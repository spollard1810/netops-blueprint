"""Validate one integration definition and map its source rows to canonical records.

Errors name a declared field and a fixed reason, never a source value: they are logged and shown.
"""

import functools
import json
import math
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from netops import api_fetch, api_schema, api_transforms

# The one envelope field a definition may fill, and must: when the source says it saw the state.
OBSERVED = "observation.timestamp"
# Steps that only check or convert the source's time; "default", "conditional" and "lookup" could supply one.
TIME_STEPS = frozenset(
    (
        "trim",
        "lowercase",
        "uppercase",
        "replace",
        "split",
        "select",
        "join",
        "matches",
        "length",
        "required",
        "enum",
        "range",
        "to_integer",
        "to_decimal",
        "round",
        "to_utc",
        "from_epoch",
    )
)
# Text a step puts into a value, which for the observation time cannot add digits to it.
TIME_TEXT = {"replace": "new", "join": "separator"}
TYPES = ("string", "integer", "number", "boolean", "array")
OVERRIDES = frozenset(
    (
        "label",
        "description",
        "type",
        "required",
        "exclude",
        "enum",
        "default",
        "minimum",
        "maximum",
        "pattern",
    )
)
NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
# The canonical contract's transaction_id form; safe as a file name.
TRANSACTION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
VERSION = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}")
RECORDS_PATH = re.compile(rf"(?:\[\]\.)?(?:{api_fetch.SEGMENT}(?:\[\])?\.)*{api_fetch.SEGMENT}")
URL_PATH = re.compile(r"/(?!/)[^?#\\\s\x00-\x1f\x7f]*")
MEDIA = re.compile(r"application/(?:[A-Za-z0-9.-]+\+)?json")
# Matched against each path segment with everything but letters and digits removed.
SECRET = re.compile(
    "password|passwd|passphrase|pwd|secret|community|credential|token|apikey|authkey|authpass|privpass"
    "|privatekey|accesskey|sharedkey|clientkey|authorization|cookie|snmpv3|keystring|^psk|psk$"
    "|sessionid|bearer|jwt$|^auth$"
)
LEARNED = re.compile("endpoint|client|learned|neighbou?r|station|supplicant|framed|^arp|arp$")
_ABSENT = object()
# Where a path expects an object and the source holds something else; no declared type matches it.
_MISMATCH = object()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _object(value, required, optional=frozenset()):
    return isinstance(value, dict) and required <= value.keys() <= required | optional


def _text(value, pattern=None, limit=200):
    return (
        isinstance(value, str)
        and len(value) <= limit
        and (
            value.isprintable() and bool(value.strip())
            if pattern is None
            else bool(pattern.fullmatch(value))
        )
    )


def _named(path, pattern):
    return any(pattern.search(re.sub("[^a-z0-9]", "", part)) for part in path.lower().split("."))


def _strings(value):
    """Every name and text inside a transform's parameters."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


@functools.cache
def _schema():
    try:
        return json.loads(Path("examples/canonical.schema.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("canonical schema is unavailable") from None


def _leaves(properties, prefix=""):
    for name, node in properties.items():
        if "properties" in node:
            yield from _leaves(node["properties"], f"{prefix}{name}.")
        elif "x-contract" in node:
            yield prefix + name


def destinations():
    """Canonical fields a mapping may fill: every entity field of the contract, and the observation time."""
    entities = {name: node for name, node in _schema()["properties"].items() if "properties" in node}
    return [*_leaves(entities), OBSERVED]


def _matches(value, kind):
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) is int or (type(value) is float and math.isfinite(value))
    if kind == "boolean":
        return type(value) is bool
    return isinstance(value, list)


def _allowed(value, rule):
    """Whether a value of the right type also satisfies the override constraints.

    A pattern has to match the whole value, within the transforms' backtracking and length limits.
    """
    return (
        ("enum" not in rule or value in rule["enum"])
        and ("minimum" not in rule or value >= rule["minimum"])
        and ("maximum" not in rule or value <= rule["maximum"])
        and (
            "pattern" not in rule
            or (
                len(value) <= api_transforms.MATCH_LIMIT
                and api_transforms.safe_pattern(rule["pattern"]).fullmatch(value) is not None
            )
        )
    )


def _check_operation(operation):
    """The declared fields by path."""
    keys = {"method", "path", "status", "media", "api_version", "records", "fields"}
    _require(_object(operation, keys), "operation has missing or unknown keys")
    _require(operation["method"] == "GET", "operation method must be GET")
    path = operation["path"]
    _require(
        _text(path, URL_PATH, 2000) and ".." not in path.split("/"),
        "operation path must be an absolute URL path",
    )
    _require(
        _text(operation["status"], re.compile("2[0-9]{2}")), "operation status must be a success status"
    )
    _require(_text(operation["media"], MEDIA), "operation media type must be JSON")
    _require(_text(operation["api_version"], limit=64), "operation API version is invalid")
    records = operation["records"]
    _require(records == "" or _text(records, RECORDS_PATH, 2000), "operation records path is invalid")
    fields = operation["fields"]
    _require(isinstance(fields, list) and fields, "operation needs declared fields")
    declared = {}
    for field in fields:
        _require(
            _object(field, {"path", "type", "required"})
            and _text(field["path"], api_fetch.FIELD_PATH, 2000)
            and field["type"] in TYPES
            and type(field["required"]) is bool,
            "declared field is malformed",
        )
        _require(field["path"] not in declared, "declared field is duplicated")
        declared[field["path"]] = field
    return declared


def _check_override(path, field, override):
    _require(
        isinstance(override, dict) and override.keys() <= OVERRIDES,
        "override is malformed or has unknown keys",
    )
    rule = field | override
    kind = rule["type"]
    _require(kind in TYPES, "override type is unknown")
    _require(
        "label" not in rule or (_text(rule["label"], limit=64) and not _named(rule["label"], SECRET)),
        "override label is invalid or secret-like",
    )
    description = rule.get("description", "")
    _require(
        isinstance(description, str) and len(description) <= 200, "override description is invalid"
    )
    _require(
        type(rule["required"]) is bool and type(rule.get("exclude", False)) is bool,
        "override flags must be boolean",
    )
    bounds = [override[key] for key in ("minimum", "maximum") if key in override]
    _require(
        not bounds
        or (
            kind in ("integer", "number")
            and all(_matches(bound, "number") for bound in bounds)
            and bounds == sorted(bounds)
        ),
        "override bounds are invalid",
    )
    if "pattern" in override:
        pattern = override["pattern"]
        _require(kind == "string" and isinstance(pattern, str), "override pattern needs a string field")
        api_transforms.safe_pattern(pattern)
    if "enum" in override:
        choices = override["enum"]
        _require(
            kind != "array"
            and isinstance(choices, list)
            and choices
            and all(_matches(choice, kind) for choice in choices),
            "override enum is invalid",
        )
    if "default" in override:
        default = override["default"]
        _require(
            kind != "array" and _matches(default, kind) and _allowed(default, rule),
            "override default does not satisfy its field",
        )
    _require(
        not (override.keys() & {"default", "enum", "pattern"} and _named(path, SECRET)),
        "secret-like source fields cannot carry values",
    )


def _keeps_time(step):
    """Whether a checked transform step leaves the digits of a time to the source."""
    name = step["name"]
    if name not in TIME_STEPS:
        return False
    argument = TIME_TEXT.get(name)
    return argument is None or not any(char.isdigit() for char in step["args"][argument])


def validate(definition):
    """Raise ValueError unless the definition is complete, closed and safe to run."""
    keys = {
        "format",
        "id",
        "version",
        "profile",
        "operation",
        "overrides",
        "identity",
        "mappings",
        "request",
    }
    _require(_object(definition, keys), "definition has missing or unknown keys")
    _require(
        type(definition["format"]) is int and definition["format"] == 1, "unsupported definition format"
    )
    _require(
        _text(definition["id"], NAME) and _text(definition["profile"], NAME),
        "definition id and profile must be lower snake case",
    )
    _require(_text(definition["version"], VERSION), "definition version must be X.Y.Z")
    fields = _check_operation(definition["operation"])

    overrides = definition["overrides"]
    _require(
        isinstance(overrides, dict) and overrides.keys() <= fields.keys(),
        "overrides must refer to declared fields",
    )
    for path, override in overrides.items():
        _check_override(path, fields[path], override)
    excluded = {path for path, override in overrides.items() if override.get("exclude")}

    identity = definition["identity"]
    _require(
        isinstance(identity, str) and identity in fields and identity not in excluded,
        "identity must be a declared, included field",
    )
    rule = fields[identity] | overrides.get(identity, {})
    _require(rule["type"] in ("string", "integer"), "identity must be a string or integer field")
    _require("default" not in rule, "identity cannot have a default")
    _require(not _named(identity, SECRET), "secret-like source fields cannot be the identity")

    mappings = definition["mappings"]
    _require(isinstance(mappings, list) and mappings, "definition needs mappings")
    targets = set(destinations())
    mapped = {}
    for mapping in mappings:
        _require(_object(mapping, {"source", "destination", "transforms"}), "mapping is malformed")
        source, target, steps = mapping["source"], mapping["destination"], mapping["transforms"]
        _require(isinstance(source, str) and source in fields, "mapping source is not a declared field")
        _require(source not in excluded, "mapping source is excluded")
        _require(not _named(source, SECRET), "secret-like source fields cannot be mapped")
        _require(isinstance(target, str) and target in targets, "unknown canonical destination")
        _require(target not in mapped, "canonical destination is mapped twice")
        mapped[target] = source
        _require(
            isinstance(steps, list)
            and all(
                _object(step, {"name"}, {"args"})
                and isinstance(step["name"], str)
                and isinstance(step.get("args", {}), dict)
                for step in steps
            ),
            "transform step is malformed",
        )
        _require(
            not any(_named(text, SECRET) for step in steps for text in _strings(step.get("args", {}))),
            "transform parameters cannot be secret-like",
        )
        api_transforms.check(steps)
        _require(
            target != OBSERVED or all(map(_keeps_time, steps)),
            "observation.timestamp transforms may only check or convert the source's time, never supply one",
        )

    observed = mapped.get(OBSERVED)
    _require(
        observed is not None,
        "map the source field that says when it saw each row to observation.timestamp;"
        " it is never filled in",
    )
    _require(
        "default" not in overrides.get(observed, {}),
        "the observation.timestamp source field cannot have a default",
    )

    # Refuses names that show a learned address, whatever a profile lists. Which paths carry management authority
    # is the profile's decision (api_fetch.check_binding); an offline preview has no profile and grants none.
    management = mapped.get("device.management_ip")
    if management is not None:
        records = definition["operation"]["records"].rsplit(".", 1)[-1]
        _require(
            management != mapped.get("endpoint.ip.addr")
            and not _named(f"{records}.{management}", LEARNED),
            "a learned endpoint address cannot be a device management address",
        )

    api_fetch.check_request(definition["request"])


def _tree(paths):
    tree = {}
    for path in paths:
        node = tree
        for key in path.split("."):
            node = node.setdefault(key, {})
    return tree


def _unknown(row, tree):
    """Whether the row holds anything no declared field covers."""
    for key, child in row.items():
        known = tree.get(key)
        if known is None or (known and isinstance(child, dict) and _unknown(child, known)):
            return True
    return False


def _find(row, path):
    """The value at a dot path, or _ABSENT. A null at any level is None: a default never replaces it."""
    for key in path.split("."):
        if row is None:
            return None
        if not isinstance(row, dict):
            return _MISMATCH
        row = row.get(key, _ABSENT)
        if row is _ABSENT:
            return _ABSENT
    return row


def _read(row, rules):
    """(values by source path, problems, states) after defaults, types and constraints.

    A state tells why a value did not come from the source: "absent", "null" or "override_default".
    """
    values, problems, states = {}, [], {}
    for path, rule in rules.items():
        found = _find(row, path)
        if found is _ABSENT:
            found = rule.get("default")
            states[path] = "absent" if found is None else "override_default"
        elif found is None:
            states[path] = "null"
        if found is None:
            if rule["required"]:
                problems.append((path, "missing required value"))
        elif not _matches(found, rule["type"]):
            problems.append((path, "wrong type"))
        elif not _allowed(found, rule):
            problems.append((path, "value outside allowed constraints"))
        else:
            values[path] = found
    return values, problems, states


def _map(values, states, mappings, rules, record):
    """Fill the canonical record in place; returns (problems, origins, losses).

    An absent value goes through the steps as None, so that a step such as "default" can supply one.
    Origins say for every filled destination whether its value is the source's, the override default or
    a transform's substitute for nothing. Losses are the optional sources that left a destination empty.
    """
    problems, origins, losses = [], {}, set()
    for mapping in mappings:
        source = mapping["source"]
        state = states.get(source)
        try:
            result = api_transforms.apply(values.get(source), mapping["transforms"])
        except ValueError:
            problems.append((source, "transform failed"))
            continue
        if result is None:
            if rules[source]["required"]:
                problems.append((source, "missing required value"))
            else:
                kind = state if state in ("absent", "null") else "emptied by transforms"
                losses.add((source, kind))
            continue
        *parents, leaf = mapping["destination"].split(".")
        node = record
        for key in parents:
            node = node.setdefault(key, {})
        node[leaf] = result
        origins[mapping["destination"]] = (
            "source"
            if state is None
            else "override_default"
            if state == "override_default"
            else "transform"
        )
    address = record.get("device", {}).get("management_ip")
    if address is not None and address == record.get("endpoint", {}).get("ip", {}).get("addr"):
        problems.append(
            ("device.management_ip", "management address equals the learned endpoint address")
        )
    return problems, origins, losses


def _violations(validator, record):
    """(canonical field, reason) for every way the record breaks the contract."""
    found = {}
    for error in validator.iter_errors(record):
        path = [str(part) for part in error.absolute_path]
        if error.validator == "required":
            for name in error.validator_value:
                if name not in error.instance:
                    found[".".join([*path, name]), "missing required canonical value"] = None
        elif error.validator == "dependentRequired":
            found["device.name", "missing required canonical value"] = None
        else:
            found[".".join(path) or "record", "value violates the canonical contract"] = None
    return list(found)


def convert(definition, documents, *, transaction_id=None, observed_by=None):
    """{"records", "errors", "warnings", "origins", "transaction_id"} for one batch of source documents.

    A row with any problem yields errors and no record. Rows are numbered from 1 across all documents.
    "origins" runs parallel to "records" (see _map). A run passes its own transaction_id and the `origin` of its
    profile, the system that saw the state. Without one a record can only name the connection it came through.
    """
    validate(definition)
    _require(isinstance(documents, list), "source documents must be a list")
    _require(
        transaction_id is None
        or (isinstance(transaction_id, str) and TRANSACTION.fullmatch(transaction_id) is not None),
        "transaction id must be a lowercase hyphenated UUID",
    )
    overrides, identity = definition["overrides"], definition["identity"]
    declared = {
        field["path"]: field | overrides.get(field["path"], {})
        for field in definition["operation"]["fields"]
    }
    rules = {path: rule for path, rule in declared.items() if not rule.get("exclude")}
    mappings = definition["mappings"]
    observed = next(mapping["source"] for mapping in mappings if mapping["destination"] == OBSERVED)
    # Every row needs its identity and the source's own time, whatever their declarations say.
    for path in (identity, observed):
        rules[path] = rules[path] | {"required": True}
    tree = _tree(declared)
    validator = Draft202012Validator(_schema(), format_checker=FormatChecker())
    collected = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    transaction = transaction_id or str(uuid.uuid4())
    records, errors, origins, seen = [], [], [], set()
    lost = Counter()
    unknown, number = False, 0
    for document in documents:
        for row in api_schema.rows(document, definition["operation"]["records"]):
            number += 1
            unknown = unknown or _unknown(row, tree)
            values, problems, states = _read(row, rules)
            key = str(values[identity]) if identity in values else None
            if key in seen:
                problems.append((identity, "duplicate identity"))
            elif key is not None:
                seen.add(key)
            if not problems:
                record = {
                    "schema_version": "1.0",
                    "composite": False,
                    "transaction_id": transaction,
                    "source": {
                        "id": definition["profile"],
                        "record_id": key,
                        "origin": observed_by or "urn:profile:" + definition["profile"],
                    },
                    "mapping": {"id": definition["id"], "version": definition["version"]},
                    "collected_at": collected,
                }
                problems, origin, losses = _map(values, states, mappings, rules, record)
                problems = problems or _violations(validator, record)
            if problems:
                errors.extend(
                    {"row": number, "field": field, "reason": reason} for field, reason in problems
                )
            else:
                records.append(record)
                origins.append(origin)
                lost.update(losses)
    warnings = []
    if unknown:
        warnings.append("source returned undeclared fields; they were ignored")
    if not number:
        warnings.append("source returned no records")
    warnings.extend(
        f"optional field {source} {kind} in {count} record(s)"
        for (source, kind), count in sorted(lost.items())
    )
    return {
        "records": records,
        "errors": errors,
        "warnings": warnings,
        "origins": origins,
        "transaction_id": transaction,
    }
