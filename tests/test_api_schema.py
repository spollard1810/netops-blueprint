"""Importing API descriptions and redacted samples into record options."""

import json
import unittest

from netops.api_schema import discover, drift, rows, value


def spec(schema, version="3.0.3", components=None, path="/devices"):
    response = {"content": {"application/json": {"schema": schema}}}
    return json.dumps(
        {
            "openapi": version,
            "info": {"title": "t", "version": "2.0"},
            "paths": {path: {"get": {"responses": {"200": response}}}},
            "components": components or {},
        }
    )


def fields(operation):
    return {entry["path"]: (entry["type"], entry["required"]) for entry in operation["fields"]}


class OpenApi(unittest.TestCase):
    def test_refs_all_of_and_nested_objects_become_one_record_option(self):
        components = {
            "responses": {
                "Devices": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "data": {
                                        "type": "object",
                                        "properties": {
                                            "devices": {
                                                "type": "array",
                                                "items": {"$ref": "#/components/schemas/Device"},
                                            }
                                        },
                                    }
                                },
                            }
                        }
                    }
                }
            },
            "schemas": {
                "Base": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"id": {"type": "integer"}},
                },
                "Device": {
                    "allOf": [
                        {"$ref": "#/components/schemas/Base"},
                        {
                            "required": ["Caption", "site", "Owner"],
                            "properties": {
                                "Caption": {"type": "string", "example": "private-name"},
                                "Owner": {"type": "string", "nullable": True},
                                "site": {
                                    "type": "object",
                                    "required": ["code"],
                                    "properties": {
                                        "code": {"type": "string"},
                                        "floor": {"type": "integer"},
                                    },
                                },
                                "tags": {"type": "array", "items": {"type": "string"}},
                                "apiToken": {"type": "string"},
                                "login": {"type": "string", "format": "password"},
                            },
                        },
                    ]
                },
            },
        }
        document = json.loads(spec({}, components=components))
        document["paths"]["/devices"]["get"]["responses"]["200"] = {
            "$ref": "#/components/responses/Devices"
        }
        (operation,) = discover(json.dumps(document))
        self.assertEqual(
            {key: operation[key] for key in operation if key != "fields"},
            {
                "method": "GET",
                "path": "/devices",
                "status": "200",
                "media": "application/json",
                "api_version": "2.0",
                "records": "data.devices",
            },
        )
        self.assertEqual(
            fields(operation),
            {
                "id": ("integer", True),
                "Caption": ("string", True),
                "Owner": ("string", False),
                "site.code": ("string", True),
                "site.floor": ("integer", False),
                "tags": ("array", False),
            },
        )
        self.assertNotIn("private-name", json.dumps(operation))

    def test_3_1_yaml_with_type_lists_unions_and_a_server_prefix(self):
        text = """
openapi: 3.1.0
info: {title: t, version: 1.10}
servers: [{url: "https://inventory.example.invalid/api/v1/"}]
paths:
  /sites:
    get:
      responses:
        200:
          description: ok
          content:
            application/json; charset=utf-8:
              schema:
                type: array
                items:
                  type: object
                  required: [on, serial, mac]
                  properties:
                    on: {type: boolean}
                    serial: {type: [string, "null"]}
                    mac: {anyOf: [{type: string}, {type: "null"}]}
                    either: {oneOf: [{type: string}, {type: integer}]}
"""
        (operation,) = discover(text)
        self.assertEqual(
            (operation["path"], operation["api_version"], operation["media"], operation["records"]),
            ("/api/v1/sites", "1.10", "application/json", ""),
        )
        self.assertEqual(
            fields(operation),
            {"on": ("boolean", True), "serial": ("string", False), "mac": ("string", False)},
        )

    def test_a_number_is_whole_only_when_a_part_that_applies_says_so(self):
        for schema, kind in (
            ({"type": ["integer", "number"]}, "number"),
            ({"type": ["number", "integer", "null"]}, "number"),
            ({"enum": [1, 2.5]}, "number"),
            ({"enum": [1, 2]}, "integer"),
            ({"allOf": [{"type": "number"}, {"type": "integer"}]}, "integer"),
            ({"allOf": [{"type": ["integer", "number"]}, {"type": "integer"}]}, "integer"),
        ):
            with self.subTest(schema=schema):
                item = {"type": "object", "properties": {"load": schema}}
                (operation,) = discover(spec({"type": "array", "items": item}, "3.1.0"))
                self.assertEqual(fields(operation)["load"][0], kind)

    def test_recursive_schemas_stop_instead_of_looping(self):
        components = {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "parent": {"$ref": "#/components/schemas/Node"},
                        "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
                        "loop": {"$ref": "#/components/schemas/A"},
                    },
                },
                "A": {"$ref": "#/components/schemas/B"},
                "B": {"$ref": "#/components/schemas/A"},
            }
        }
        (operation,) = discover(spec({"$ref": "#/components/schemas/Node"}, components=components))
        self.assertEqual(fields(operation), {"name": ("string", False), "children": ("array", False)})


class Swagger(unittest.TestCase):
    def test_swagger_2_nested_lists_are_separate_record_options(self):
        text = """
swagger: "2.0"
info: {title: t, version: "7"}
basePath: /rest
produces: [application/json]
paths:
  /zones:
    get:
      responses:
        "200": {$ref: "#/responses/Zones"}
  /report:
    get:
      produces: [text/csv]
      responses:
        "200": {schema: {type: object, properties: {name: {type: string}}}}
  /zones/{id}:
    get:
      responses:
        "200": {schema: {type: object, properties: {name: {type: string}}}}
responses:
  Zones:
    description: ok
    schema:
      type: object
      properties:
        zones:
          type: array
          items:
            type: object
            properties:
              zone: {type: string}
              devices:
                type: array
                items: {$ref: "#/definitions/Device"}
definitions:
  Device:
    type: object
    properties:
      id: {type: integer}
"""
        operations = discover(text)
        self.assertEqual({operation["path"] for operation in operations}, {"/rest/zones"})
        self.assertEqual(
            {operation["records"]: fields(operation) for operation in operations},
            {
                "zones": {"zone": ("string", False), "devices": ("array", False)},
                "zones[].devices": {"id": ("integer", False)},
            },
        )


class Samples(unittest.TestCase):
    def test_later_rows_widen_types_and_requiredness(self):
        sample = {
            "data": {
                "devices": [
                    {
                        "id": 1,
                        "load": 1,
                        "name": "a",
                        "mixed": "x",
                        "password": "hunter2",
                        "gone": None,
                    },
                    {"id": 2, "load": 1.5, "name": None, "mixed": 3, "extra": {"rack": "r1"}},
                ]
            }
        }
        (operation,) = discover(json.dumps(sample), sample=True)
        self.assertEqual(
            (operation["path"], operation["api_version"], operation["records"]),
            ("/", "sample", "data.devices"),
        )
        self.assertEqual(
            fields(operation),
            {
                "id": ("integer", True),
                "load": ("number", True),
                "name": ("string", False),
                "extra.rack": ("string", False),
            },
        )
        self.assertNotIn("hunter2", json.dumps(operation))

    def test_every_discovered_selector_reads_its_records_back(self):
        document = [
            {"site": "a", "zones": [{"devices": [{"id": 1}]}, {"devices": []}]},
            {"site": "b", "zones": [{"devices": [{"id": 2}]}]},
        ]
        operations = discover(json.dumps(document), sample=True)
        self.assertEqual([o["records"] for o in operations], ["", "[].zones", "[].zones[].devices"])
        self.assertEqual(rows(document, "[].zones[].devices"), [{"id": 1}, {"id": 2}])
        self.assertEqual(len(rows(document, "[].zones")), 3)
        self.assertEqual(rows(document, ""), document)


class Traversal(unittest.TestCase):
    def test_a_collection_missing_from_any_parent_is_refused_while_an_empty_one_is_read(self):
        document = {"zones": [{"devices": [{"id": 1}]}, {"devices": []}]}
        self.assertEqual(rows(document, "zones[].devices"), [{"id": 1}])
        self.assertEqual(rows({"zones": []}, "zones[].devices"), [])
        # Mixed parents: one complete item must not hide another that lacks the collection.
        for partial in ({}, {"devices": None}):
            mixed = {"zones": [{"devices": [{"id": 1}]}, partial]}
            with self.subTest(partial=partial), self.assertRaises(ValueError):
                rows(mixed, "zones[].devices")
        self.assertEqual(rows({"data": {"id": 3}}, "data"), [{"id": 3}])
        for wrong, records in (
            ({"error": "no"}, "data.devices"),
            (document, "zones.devices"),
            (document, "zones[]"),
            ({"data": [1]}, "data"),
            ("text", ""),
        ):
            with self.subTest(records=records), self.assertRaises(ValueError):
                rows(wrong, records)

    def test_default_applies_to_absent_values_only(self):
        row = {"site": {"code": None}}
        self.assertIsNone(value(row, "site.code", "x"))
        self.assertEqual(value(row, "site.floor", "x"), "x")
        self.assertIsNone(value(row, "site.code.more"))


class Drift(unittest.TestCase):
    def test_changes_are_named_and_a_rename_is_not_guessed(self):
        old, new = (
            discover(json.dumps([item]), sample=True)[0]
            for item in ({"id": 1, "Caption": "a"}, {"id": "s-1", "Name": "b"})
        )
        self.assertEqual(
            drift(old, new),
            [
                "field removed: Caption",
                "field type changed: id (integer to string)",
                "field added: Name (string, required)",
            ],
        )
        self.assertEqual(drift(old, old), [])
        with self.assertRaises(ValueError):
            drift(old, {"fields": "secret"})


class Malformed(unittest.TestCase):
    def test_bad_input_raises_without_echoing_it(self):
        remote = spec({"$ref": "https://private.example.invalid/schema.json"})
        missing = spec({"$ref": "#/components/schemas/private"})
        merge = "openapi: 3.0.0\nbase: &private {a: 1}\nmore: {<<: *private}\n"
        deep: dict = {"type": "string"}
        for _ in range(60):
            deep = {"type": "object", "properties": {"private": deep}}
        # Each level names the one below twice: shallow enough to pass the depth limit, 2**18 expansions.
        bomb = {
            f"S{n}": {"allOf": [{"$ref": f"#/components/schemas/S{n + 1}"}] * 2} for n in range(18)
        } | {"S18": {"type": "object"}}
        cases = {
            "empty": ("", False),
            "not a spec": ('{"private": 1}', False),
            "bad yaml": ("openapi: [private", False),
            "paths": ('{"openapi": "3.0.0", "info": {"version": "1"}, "paths": ["private"]}', False),
            "remote": (remote, False),
            "missing": (missing, False),
            "merge": (merge, False),
            "deep": (spec(deep), False),
            "bomb": (spec({"$ref": "#/components/schemas/S0"}, components={"schemas": bomb}), False),
            "sample syntax": ('{"private":', True),
            "sample scalar": ('"private"', True),
            "sample depth": ("[" * 100_000, True),
        }
        for name, (text, sample) in cases.items():
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                discover(text, sample)
            self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
