"""PostgreSQL refresh inbox. Netdisco, not this queue, performs collection."""

from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path

from psycopg.types.json import Jsonb

from netops_inventory.model import Device, inventory

from . import bootstrap, change


@dataclass(frozen=True)
class Target:
    device: Device
    pin: dict
    action: str

    @property
    def key(self):
        return self.device.site, self.device.name, self.action

    @cached_property
    def fingerprint(self):
        return change.digest([asdict(self.device), self.pin, self.action])


def targets(root: Path):
    devices = inventory(root / "devices.yml")
    result = {}
    for path in sorted((root / "sites").glob("*.yml")):
        policy, scope = bootstrap.site(devices, path)
        if policy["site"] != path.stem:
            raise ValueError("site name mismatch")
        if policy["mode"] != "live":
            continue
        for name, pin in policy["switches"].items():
            for action in ("macsuck", "arpnip") if pin.get("gateway") else ("macsuck",):
                t = Target(scope[name], pin, action)
                result[t.key] = t
    if not result:
        raise ValueError("no live sites: stop the worker before decommissioning")
    return result


# Three partial-index probes, one round trip. Idle ticks take no locks and do no writes.
READY = """SELECT
 EXISTS(SELECT FROM refresh.work WHERE period IS NOT NULL AND next_poll<=now() AND attempts<3) AS tick,
 EXISTS(SELECT FROM refresh.work WHERE lease IS NOT NULL) AS active,
 EXISTS(SELECT FROM refresh.work WHERE lease IS NULL AND attempts<3 AND due_at IS NOT NULL
           AND greatest(due_at,not_before)<=now()) AS pending"""


# First future UTC slot, independent of membership, restart time and local clock changes.
SLOT = "to_timestamp((floor((extract(epoch FROM now())-slot%period)/period)+1)*period+slot%period)"


def register(conn, scope, period=None):
    if period is not None and not 300 <= period <= 86400:
        raise ValueError("reconciliation period must be 300..86400 seconds")
    rows = []
    for t in scope.values():
        legacy = t.device.model.startswith("Catalyst 2960")
        rows.append(
            dict(
                site=t.device.site,
                asset=t.device.name,
                action=t.action,
                identity_hash=t.fingerprint,
                allow_event=bool(t.pin["ports"]) and t.action == "macsuck",
                min_gap=180 if legacy else 60,
                period=max(600, period) if legacy and period else period,
            )
        )
    if not rows:
        raise ValueError("refusing empty registry")
    with conn.transaction():
        conn.execute("LOCK TABLE refresh.work IN SHARE ROW EXCLUSIVE MODE")
        conn.execute(
            """CREATE TEMP TABLE desired ON COMMIT DROP AS SELECT * FROM jsonb_to_recordset(%s)
            AS r(site text, asset text, action text,identity_hash text,allow_event boolean,min_gap integer,period integer)""",
            (Jsonb(rows),),
        )
        conn.execute("CREATE UNIQUE INDEX ON desired(site,asset,action,identity_hash)")
        conn.execute("""DELETE FROM refresh.work w WHERE NOT EXISTS
            (SELECT FROM desired d WHERE (d.site,d.asset,d.action,d.identity_hash)=(w.site,w.asset,w.action,w.identity_hash))""")
        conn.execute("""INSERT INTO refresh.work(site,asset,action,identity_hash,allow_event,min_gap,period)
            SELECT * FROM desired ON CONFLICT (site,asset,action) DO UPDATE SET period=excluded.period,
            next_poll=NULL WHERE refresh.work.period IS DISTINCT FROM excluded.period""")
        conn.execute(
            f"UPDATE refresh.work SET next_poll={SLOT} WHERE period IS NOT NULL AND next_poll IS NULL"
        )


def tick(conn):
    # Missed intervals collapse into one refresh. Never push an earlier request out.
    return conn.execute(f"""UPDATE refresh.work SET next_poll={SLOT},
        generation=generation+1,first_at=coalesce(first_at,now()),last_at=now(),
        due_at=least(due_at,now()) WHERE period IS NOT NULL AND next_poll<=now() AND attempts<3""").rowcount


# A single dispatcher holds a session advisory lock. Claims commit before API calls;
# producers can mark leased keys dirty without waiting on network I/O.
CLAIM = """
WITH busy AS MATERIALIZED (SELECT site,asset FROM refresh.work WHERE lease IS NOT NULL),
slots AS (SELECT site,count(*) AS used FROM busy GROUP BY site),
ready AS MATERIALIZED (
 SELECT w.site,w.asset,w.action,coalesce(s.used,0) AS used,
        w.first_at - CASE WHEN w.urgent THEN interval '120 seconds' ELSE interval '0' END AS rank_at,
        row_number() OVER(PARTITION BY w.site,w.asset ORDER BY w.first_at - CASE WHEN w.urgent THEN interval '120 seconds' ELSE interval '0' END,w.action) AS device_rank
 FROM refresh.work w LEFT JOIN slots s USING(site)
 WHERE w.lease IS NULL AND w.attempts<3 AND w.due_at IS NOT NULL AND greatest(w.due_at,w.not_before)<=now()
 AND coalesce(s.used,0)<%(site)s AND NOT EXISTS(SELECT FROM busy b WHERE b.asset=w.asset AND b.site=w.site)
), ranked AS (
 SELECT *, row_number() OVER(PARTITION BY site ORDER BY rank_at,asset) AS pos
 FROM ready WHERE device_rank=1
), picked AS (
 SELECT w.site,w.asset,w.action FROM ranked r JOIN refresh.work w USING(site,asset,action)
 WHERE r.pos+r.used<=%(site)s AND w.lease IS NULL AND w.attempts<3
 AND w.due_at IS NOT NULL AND greatest(w.due_at,w.not_before)<=now()
 ORDER BY r.pos+r.used, r.rank_at, r.site, r.asset
 LIMIT %(n)s FOR UPDATE OF w SKIP LOCKED
)
UPDATE refresh.work w SET lease=nextval('refresh.fence'),claimed=w.generation,claimed_at=now(),
 expires=now()+interval '120 seconds',first_at=NULL,due_at=NULL,urgent=false
FROM picked p WHERE (w.site,w.asset,w.action)=(p.site,p.asset,p.action)
RETURNING w.site,w.asset,w.action,w.identity_hash,w.lease,w.last_at,w.claimed_at,w.min_gap
"""


def claim(conn, limit, per_site):
    return conn.execute(CLAIM, {"site": per_site, "n": limit}).fetchall()


def complete(conn, leases):
    if leases:
        conn.execute(
            """UPDATE refresh.work SET lease=NULL,expires=NULL,attempts=0,failure=NULL,
            last_success=now(),not_before=now()+make_interval(secs=>min_gap)
            WHERE lease=ANY(%s::bigint[])""",
            (leases,),
        )


def defer(conn, leases, reason, delay, *, failed=False, blocked=False):
    if leases:
        conn.execute(
            """UPDATE refresh.work SET lease=NULL,expires=NULL,
            first_at=least(first_at,claimed_at), due_at=least(due_at,now()),
            not_before=now()+make_interval(secs=>%s::integer * CASE WHEN %s THEN (1 << attempts) ELSE 1 END),
            attempts=CASE WHEN %s THEN 3 WHEN %s THEN attempts+1 ELSE attempts END,failure=%s
            WHERE lease=ANY(%s::bigint[])""",
            (delay, failed, blocked, failed, reason, leases),
        )
