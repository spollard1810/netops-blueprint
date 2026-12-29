"""Turn an API description or a redacted JSON sample into the record options a mapping can select.

Only field names, types and requiredness leave this module: examples, defaults, enum values and fields
that look like secrets are dropped. References are resolved inside the document only.
"""

import json
import re
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

import yaml

MAX_TEXT = 8_000_000
MAX_DEPTH = 40
MAX_SCHEMA_VISITS = 200_000
MAX_OPERATIONS = 1_000
MAX_FIELDS = 1_000
MAX_ROWS = 100_000

TYPES = ("string", "integer", "number", "boolean", "array")
OPERATION_KEYS = ("method", "path", "status", "media", "api_version", "records")
OPENAPI = re.compile(r"3\.[01](\.\d+)?(-.+)?")
SUCCESS = re.compile(r"2\d\d")
SECRET = re.compile(
    r"password|passwd|passphrase|pwd|secret|token|apikey|credential|privatekey|authorization|cookie"
    r"|presharedkey|psk$|sessionid|snmpcommunity|^community(string)?$|^auth$"
)


class _SpecLoader(yaml.SafeLoader):
    """Safe YAML with YAML 1.2 booleans, numbers such as 1.10 and dates kept as text, and no merge keys."""

    yaml_implicit_resolvers = {
        first: [
            (tag, pattern)
            for tag, pattern in resolvers
            if tag.rsplit(":", 1)[1] in ("int", "null", "merge")
        ]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def flatten_mapping(self, node):
        # Nested merge keys expand exponentially while loading, before any later limit can apply.
        if any(key.tag == "tag:yaml.org,2002:merge" for key, _ in node.value):
            raise ValueError("YAML merge keys are not supported")
        super().flatten_mapping(node)


_SpecLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


class _Node(NamedTuple):
    kind: str
    required: bool
    children: dict
    item: "_Node | None"


@dataclass
class _Shape:
    """What the parts of one composed schema say together."""

    types: set = field(default_factory=set)
    properties: dict = field(default_factory=dict)
    required: set = field(default_factory=set)
    items: list = field(default_factory=list)
    enum: list = field(default_factory=list)
    nullable: bool = False
    secret: bool = False

    def kind(self):
        types = set(self.types)
        if self.properties:
            types.add("object")
        if self.items:
            types.add("array")
        if not types:
            types = _either({_kind(item) for item in self.enum if item is not None})
        if types == {"integer", "number"}:  # two parts that both apply: a number, and a whole one
            return "integer"
        if len(types) != 1:
            return None
        kind = types.pop()
        return kind if kind == "object" or kind in TYPES else None


def _mapping(node):
    if not isinstance(node, dict):
        raise ValueError("malformed specification")
    return node


def _sequence(node):
    if not isinstance(node, list):
        raise ValueError("malformed specification")
    return node


def _kind(item):
    if isinstance(item, bool):
        return "boolean"
    for python, kind in (
        (int, "integer"),
        (float, "number"),
        (str, "string"),
        (list, "array"),
        (dict, "object"),
    ):
        if isinstance(item, python):
            return kind
    return None


def _either(kinds):
    """The kinds one value may have. Where it may be whole or not, a decimal is as good: it is a number."""
    return kinds - {"integer"} if "number" in kinds else kinds


def _usable(name):
    """A name that a dot path can carry and that does not announce a secret."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= 128
        and not any(mark in name for mark in ".[]")
        and not SECRET.search(re.sub(r"[^a-z0-9]", "", name.lower()))
    )


class _Walker:
    def __init__(self, document):
        self.document = document
        self.budget = MAX_SCHEMA_VISITS

    def spend(self):
        self.budget -= 1
        if self.budget < 0:
            raise ValueError("specification is too complex")

    def resolve(self, ref):
        self.spend()
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise ValueError("only local references are supported")
        node = self.document
        for part in ref[2:].split("/"):
            part = unquote(part).replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdecimal() and int(part) < len(node):
                node = node[int(part)]
            else:
                raise ValueError("unresolved local reference")
        return node

    def follow(self, node):
        """A path item or response object, through any references."""
        seen = set()
        while "$ref" in _mapping(node):
            if id(node) in seen:
                raise ValueError("reference cycle")
            seen.add(id(node))
            node = self.resolve(node["$ref"])
        return node

    def entries(self, schema):
        found = set()
        while isinstance(schema, dict) and id(schema) not in found:
            found.add(id(schema))
            if "$ref" not in schema:
                break
            schema = self.resolve(schema["$ref"])
        return found

    def build(self, schemas, ancestors=frozenset(), depth=0):
        """The tree for schemas that all apply, or None when the value is recursive, secret or untyped."""
        if depth > MAX_DEPTH:
            raise ValueError("specification is nested too deeply")
        entries = set()
        for schema in schemas:
            entries |= self.entries(schema)
        if entries & ancestors:
            return None
        shape = _Shape()
        for schema in schemas:
            self.collect(schema, shape, frozenset())
        kind = shape.kind()
        if shape.secret or kind is None:
            return None
        ancestors |= entries
        children, item = {}, None
        if kind == "object":
            for name, parts in shape.properties.items():
                if not _usable(name):
                    continue
                child = self.build(parts, ancestors, depth + 1)
                if child:
                    children[name] = child._replace(required=child.required and name in shape.required)
        elif kind == "array" and shape.items:
            item = self.build(shape.items, ancestors, depth + 1)
        return _Node(kind, not shape.nullable, children, item)

    def collect(self, schema, shape, chain):
        self.spend()
        if isinstance(schema, bool):
            return
        if id(_mapping(schema)) in chain:
            return
        if len(chain) > MAX_DEPTH:
            raise ValueError("specification is nested too deeply")
        chain = chain | {id(schema)}
        if "$ref" in schema:
            self.collect(self.resolve(schema["$ref"]), shape, chain)
        if "type" in schema:
            types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not all(isinstance(name, str) for name in types):
                raise ValueError("malformed specification")
            shape.nullable |= "null" in types
            shape.types |= _either({name for name in types if name != "null"})
        shape.nullable |= schema.get("nullable") is True or schema.get("x-nullable") is True
        shape.secret |= schema.get("format") == "password" or schema.get("writeOnly") is True
        for name, part in _mapping(schema.get("properties", {})).items():
            shape.properties.setdefault(name, []).append(part)
        shape.required.update(
            name for name in _sequence(schema.get("required", [])) if isinstance(name, str)
        )
        if "items" in schema:
            shape.items.append(schema["items"])
        if "enum" in schema:
            shape.enum.extend(_sequence(schema["enum"]))
            shape.nullable |= None in schema["enum"]
        for part in _sequence(schema.get("allOf", [])):
            self.collect(part, shape, chain)
        for key in ("oneOf", "anyOf"):
            if key not in schema:
                continue
            branches = _sequence(schema[key])
            typed = [b for b in branches if not (isinstance(b, dict) and b.get("type") == "null")]
            shape.nullable |= len(typed) < len(branches)
            # Several alternatives would need a guess, so only a single one contributes.
            if len(typed) == 1:
                self.collect(typed[0], shape, chain)


def _infer(values, depth=0):
    """The tree for every non-null value seen at one position of a sample, or None when types disagree."""
    if depth > MAX_DEPTH:
        raise ValueError("sample is nested too deeply")
    kinds = _either({_kind(item) for item in values})
    if len(kinds) != 1:
        return None
    kind = kinds.pop()
    children, item = {}, None
    if kind == "object":
        columns = {}
        for row in values:
            for name, cell in row.items():
                columns.setdefault(name, []).append(cell)
        for name, cells in columns.items():
            if not _usable(name):
                continue
            present = [cell for cell in cells if cell is not None]
            child = _infer(present, depth + 1)
            if child:
                children[name] = child._replace(required=len(present) == len(values))
    elif kind == "array":
        item = _infer([cell for items in values for cell in items if cell is not None], depth + 1)
    return _Node(kind, True, children, item)


def _fields(node, prefix="", required=True):
    found = []
    for name, child in node.children.items():
        if child.kind == "object":
            found += _fields(child, f"{prefix}{name}.", required and child.required)
        else:
            found.append(
                {"path": prefix + name, "type": child.kind, "required": required and child.required}
            )
    if len(found) > MAX_FIELDS:
        raise ValueError("too many fields in one record")
    return found


def _nested(node, prefix):
    """Every array of objects below an object, as a records selector with its fields."""
    for name, child in node.children.items():
        if child.kind == "object":
            yield from _nested(child, f"{prefix}{name}.")
        elif child.kind == "array" and child.item and child.item.kind == "object":
            yield prefix + name, _fields(child.item)
            yield from _nested(child.item, f"{prefix}{name}[].")


def _operations(path, status, media, version, tree):
    if tree.kind == "array" and tree.item and tree.item.kind == "object":
        options = [("", _fields(tree.item)), *_nested(tree.item, "[].")]
    elif tree.kind == "object":
        options = list(_nested(tree, ""))
        own = _fields(tree)
        # A bare envelope around lists is not a record of its own.
        if not options or any(entry["type"] != "array" for entry in own):
            options.append(("", own))
    else:
        options = []
    return [
        {
            "method": "GET",
            "path": path,
            "status": status,
            "media": media,
            "api_version": version,
            "records": records,
            "fields": fields,
        }
        for records, fields in options
        if fields
    ]


def _base_path(document, item, operation, swagger):
    """The path prefix the description serves under; hosts and schemes are never imported."""
    if swagger:
        base = document.get("basePath", "")
    else:
        servers = operation.get("servers") or item.get("servers") or document.get("servers")
        if not servers:
            return ""
        url = _mapping(_sequence(servers)[0]).get("url", "")
        try:
            parts = urlsplit(url if isinstance(url, str) else "")
        except ValueError:
            raise ValueError("malformed specification") from None
        base = parts.path if parts.netloc or parts.path.startswith("/") and not parts.scheme else ""
    if not isinstance(base, str) or not base.startswith("/") or "{" in base:
        return ""
    return base.rstrip("/")


def _json_media(names):
    """The JSON media type among those listed, as (normal form, name as written)."""
    listed = {str(name).split(";")[0].strip().lower(): name for name in names}
    if "application/json" in listed:
        return "application/json", listed["application/json"]
    for media, name in listed.items():
        if media.startswith("application/") and media.endswith("+json"):
            return media, name
    return None, None


def _import(document):
    if not isinstance(document, dict):
        raise ValueError("unsupported specification")
    swagger = str(document.get("swagger", "")) == "2.0"
    if not swagger and not OPENAPI.fullmatch(str(document.get("openapi", ""))):
        raise ValueError("only OpenAPI 3.0, OpenAPI 3.1 and Swagger 2.0 are supported")
    info = document.get("info")
    version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str | int | float) or not str(version).strip() or len(str(version)) > 64:
        raise ValueError("specification needs an API version of at most 64 characters")
    walker = _Walker(document)
    operations = []
    for path, item in _mapping(document.get("paths", {})).items():
        # A templated path cannot be fetched: nothing supplies its parameters.
        if not isinstance(path, str) or not path.startswith("/") or "{" in path:
            continue
        item = walker.follow(item)
        if "get" not in item:
            continue
        get = _mapping(item["get"])
        full_path = _base_path(document, item, get, swagger) + path
        responses = {
            str(code).upper(): node for code, node in _mapping(get.get("responses", {})).items()
        }
        if "2XX" in responses:
            responses.setdefault("200", responses.pop("2XX"))
        for status in sorted(code for code in responses if SUCCESS.fullmatch(code)):
            response = walker.follow(responses[status])
            if swagger:
                produces = _sequence(get.get("produces", document.get("produces", [])))
                media = _json_media(produces)[0] if produces else "application/json"
                schema = response.get("schema")
            else:
                content = _mapping(response.get("content", {}))
                media, name = _json_media(content)
                schema = _mapping(content[name]).get("schema") if media else None
            if not media or schema is None:
                continue
            tree = walker.build([schema])
            if tree:
                operations += _operations(full_path, status, media, str(version), tree)
            if len(operations) > MAX_OPERATIONS:
                raise ValueError("specification has too many record options")
    return operations


def discover(text: str, sample: bool = False) -> list[dict]:
    """Importable GET record options from a specification, or from a redacted JSON sample."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ValueError("input is empty or too large")
    if sample:
        try:
            document = json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError("sample is not valid JSON") from None
        if not isinstance(document, dict | list):
            raise ValueError("sample must be a JSON object or array")
        tree = _infer([document])
        return _operations("/", "200", "application/json", "sample", tree) if tree else []
    try:
        try:
            document = json.loads(text)
        except ValueError:
            document = yaml.load(text, Loader=_SpecLoader)
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("specification is not valid JSON or supported YAML") from None
    return _import(document)


def rows(document, records: str) -> list[dict]:
    """The record objects a selector such as 'data.devices' or 'zones[].devices' picks from a document.

    A missing or null value anywhere on the selector, also in only some list items, is an error, so a
    partial collection is never returned; an empty list is a legitimate answer.
    """
    if not isinstance(records, str):
        raise ValueError("invalid records selector")
    segments = records.split(".") if records else []
    nodes = [document]
    for index, segment in enumerate(segments):
        name = segment.removesuffix("[]")
        each = name != segment
        # A bare '[]' stands for a root list; the last segment never takes '[]'.
        if (
            (each and index == len(segments) - 1)
            or (not name and (index or not each))
            or "[" in name
            or "]" in name
        ):
            raise ValueError("invalid records selector")
        found = []
        for node in nodes:
            if name:
                if not isinstance(node, dict):
                    raise ValueError("document does not match the records selector")
                node = node.get(name)
                if node is None:
                    raise ValueError("records are missing from the document")
            if not each:
                found.append(node)
            elif isinstance(node, list):
                found.extend(node)
            else:
                raise ValueError("document does not match the records selector")
        nodes = found
        if len(nodes) > MAX_ROWS:
            raise ValueError("too many records")
    selected = []
    for node in nodes:
        if isinstance(node, list):
            selected.extend(node)
        else:
            selected.append(node)
        if len(selected) > MAX_ROWS:
            raise ValueError("too many records")
    if not all(isinstance(row, dict) for row in selected):
        raise ValueError("records must be objects")
    return selected


def value(row, path: str, default=None):
    """The value at a dot path, or the default when it is absent. A present null stays None."""
    for name in path.split("."):
        if not isinstance(row, dict) or name not in row:
            return default
        row = row[name]
    return row


def _by_path(operation):
    fields = operation.get("fields") if isinstance(operation, dict) else None
    if not isinstance(fields, list) or not all(
        isinstance(entry, dict)
        and isinstance(entry.get("path"), str)
        and entry.get("type") in TYPES
        and isinstance(entry.get("required"), bool)
        for entry in fields
    ):
        raise ValueError("invalid operation")
    return {entry["path"]: entry for entry in fields}


def drift(oldop: dict, newop: dict) -> list[str]:
    """What changed between two imports, by name only. A rename reads as one removal and one addition."""
    old, new = _by_path(oldop), _by_path(newop)
    changes = [f"{key} changed" for key in OPERATION_KEYS if oldop.get(key) != newop.get(key)]
    changes += [f"field removed: {path}" for path in old if path not in new]
    for path, entry in new.items():
        need = "required" if entry["required"] else "optional"
        if path not in old:
            changes.append(f"field added: {path} ({entry['type']}, {need})")
            continue
        if old[path]["type"] != entry["type"]:
            changes.append(f"field type changed: {path} ({old[path]['type']} to {entry['type']})")
        if old[path]["required"] != entry["required"]:
            changes.append(f"field now {need}: {path}")
    return changes
