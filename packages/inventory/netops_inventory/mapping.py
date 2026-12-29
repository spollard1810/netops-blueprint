"""Field mappings between an external API and our names, kept in YAML instead of code (docs/connectors.md).

connectors/<source>/mapping.yml holds the shipped defaults; inventory/mappings/<source>.yml holds only what differs at
this company and wins per field. Code outside a connector never names a field of its API.
"""

import os
import re
from pathlib import Path

from .model import load as load_yaml

SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
RULE = {"from", "pattern", "match", "default"}


def _rule(where, rule):
    if isinstance(rule, str):
        rule = {"from": rule}
    if not isinstance(rule, dict) or rule.keys() - RULE or not rule.keys() & {"from", "default"}:
        raise ValueError(f"{where}: a rule is a field name, or uses only {', '.join(sorted(RULE))}")
    path = rule.get("from")
    if path is not None and not (
        isinstance(path, str) and all(map(SEGMENT.fullmatch, path.split(".")))
    ):
        raise ValueError(f"{where}: invalid field name {path!r}")
    pattern = re.compile(rule["pattern"]) if "pattern" in rule else None
    if pattern and "value" not in pattern.groupindex:
        raise ValueError(f"{where}: pattern needs a (?P<value>...) group")
    match = [
        (re.compile(str(expression), re.I), value)
        for expression, value in (rule.get("match") or {}).items()
    ]
    return {"from": path, "pattern": pattern, "match": match, "default": rule.get("default")}


def lookup(row, path):
    """`path` in one API record: the exact key first, then nested objects separated by dots."""
    if path in row:
        return row[path]
    for part in path.split("."):
        if not isinstance(row, dict) or part not in row:
            return None
        row = row[part]
    return row


def text(value):
    """One line without surrounding or doubled spaces; "" for a missing value."""
    return "" if value is None else " ".join(str(value).split())


class Mapping:
    def __init__(self, api, fields, values=None, local=None):
        self.api = api
        self.local = local  # the file with this company's own rules; None: as shipped
        self.fields = {}
        for name, rules in fields.items():
            rules = rules if isinstance(rules, list) else [] if rules is None else [rules]
            self.fields[name] = [_rule(f"{api}.{name}", rule) for rule in rules]
        self.values = {
            name: {text(old).casefold(): new for old, new in (table or {}).items()}
            for name, table in (values or {}).items()
        }
        unknown = self.values.keys() - self.fields.keys()
        if unknown:
            raise ValueError(f"{api}: values for unmapped fields: {', '.join(sorted(unknown))}")

    def require(self, *names):
        missing = [name for name in names if not self.fields.get(name)]
        if missing:
            raise ValueError(f"{self.api}: map these fields: {', '.join(missing)}")
        return self

    def sources(self):
        """Every field of the API these mappings read."""
        return sorted(
            {rule["from"] for rules in self.fields.values() for rule in rules if rule["from"]}
        )

    def raw(self, name, row):
        """First non-empty value, unchanged (numbers, lists, booleans)."""
        for rule in self.fields.get(name, ()):
            value = lookup(row, rule["from"]) if rule["from"] else None
            if rule["pattern"] or rule["match"]:
                value = self._select(rule, text(value))
            if value is None or value == "" or value == []:
                value = rule["default"]
            if value is not None and text(value):
                return self.values.get(name, {}).get(text(value).casefold(), value)
        return None

    def get(self, name, row):
        """First usable value as one line of text, or None."""
        return text(self.raw(name, row)) or None

    @staticmethod
    def _select(rule, value):
        if rule["pattern"]:
            found = rule["pattern"].search(value)
            value = text(found["value"]) if found else ""
        if value and rule["match"]:
            return next(
                (result for expression, result in rule["match"] if expression.search(value)), None
            )
        return value


def read(defaults, name, overrides=None):
    """A connector's shipped mapping with this company's changes (inventory/mappings/<name>.yml) on top."""
    local = Path(overrides or os.getenv("NETOPS_MAPPINGS", "inventory/mappings")) / f"{name}.yml"
    local = local if local.exists() else None
    fields, values = {}, {}
    for path in filter(None, (Path(defaults), local)):
        document = load_yaml(path) or {}
        if document.keys() - {"fields", "values"}:
            raise ValueError(f"{path}: expected only fields and values")
        new = document.get("fields") or {}
        unknown = new.keys() - fields.keys() if path == local else ()
        if unknown:
            raise ValueError(
                f"{path}: unknown name {', '.join(sorted(unknown))}; use: {', '.join(sorted(fields))}"
            )
        fields |= new
        for field, table in (document.get("values") or {}).items():
            values[field] = values.get(field, {}) | (table or {})
    return Mapping(name, fields, values, local)
