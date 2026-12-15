-- Run as the netdisco database owner. No changes to Netdisco-managed tables.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA IF NOT EXISTS netops;
CREATE TABLE IF NOT EXISTS netops.camera (
    mac macaddr PRIMARY KEY,
    name text COLLATE "C" NOT NULL,
    checked timestamptz NOT NULL,
    status jsonb NOT NULL,
    seen timestamptz,
    location jsonb,
    CHECK ((location IS NULL) = (seen IS NULL))
);
CREATE INDEX IF NOT EXISTS camera_name ON netops.camera (lower(name),mac);
CREATE INDEX IF NOT EXISTS camera_seen ON netops.camera (seen DESC NULLS LAST,mac);
CREATE OR REPLACE FUNCTION netops.observe(batch jsonb, observed_at timestamptz)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    INSERT INTO netops.camera AS old (mac,name,checked,status,seen,location)
    SELECT (item->>'mac')::macaddr,item->>'name',observed_at,item - 'last',
           (item#>>'{last,seen}')::timestamptz,
           CASE WHEN item#>>'{last,seen}' IS NOT NULL THEN item->'last' END
    FROM jsonb_array_elements(batch) AS items(item)
    WHERE item#>>'{last,seen}' IS NULL OR (item#>>'{last,seen}')::timestamptz <= least(observed_at,statement_timestamp()+interval '5 seconds')
    ON CONFLICT (mac) DO UPDATE SET
        name = CASE WHEN excluded.checked > old.checked THEN excluded.name ELSE old.name END,
        status = CASE WHEN excluded.checked > old.checked THEN excluded.status ELSE old.status END,
        checked = greatest(old.checked,excluded.checked),
        seen = greatest(old.seen,excluded.seen),
        location = CASE WHEN old.seen IS NULL OR excluded.seen > old.seen THEN excluded.location ELSE old.location END
    WHERE (excluded.checked > old.checked AND excluded.status IS DISTINCT FROM old.status)
           OR excluded.seen > old.seen OR (old.seen IS NULL AND excluded.seen IS NOT NULL);
$$;
REVOKE ALL ON FUNCTION netops.observe(jsonb,timestamptz) FROM PUBLIC;
GRANT SELECT (ip,port,status) ON public.device_port_power TO tracker;
GRANT SELECT (ip,last_discover) ON public.device TO tracker;
GRANT USAGE ON SCHEMA netops TO tracker;
GRANT SELECT ON netops.camera TO tracker;
GRANT EXECUTE ON FUNCTION netops.observe(jsonb,timestamptz) TO tracker;
COMMIT;
