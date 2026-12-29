"""Value transforms for API mappings: a closed registry of named functions, never code taken from a definition.

A step is {"name": str, "args": {...}} with exactly the arguments its catalog entry shows. None passes through
a step unless the transform exists to handle it. Errors never carry the value or the arguments.

A site adds its own function in reviewed Python, imported by everything that validates or converts:

    @register("strip_suffix", label="Strip suffix", args={"suffix": ".example.com"})
    def strip_suffix(value, suffix):
        return value.removesuffix(suffix)
"""

import json
import re
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal
from functools import lru_cache
from ipaddress import ip_address, ip_network
from math import isfinite

# Python does not promise to keep these two: a newer Python must pass tests/test_api_transforms.py first.
from re import _constants as sre
from re import _parser
from typing import NamedTuple

_MAX_STEPS = 32
_MAX_TEXT = 4096
_MAX_ITEMS = 4096
_MAX_DEPTH = 4
_MAX_ARG = 256
_MAX_NUMBER = 2**64
# Python's matcher has no timeout, so both sides of a match are bounded and so is the backtracking.
_MAX_PATTERN = 128
MATCH_LIMIT = 128
_MAX_PATHS = 5_000_000

_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
_MAC = re.compile(
    r"[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}|[0-9a-f]{12}"
)
_SPAN = re.compile(r"\s*([0-9]{1,10})(?:\s*-\s*([0-9]{1,10}))?\s*")


class _Transform(NamedTuple):
    function: Callable
    label: str
    group: str
    args: dict
    valid: Callable[[dict], bool]
    nulls: bool


_REGISTRY: dict[str, _Transform] = {}


def _kind(value) -> str:
    return "number" if type(value) in (int, float) else type(value).__name__


def register(
    name: str,
    *,
    label: str,
    group: str = "custom",
    args: dict | None = None,
    check: Callable[[dict], bool] | None = None,
    nulls: bool = False,
):
    """Decorator adding `function(value, **args)`. `args` are the editor's starting values; without `check`,
    a step's arguments must be of the same JSON types."""
    defaults = dict(args or {})

    def same_types(given: dict) -> bool:
        if any(_kind(given[key]) != _kind(default) for key, default in defaults.items()):
            return False
        return len(json.dumps(given, allow_nan=False)) <= _MAX_TEXT

    def add(function: Callable) -> Callable:
        valid = check or same_types
        if not _NAME.fullmatch(name) or name in _REGISTRY or "value" in defaults or not valid(defaults):
            raise ValueError("transform registration is invalid or already taken")
        _REGISTRY[name] = _Transform(function, label, group, defaults, valid, nulls)
        return function

    return add


def catalog() -> list[dict]:
    return [
        {"name": name, "label": entry.label, "group": entry.group, "args": deepcopy(entry.args)}
        for name, entry in _REGISTRY.items()
    ]


def _resolve(step) -> tuple[str, _Transform, dict]:
    name = step.get("name") if isinstance(step, dict) and step.keys() <= {"name", "args"} else None
    entry = _REGISTRY.get(name) if isinstance(name, str) else None
    if entry is None:
        raise ValueError("unknown or malformed transform step")
    args = step.get("args", {})
    if not isinstance(args, dict) or args.keys() != entry.args.keys():
        raise ValueError("transform arguments do not match the catalog")
    try:
        valid = entry.valid(args)
    except Exception:
        valid = False
    if not valid:
        raise ValueError("transform arguments are invalid")
    return name, entry, args


def _steps(steps) -> list:
    if not isinstance(steps, list) or len(steps) > _MAX_STEPS:
        raise ValueError("transforms must be a list of at most 32 steps")
    return [_resolve(step) for step in steps]


def check(steps: list) -> None:
    _steps(steps)


def _bounded(value, depth: int = 0) -> None:
    if isinstance(value, str):
        valid = len(value) <= _MAX_TEXT
    elif isinstance(value, int):
        valid = abs(value) <= _MAX_NUMBER
    elif isinstance(value, float):
        valid = isfinite(value)
    elif isinstance(value, list):
        valid = depth < _MAX_DEPTH and len(value) <= _MAX_ITEMS
        if valid:
            for item in value:
                _bounded(item, depth + 1)
    else:
        valid = value is None
    if not valid:
        raise ValueError("value is not a finite, bounded scalar or list")


def apply(value, steps: list):
    resolved = _steps(steps)
    if resolved:
        _bounded(value)
    for name, entry, args in resolved:
        if value is None and not entry.nulls:
            continue
        try:
            value = entry.function(value, **args)
            _bounded(value)
        except Exception:
            # Library and site exceptions quote their input; only the registered name leaves here.
            raise ValueError(f"transform {name} rejected the value") from None
    return value


def _need(condition) -> None:
    if not condition:
        raise ValueError


def _text(value) -> str:
    _need(isinstance(value, str))
    return value


def _items(value) -> list:
    _need(isinstance(value, list))
    return value


def _numeric(value):
    _need(type(value) in (int, float))
    return value


def _decimal(value) -> Decimal:
    if isinstance(value, str):
        value = value.strip()
        _need(len(value) <= 64 and _NUMBER.fullmatch(value))
    else:
        _numeric(value)
    number = Decimal(str(value))
    _need(number.is_finite() and abs(number) <= _MAX_NUMBER)
    return number


def _integer(value) -> int:
    number = _decimal(value)
    _need(number == number.to_integral_value())
    return int(number)


def _word(value) -> bool:
    return isinstance(value, str) and len(value) <= _MAX_ARG


def _scalar(value) -> bool:
    if isinstance(value, float):
        return isfinite(value)
    if isinstance(value, int):
        return abs(value) <= _MAX_NUMBER
    return _word(value)


def _same(left, right) -> bool:
    """Equality in which true is not 1 and false is not 0."""
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def _count(value) -> bool:
    return type(value) is int and 0 <= value <= _MAX_ITEMS


def _paths(nodes) -> int:
    """Upper bound of the ways the matcher can backtrack through parsed pattern nodes."""
    total = 1
    for op, arg in nodes:
        if op in (sre.LITERAL, sre.NOT_LITERAL, sre.IN, sre.ANY, sre.AT):
            continue
        if op is sre.SUBPATTERN:
            ways = _paths(arg[3])
        elif op is sre.BRANCH:
            ways = sum(_paths(branch) for branch in arg[1])
        elif op in (sre.MAX_REPEAT, sre.MIN_REPEAT):
            low, high, body = arg
            inner = _paths(body)
            if high == 1:
                ways = inner + (low == 0)
            else:
                _need(inner == 1)  # A repeated choice backtracks exponentially.
                ways = min(high, MATCH_LIMIT) - min(low, MATCH_LIMIT) + 1
        else:
            raise ValueError  # Backreferences, lookarounds, atomic and possessive forms.
        total *= ways
        _need(total <= _MAX_PATHS)
    return total


@lru_cache(maxsize=256)
def safe_pattern(pattern: str) -> re.Pattern:
    """Compile a pattern whose backtracking is bounded for `fullmatch` of at most MATCH_LIMIT characters."""
    try:
        _need(isinstance(pattern, str) and 0 < len(pattern) <= _MAX_PATTERN)
        _paths(_parser.parse(pattern))
        return re.compile(pattern)
    except Exception:
        raise ValueError("pattern is invalid or may backtrack without bound") from None


@register("trim", label="Trim spaces", group="text")
def _trim(value):
    return _text(value).strip()


@register("lowercase", label="Lowercase", group="text")
def _lowercase(value):
    return _text(value).lower()


@register("uppercase", label="Uppercase", group="text")
def _uppercase(value):
    return _text(value).upper()


@register(
    "replace",
    label="Replace text",
    group="text",
    args={"old": "-", "new": " "},
    check=lambda a: _word(a["old"]) and a["old"] != "" and _word(a["new"]),
)
def _replace(value, old, new):
    return _text(value).replace(old, new)


@register(
    "split",
    label="Split into a list",
    group="text",
    args={"separator": ","},
    check=lambda a: _word(a["separator"]) and a["separator"] != "",
)
def _split(value, separator):
    return _text(value).split(separator)


@register(
    "join",
    label="Join a list",
    group="text",
    args={"separator": ","},
    check=lambda a: _word(a["separator"]),
)
def _join(value, separator):
    _need(all(type(item) in (str, int, float) for item in _items(value)))
    return separator.join(map(str, value))


@register(
    "matches",
    label="Require a pattern",
    group="text",
    args={"pattern": "[A-Za-z0-9._-]+"},
    check=lambda a: bool(safe_pattern(a["pattern"])),
)
def _matches(value, pattern):
    _need(len(_text(value)) <= MATCH_LIMIT and safe_pattern(pattern).fullmatch(value))
    return value


@register(
    "length",
    label="Require a length",
    group="text",
    args={"minimum": 1, "maximum": 64},
    check=lambda a: _count(a["minimum"]) and _count(a["maximum"]) and a["minimum"] <= a["maximum"],
)
def _length(value, minimum, maximum):
    _need(isinstance(value, (str, list)) and minimum <= len(value) <= maximum)
    return value


@register("to_integer", label="Whole number", group="number")
def _to_integer(value):
    return _integer(value)


@register("to_decimal", label="Decimal number", group="number")
def _to_decimal(value):
    return float(_decimal(value))


@register(
    "round",
    label="Round half up",
    group="number",
    args={"places": 2},
    check=lambda a: type(a["places"]) is int and 0 <= a["places"] <= 12,
)
def _round(value, places):
    rounded = _decimal(_numeric(value)).quantize(
        Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP, context=Context(prec=50)
    )
    return float(rounded) if places else int(rounded)


def _valid_range(args: dict) -> bool:
    bounds = [bound for bound in (args["minimum"], args["maximum"]) if bound is not None]
    return (
        bool(bounds)
        and all(type(bound) in (int, float) and _scalar(bound) for bound in bounds)
        and bounds == sorted(bounds)
    )


@register(
    "range",
    label="Require a range",
    group="number",
    args={"minimum": 0, "maximum": 100},
    check=_valid_range,
)
def _range(value, minimum, maximum):
    _numeric(value)
    _need((minimum is None or value >= minimum) and (maximum is None or value <= maximum))
    return value


@register("validate_ip", label="IP address", group="network")
def _validate_ip(value):
    text = _text(value).strip()
    _need("%" not in text)
    return ip_address(text).compressed


@register("validate_cidr", label="Network prefix (CIDR)", group="network")
def _validate_cidr(value):
    text = _text(value).strip()
    _need("/" in text and "%" not in text)
    return ip_network(text).compressed


@register("normalize_mac", label="MAC address", group="network")
def _normalize_mac(value):
    text = _text(value).strip().lower()
    _need(_MAC.fullmatch(text))
    digits = re.sub(r"[^0-9a-f]", "", text)
    _need(digits != "0" * 12)
    return ":".join(digits[at : at + 2] for at in range(0, 12, 2))


@register("validate_vlan", label="VLAN ID", group="network")
def _validate_vlan(value):
    vlan = _integer(value)
    _need(1 <= vlan <= 4094)
    return vlan


def _zulu(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


@register("to_utc", label="ISO time to UTC", group="time")
def _to_utc(value):
    moment = datetime.fromisoformat(_text(value).strip())
    _need(moment.utcoffset() is not None)  # A time without an offset cannot be placed.
    return _zulu(moment)


@register(
    "from_epoch",
    label="Epoch to UTC",
    group="time",
    args={"unit": "seconds"},
    check=lambda a: a["unit"] in ("seconds", "milliseconds"),
)
def _from_epoch(value, unit):
    number = _decimal(value)
    _need(number > 0)  # Sources send 0 or -1 for "never".
    microseconds = int(number * (1_000_000 if unit == "seconds" else 1_000))
    return _zulu(datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=microseconds))


@register(
    "default",
    label="Default when empty",
    group="logic",
    args={"fallback": "unknown"},
    check=lambda a: _scalar(a["fallback"]) and a["fallback"] != "",
    nulls=True,
)
def _default(value, fallback):
    return fallback if value is None or value == "" else value


@register("required", label="Require a value", group="logic", nulls=True)
def _required(value):
    _need(value is not None and value != [] and not (isinstance(value, str) and not value.strip()))
    return value


@register(
    "conditional",
    label="If equal, then, otherwise",
    group="logic",
    args={"equals": "up", "then": "online", "otherwise": "offline"},
    check=lambda a: all(item is None or _scalar(item) for item in a.values()),
    nulls=True,
)
def _conditional(value, equals, then, otherwise):
    return then if _same(value, equals) else otherwise


@register(
    "enum",
    label="Allow only listed values",
    group="logic",
    args={"values": ["online", "offline"]},
    check=lambda a: (
        isinstance(a["values"], list)
        and 0 < len(a["values"]) <= _MAX_ARG
        and all(map(_scalar, a["values"]))
    ),
)
def _enum(value, values):
    _need(any(_same(value, allowed) for allowed in values))
    return value


@register(
    "lookup",
    label="Look up in a reviewed table",
    group="logic",
    args={"table": {"1": "up", "2": "down"}},
    check=lambda a: (
        isinstance(a["table"], dict)
        and 0 < len(a["table"]) <= _MAX_ARG
        and all(_word(key) and _scalar(item) for key, item in a["table"].items())
    ),
)
def _lookup(value, table):
    _need(type(value) in (str, int, bool))
    # JSON object keys are strings: 1 is looked up as "1" and true as "true".
    return table[str(value).lower() if isinstance(value, bool) else str(value)]


@register("expand_ranges", label="Expand number ranges", group="array")
def _expand_ranges(value):
    found = []
    for part in _text(value).split(","):
        span = _SPAN.fullmatch(part)
        _need(span)
        first = int(span[1])
        last = int(span[2] or first)
        _need(first <= last and len(found) + last - first < _MAX_ITEMS)
        found.extend(range(first, last + 1))
    return found


@register("flatten", label="Flatten nested lists", group="array")
def _flatten(value):
    return [
        leaf
        for item in _items(value)
        for leaf in (_flatten(item) if isinstance(item, list) else (item,))
    ]


@register("unique", label="Remove duplicates", group="array")
def _unique(value):
    _need(not any(isinstance(item, list) for item in _items(value)))
    return list({(isinstance(item, bool), item): item for item in value}.values())


@register(
    "select",
    label="Select by position",
    group="array",
    args={"index": 0},
    check=lambda a: type(a["index"]) is int and -_MAX_ITEMS <= a["index"] < _MAX_ITEMS,
)
def _select(value, index):
    return _items(value)[index]
