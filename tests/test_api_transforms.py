import json
import unittest

from netops import api_transforms
from netops.api_transforms import apply, catalog, check, register


def step(transform, **args):
    return {"name": transform, "args": args} if args else {"name": transform}


class Transforms(unittest.TestCase):
    def test_vendor_values_become_canonical(self):
        cases = [
            ("  CORE-SW01.Example ", [step("trim"), step("lowercase")], "core-sw01.example"),
            ("00-1A-2B-3C-4D-5E", [step("normalize_mac")], "00:1a:2b:3c:4d:5e"),
            ("001a.2b3c.4d5e", [step("normalize_mac")], "00:1a:2b:3c:4d:5e"),
            ("2001:0DB8:0000::0001", [step("validate_ip")], "2001:db8::1"),
            ("192.0.2.0/255.255.255.0", [step("validate_cidr")], "192.0.2.0/24"),
            ("120", [step("validate_vlan")], 120),
            ("2026-03-01T10:30:00+02:00", [step("to_utc")], "2026-03-01T08:30:00Z"),
            (1767225600000, [step("from_epoch", unit="milliseconds")], "2026-01-01T00:00:00Z"),
            ("10, 20-22,10", [step("expand_ranges"), step("unique")], [10, 20, 21, 22]),
            (
                "GigabitEthernet1/0/1",
                [
                    step("replace", old="GigabitEthernet", new="Gi"),
                    step("matches", pattern=r"(?:Gi|Te)[0-9]+/[0-9]+/[0-9]+"),
                ],
                "Gi1/0/1",
            ),
            (
                "rack 4 | floor 2 | hq ",
                [
                    step("split", separator="|"),
                    step("select", index=-1),
                    step("trim"),
                    step("uppercase"),
                ],
                "HQ",
            ),
            (
                [["a"], ["b", "a"]],
                [step("flatten"), step("unique"), step("join", separator=";")],
                "a;b",
            ),
            (2, [step("lookup", table={"1": "up", "2": "down"})], "down"),
            (True, [step("lookup", table={"true": "online", "false": "offline"})], "online"),
            (
                "12.345",
                [step("to_decimal"), step("round", places=2), step("range", minimum=0, maximum=None)],
                12.35,
            ),
        ]
        for value, steps, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(apply(value, steps), expected)

    def test_zero_false_and_missing_stay_distinct(self):
        fallback = [step("default", fallback=7)]
        self.assertEqual(apply(0, fallback), 0)
        self.assertIs(apply(False, fallback), False)
        self.assertEqual(apply(None, fallback), 7)
        self.assertEqual(apply(0, [step("required"), step("to_integer")]), 0)
        self.assertIsNone(apply(None, [step("trim"), step("validate_ip")]))
        self.assertEqual(apply(None, [step("trim"), step("default", fallback="none")]), "none")
        self.assertEqual(apply(True, [step("conditional", equals=1, then="yes", otherwise="no")]), "no")
        self.assertEqual(apply([1, True, 1], [step("unique")]), [1, True])

    def test_bad_values_are_rejected(self):
        cases = [
            (True, step("to_integer")),
            ("1.5", step("to_integer")),
            ("1e999", step("to_integer")),
            ("nan", step("to_decimal")),
            (float("inf"), step("round", places=1)),
            (0, step("validate_vlan")),
            (4095, step("validate_vlan")),
            (True, step("validate_vlan")),
            ("fe80::1%eth0", step("validate_ip")),
            ("192.0.2.5/24", step("validate_cidr")),
            ("00:00:00:00:00:00", step("normalize_mac")),
            ("00:1a-2b:3c:4d:5e", step("normalize_mac")),
            ("2026-01-01T00:00:00", step("to_utc")),
            (0, step("from_epoch", unit="seconds")),
            ("1-100000", step("expand_ranges")),
            ("22-20", step("expand_ranges")),
            ("a" * 200, step("matches", pattern="a+")),
            ([], step("required")),
            ("abc", step("length", minimum=1, maximum=2)),
            ("5", step("range", minimum=0, maximum=10)),
            ("other", step("enum", values=["online", "offline"])),
            (3, step("lookup", table={"1": "up"})),
            ([1], step("select", index=1)),
            ("a" * 4000, step("replace", old="a", new="bb")),
            ({"nested": 1}, step("required")),
        ]
        for value, one in cases:
            with self.subTest(step=one["name"], value=str(value)[:20]), self.assertRaises(ValueError):
                apply(value, [one])

    def test_errors_do_not_quote_the_value(self):
        for one in (step("validate_ip"), step("to_utc"), step("to_integer")):
            with self.subTest(step=one["name"]), self.assertRaises(ValueError) as caught:
                apply("hunter2-token", [one])
            self.assertNotIn("hunter2", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)

    def test_unsafe_or_unknown_steps_fail_the_check(self):
        patterns = [
            r"(a+)+",
            r"(a|aa)*b",
            r"(?:a?){30}",
            r"a*a*a*a*b",
            r"(\w)\1",
            r"(?=a)a",
            "(",
            "a" * 129,
        ]
        bad = [step("matches", pattern=pattern) for pattern in patterns] + [
            step("eval"),
            step("replace"),
            step("trim", extra=1),
            step("replace", old="", new="x"),
            step("round", places=True),
            step("default", fallback=float("nan")),
            step("range", minimum=2, maximum=1),
            {"name": "trim", "code": "x"},
            "trim",
        ]
        for one in bad:
            with self.subTest(step=one), self.assertRaises(ValueError):
                check([one])
        with self.assertRaises(ValueError):
            check([step("trim")] * 33)

    def test_every_catalog_entry_is_usable_as_shown(self):
        entries = json.loads(json.dumps(catalog(), allow_nan=False))
        for entry in entries:
            with self.subTest(name=entry["name"]):
                check([{"name": entry["name"], "args": entry["args"]}])

    def test_a_reviewed_function_can_be_registered(self):
        self.addCleanup(api_transforms._REGISTRY.pop, "test_strip_suffix", None)

        @register("test_strip_suffix", label="Strip suffix", args={"suffix": ".example.test"})
        def strip_suffix(value, suffix):
            if not value.endswith(suffix):
                raise KeyError(value)
            return value.removesuffix(suffix)

        steps = [step("lowercase"), step("test_strip_suffix", suffix=".example.test")]
        self.assertEqual(apply("AP-7.Example.Test", steps), "ap-7")
        self.assertIn("test_strip_suffix", [entry["name"] for entry in catalog()])
        with self.assertRaises(ValueError) as caught:
            apply("private-host", steps)
        self.assertNotIn("private-host", str(caught.exception))
        with self.assertRaises(ValueError):
            check([step("test_strip_suffix", suffix=1)])
        for taken in ("test_strip_suffix", "trim"):
            with self.subTest(name=taken), self.assertRaises(ValueError):
                register(taken, label="Again")(strip_suffix)


if __name__ == "__main__":
    unittest.main()
