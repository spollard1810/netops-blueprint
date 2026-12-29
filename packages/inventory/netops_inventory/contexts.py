"""Config contexts as files: which ones count for a device, what they add up to, and where each value comes from.

    standards/contexts/global.yml, model-MODEL.yml, site-SITE.yml, role-ROLE.yml   values, from general to specific
    standards/platforms/PLATFORM.yml                                               the blocks of a platform
    standards/schema.yml                                                           which values there are

NetBox has the final word on the values of a switch. Its rules (4.7: extras/querysets.py, utilities/data.py) are applied
here to the files, so that a change is tried before it is merged (netops.standard) and what NetBox holds can be compared
with what was reviewed (`unreviewed`). lab/contexts_check.py holds both against each other in a real NetBox.

`python -m netops_inventory.contexts` says what is wrong in the files of this folder.
"""

import json
import re
import sys
from dataclasses import dataclass
from difflib import get_close_matches
from functools import partial
from pathlib import Path

import yaml
from jinja2 import Environment, TemplateSyntaxError, nodes
from jsonschema import Draft202012Validator, FormatChecker, SchemaError

SCHEMA = "standards/schema.yml"
# File name -> what NetBox assigns the config context to, and its weight: of two values the one with more weight counts.
KINDS = {"model": ("device_types", 2500), "site": ("sites", 3000), "role": ("roles", 3500)}
SLUG = re.compile(r"[A-Za-z0-9_-]+")
FORMATS = FormatChecker(("ipv4", "ipv6", "regex"))
FLAT = "Only NetBox knows whether a role is below another one: then the file of that one counts too."
NOT_VALUES = {"device", "loop", *Environment().globals}  # what templates have without anybody's values

# What nobody should be able to read: a hash, a private key, a long key, a password as a switch prints it.
SECRET = re.compile(
    r"\$(?:1|2[aby]?|5|6|8|9|14|y|sha512)\$\S|-----BEGIN |\b[0-9a-fA-F]{32,}\b"
    r"|(?i:\b(?:key|password|secret) (?:7 [0-9a-f]{6}|0 \S))"
)
# Under such a name only the name of a password may stand: small letters, digits, - and _, as in OpenBao.
SECRET_NAME = re.compile(
    r"(?:^|[_-])(?:(?:key|password|passwd|passphrase|secret|psk|token)s?|communit(?:y|ies))$", re.I
)


class Invalid(ValueError):
    """What is wrong in the files, one sentence each, with file, line and name."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


# --- one file -----------------------------------------------------------------------------------------------------


def load(path, name=None):
    """(values, {path of names: line}) of one file. Stricter than YAML: what is read is what is written there, and
    NetBox can hold it (JSON)."""
    name, wrong, lines = name or Path(path).name, [], {}
    try:
        text = Path(path).read_text(encoding="utf-8")
        node = yaml.compose(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except UnicodeDecodeError:
        raise Invalid([f"{name}: is not UTF-8 text"]) from None
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        why = [getattr(error, key, None) for key in ("context", "problem", "reason")]
        line = f", line {mark.line + 1}" if mark else ""
        raise Invalid([f"{name}{line}: is not YAML: {', '.join(filter(None, why))}"]) from None
    if node is None or not node.value:
        raise Invalid([f"{name}: is empty; write a value into it or delete the file"])
    if not isinstance(node, yaml.MappingNode):
        raise Invalid([f"{name}: has to be names with values, such as ntp: {{servers: [10.1.1.10]}}"])

    def build(node, path, inside):
        line = lines.setdefault(path, node.start_mark.line + 1)
        kind, value = node.tag.removeprefix("tag:yaml.org,2002:"), node.value
        inside = (*inside, id(node))
        if inside.count(id(node)) > 1:
            wrong.append((line, path, "contains itself"))
        elif kind == "map":
            return mapping(value, path, inside)
        elif kind == "seq":
            return [build(item, (*path, number), inside) for number, item in enumerate(value)]
        elif kind == "null":
            return None
        elif kind == "bool" and value.lower() in ("true", "false"):
            return value.lower() == "true"
        elif kind == "int" and re.fullmatch(r"0|-?[1-9][0-9]*", value):
            return int(value)
        elif (
            kind == "float" and re.fullmatch(r"-?[0-9]+\.[0-9]+", value) and repr(float(value)) == value
        ):
            return float(value)
        elif kind != "str":
            wrong.append((line, path, f"{value} means something else to YAML; put it in quotes"))
        elif re.search(r"[\x00-\x08\x0b-\x1f\x7f]", value):
            wrong.append((line, path, "has a character that cannot be printed"))
        else:
            return value

    def mapping(pairs, path, inside):
        result = {}
        for key, item in pairs:
            here, line = (*path, key.value), key.start_mark.line + 1
            if key.tag != "tag:yaml.org,2002:str":  # 10, yes, << or a list
                said = key.value if isinstance(key.value, str) else "a list"
                wrong.append((line, path, f"{said} is no name; put it in quotes or write it out"))
            elif key.value in result:
                wrong.append((line, here, f"is there twice, first in line {lines[here]}"))
            else:
                lines[here] = line
                result[key.value] = build(item, here, inside)
        return result

    values = build(node, (), ())
    if wrong:
        raise Invalid([_said(name, *item) for item in wrong])
    return values, lines


def _said(name, line, path, text):
    return f"{name}, line {line}{', ' if path else ''}{dotted(path)}: {text}"


def dotted(path):
    """("ntp", "servers", 1) as a person says it: ntp.servers (entry 2)"""
    text = ""
    for part in path:
        text += f" (entry {part + 1})" if isinstance(part, int) else f".{part}" if text else part
    return text


def shown(path, value):
    """A value as text. What looks like a password is not repeated: this ends up in logs and on pages."""
    if _is_secret(path, value):
        return "(not shown: looks like a password)"
    if isinstance(value, list):
        text = f"[{', '.join(shown(path, item) for item in value)}]"
    elif isinstance(value, dict):
        text = f"{{{', '.join(f'{key}: {shown((*path, key), item)}' for key, item in value.items())}}}"
    elif isinstance(value, str):
        text = " / ".join(value.splitlines()) or "''"
    else:
        text = json.dumps(value)
    return text if len(text) <= 160 else text[:157] + "..."


def _is_secret(path, value):
    if not isinstance(value, str):
        return False
    name = next((part for part in reversed(path) if isinstance(part, str)), "")
    named = SECRET_NAME.search(name) and not re.fullmatch(r"[a-z0-9_-]*", value)
    return bool(named or SECRET.search(value))


def _texts(value, path=()):
    """(path, text) of every text in it."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, (dict, list)):
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield from _texts(item, (*path, key))


# --- several files, as NetBox puts them together ------------------------------------------------------------------


def entries(root):
    """[{name, file, weight, platforms|device_types|sites|roles: [slug]}] for every file with values, in the order
    NetBox applies them: by weight, then by name. The file names decide; nothing lists them."""
    found, wrong = [], []
    for path in sorted(Path(root, "standards").glob("*/*")):
        folder, (kind, _, slug) = path.parent.name, path.stem.partition("-")
        if folder not in ("platforms", "contexts") or path.suffix not in (".yml", ".yaml"):
            continue
        file = path.relative_to(root).as_posix()
        if folder == "platforms" and SLUG.fullmatch(path.stem) and path.suffix == ".yml":
            found.append((f"platform {path.stem}", file, 2000, {"platforms": [path.stem]}))
        elif folder == "contexts" and path.name == "global.yml":
            found.append(("global", file, 1000, {}))
        elif folder == "contexts" and kind in KINDS and SLUG.fullmatch(slug) and path.suffix == ".yml":
            assigned, weight = KINDS[kind]
            found.append((f"{kind} {slug}", file, weight, {assigned: [slug]}))
        elif folder == "platforms":
            wrong.append(f"{file}: name it PLATFORM.yml, for example ios.yml")
        else:
            names = ", ".join(f"{kind}-{kind.upper()}.yml" for kind in KINDS)
            wrong.append(f"{file}: name it global.yml or one of {names}")
    if wrong:
        raise Invalid(wrong)
    found = [
        {"name": f"Standard - {name}", "file": file, "weight": weight} | assigned
        for name, file, weight, assigned in found
    ]
    return sorted(found, key=lambda entry: (entry["weight"], entry["name"]))


def applies(entry, here):
    """Every kind of thing a context is assigned to has to fit the device, each by any one of its members.
    `here`: {kind: [slug]} of the device."""
    return all(set(entry[kind]) & set(slugs) for kind, slugs in here.items() if entry.get(kind))


def parents(rows):
    """{slug: slug of what it is below of} from NetBox's list of device roles or platforms (API: id, slug, parent)."""
    slugs = {row["id"]: row["slug"] for row in rows}
    return {row["slug"]: slugs.get((row["parent"] or {}).get("id")) for row in rows}


def above(slug, parents):
    """The slug and everything it is below of: the context of a role or a platform applies to those below it too."""
    found = []
    while slug and slug not in found:
        found.append(slug)
        slug = parents.get(slug)
    return found


@dataclass(frozen=True)
class Origin:
    value: object
    place: str  # the file and line it comes from
    before: tuple = ()  # (value, place) of what it replaced, the newest first


def combine(layers):
    """(values, {path of names: Origin}) of [(values, function: path -> place)], the lightest first.

    Names with values merge. Everything else replaces: a list as a whole, nothing (null), and names without any value
    ({}).
    """
    values, origins = {}, {}

    def lay(base, over, place, at):
        merged = dict(base)
        for key, value in over.items():
            path, old = (*at, key), base.get(key)
            if value and old and isinstance(value, dict) and isinstance(old, dict):
                merged[key] = lay(old, value, place, path)
                continue
            gone = [origins.pop(leaf) for leaf in list(origins) if leaf[: len(path)] == path]
            before = tuple(pair for one in gone for pair in ((one.value, one.place), *one.before))
            for leaf, item in _leaves(value, path):
                origins[leaf] = Origin(item, place(leaf), before)
            merged[key] = value
        return merged

    for over, place in layers:
        values = lay(values, over, place, ())
    return values, origins


def _leaves(value, path):
    """(path, value) of everything that is replaced as a whole."""
    if value and isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, (*path, key))
    else:
        yield path, value


@dataclass(frozen=True)
class Merged:
    """What the files add up to for one device. `values` are shared with other devices: do not change them."""

    values: dict
    origins: dict  # {path of names: Origin}
    counted: list  # the entries that apply to it, the lightest first
    names: frozenset  # the first names that belong to this standard, whatever else is in NetBox
    note: str = ""


class Contexts:
    """The files below `root`/standards, read and checked once. Raises Invalid with everything that is wrong."""

    def __init__(self, root="."):
        self.root = Path(root)
        if not (self.root / SCHEMA).is_file():
            raise Invalid([f"{SCHEMA} is missing: it says which values there are"])
        self.schema, _ = load(self.root / SCHEMA, SCHEMA)
        try:
            Draft202012Validator.check_schema(self.schema)
        except SchemaError as error:
            raise Invalid([f"{SCHEMA}, {dotted(error.absolute_path)}: {error.message}"]) from None
        self.entries, wrong = entries(self.root), []
        self.names = frozenset(self.schema.get("properties", ())) | self._used(wrong)
        for entry in self.entries:
            try:
                entry["values"], entry["lines"] = load(self.root / entry["file"], entry["file"])
            except Invalid as problem:
                wrong += problem.problems
            else:
                wrong += self._wrong(entry)
        if wrong:
            raise Invalid(wrong)
        self.flat = FLAT if any("roles" in entry for entry in self.entries) else ""

    def _used(self, wrong):
        """The names the templates take values from. A value none of them uses would do nothing."""
        used = set()
        for path in sorted((self.root / "standards").rglob("*.j2")):
            try:
                names = list(Environment().parse(path.read_text(encoding="utf-8")).find_all(nodes.Name))
            except TemplateSyntaxError as error:
                file = path.relative_to(self.root).as_posix()
                wrong.append(f"{file}, line {error.lineno}: {error.message}")
            else:
                made = {name.name for name in names if name.ctx != "load"}
                used |= {name.name for name in names} - made
        return used - NOT_VALUES

    def _wrong(self, entry):
        """What does not fit the schema, one sentence for each place."""
        values, found = entry["values"], {}
        for path, text in _texts(values):
            if _is_secret(path, text):
                found[path] = (
                    "looks like a password; store it with `sh setup.sh template-password NAME` and write "
                    "NAME here"
                )
        for name in values.keys() - self.names:
            nearest = _nearest(name, self.names)
            found[(name,)] = f"is no value of this standard, and no template uses it{nearest}"
        if "standard" in values and "platforms" not in entry:
            found[("standard",)] = (
                "belongs into standards/platforms/PLATFORM.yml; jobs read it only there"
            )
        for error in Draft202012Validator(self.schema, format_checker=FORMATS).iter_errors(values):
            for path, text in _in_words(error):
                found.setdefault(path, text)
        rows = sorted((self._line(entry, path), dotted(path), path) for path in found)
        return [_said(entry["file"], line, path, found[path]) for line, _, path in rows]

    @staticmethod
    def _line(entry, path):
        while path not in entry["lines"]:
            path = path[:-1]
        return entry["lines"][path]

    def _place(self, entry, path):
        return f"{entry['file']} line {self._line(entry, path)}"

    def merged(self, platform, site, role=None, model=None, parents=None):
        """What NetBox makes of these files for a device. Everything by its short name (slug) in NetBox; `model` is
        the device type. `parents`: {"roles": {slug: slug of its parent}, "platforms": {...}}, which only NetBox
        knows."""
        below = parents or {}
        here = {
            "platforms": above(platform, below.get("platforms", {})),
            "device_types": [model],
            "sites": [site],
            "roles": above(role, below.get("roles", {})),
        }
        counted = [entry for entry in self.entries if applies(entry, here)]
        values, origins = self._combined(counted)
        return Merged(values, origins, counted, self.names, self.flat if parents is None else "")

    def _combined(self, counted):
        return combine([(entry["values"], partial(self._place, entry)) for entry in counted])

    def changed(self, entry, live):
        """[in words, where the config context NetBox has for this file says something else than the file]"""
        values, origins = self._combined([entry])
        live = live if isinstance(live, dict) else {}
        return unreviewed(live, Merged(values, origins, [entry], live.keys() | values.keys()))

    def lacks(self):
        """[what a device would lack], for each platform with the values for everybody, and with each other file too"""
        wrong = []
        for platform in (slug for entry in self.entries for slug in entry.get("platforms", [])):
            always = self.missing(self.merged(platform, None))
            wrong += [f"standards/platforms/{platform}.yml: {text}" for text in always]
            for kind, (assigned, _) in KINDS.items():
                for entry in self.entries:
                    for slug in entry.get(assigned, []):
                        merged = self.merged(platform, **({"site": None} | {kind: slug}))
                        missing = [text for text in self.missing(merged) if text not in always]
                        wrong += [f"{entry['file']}: {text}" for text in missing]
        return list(dict.fromkeys(wrong))

    def missing(self, merged):
        """[what the blocks of this device's platform need and no file gives]"""
        standard = merged.values.get("standard", {})
        found = [
            f"standard.{key} is missing; without any block it is empty: {empty}"
            for key, empty in (("order", "[]"), ("push", "[]"), ("blocks", "{}"))
            if key not in standard
        ]
        order, blocks = standard.get("order", []), standard.get("blocks", {})
        for name in order:
            if "owns" not in blocks.get(name, {}):
                found.append(
                    f"standard.order has {name}, but standard.blocks does not say which lines it owns"
                )
            for path in self.schema.get("x-needs", {}).get(name, []):
                value = merged.values
                for part in path.split("."):
                    value = value.get(part) if isinstance(value, dict) else None
                if value is None:
                    found.append(
                        f"the block {name} needs {path}, and no file has it; if there is none, write so: an "
                        "empty list, or '' for a text"
                    )
        for key in ("push", "offer"):
            for name in standard.get(key, []):
                if name not in order:
                    found.append(f"standard.{key} has {name}, which is not in standard.order")
        return found


def _nearest(name, known):
    near = get_close_matches(name, known, 1)
    return f"; did you mean {near[0]}?" if near else ""


def _in_words(error):
    """(path, sentence) for what the schema refuses. The schema's own descriptions say what is expected."""
    path, wanted = tuple(error.absolute_path), error.schema.get("description", "something else")
    if error.validator == "additionalProperties":
        known, patterns = error.schema.get("properties", {}), error.schema.get("patternProperties", {})
        for name in error.instance.keys() - known.keys():
            if not any(re.search(pattern, name) for pattern in patterns):
                there = f"; there is {', '.join(known)}" if known else f"; it has to be {wanted}"
                yield (*path, name), f"is not known{_nearest(name, known) or there}"
    elif error.validator == "required":
        lacks = [name for name in error.validator_value if name not in error.instance]
        yield path, f"lacks {' and '.join(lacks)}; it has to be {wanted}"
    elif error.validator == "uniqueItems":
        yield path, "has an entry twice"
    elif error.instance is None:
        yield path, f"has no value; it has to be {wanted}"
    else:
        text = error.validator == "type" and error.validator_value == "string"
        quotes = "; put it in quotes" if text and not isinstance(error.instance, (dict, list)) else ""
        yield path, f"has to be {wanted}, not {shown(path, error.instance)}{quotes}"


def check(root="."):
    """[everything that is wrong in the files, and what a device would lack with them]"""
    try:
        return Contexts(root).lacks()
    except Invalid as error:
        return error.problems


# --- for people, and before a push --------------------------------------------------------------------------------


def explain(merged):
    """[one line for each value of a device: what it is, where it comes from, and what it replaced]"""
    lines = []
    for path, origin in sorted(merged.origins.items()):
        if path[0] != "standard":  # the blocks of the platform: one line below says where they are
            before = " and ".join(f"{shown(path, value)} in {place}" for value, place in origin.before)
            place = origin.place + (before and f", instead of {before}")
            lines.append(f"{dotted(path)}: {shown(path, origin.value)} ({place})")
    files = [entry["file"] for entry in merged.counted if "standard" in entry["values"]]
    return [*lines, *(f"standard: which lines belong to which block ({file})" for file in files)]


def unreviewed(live, reviewed):
    """[in words, where what NetBox has for a device differs from the reviewed files]: somebody changed a context, or
    the context data of the device itself, on a page of NetBox. `live`: the device's `config_context` from NetBox;
    `reviewed`: Contexts.merged. Other people's names are left out: a NetBox has contexts for other things too."""
    if not isinstance(live, dict):
        raise ValueError("NetBox gave no config context for this device")
    have = {
        path: value
        for name in live.keys() & reviewed.names
        for path, value in _leaves(live[name], (name,))
    }
    found = []
    for path in sorted(have.keys() | reviewed.origins.keys()):
        origin = reviewed.origins.get(path)
        there = shown(path, have[path]) if path in have else "nothing"
        if origin is None:
            found.append(f"{dotted(path)}: NetBox has {there}, and no reviewed file has it")
        elif path not in have or _json(have[path]) != _json(origin.value):
            found.append(
                f"{dotted(path)}: NetBox has {there}, and {origin.place} has {shown(path, origin.value)}"
            )
    return found


def _json(value):
    return json.dumps(value, sort_keys=True)  # 1 is not true, and names have no order


if __name__ == "__main__":
    if problems := check(*sys.argv[1:]):
        raise SystemExit("\n".join(problems))
    print("The files in standards/ fit together.")
