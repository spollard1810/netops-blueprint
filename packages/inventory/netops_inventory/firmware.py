"""Which firmware a switch should have: inventory/firmware.yml (docs/firmware.md).

    C9300: {version: 17.12.4, file: cat9k_iosxe.17.12.04.SPA.bin, sha512: ...}

`older: true` in a rule: this version is wanted also where a switch has a newer one already. Otherwise that switch is left alone.

A name is the beginning of the part number; the longest that fits counts, so C9300L is not C9300 if both are listed.
"""

import re
from pathlib import Path

from .model import load

SETTINGS = "inventory/firmware.yml"


def rules(path=SETTINGS):
    """{beginning of the part number: {version, file, sha512}, some with older: true}; {} without the file."""
    path = Path(path)
    found = (load(path) or {}) if path.is_file() else {}
    if not isinstance(found, dict):
        raise ValueError(f"{path.name}: expected lines like `C9300: {{version, file, sha512}}`")
    for model, rule in found.items():
        if (
            not isinstance(rule, dict)
            or rule.keys() - {"older"} != {"version", "file", "sha512"}
            or type(rule.get("older", True)) is not bool
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{3,120}", str(rule["file"]))
            or not re.fullmatch(r"[0-9a-fA-F]{128}", str(rule["sha512"]))
        ):
            raise ValueError(
                f"{path.name}: {model} needs version, file and its sha512 (128 characters), and at most `older: true` besides"
            )
    return {
        str(model).upper(): rule | {"version": str(rule["version"])} for model, rule in found.items()
    }


def wanted(rules, model):
    fits = [name for name in rules if (model or "").upper().startswith(name)]
    return rules[max(fits, key=len)] if fits else None


def _numbers(version):
    return [int(n) for n in re.findall(r"\d+", version)]


def same(one, other):
    """17.12.04 and 17.12.4 are the same version, 4.32.2F and 4.32.2 as well."""
    return _numbers(one) == _numbers(other)


def newer(one, other):
    return _numbers(one) > _numbers(other)
