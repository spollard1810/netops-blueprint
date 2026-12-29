"""The integration mapper: synthetic batches in, canonical records or safe row errors out."""

import copy
import json
import unittest
from pathlib import Path

from netops import api_fetch, api_mapping

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "api"
MARKER = "synthetic-marker"
SEEN = "2026-01-02T03:04:05Z"
LATER = "2026-01-02T03:05:06Z"


def mapped(source, destination, *transforms):
    """A transform is its name, or a whole step when it takes arguments."""
    return {
        "source": source,
        "destination": destination,
        "transforms": [{"name": t} if isinstance(t, str) else t for t in transforms],
    }


def step(name, **args):
    return {"name": name, "args": args}


def field(path, kind="string", required=False):
    return {"path": path, "type": kind, "required": required}


DEFINITION = {
    "format": 1,
    "id": "device_inventory",
    "version": "1.0.0",
    "profile": "inventory_read",
    "operation": {
        "method": "GET",
        "path": "/devices",
        "status": "200",
        "media": "application/json",
        "api_version": "2.0",
        "records": "data.devices",
        "fields": [
            field("id", "integer", True),
            field("Caption", required=True),
            field("IPAddress"),
            field("EndpointIP"),
            field("Site.Name"),
            field("password"),
            field("ObservedAt"),
        ],
    },
    "overrides": {"Site.Name": {"default": "synthetic-site"}},
    "identity": "id",
    "mappings": [
        mapped("Caption", "device.name", "trim", "lowercase"),
        mapped("IPAddress", "device.management_ip", "validate_ip"),
        mapped("Site.Name", "site.name"),
        mapped("ObservedAt", "observation.timestamp"),
    ],
    "request": {
        "query": {},
        "headers": {},
        "timeout": 10,
        "rate": 1,
        "pagination": {"mode": "none", "max_pages": 1},
    },
}
ROW = {"id": 1, "Caption": " Synthetic-SW1 ", "IPAddress": "192.0.2.10", "ObservedAt": SEEN}


def batch(*rows):
    return {"data": {"devices": list(rows)}}


def problems(result):
    return [(error["row"], error["field"]) for error in result["errors"]]


class Demo(unittest.TestCase):
    def test_demo_batch_becomes_canonical_records(self):
        definition = json.loads((EXAMPLES / "device_inventory.json").read_text(encoding="utf-8"))
        sample = json.loads((EXAMPLES / "sample.json").read_text(encoding="utf-8"))
        rows = sample["data"]["devices"]
        result = api_mapping.convert(definition, [sample])
        self.assertEqual(result["errors"], [])
        self.assertTrue(rows)
        for row, record in zip(rows, result["records"], strict=True):
            self.assertEqual(record["source"]["record_id"], str(row["id"]))
            self.assertEqual(record["source"]["origin"], "urn:profile:inventory_read")
            self.assertEqual(record["device"]["name"], row["Caption"].strip().lower())
            self.assertEqual(record["device"]["management_ip"], row["IPAddress"])
            self.assertEqual(record["vlan"], {"id": row["VlanID"]})
            self.assertEqual(record["observation"], {"timestamp": row["ObservedAt"]})
            self.assertEqual(list(record["endpoint"]), ["mac"])


class Destinations(unittest.TestCase):
    def test_only_canonical_leaves_are_offered(self):
        offered = api_mapping.destinations()
        self.assertIn("endpoint.mac.addr", offered)
        self.assertIn("interface.ip.addr", offered)
        self.assertNotIn("endpoint.mac", offered)
        self.assertNotIn("transaction_id", offered)


class Convert(unittest.TestCase):
    def test_batch_spans_documents_with_one_transaction(self):
        second = {
            "id": 2,
            "Caption": "synthetic-sw2",
            "IPAddress": None,
            "Site": {"Name": "other-site"},
            "ObservedAt": LATER,
        }
        result = api_mapping.convert(DEFINITION, [batch(ROW), batch(second)])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], ["optional field IPAddress null in 1 record(s)"])
        first, other = result["records"]
        self.assertEqual(first["device"], {"name": "synthetic-sw1", "management_ip": "192.0.2.10"})
        self.assertEqual(first["site"], {"name": "synthetic-site"})
        self.assertEqual(other["device"], {"name": "synthetic-sw2"})
        self.assertEqual(other["site"], {"name": "other-site"})
        self.assertEqual({r["transaction_id"] for r in result["records"]}, {result["transaction_id"]})
        self.assertEqual([r["observation"]["timestamp"] for r in result["records"]], [SEEN, LATER])

    def test_a_record_names_the_system_that_saw_it_when_the_profile_does(self):
        schema = json.loads((EXAMPLES.parent / "canonical.schema.json").read_text(encoding="utf-8"))
        origin = schema["$defs"]["source"]["properties"]["origin"]
        self.assertEqual(origin["pattern"], f"^{api_fetch.SYSTEM.pattern}$")
        for named, expected in (
            ("urn:solarwinds:orion", "urn:solarwinds:orion"),
            (None, "urn:profile:inventory_read"),
        ):
            result = api_mapping.convert(DEFINITION, [batch(ROW)], observed_by=named)
            (record,) = result["records"]
            self.assertEqual(
                record["source"], {"id": "inventory_read", "record_id": "1", "origin": expected}
            )

    def test_bad_rows_are_left_out_without_echoing_values(self):
        rows = (
            ROW,
            {"id": 2, "Caption": 7, "ObservedAt": SEEN},
            {"id": 3, "ObservedAt": SEEN},
            {"id": 1, "Caption": "synthetic-copy", "ObservedAt": SEEN},
            {"Caption": "synthetic-anonymous", "ObservedAt": SEEN},
            {"id": 5, "Caption": "synthetic-sw5", "IPAddress": MARKER, "ObservedAt": SEEN},
            {"id": 6, "Caption": "   ", "ObservedAt": SEEN},
        )
        result = api_mapping.convert(DEFINITION, [batch(*rows)])
        self.assertEqual([r["source"]["record_id"] for r in result["records"]], ["1"])
        self.assertEqual(
            problems(result),
            [
                (2, "Caption"),
                (3, "Caption"),
                (4, "id"),
                (5, "id"),
                (6, "IPAddress"),
                (7, "device.name"),
            ],
        )
        self.assertNotIn(MARKER, json.dumps(result["errors"]))

    def test_an_endpoint_address_never_fills_a_missing_management_address(self):
        definition = copy.deepcopy(DEFINITION)
        definition["overrides"]["IPAddress"] = {"required": True}
        rows = (
            {"id": 1, "Caption": "synthetic-sw1", "EndpointIP": "198.51.100.21", "ObservedAt": SEEN},
            {
                "id": 2,
                "Caption": "synthetic-sw2",
                "IPAddress": MARKER,
                "EndpointIP": "198.51.100.22",
                "ObservedAt": SEEN,
            },
        )
        result = api_mapping.convert(definition, [batch(*rows)])
        self.assertEqual(result["records"], [])
        self.assertEqual(
            [(e["row"], e["field"], e["reason"]) for e in result["errors"]],
            [(1, "IPAddress", "missing required value"), (2, "IPAddress", "transform failed")],
        )

    def test_default_replaces_absence_only(self):
        definition = copy.deepcopy(DEFINITION)
        definition["overrides"]["Site.Name"]["required"] = True
        result = api_mapping.convert(definition, [batch({**ROW, "Site": {"Name": None}})])
        self.assertEqual(problems(result), [(1, "Site.Name")])

    def test_override_constraints_reject_the_row(self):
        definition = copy.deepcopy(DEFINITION)
        definition["overrides"]["id"] = {"maximum": 10}
        result = api_mapping.convert(definition, [batch({**ROW, "id": 11})])
        self.assertEqual(result["records"], [])
        self.assertIn((1, "id"), problems(result))

    def test_undeclared_fields_are_reported_and_never_emitted(self):
        row = {**ROW, "password": MARKER, "Extra": MARKER, "Site": {"Name": "a", "Other": MARKER}}
        result = api_mapping.convert(DEFINITION, [batch(row)])
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertNotIn(MARKER, json.dumps(result))

    def test_every_row_needs_its_own_utc_time_even_from_an_optional_field(self):
        absent = {key: value for key, value in ROW.items() if key != "ObservedAt"}
        bad = (
            None,
            "",
            "   ",
            "2026-01-02T03:04:05",
            "2026-01-02T13:04:05+10:00",
            "2026-02-30T03:04:05Z",
            MARKER,
        )
        rows = [ROW, {**absent, "id": 2}]
        rows += [{**ROW, "id": number, "ObservedAt": value} for number, value in enumerate(bad, 3)]
        result = api_mapping.convert(DEFINITION, [batch(*rows)])
        self.assertEqual([r["source"]["record_id"] for r in result["records"]], ["1"])
        self.assertEqual([error["row"] for error in result["errors"]], list(range(2, len(rows) + 1)))
        self.assertNotIn(MARKER, json.dumps(result["errors"]))

    def test_source_times_are_converted_to_utc(self):
        cases = (
            ((step("to_utc"),), "string", "2026-01-02T13:04:05+10:00"),
            ((step("from_epoch", unit="seconds"),), "integer", 1767323045),
            (
                (step("replace", old=" UTC", new="Z"), step("to_utc")),
                "string",
                "2026-01-02 03:04:05 UTC",
            ),
        )
        for steps, kind, value in cases:
            with self.subTest(value=value):
                definition = copy.deepcopy(DEFINITION)
                definition["operation"]["fields"][-1] = field("ObservedAt", kind)
                definition["mappings"][-1] = mapped("ObservedAt", "observation.timestamp", *steps)
                result = api_mapping.convert(definition, [batch({**ROW, "ObservedAt": value})])
                self.assertEqual(result["errors"], [])
                self.assertEqual(result["records"][0]["observation"], {"timestamp": SEEN})


class OptionalAndRequired(unittest.TestCase):
    def test_optional_loss_is_counted_apart_for_absent_and_null(self):
        absent = {key: value for key, value in ROW.items() if key != "IPAddress"}
        rows = (
            {**absent, "id": 1},
            {**ROW, "id": 2, "IPAddress": None},
            {**ROW, "id": 3, "IPAddress": None},
            ROW | {"id": 4},
        )
        result = api_mapping.convert(DEFINITION, [batch(*rows)])
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            result["warnings"],
            [
                "optional field IPAddress absent in 1 record(s)",
                "optional field IPAddress null in 2 record(s)",
            ],
        )
        self.assertNotIn("management_ip", result["records"][1]["device"])

    def test_a_required_null_is_refused_even_with_a_default_or_a_filling_transform(self):
        definition = copy.deepcopy(DEFINITION)
        definition["overrides"]["Site.Name"]["required"] = True
        definition["mappings"][2]["transforms"] = [step("default", fallback="filled")]
        rows = [{**ROW, "id": 1, "Site": {"Name": None}}, {**ROW, "id": 2, "Site": None}]
        result = api_mapping.convert(definition, [batch(*rows)])
        self.assertEqual(result["records"], [])
        self.assertEqual(problems(result), [(1, "Site.Name"), (2, "Site.Name")])

    def test_a_default_replaces_neither_a_null_parent_nor_a_parent_of_another_type(self):
        rows = [{**ROW, "id": 1, "Site": None}, {**ROW, "id": 2, "Site": "flat"}]
        result = api_mapping.convert(DEFINITION, [batch(*rows)])
        self.assertEqual([r["source"]["record_id"] for r in result["records"]], ["1"])
        self.assertNotIn("site", result["records"][0])
        self.assertEqual(result["warnings"], ["optional field Site.Name null in 1 record(s)"])
        self.assertEqual(
            [(e["row"], e["field"], e["reason"]) for e in result["errors"]],
            [(2, "Site.Name", "wrong type")],
        )


class Transaction(unittest.TestCase):
    def test_the_transaction_of_the_run_is_kept(self):
        identifier = "0f8fad5b-d9cb-469f-a165-70867728950e"
        result = api_mapping.convert(DEFINITION, [batch(ROW)], transaction_id=identifier)
        self.assertEqual(result["transaction_id"], identifier)
        self.assertEqual(result["records"][0]["transaction_id"], identifier)

    def test_anything_but_a_lowercase_uuid_is_refused(self):
        for wrong in ("", "../" + MARKER, "0F8FAD5B-D9CB-469F-A165-70867728950E", 7):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError) as caught:
                api_mapping.convert(DEFINITION, [batch(ROW)], transaction_id=wrong)
            self.assertNotIn(MARKER, str(caught.exception))


class ManagementAuthority(unittest.TestCase):
    PROFILE = {
        "id": "inventory_read",
        "path": "/devices",
        "url": "https://inventory.example.invalid",
        "auth": "bearer",
        "owner": "network",
        "timeout": 10,
        "rate": 1,
        "max_pages": 1,
        "query": {},
        "headers": {},
    }

    def test_the_demo_does_not_grant_management_authority(self):
        demo = json.loads((EXAMPLES / "device_inventory.json").read_text(encoding="utf-8"))
        api_mapping.validate(demo)
        profile = self.PROFILE | {"api_version": "2.0"}
        with self.assertRaisesRegex(ValueError, "management address source"):
            api_fetch.check_binding(demo, profile)
        api_fetch.check_binding(demo, profile | {"management_sources": ["IPAddress"]})

    def test_an_alias_previews_offline_but_binds_only_when_its_path_is_reviewed(self):
        for alias in ("IP", "Address", "PeerIP", "details.IPAddress"):
            definition = copy.deepcopy(DEFINITION)
            definition["operation"]["fields"][2] = field(alias)
            definition["mappings"][1] = mapped(alias, "device.management_ip", "validate_ip")
            row = {key: value for key, value in ROW.items() if key != "IPAddress"}
            parent, _, name = alias.rpartition(".")
            row |= {parent: {name: "192.0.2.10"}} if parent else {name: "192.0.2.10"}
            with self.subTest(alias=alias):
                preview = api_mapping.convert(definition, [batch(row)])
                self.assertEqual(preview["records"][0]["device"]["management_ip"], "192.0.2.10")
                with self.assertRaisesRegex(ValueError, "management address source"):
                    api_fetch.check_binding(definition, self.PROFILE)
                api_fetch.check_binding(definition, self.PROFILE | {"management_sources": [alias]})


class Definition(unittest.TestCase):
    def test_the_source_time_must_be_mapped(self):
        definition = copy.deepcopy(DEFINITION)
        definition["mappings"].pop()
        with self.assertRaisesRegex(ValueError, r"observation\.timestamp"):
            api_mapping.convert(definition, [batch(ROW)])

    def test_the_source_time_cannot_be_supplied_by_the_definition(self):
        cases = (
            step("default", fallback=SEEN),
            step("conditional", equals="", then=SEEN, otherwise=SEEN),
            step("lookup", table={"now": SEEN}),
            step("replace", old="now", new=SEEN),
            step("join", separator="-01-02T03:04:05Z"),
        )
        for supplied in cases:
            with self.subTest(supplied["name"]):
                self.rejected(lambda d, s=supplied: d["mappings"][-1]["transforms"].append(s))
        with self.subTest("override default"):
            self.rejected(lambda d: d["overrides"].update(ObservedAt={"default": SEEN}))

    def rejected(self, change):
        definition = copy.deepcopy(DEFINITION)
        change(definition)
        with self.assertRaises(ValueError):
            api_mapping.validate(definition)

    def test_unsafe_or_malformed_definitions(self):
        def add(source, destination):
            return lambda d: d["mappings"].append(mapped(source, destination))

        cases = {
            "unknown key": lambda d: d.update(server="https://inventory.example.invalid"),
            "missing key": lambda d: d.pop("overrides"),
            "secret source": add("password", "device.serial"),
            "secret default": lambda d: d["overrides"].update(password={"default": MARKER}),
            "secret label": lambda d: d["overrides"].update(EndpointIP={"label": "API token"}),
            "secret parameter": lambda d: d["mappings"][0]["transforms"].append(
                {"name": "trim", "args": {"password": MARKER}}
            ),
            "learned address": lambda d: d["mappings"][1].update(source="EndpointIP"),
            "duplicate destination": add("EndpointIP", "device.name"),
            "unknown destination": add("EndpointIP", "device.password"),
            "envelope destination": add("EndpointIP", "source.origin"),
            "undeclared source": add("Nothing", "device.serial"),
            "excluded source": lambda d: d["overrides"].update(Caption={"exclude": True}),
            "identity": lambda d: d.update(identity="Nothing"),
            "default type": lambda d: d["overrides"]["Site.Name"].update(default=1),
            "backtracking pattern": lambda d: d["overrides"]["Site.Name"].update(pattern="(a+)+"),
            "duplicate field": lambda d: d["operation"]["fields"].append(field("id")),
            "full URL": lambda d: d["operation"].update(
                path="https://inventory.example.invalid/devices"
            ),
            "unknown transform": lambda d: d["mappings"][0]["transforms"].append({"name": "eval"}),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.rejected(change)


if __name__ == "__main__":
    unittest.main()
