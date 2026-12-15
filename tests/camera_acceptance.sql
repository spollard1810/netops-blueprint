-- Disposable database only. All generated rows and changes roll back.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE tracker;
SELECT netops.observe('[{"mac":"02:00:ff:00:00:01","name":"west.Dock","last":{"device":"leaf-01","port":"Ethernet1","seen":"2026-01-01T10:00:00Z"}}]', '2026-01-01 10:00:01+00');
SELECT netops.observe('[{"mac":"02:00:ff:00:00:01","name":"west.Dock","last":{"device":"leaf-02","port":"Ethernet5","seen":"2026-01-01T10:02:00Z"}}]', '2026-01-01 10:02:01+00');
SELECT netops.observe('[{"mac":"02:00:ff:00:00:01","name":"east.Old","last":{"device":"leaf-01","port":"Ethernet1","seen":"2026-01-01T10:01:00Z"}}]', '2026-01-01 10:01:01+00');
SELECT netops.observe('[{"mac":"02:00:ff:00:00:01","name":"west.Renamed","last":null}]', '2026-01-01 10:03:00+00');
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM netops.camera WHERE mac='02:00:ff:00:00:01' AND name='west.Renamed'
        AND location->>'device'='leaf-02' AND location->>'port'='Ethernet5' AND seen='2026-01-01 10:02:00+00')
    THEN RAISE EXCEPTION 'Movement, rename or monotonic observation failed'; END IF;
    IF has_table_privilege('tracker','netops.camera','DELETE,UPDATE,TRUNCATE,INSERT')
    THEN RAISE EXCEPTION 'Tracker must only write through the observation function'; END IF;
END $$;
RESET ROLE;
INSERT INTO netops.camera(mac,name,checked,status,seen,location)
SELECT ('02:fa:'||substr(lpad(to_hex(i),8,'0'),1,2)||':'||substr(lpad(to_hex(i),8,'0'),3,2)||':'||substr(lpad(to_hex(i),8,'0'),5,2)||':'||substr(lpad(to_hex(i),8,'0'),7,2))::macaddr,
       'nvr-'||i%11||'.camera'||i, now(),'{}',now()-i*interval '1 minute','{}'
FROM generate_series(1,10000) i;
ANALYZE netops.camera;
EXPLAIN (ANALYZE,BUFFERS) SELECT location FROM netops.camera WHERE mac='02:fa:00:00:00:02';
EXPLAIN (ANALYZE,BUFFERS) SELECT name FROM netops.camera ORDER BY seen DESC NULLS LAST, mac LIMIT 20;
EXPLAIN (ANALYZE,BUFFERS) SELECT name FROM netops.camera WHERE lower(name) LIKE 'nvr-4.camera10%' ORDER BY lower(name),mac LIMIT 20;
ROLLBACK;
