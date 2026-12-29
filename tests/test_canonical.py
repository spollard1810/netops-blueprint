"""The canonical record contract, its synthetic fixture, and the stage history contract beside it."""

import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from netops_inventory.model import PLATFORMS

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
SCHEMA = json.loads((EXAMPLES / "canonical.schema.json").read_text(encoding="utf-8"))
FIXTURE = json.loads((EXAMPLES / "canonical.json").read_text(encoding="utf-8"))
TRACE_SCHEMA = json.loads((ROOT / "lab/feedback/trace.schema.json").read_text(encoding="utf-8"))
ENTITIES = {
    "device": {
        "name": "synthetic-sw1",
        "serial": "SYN0000001",
        "manufacturer": "Cisco",
        "model": "C9300-48P",
        "management_ip": "192.0.2.10",
        "platform": "ios",
        "software_version": "17.9.4",
        "availability": "up",
    },
    "interface": {
        "name": "GigabitEthernet1/0/24",
        "description": "synthetic camera port",
        "admin_status": "up",
        "oper_status": "lower-layer-down",
        "ip": {"addr": "198.51.100.1"},
    },
    "endpoint": {
        "mac": {"addr": "02:00:00:00:01:01"},
        "ip": {"addr": "2001:db8::10"},
        "hostname": "synthetic-cam1.example.net",
        "authentication_status": "authenticated",
    },
    "vlan": {"id": 110, "name": "cameras"},
    "site": {"id": "site-1", "name": "synthetic-site"},
    "circuit": {"id": "SYN-CIRCUIT-1", "provider": "Synthetic Carrier"},
}
ENVELOPE = ("schema_version", "composite", "transaction_id", "source", "mapping", "observation")
FULL = {**{key: FIXTURE[key] for key in (*ENVELOPE, "collected_at")}, **ENTITIES}
IP_FIELDS = ("/device/management_ip", "/interface/ip/addr", "/endpoint/ip/addr")


def leaves(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from leaves(child, f"{path}/{key}")
    else:
        yield path


FIELDS = [path for name in ENTITIES for path in leaves(ENTITIES[name], f"/{name}")]
ENTRY = {key: FIXTURE[key] for key in ("source", "mapping", "observation", "collected_at")}
COMPOSITE = {**FULL, "composite": True, "provenance": {path: ENTRY for path in FIELDS}}
# The mapping stage that would have produced the fixture.
STAGE = {
    "schema_version": "1.0",
    "transaction_id": FIXTURE["transaction_id"],
    "correlation_id": "corr-1",
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "span_id": "a100000000000001",
    "parent_span_id": None,
    "stage": "mapping",
    "time": FIXTURE["collected_at"],
    "duration_ms": 5,
    "outcome": "succeeded",
    "source": f"urn:lab:{FIXTURE['source']['id']}",
    "record": {"entity": "device", "key": FIXTURE["source"]["record_id"]},
    "revisions": {
        "code": "a1b2c3d",
        "data_schema": FIXTURE["schema_version"],
        "mapping": FIXTURE["mapping"]["version"],
    },
    "retry_count": 0,
}
REPLAYED = {"relation": "replay_of", "trace_id": STAGE["trace_id"], "span_id": STAGE["span_id"]}
REPLAY = {
    **STAGE,
    "stage": "replay",
    "trace_id": "0af7651916cd43dd8448eb211c80319c",
    "span_id": "b200000000000001",
    "links": [REPLAYED],
}


def changed(record, path, *value):
    """A copy of record with the field at path set to value, or removed without one."""
    result = copy.deepcopy(record)
    *parents, last = path.strip("/").split("/")
    node = result
    for key in parents:
        node = node[key]
    if value:
        node[last] = value[0]
    else:
        del node[last]
    return result


class SchemaCase(unittest.TestCase):
    schema = SCHEMA

    @classmethod
    def setUpClass(cls):
        Draft202012Validator.check_schema(cls.schema)
        cls.validator = Draft202012Validator(cls.schema, format_checker=FormatChecker())

    def accepted(self, record):
        self.assertEqual([error.message for error in self.validator.iter_errors(record)], [])

    def rejected(self, record, *about):
        with self.subTest(about=about):
            self.assertFalse(self.validator.is_valid(record))


class Contract(SchemaCase):
    def test_fixture_and_every_field_are_accepted(self):
        for record in (FIXTURE, FULL, COMPOSITE):
            self.accepted(record)

    def test_wrong_types(self):
        for path in leaves(FULL):
            wrong = 1 if path not in ("/vlan/id", "/composite") else "1"
            self.rejected(changed(FULL, path, wrong), path)
        for name in ENTITIES:
            self.rejected(changed(FULL, f"/{name}", []), name)

    def test_required_loss(self):
        for path in (
            *(f"/{key}" for key in (*ENVELOPE, "collected_at")),
            "/source/id",
            "/source/record_id",
            "/source/origin",
            "/mapping/id",
            "/mapping/version",
            "/observation/timestamp",
            "/device/name",
            "/interface/name",
            "/interface/ip/addr",
            "/endpoint/mac",
            "/endpoint/mac/addr",
            "/endpoint/ip/addr",
            "/vlan/id",
            "/site/name",
            "/circuit/id",
            "/circuit/provider",
        ):
            self.rejected(changed(FULL, path), path)

    def test_nulls(self):
        for path in (*leaves(FULL), *(f"/{name}" for name in ENTITIES)):
            self.rejected(changed(FULL, path, None), path)

    def test_record_needs_an_entity_and_an_interface_its_device(self):
        envelope = {key: value for key, value in FULL.items() if key not in ENTITIES}
        self.rejected(envelope, "no entity")
        self.rejected(changed(FULL, "/device"), "interface without device")

    def test_timestamps(self):
        for time in ("2028-02-29T00:00:00Z", "2000-02-29T23:59:59.123456Z"):
            self.accepted(changed(FULL, "/observation/timestamp", time))
        for time in (
            "",
            "2026-12-27T15:00:00",
            "2026-12-27T15:00:00+00:00",
            "2026-12-27 15:00:00Z",
            "2026-12-27T24:00:00Z",
            "2026-13-01T00:00:00Z",
            "2026-04-31T00:00:00Z",
            "2026-02-29T00:00:00Z",
            "2100-02-29T00:00:00Z",
            "2026-12-27T15:00:00Z\n",
        ):
            self.rejected(changed(FULL, "/observation/timestamp", time), time)
            self.rejected(changed(FULL, "/collected_at", time), time)

    def test_ip_mac_and_vlan_ranges(self):
        for path in IP_FIELDS:
            self.accepted(changed(FULL, path, "2001:db8::1"))
            for address in (
                "192.0.2.256",
                "192.0.2.010",
                "192.0.2.1/24",
                "192.0.2.1\n",
                "0.0.0.0",
                "127.0.0.1",
                "224.0.0.1",
                "255.255.255.255",
                "::",
                "::1",
                "ff02::1",
                "fe80::1%eth0",
                "2001:DB8::1",
                "2001:db8::g",
                "synthetic.example.net",
            ):
                self.rejected(changed(FULL, path, address), path, address)
        for mac in (
            "02:00:00:00:01",
            "02:00:00:00:01:01:01",
            "02:00:00:00:01:0g",
            "02-00-00-00-01-01",
            "02:00:00:00:01:0A",
            "01:00:5e:00:00:01",
            "ff:ff:ff:ff:ff:ff",
            "00:00:00:00:00:00",
        ):
            self.rejected(changed(FULL, "/endpoint/mac/addr", mac), mac)
        for vlan in (1, 4094):
            self.accepted(changed(FULL, "/vlan/id", vlan))
        for vlan in (0, 4095, 1.5):
            self.rejected(changed(FULL, "/vlan/id", vlan), vlan)

    def test_unknown_schema_version(self):
        for version in ("0.9", "1.1", "2.0", 1.0):
            self.rejected(changed(FULL, "/schema_version", version), version)

    def test_composite_needs_provenance_for_every_field(self):
        for path in FIELDS:
            record = copy.deepcopy(COMPOSITE)
            del record["provenance"][path]
            self.rejected(record, path)
        self.rejected({**FULL, "composite": True}, "no provenance")
        self.rejected({**COMPOSITE, "composite": False}, "provenance on a single-source record")
        unknown = {**COMPOSITE["provenance"], "/device/colour": ENTRY}
        self.rejected({**COMPOSITE, "provenance": unknown}, "unknown field")
        for key in ENTRY:
            partial = {name: value for name, value in ENTRY.items() if name != key}
            record = {**COMPOSITE, "provenance": dict.fromkeys(FIELDS, partial)}
            self.rejected(record, "entry without", key)

    def test_secrets_have_no_place(self):
        objects = ("", "/source", "/mapping", "/observation", "/interface/ip", "/endpoint/mac")
        for parent in (*objects, "/endpoint/ip", *(f"/{name}" for name in ENTITIES)):
            for name in ("password", "token", "api_key", "authorization", "community"):
                self.rejected(changed(FULL, f"{parent}/{name}", "synthetic-marker"), parent, name)
        record = copy.deepcopy(COMPOSITE)
        record["provenance"]["/device/name"] = {**ENTRY, "token": "synthetic-marker"}
        self.rejected(record, "provenance entry")
        for path, value in (
            ("/source/origin", "https://user:synthetic-marker@api.example.net"),
            ("/source/id", "user:synthetic-marker@api"),
            ("/endpoint/hostname", "user:synthetic-marker@api.example.net"),
        ):
            self.rejected(changed(FULL, path, value), path)

    def test_every_inventory_platform_is_accepted(self):
        platform = SCHEMA["properties"]["device"]["properties"]["platform"]
        self.assertEqual(set(platform["enum"]), set(PLATFORMS))

    def test_every_field_states_meaning_and_ownership(self):
        def walk(node, path):
            required = node.get("required", [])
            for name, child in node["properties"].items():
                field = f"{path}/{name}"
                if "$ref" in child:
                    child = {**SCHEMA["$defs"][child["$ref"].rsplit("/", 1)[1]], **child}
                with self.subTest(field):
                    self.assertTrue(child.get("description"))
                    if "properties" in child:
                        walk(child, field)
                        continue
                    contract = child["x-contract"]
                    keys = {"authority", "writer", "freshness", "required", "since"}
                    self.assertEqual(set(contract), keys)
                    expected = ("with parent" if path else "always") if name in required else "optional"
                    if field == "/provenance":
                        expected = "when composite"
                    self.assertEqual(contract["required"], expected)

        walk(SCHEMA, "")


class StageHistory(SchemaCase):
    schema = TRACE_SCHEMA

    def test_transaction_id_means_the_same_in_both_contracts(self):
        canonical = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
        identifier = FIXTURE["transaction_id"]
        for value in (identifier, "7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60"):
            self.assertTrue(canonical.is_valid({**FIXTURE, "transaction_id": value}), value)
            self.accepted({**STAGE, "transaction_id": value})
        for value in (
            "",
            "txn-synthetic-0001",
            identifier.upper(),
            identifier.replace("-", ""),
            identifier[:-1],
            f"urn:uuid:{identifier}",
            f"{{{identifier}}}",
            f"{identifier}\n",
            1,
            None,
        ):
            self.assertFalse(canonical.is_valid({**FIXTURE, "transaction_id": value}), value)
            self.rejected({**STAGE, "transaction_id": value}, value)
        self.rejected(changed(STAGE, "/transaction_id"), "missing")

    def test_error_goes_with_an_unsuccessful_outcome(self):
        error = {"code": "mapping_invalid"}
        for outcome in ("failed", "rejected", "uncertain"):
            self.accepted({**STAGE, "outcome": outcome, "error": error})
            self.rejected({**STAGE, "outcome": outcome}, outcome, "without error")
        for outcome in ("succeeded", "skipped"):
            self.rejected({**STAGE, "outcome": outcome, "error": error}, outcome, "with error")

    def test_cleartext_has_no_place(self):
        failed = {
            **STAGE,
            "outcome": "failed",
            "error": {"code": "http_error"},
            "http": {"method": "POST", "status_code": 500},
        }
        self.accepted(failed)
        for parent in ("", "/error", "/http", "/record", "/revisions"):
            for name in ("message", "body", "headers"):
                record = changed(failed, f"{parent}/{name}", "synthetic-marker")
                self.rejected(record, parent, name)

    def test_trace_and_span_ids(self):
        self.accepted({**STAGE, "parent_span_id": "a100000000000002"})
        for name, size in (("trace_id", 32), ("span_id", 16), ("parent_span_id", 16)):
            for value in ("0" * size, "A" * size, "g" * size, "a" * (size - 1), "a" * (size + 1), 1):
                self.rejected({**STAGE, name: value}, name, value)
            self.rejected(changed(STAGE, f"/{name}"), name, "missing")

    def test_replay_is_a_new_trace_linked_to_the_replayed_span(self):
        self.accepted(REPLAY)
        self.rejected({**STAGE, "links": [REPLAYED]}, "link outside replay")
        self.rejected(changed(REPLAY, "/links"), "replay without link")
        self.rejected({**REPLAY, "parent_span_id": STAGE["span_id"]}, "replay with a parent")
        self.rejected({**REPLAY, "links": []}, "no links")
        for name, value in (
            ("relation", "child_of"),
            ("trace_id", "0" * 32),
            ("span_id", "0" * 16),
            ("body", "synthetic-marker"),
        ):
            self.rejected({**REPLAY, "links": [{**REPLAYED, name: value}]}, "link", name)
        for name in REPLAYED:
            self.rejected({**REPLAY, "links": [changed(REPLAYED, f"/{name}")]}, "link without", name)
