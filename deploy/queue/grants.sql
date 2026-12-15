-- Run as the schema owner after the DBA creates these NOLOGIN groups in the inbox database.
BEGIN;
GRANT USAGE ON SCHEMA refresh TO refresh_receiver, refresh_operator, refresh_worker, refresh_monitor;
GRANT EXECUTE ON FUNCTION refresh.events(text,text[]) TO refresh_receiver;
GRANT EXECUTE ON FUNCTION refresh.operator(text,text,text) TO refresh_operator;
GRANT SELECT ON refresh.metrics TO refresh_monitor;
GRANT USAGE ON SEQUENCE refresh.fence TO refresh_worker;
GRANT SELECT ON refresh.work TO refresh_worker;
GRANT UPDATE (generation,claimed,first_at,last_at,due_at,urgent,not_before,lease,claimed_at,
              expires,attempts,failure,last_success,submitted,next_poll) ON refresh.work TO refresh_worker;
-- The installer owns registration; a worker cannot add targets or change identity pins.
COMMIT;
