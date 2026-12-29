import unittest

from lab.release_capacity import MEASURED, STALL, require

COMPLETE = dict.fromkeys(MEASURED, 1.0) | {
    "switches": 1300,
    "endpoints": 62400,
    "rounds": 36,
    "stalled": 7800,
    "remaining": 0,
    "coverage": 1.0,
    "restored_switches": 1300,
    "restored_endpoints": 62400,
    "worker_remaining": 0,
    "worker_queue_age_s": float(STALL),
}


class Evidence(unittest.TestCase):
    """The release gate publishes nothing when an observation is missing or short."""

    def test_complete_observations_are_accepted(self):
        require(COMPLETE)

    def test_missing_observations_are_refused(self):
        for key in ("wal_bytes", "backup_bytes", "restore_s", "worker_queue_age_s", "remaining"):
            with self.subTest(absent=key), self.assertRaises(SystemExit):
                require({name: value for name, value in COMPLETE.items() if name != key})

    def test_short_or_unrecovered_runs_are_refused(self):
        for key, value in (
            ("switches", 1299),
            ("endpoints", 62399),
            ("rounds", 35),
            ("remaining", 1),
            ("coverage", 62399 / 62400),
            ("restored_endpoints", 0),
            ("backup_s", None),
            ("worker_queue_age_s", STALL - 1.0),
            ("worker_remaining", 1),
        ):
            with self.subTest(observation=key), self.assertRaises(SystemExit):
                require(COMPLETE | {key: value})


if __name__ == "__main__":
    unittest.main()
