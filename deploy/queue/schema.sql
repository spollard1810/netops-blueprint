-- Dedicated operations database. Run as the non-login schema owner, never in NetBox/Netdisco.
BEGIN;
CREATE SCHEMA IF NOT EXISTS refresh;
REVOKE ALL ON SCHEMA refresh FROM PUBLIC;
CREATE SEQUENCE IF NOT EXISTS refresh.fence;
CREATE TABLE IF NOT EXISTS refresh.work (
  site text NOT NULL, asset text NOT NULL,
  action text NOT NULL CHECK(action IN ('macsuck','arpnip')),
  identity_hash text NOT NULL,
  allow_event boolean NOT NULL DEFAULT false,
  min_gap integer NOT NULL CHECK(min_gap BETWEEN 60 AND 3600),
  period integer CHECK(period BETWEEN min_gap AND 86400),
  slot integer GENERATED ALWAYS AS
    ((('x'||substr(md5(site||':'||asset||':'||action),1,7))::bit(28))::integer) STORED,
  next_poll timestamptz,
  generation bigint NOT NULL DEFAULT 0, claimed bigint NOT NULL DEFAULT 0,
  first_at timestamptz, last_at timestamptz, due_at timestamptz,
  urgent boolean NOT NULL DEFAULT false,
  not_before timestamptz NOT NULL DEFAULT 'epoch',
  lease bigint, claimed_at timestamptz, expires timestamptz,
  attempts integer NOT NULL DEFAULT 0, failure text,
  last_success timestamptz, submitted bigint NOT NULL DEFAULT 0,
  PRIMARY KEY(site,asset,action),
  CHECK (NOT allow_event OR action='macsuck'),
  CHECK ((lease IS NULL) = (expires IS NULL))
) WITH (fillfactor=80);
CREATE INDEX IF NOT EXISTS work_due ON refresh.work (greatest(due_at,not_before))
  WHERE due_at IS NOT NULL AND lease IS NULL AND attempts<3;
CREATE UNIQUE INDEX IF NOT EXISTS work_one_per_device ON refresh.work(site,asset) WHERE lease IS NOT NULL;
CREATE INDEX IF NOT EXISTS work_lease ON refresh.work(expires) WHERE lease IS NOT NULL;
CREATE INDEX IF NOT EXISTS work_tick ON refresh.work(next_poll) WHERE period IS NOT NULL;

-- A receiver can only dirty pre-admitted MAC keys. No arbitrary inserts, ports or commands.
CREATE OR REPLACE FUNCTION refresh.events(p_site text, assets text[]) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  stamp timestamptz := statement_timestamp();
  accepted bigint;
BEGIN
  IF cardinality(assets) NOT BETWEEN 1 AND 10000 OR assets IS NULL THEN
    RAISE EXCEPTION 'expected between 1 and 10000 switch names';
  END IF;
  WITH burst AS (
    SELECT asset,count(*) AS n FROM unnest(assets) t(asset) GROUP BY asset
  ), locked AS MATERIALIZED (
    SELECT w.site,w.asset,b.n FROM refresh.work w JOIN burst b USING(asset)
    WHERE w.site=p_site AND w.action='macsuck' AND w.allow_event AND w.attempts<3
    ORDER BY w.asset FOR UPDATE OF w
  ), changed AS (
    UPDATE refresh.work w SET
      generation=w.generation+b.n,
      first_at=least(w.first_at,stamp), last_at=greatest(w.last_at,stamp),
      due_at=CASE WHEN w.urgent THEN w.due_at ELSE
        least(least(w.first_at,stamp)+interval '120 seconds',
              greatest(w.last_at,stamp)+make_interval(secs=>15+w.slot%15)) END
    FROM locked b WHERE w.site=b.site AND w.asset=b.asset AND w.action='macsuck'
    RETURNING b.n
  ) SELECT coalesce(sum(n),0) INTO accepted FROM changed;
  RETURN accepted;
END $$;
REVOKE ALL ON FUNCTION refresh.events(text,text[]) FROM PUBLIC;

CREATE OR REPLACE FUNCTION refresh.operator(p_site text, p_asset text, p_action text) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  WITH changed AS (
    UPDATE refresh.work SET generation=generation+1,urgent=true,
      first_at=coalesce(first_at,statement_timestamp()),last_at=greatest(last_at,statement_timestamp()),
      due_at=statement_timestamp()
    WHERE site=p_site AND asset=p_asset AND action=p_action AND attempts<3 RETURNING 1
  ) SELECT EXISTS(SELECT FROM changed)
$$;
REVOKE ALL ON FUNCTION refresh.operator(text,text,text) FROM PUBLIC;

CREATE OR REPLACE VIEW refresh.metrics AS
SELECT count(*) AS targets,
       count(*) FILTER(WHERE due_at IS NOT NULL AND lease IS NULL AND attempts<3) AS pending,
       count(*) FILTER(WHERE lease IS NOT NULL) AS in_flight,
       count(*) FILTER(WHERE expires<=now()) AS expired,
       count(*) FILTER(WHERE attempts>=3) AS failed,
       coalesce(max(extract(epoch FROM now()-least(first_at,CASE WHEN lease IS NOT NULL THEN claimed_at END))) FILTER(WHERE attempts<3),0)::double precision AS oldest_seconds,
       coalesce(sum(generation),0)::bigint AS signals,
       coalesce(sum(submitted),0)::bigint AS submissions
FROM refresh.work;
COMMIT;
