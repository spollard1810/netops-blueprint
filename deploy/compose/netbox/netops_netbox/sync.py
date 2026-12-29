"""Write observed endpoints to NetBox: only rows that changed, in bulk, in one transaction.

A move is recorded in NetBox's change log (old and new port). Coming, going, VLAN, IP and name updates are not: they
would fill the log without helping anyone find a device. A later sighting in the same place only moves the times: no
change record, event or `last_updated`. Reading the same answer again writes nothing.
"""

import uuid
from datetime import timedelta
from functools import partial
from itertools import batched

from core.choices import ObjectChangeActionChoices
from core.models import ObjectType
from dcim.models import Device, Interface
from django.db import connection, transaction
from django.db.models import Case, Value, When
from django.utils import timezone
from extras.models import CachedValue
from netbox.search.backends import search_backend

from netops_inventory import endpoints

from .models import CURRENT, NAC_FIELDS, Endpoint, EndpointKindChoices, EndpointStatusChoices

BATCH = 1000
LOCK = 0x6E65746F  # one run at a time, whoever starts it
FORGET = timedelta(
    days=90
)  # missing this long is dropped, like Netdisco's expire_nodes; known cameras stay
USER_NAME = "netdisco-sync"
STORED = (
    "id",
    "mac",
    "switch",
    "port",
    "vlan",
    "ip",
    "hostname",
    "status",
    "kind",
    "asset_id",
    "device_id",
    "interface_id",
    "source",
    "observed",
    "basis",
    "retained",
)
WRITTEN = (
    "status",
    "kind",
    "switch",
    "port",
    "device",
    "interface",
    "vlan",
    "ip",
    "hostname",
    "asset",
    "since",
    "moved",
    "missing_since",
    "source",
    "observed",
    "collected",
    "basis",
    "retained",
    "last_updated",
)
TYPE_TIMES = ("nac_collected", "nac_reported")


def cameras():
    """{mac: device id} of the cameras NetBox knows (custom field cam_mac, docs/cameras.md)."""
    rows = Device.objects.filter(custom_field_data__cam_mac__isnull=False).values_list(
        "pk", "custom_field_data"
    )
    return {mac: pk for pk, data in rows if (mac := endpoints.normalize(data.get("cam_mac")))}


def kind(asset, category):
    """A camera is one NetBox has a record of, or one the access control system recognizes."""
    camera = asset or category == endpoints.CAMERA
    return EndpointKindChoices.CAMERA if camera else EndpointKindChoices.OTHER


def _known():
    result = {}
    for row in Endpoint.objects.values(*STORED):
        row["mac"] = endpoints.normalize(row["mac"])
        row["ip"] = str(row["ip"].ip) if row["ip"] else None
        result[row["mac"]] = row
    return result


def _links(located):
    """NetBox devices and interfaces for the reported names; absent ones stay unlinked."""
    names = {s["switch"] for s in located.values()}
    devices = dict(Device.objects.filter(name__in=names).values_list("name", "pk"))
    ports = {
        (device, name): pk
        for device, name, pk in Interface.objects.filter(device__in=devices.values()).values_list(
            "device_id", "name", "pk"
        )
    }
    return {
        mac: (devices.get(s["switch"]), ports.get((devices.get(s["switch"]), s["port"])))
        for mac, s in located.items()
    }


def _one_at_a_time():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])


def _update(rows, names):
    """Write these fields of the rows. After an outage every endpoint of the network changes at once. Django's bulk_update
    makes a condition for each field of each row, and all of them before the first write: gigabytes, and many minutes."""
    fields = [Endpoint._meta.get_field(name) for name in names]
    columns = [f'"{field.column}"' for field in fields]
    # Without the length: a text that is too long is an error, never cut.
    kinds = [field.db_type(connection).partition("(")[0] for field in fields]
    query = (
        f"UPDATE {Endpoint._meta.db_table} AS e SET {', '.join(f'{name} = v.{name}' for name in columns)} "
        f"FROM unnest(%s::bigint[], {', '.join(f'%s::{kind}[]' for kind in kinds)}) "
        f"AS v(id, {', '.join(columns)}) WHERE e.id = v.id"
    )
    with connection.cursor() as cursor:
        for some in batched(rows, BATCH):
            values = (
                [field.get_db_prep_save(getattr(row, field.attname), connection) for row in some]
                for field in fields
            )
            cursor.execute(query, [[row.pk for row in some], *values])


def _search_again(rows):
    """Renew these endpoints in the search index. NetBox takes the old entries out one endpoint at a time, which takes minutes when
    the whole network got other addresses or names."""
    kind = ObjectType.objects.get_for_model(Endpoint)
    for some in batched(rows, BATCH):
        old = CachedValue.objects.filter(object_type=kind, object_id__in=[row.pk for row in some])
        old._raw_delete(old.db)
        search_backend.cache(some, remove_existing=False)


@transaction.atomic
def identify(records, *, source=""):
    """Store what each MAC is (netops_inventory.endpoints.IDENTITY); return how many of them NetBox has, and changed.

    Only adds to what Netdisco found: it never creates an endpoint and says nothing about where one is. An empty value
    keeps the last one, marked as such. `records` are all the source has now: a type it no longer says anything about is
    marked stale. A record may carry "collected" (when its newest message arrived), "reported" (the source's own time)
    and "omitted" (the names that message lacked).
    """
    _one_at_a_time()
    records = {record["mac"]: record for record in records}
    now = timezone.now()
    if not records:
        typed = Endpoint.objects.filter(nac_stale=False).exclude(**dict.fromkeys(NAC_FIELDS, ""))
        return {"found": 0, "changed": typed.update(nac_stale=True, last_updated=now)}
    room = {name: Endpoint._meta.get_field(name).max_length for name in (*NAC_FIELDS, "nac_reported")}
    found, changed, reread = 0, [], []
    for endpoint in Endpoint.objects.all():
        if record := records.get(endpoints.normalize(endpoint.mac)):
            found += 1
            new = {name: (record[name] or getattr(endpoint, name))[: room[name]] for name in NAC_FIELDS}
            omitted = record.get("omitted", [name for name in NAC_FIELDS if not record[name]])
            new["nac_retained"] = ",".join(name for name in omitted if new.get(name))
            new["kind"] = kind(endpoint.asset_id, new["category"])
            new["nac_source"], new["nac_stale"] = source, False
            times = {
                "nac_collected": record.get("collected"),
                "nac_reported": record.get("reported", "")[: room["nac_reported"]],
            }
        elif not endpoint.nac_stale and any(getattr(endpoint, name) for name in NAC_FIELDS):
            new, times = {"nac_stale": True}, {}
        else:
            continue
        differs = any(getattr(endpoint, name) != value for name, value in new.items())
        if differs:
            endpoint.last_updated = now
            changed.append(endpoint)
        elif any(getattr(endpoint, name) != value for name, value in times.items()):
            reread.append(endpoint)  # it says the same again, later: only the times move
        else:
            continue
        for name, value in (new | times).items():
            setattr(endpoint, name, value)
    written = (
        *NAC_FIELDS,
        *TYPE_TIMES,
        "kind",
        "nac_retained",
        "nac_source",
        "nac_stale",
        "last_updated",
    )
    _update(changed, written)
    _update(reread, TYPE_TIMES)
    return {"found": found, "changed": len(changed)}


@transaction.atomic
def unconfirmed(reason=endpoints.UNREADABLE):
    """The source cannot be read: nothing is known to be current. The last known ports and their times stay."""
    _one_at_a_time()
    return Endpoint.objects.filter(status__in=CURRENT).update(
        status=EndpointStatusChoices.STALE, basis=reason, last_updated=timezone.now()
    )


def _sighted_again(rows, now):
    """[(id, time the source saw it)] of endpoints found where and as they were: only the times move."""
    if not rows:
        return
    ids, times = map(list, zip(*rows, strict=True))
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE netops_netbox_endpoint AS e SET observed = v.observed, collected = %s "
            "FROM unnest(%s::bigint[], %s::timestamptz[]) AS v(id, observed) WHERE e.id = v.id",
            [now, ids, times],
        )


@transaction.atomic
def apply(
    sightings,
    *,
    source="",
    uplinks=(),
    doubtful=(),
    own=(),
    polled=(),
    held=(),
    now=None,
    tell=None,
):
    """Store where every MAC is now; return how many rows each kind of change touched. `held` switches answered, but
    their reading is not believed yet. `tell` gets what happened, once it is stored (events.endpoints); not on the very
    first run, when everything is new."""
    _one_at_a_time()
    now = now or timezone.now()
    located = endpoints.locate(sightings, set(uplinks), set(own), set(doubtful))
    known, held = _known(), set(held)
    polled = set(polled) - held
    endpoints.hold(known, located)
    result = endpoints.compare(known, located, polled)
    proof = {
        mac: endpoints.evidence(known.get(mac), sighting, polled, held) | {"source": source}
        for mac, sighting in located.items()
    }
    links, assets = _links(located), cameras()
    # The same port of the same device under another name: the switch was renamed, nothing was replugged.
    renamed = {
        mac
        for mac in result["moved"]
        if known[mac]["device_id"]
        and (known[mac]["device_id"], known[mac]["port"]) == (links[mac][0], located[mac]["port"])
    }
    result["moved"] = [mac for mac in result["moved"] if mac not in renamed]
    result["changed"].extend(renamed)

    touched = {mac for macs in result.values() for mac in macs}
    sighted = []
    for mac, before in known.items():
        if mac in touched:
            continue
        link = links.get(mac, (before["device_id"], before["interface_id"]))
        new = proof.get(mac)
        # A switch, port or camera added to NetBox later, a camera whose record went away, or other grounds.
        if (
            (before["device_id"], before["interface_id"]) != link
            or before["asset_id"] != assets.get(mac)
            or (new and any(before[key] != new[key] for key in ("source", "basis", "retained")))
        ):
            result["changed"].append(mac)
        elif new and before["observed"] != new["observed"]:
            sighted.append((before["id"], new["observed"]))

    def fill(endpoint, mac):
        endpoint.asset_id = assets.get(mac)
        endpoint.kind = kind(endpoint.asset_id, endpoint.category)
        endpoint.last_updated = now
        if mac not in located:
            return endpoint
        sighting = located[mac]
        # A sighting at another time or place is a new one; the same one keeps when it was first read.
        if (endpoint.switch, endpoint.port, endpoint.observed) != (
            sighting["switch"],
            sighting["port"],
            proof[mac]["observed"],
        ):
            endpoint.collected = now
        endpoint.status = endpoints.state(sighting, polled)
        endpoint.missing_since = None
        endpoint.switch, endpoint.port = sighting["switch"], sighting["port"]
        endpoint.device_id, endpoint.interface_id = links[mac]
        endpoint.vlan = sighting.get("vlan")
        # Keep the last known address and name when this run has none.
        endpoint.ip = sighting.get("ip") or endpoint.ip
        endpoint.hostname = sighting.get("hostname") or endpoint.hostname
        for name, value in proof[mac].items():
            setattr(endpoint, name, value)
        return endpoint

    new = [
        fill(Endpoint(mac=mac, formats=endpoints.formats(mac), first_seen=now, since=now), mac)
        for mac in result["new"]
    ]
    Endpoint.objects.bulk_create(new, batch_size=BATCH)

    def write(macs, rows):
        _update([rows[known[mac]["id"]] for mac in macs], WRITTEN)
        # Bulk writes send no signals, so refresh the search index here. It has an endpoint's address and name, not its place.
        _search_again(
            [
                rows[known[mac]["id"]]
                for mac in macs
                if any(
                    located.get(mac, {}).get(key) not in (None, "", known[mac][key])
                    for key in ("ip", "hostname")
                )
            ]
        )

    stored = Endpoint.objects.in_bulk([known[mac]["id"] for mac in result["moved"]])
    moves, request = [], uuid.uuid4()
    for mac in result["moved"]:
        endpoint = stored[known[mac]["id"]]
        endpoint.snapshot()
        fill(endpoint, mac)
        endpoint.since = endpoint.moved = now
        change = endpoint.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        change.user_name, change.request_id = USER_NAME, request
        moves.append(change)
    write(result["moved"], stored)
    # Some at a time: after an outage of Netdisco this is every endpoint of the network.
    for macs in batched(result["changed"], BATCH):
        rows = Endpoint.objects.in_bulk([known[mac]["id"] for mac in macs])
        for mac in macs:
            fill(rows[known[mac]["id"]], mac)
        write(macs, rows)
    if moves:
        type(moves[0]).objects.bulk_create(moves, batch_size=BATCH)
    _sighted_again(sighted, now)
    Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["missing"]]).update(
        status=EndpointStatusChoices.MISSING,
        basis=endpoints.GONE,
        missing_since=now,
        last_updated=now,
    )
    Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["stale"]]).update(
        status=EndpointStatusChoices.STALE,
        basis=Case(
            When(switch__in=held, then=Value(endpoints.PARTIAL)), default=Value(endpoints.UNREAD)
        ),
        last_updated=now,
    )
    if tell and known:
        gone = Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["missing"]])
        moved = [(stored[known[mac]["id"]], known[mac]) for mac in result["moved"]]
        happened = [("new", endpoint, None) for endpoint in new]
        happened += [("moved", e, {"switch": k["switch"], "port": k["port"]}) for e, k in moved]
        # A flow may act on a port it is told about, so one that is not certain is not told.
        happened = [h for h in happened if h[1].status == EndpointStatusChoices.ACTIVE]
        happened += [("missing", endpoint, None) for endpoint in gone]
        if happened:
            transaction.on_commit(partial(tell, happened))
    old = Endpoint.objects.filter(
        status=EndpointStatusChoices.MISSING, missing_since__lt=now - FORGET, switch__in=polled
    )
    result["forgotten"] = list(old.filter(asset=None).values_list("mac", flat=True))
    old.filter(asset=None).delete()
    search_backend.cache(new, remove_existing=False)
    return {kind: len(macs) for kind, macs in result.items()}
