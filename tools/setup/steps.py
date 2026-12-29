"""The onboarding as plain steps: what to ask, how to check it, what to store. No screen code (screens.py draws them).

A step never stores an answer it could not verify. Logins go to OpenBao; Netdisco and Oxidized read theirs from files
only this user can read (compose.env, state/oxidized/secrets), so those two are written there as well. Progress and the
other answers are kept in state/onboarding.json, never a secret, so the onboarding can be left and resumed.

What the platform may contact is in inventory/onboarding.yml, which its services read. An answer that would let them
contact more than was approved stays in state/onboarding.json until its proposal is merged (Session.keep, publish).
"""

import difflib
import ipaddress
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import requests
import yaml

from connectors.clearpass import connector as clearpass
from connectors.cloudvision import connector as cloudvision
from connectors.ion import connector as ion
from connectors.meraki import connector as meraki
from connectors.solarwinds import connector as solarwinds
from netops.actions import PHYSICAL, SHOW
from netops.sections import CONNECT, CONNECT_USER
from netops_inventory import mapping, onboard
from netops_inventory.model import PLATFORMS, SWITCH_ROLES

from . import connect, services, upkeep
from .services import ROOT, STATE, Jobs, Stopped, Vault, compose, inside, save, settings, sql

PROGRESS = STATE / "onboarding.json"
ONBOARDING = "inventory/onboarding.yml"
MAPPING = "inventory/mappings/solarwinds.yml"
OXIDIZED = STATE / "oxidized" / "secrets"


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    # text, secret, choice (one of options), many (any of options), confirm; account: text that is not kept as an answer,
    # because the next one here can be somebody else
    kind: str = "text"
    help: str = ""
    default: object = ""
    options: tuple = ()  # (value, label) pairs
    suggestions: tuple = ()
    when: tuple = ()  # (another field, value): asked only then


@dataclass
class Result:
    message: str
    ok: bool = True
    columns: tuple = ()
    rows: list = field(default_factory=list)


@contextmanager
def _candidate(path, text, mode=0o644):
    """Check a private copy before replacing a settings or progress file, even on interruption."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as folder:
        candidate = Path(folder) / path.name
        save(candidate, text, mode)
        yield candidate


class Session:
    """Answers and progress of one onboarding; `say` shows what a long step is doing."""

    def __init__(self, say=lambda text: None):
        self.say = say
        self.memory = {}  # never written to disk
        self.answers, self.done = {}, []
        # {line of inventory/onboarding.yml: [what was approved when it was answered, the answer]}
        self.waiting = {}
        if PROGRESS.exists():
            kept = json.loads(PROGRESS.read_text(encoding="utf-8"))
            self.answers, self.done = kept["answers"], kept["done"]
            self.waiting = kept.get("waiting", {})

    def finish(self, step, answers, fields):
        """`fields`: what was asked, from before the step ran (a step may ask something else, or nothing, afterwards)."""
        if fields:  # skipping asks nothing, and keeps what was answered and checked before
            harmless = {f.name for f in fields if f.kind in ("text", "choice", "many")}
            self.answers[step.id] = {k: v for k, v in answers.items() if k in harmless}
            # What follows was checked against the old answers.
            for later in STEPS[STEPS.index(step) + 1 :]:
                if later.id in self.done and step.id in later.needs:
                    self.done.remove(later.id)
        if step.id not in self.done:
            self.done.append(step.id)
        self.write()

    def write(self):
        kept = {"answers": self.answers, "done": self.done, "waiting": self.waiting}
        with _candidate(PROGRESS, json.dumps(kept, indent=2) + "\n", 0o600) as progress:
            progress.replace(PROGRESS)

    def answer(self, step, name, default=""):
        return self.answers.get(step, {}).get(name, default)

    def unapproved(self):
        """{line of inventory/onboarding.yml: answer}. An answer ends once the approved line is another one than it was
        given for: it was merged, or somebody else changed that line meanwhile."""
        _, approved = _approved()
        return {name: new for name, (old, new) in self.waiting.items() if approved.get(name) == old}

    def setting(self, name):
        """A line of inventory/onboarding.yml as answered here."""
        return self.unapproved().get(name, documents(ONBOARDING).get(name))

    def settings(self, **lines):
        """inventory/onboarding.yml as answered here, with `lines` changed; None takes a line out."""
        if lines := self.unapproved() | lines:
            return _settings_text(**lines)
        if not (ROOT / ONBOARDING).exists():
            raise Stopped("Enter the management networks first")
        return (ROOT / ONBOARDING).read_text("utf-8")

    def keep(self, **lines):
        """Take answers for inventory/onboarding.yml, and say whether they count now. They do unless the platform would
        contact more than was approved: then all of them wait for `publish`, and the approved file stays in force."""
        text, approved = _approved()
        answered = self.settings(**lines)
        old, wanted = DEFAULTS | approved, yaml.safe_load(answered)
        other = [name for name in {**old, **wanted} if old.get(name) != wanted.get(name)]
        counts = _inside(wanted.get("management_networks"), approved.get("management_networks"))
        if counts:
            _put_settings(answered if other else text)
        self.waiting = {} if counts else {n: [approved.get(n), wanted.get(n)] for n in other}
        self.write()
        if not counts:
            _put_settings(text)
        return counts


class Step:
    id = title = intro = ""
    action = "Check and save"
    needs = ()  # steps this one was checked against
    optional = False

    def fields(self, session):
        return []

    def reference(self, session):
        """(columns, rows) worth seeing while filling in the form, or None."""
        return None

    def run(self, session, answers):
        raise NotImplementedError


@contextmanager
def variables(**values):
    """Environment variables for the connectors, only while one is asked."""
    old = {name: os.environ.get(name) for name in values}
    for name, value in values.items():
        os.environ[name] = value or ""
        if not value:
            del os.environ[name]
    try:
        yield
    finally:
        for name, value in old.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


def _trust():
    """The authorities the jobs trust, so a check here means the same as a job later."""
    bundle = services.FOUNDATION / "ca-bundle.crt"
    return {"REQUESTS_CA_BUNDLE": str(bundle)} if bundle.exists() else {}


def words(text):
    return [part for part in re.split(r"[,\s]+", text or "") if part]


def documents(path):
    file = ROOT / path
    return (yaml.safe_load(file.read_text(encoding="utf-8")) or {}) if file.exists() else {}


def _approved():
    """(text, content) of inventory/onboarding.yml as merged last; nothing before the first time."""
    text = services.git("show", f"HEAD:{ONBOARDING}", check=False)
    return text, yaml.safe_load(text) or {}


def _inside(networks, approved):
    """Whether every network lies in one of the approved ones."""
    allowed = [ipaddress.ip_network(text) for text in approved or []]
    return bool(networks) and all(
        any(new.version == old.version and new.subnet_of(old) for old in allowed)
        for new in map(ipaddress.ip_network, networks)
    )


def _put_settings(text):
    """What the services read; "" takes the file away."""
    if not text:
        (ROOT / ONBOARDING).unlink(missing_ok=True)
    elif not (ROOT / ONBOARDING).exists() or (ROOT / ONBOARDING).read_text("utf-8") != text:
        with _candidate(ROOT / ONBOARDING, text) as candidate:
            candidate.replace(ROOT / ONBOARDING)


@contextmanager
def proposed(session, **lines):
    """The settings as answered here, with `lines` changed, in a file for netops_inventory.onboard. Nobody else reads it."""
    with _candidate(PROGRESS.with_name(Path(ONBOARDING).name), session.settings(**lines)) as file:
        try:
            yield file
        except ValueError as problem:
            raise ValueError(str(problem).replace(str(file), ONBOARDING)) from None


def contacted():
    """The networks the platform may contact now."""
    return services.scope_of(ROOT / ONBOARDING) if (ROOT / ONBOARDING).exists() else []


def _account():
    """Asked wherever a step proposes something: Gitea only sees the installer's account."""
    text = (
        services.nobody_listed()
        or "your own, not bootstrap. What you start here, somebody else has to approve"
    )
    return Field("account", "Your account in Gitea", "account", help=text, default=services.proposer())


def publish(session, title, *more):
    """Have the settings as answered here approved, together with the files in `more`. They count once they are merged."""
    files = {path: (ROOT / path).read_text("utf-8") for path in more}
    services.publish({ONBOARDING: session.settings()} | files, title, session.say)
    session.waiting = {}
    session.write()


DEFAULTS = {"site_owner": "source", "new_host_keys": "record"}


def _settings_text(**values):
    merged = DEFAULTS | documents(ONBOARDING) | values
    merged = {k: v for k, v in merged.items() if v is not None}
    text = "# What the platform may contact (meaning of every line: examples/onboarding.yml).\n"
    text += yaml.safe_dump(merged, sort_keys=False, default_flow_style=None, width=110)
    return text


# --- 1 ---------------------------------------------------------------------------------------------------------------


class Networks(Step):
    id = "networks"
    title = "Management networks"
    intro = (
        "The networks your switches and routers are managed in. The platform contacts devices only inside these networks, "
        "whatever another system says. Separate several with commas."
    )

    def fields(self, session):
        listed = session.setting("management_networks") or []
        return [
            Field(
                "networks",
                "Networks",
                help="for example 10.20.0.0/24, 10.21.0.0/22",
                default=", ".join(listed),
            )
        ]

    def run(self, session, answers):
        found = []
        for text in words(answers["networks"]):
            try:
                network = ipaddress.ip_network(text)
            except ValueError:
                fixed = _network(text)
                hint = f"; did you mean {fixed}?" if fixed else ""
                return Result(f"{text} is not a network{hint}", ok=False)
            if onboard.too_broad(network):
                return Result(
                    f"{text} is far too large; list the management networks themselves", ok=False
                )
            found.append(network)
        if not found:
            return Result("Enter at least one network", ok=False)
        if clash := _docker_networks(found):
            network, name, used = clash
            return Result(
                f"{network} overlaps {used}, which Docker uses on this server for {name}: the server could not reach "
                "your switches there. docs/server.md (Address conflicts) shows how to move Docker to other addresses.",
                ok=False,
            )
        total = sum(network.num_addresses for network in found)
        counts = session.keep(management_networks=[str(network) for network in found])
        now = contacted()
        services.polling_scope(now)
        if not counts:
            return Result(
                f"Kept {total} addresses. They count once somebody else has approved them, which Import and compare asks "
                f"for. Until then the platform contacts {'only ' + ', '.join(now) if now else 'no device'} by itself, and "
                "Switch logins tries only the devices you choose."
            )
        return Result(
            f"Saved {total} addresses. Finish Import and compare to publish the scope. "
            "Review in_netdisco_only in discover and retire old targets in Netdisco."
        )


def _network(text):
    try:
        return ipaddress.ip_network(text, strict=False)
    except ValueError:
        return None


def _docker_networks(wanted, *which):
    ids = services.run("docker", "network", "ls", "-q", *which).split()
    for network in json.loads(services.run("docker", "network", "inspect", *ids)):
        for config in network["IPAM"]["Config"] or []:
            used = ipaddress.ip_network(config.get("Subnet") or "0.0.0.0/32")
            for one in wanted:
                if one.version == used.version and one.overlaps(used):
                    return one, network["Name"], used
    return None


# --- 2 ---------------------------------------------------------------------------------------------------------------


class SolarWinds(Step):
    id = "solarwinds"
    title = "SolarWinds"
    intro = (
        "SolarWinds says which devices exist and where they are. Everything this account can see is offered for import, so "
        "limit the account in SolarWinds. It only needs to read. Use either a username and password or an API key."
    )

    def fields(self, session):
        fields = [
            Field("server", "Server", help="name or address, for example solarwinds.example.net"),
            Field(
                "kind",
                "Login with",
                "choice",
                default="password",
                options=(("password", "Username and password"), ("key", "API key (2026.4.1 or later)")),
            ),
            Field(
                "username",
                "Username",
                help="a domain account as DOMAIN\\user",
                when=("kind", "password"),
            ),
            Field("password", "Password", "secret", when=("kind", "password")),
            Field("key", "API key", "secret", when=("kind", "key")),
        ]
        return fields + _trust_field(session, "SolarWinds")

    def run(self, session, answers):
        server = (answers.get("server") or "").strip().rstrip("/")
        if not server:
            return Result("Enter the SolarWinds server", ok=False)
        login = (
            {"SWIS_KEY": answers.get("key")}
            if answers.get("kind") == "key"
            else {"SWIS_USER": answers.get("username"), "SWIS_PASSWORD": answers.get("password")}
        )
        if not all(login.values()):
            return Result(
                "Enter the API key" if "SWIS_KEY" in login else "Enter username and password", ok=False
            )
        try:
            url = _swis_url(server)
        except Stopped as problem:
            return Result(str(problem), ok=False)
        trusted = _trusted(session, answers, url, "SolarWinds")
        try:
            rows, paths = _ask_solarwinds(url, login, trusted)
        except requests.exceptions.SSLError:
            return _unverified(session, url, "SolarWinds")
        except requests.exceptions.RequestException as problem:
            return Result(f"{url} did not answer properly: {type(problem).__name__}", ok=False)
        except (ValueError, RuntimeError) as problem:
            return Result(str(problem), ok=False)
        if not rows:
            return Result(
                "The login works, but this account sees no nodes. Check its limitations.", ok=False
            )
        session.memory["nodes"] = (rows, paths)
        secret = {"url": url, "fingerprint": trusted}
        secret |= {"api_key": login.get("SWIS_KEY")}
        secret |= {"username": login.get("SWIS_USER"), "password": login.get("SWIS_PASSWORD")}
        Vault().put("solarwinds/read", **{k: v for k, v in secret.items() if v})
        return Result(
            f"Signed in. This account sees {len(rows)} nodes and {sum(p.startswith('custom.') for p in paths)} "
            "custom properties. The login is stored in OpenBao."
        )


def _swis_url(server):
    """https://server:port, trying the current port and then the one used before 2023.1."""
    parts = urlsplit(server if "://" in server else "https://" + server)
    if parts.scheme != "https" or not parts.hostname:
        raise Stopped("Enter a server name or an https:// address")
    problems = []
    for port in [parts.port] if parts.port else [17774, 17778]:
        try:
            socket.create_connection((parts.hostname, port), timeout=6).close()
            host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
            return f"https://{host}:{port}"
        except socket.gaierror:
            raise Stopped(f"This server cannot resolve the name {parts.hostname}") from None
        except OSError as problem:
            problems.append(f"port {port}: {problem.strerror or 'no answer'}")
    raise Stopped(
        f"Cannot connect to {parts.hostname} ({'; '.join(problems)}). A firewall may be in between."
    )


def _certificate(url):
    parts = urlsplit(url)
    pem = ssl.get_server_certificate((parts.hostname, parts.port or 443), timeout=10)
    digest = sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    text = services.run("openssl", "x509", "-noout", "-subject", "-enddate", data=pem)
    shown = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    pretty = ":".join(digest[i : i + 2] for i in range(0, 64, 2))
    return {
        "url": url,
        "sha256": pretty,
        "short": pretty[:11] + "..." + pretty[-5:],
        "subject": shown.get("subject", "").strip(),
        "until": shown.get("notAfter", ""),
    }


def _unverified(session, url, system):
    found = session.memory["certificate " + system] = _certificate(url)
    return Result(
        f"{url} shows a certificate this server cannot verify. {system} creates one like this for itself. "
        f"Compare the fingerprint with the certificate on the {system} server, then tick the box and check again.",
        ok=False,
        columns=("Certificate", ""),
        rows=[
            ("Issued to", found["subject"]),
            ("Valid until", found["until"]),
            # In two halves: all of it has to be visible to be compared.
            ("SHA-256", found["sha256"][:48]),
            ("", found["sha256"][48:]),
        ],
    )


def _trust_field(session, system):
    seen = session.memory.get("certificate " + system)
    text = f"I compared it: trust the certificate {seen['short']}" if seen else ""
    return [Field("trust", text, "confirm", default=False)] if seen else []


def _trusted(session, answers, url, system):
    """The fingerprint somebody compared, on the screen or beforehand (`fingerprint`, for a run without screens)."""
    seen = session.memory.get("certificate " + system) or {}
    if answers.get("trust") and seen.get("url") == url:
        return seen["sha256"]
    return answers.get("fingerprint") or None


def _ask_solarwinds(url, login, fingerprint=None):
    names = ("SWIS_KEY", "SWIS_USER", "SWIS_PASSWORD")
    login = {**dict.fromkeys(names), **login, "SWIS_URL": url, "SWIS_FINGERPRINT": fingerprint}
    with variables(**login, **_trust()):
        return solarwinds.everything(solarwinds.Client().query)


def nodes(session):
    """(rows, field names) from SolarWinds; asked again with the stored login after a restart."""
    if "nodes" not in session.memory:
        kept = Vault().get("solarwinds/read")
        if not kept:
            raise Stopped("Finish the SolarWinds step first")
        login = {
            "SWIS_KEY": kept.get("api_key"),
            "SWIS_USER": kept.get("username"),
            "SWIS_PASSWORD": kept.get("password"),
        }
        session.memory["nodes"] = _ask_solarwinds(kept["url"], login, kept.get("fingerprint"))
    return session.memory["nodes"]


# --- 3 ---------------------------------------------------------------------------------------------------------------

LEVELS = {
    "name": "Device name",
    "address": "Management address",
    "model": "Model",
    "region": "Region",
    "site": "Site",
    "building": "Building",
    "floor": "Floor",
    "room": "Room",
}


def _shown(rules):
    """A rule as the form shows it, or None when it is more than field names."""
    rules = rules if isinstance(rules, list) else [rules]
    return ", ".join(rules) if all(isinstance(rule, str) for rule in rules) else None


class Mapping(Step):
    id = "mapping"
    title = "Match the fields"
    intro = (
        "Which SolarWinds field fills which of ours. Write one or several field names; the first one with a value wins. "
        "Empty keeps the built-in rule, a single - leaves it unused. Check as often as you like: nothing is imported yet."
    )
    action = "Preview and save"
    needs = ("solarwinds",)

    def fields(self, session):
        _, paths = nodes(session)
        shipped = yaml.safe_load(Path(solarwinds.__file__).with_name("mapping.yml").read_text("utf-8"))[
            "fields"
        ]
        own = documents(MAPPING).get("fields") or {}
        result = []
        for name, label in LEVELS.items():
            standard = _shown(shipped[name]) or "from the system name"
            value = (
                "-" if name in own and own[name] is None else _shown(own[name]) if name in own else ""
            )
            result.append(
                Field(
                    name,
                    label,
                    help=f"built in: {standard}",
                    default=value or "",
                    suggestions=tuple(paths),
                )
            )
        extra = _models(own.get("platform"), own.get("role"), shipped)
        result.append(
            Field(
                "models",
                "More models",
                help="text in the model = platform role; for example C1000 = ios access, C9606 = ios core",
                default=", ".join(
                    f"{text} = {platform} {role}" for text, (platform, role) in extra.items()
                ),
            )
        )
        return result

    def reference(self, session):
        rows, paths = nodes(session)
        table = []
        for path in paths:
            values = [text for row in rows if (text := mapping.text(row.get(path)))]
            examples = list(dict.fromkeys(values))[:3]
            table.append(
                (path, f"{len(values)} of {len(rows)}", " | ".join(value[:30] for value in examples))
            )
        return ("SolarWinds field", "Filled", "Examples"), table

    def run(self, session, answers):
        rows, paths = nodes(session)
        document = documents(MAPPING)
        own = document.get("fields") or {}
        for name in LEVELS:
            text = (answers.get(name) or "").strip()
            chosen = [part.strip() for part in text.split(",") if part.strip()]
            if text == "-":
                if name in ("name", "address", "model"):
                    return Result(f"{LEVELS[name]} is needed for every device", ok=False)
                own[name] = None
                continue
            for path in chosen:
                if path not in paths:
                    near = difflib.get_close_matches(path, paths, 3, 0.4)
                    hint = f" Did you mean {' or '.join(near)}?" if near else ""
                    return Result(f"SolarWinds has no field {path}.{hint}", ok=False)
            if chosen:
                own[name] = chosen[0] if len(chosen) == 1 else chosen
            # A rule somebody wrote by hand stays unless this form replaces it.
            elif name in own and (own[name] is None or _shown(own[name])):
                del own[name]
        try:
            _set_models(own, answers.get("models") or "")
            document["fields"] = own
            text = "# Which SolarWinds field fills which of ours. Only what differs from connectors/solarwinds/mapping.yml.\n"
            text += yaml.safe_dump(document, sort_keys=False, width=110)
            with _candidate(ROOT / MAPPING, text) as candidate:
                placed = preview(session, mappings=candidate.parent)
                candidate.replace(ROOT / MAPPING)
        except ValueError as problem:
            return Result(str(problem), ok=False)
        (ROOT / MAPPING).parent.chmod(0o755)
        held = [device for device in placed["devices"] if device["blocking"]]
        unplaced = sum("source gives no site" in device["notes"] for device in placed["devices"])
        table = [
            _row(device) for device in sorted(placed["devices"], key=lambda d: bool(d["blocking"]))
        ]
        text = f"{len(placed['devices']) - len(held)} devices can be imported, {len(held)} cannot."
        if unplaced:
            text += f" {unplaced} have no site and would go to the site Unplaced."
        return Result(
            text,
            columns=("Name", "Problem", "Address", "Model", "Platform", "Role", "Where"),
            rows=table,
        )


def _row(device):
    where = " / ".join(filter(None, [device["region"], device["site"], *device["location"]]))
    return (
        device["name"] or f"node {device['id']}",
        ", ".join(device["blocking"]) or "ok",
        device["address"] or "",
        device["model"] or "",
        device["platform"] or "",
        device["role"] or "",
        where,
    )


def _models(platform, role, shipped):
    """{text: (platform, role)} this company added in front of the built-in patterns."""
    if not platform or not role:
        return {}
    known = shipped["platform"]["match"]
    return {
        re.sub(r"\\(.)", r"\1", text): (value, role["match"].get(text, ""))
        for text, value in platform["match"].items()
        if text not in known
    }


def _set_models(own, text):
    shipped = yaml.safe_load(Path(solarwinds.__file__).with_name("mapping.yml").read_text("utf-8"))[
        "fields"
    ]
    added = {}
    for part in filter(None, (piece.strip() for piece in text.split(","))):
        found = re.fullmatch(r"(.+?)\s*=\s*([a-z-]+)\s+([a-z0-9_-]+)", part)
        if not found:
            raise ValueError(f"More models: write {part!r} as: text in the model = platform role")
        if found[2] not in onboard.PLATFORMS:
            raise ValueError(f"unknown platform {found[2]}; use one of {', '.join(onboard.PLATFORMS)}")
        added[re.escape(found[1])] = (found[2], found[3])
    ours = _models(own.get("platform"), own.get("role"), shipped)
    for number, name in enumerate(("platform", "role")):
        if added:
            first = {pattern: values[number] for pattern, values in added.items()}
            own[name] = {**shipped[name], "match": first | shipped[name]["match"]}
        elif ours:
            del own[name]


def preview(session, only=None, *, mappings=None):
    """What the import would do with the settings as answered (netops_inventory.onboard.place)."""
    rows, _ = nodes(session)
    fields = solarwinds.load_mapping(mappings or (ROOT / MAPPING).parent)
    with proposed(session) as file:
        allowed = onboard.networks(file)
    return onboard.place(solarwinds.records(rows, fields), allowed, only)


# --- 4 ---------------------------------------------------------------------------------------------------------------


class Devices(Step):
    id = "devices"
    title = "First devices"
    intro = (
        "Start with a few devices you know well, so you can compare the result with what you expect. Choose none to import "
        "all of them. You can come back here and add more later."
    )
    action = "Save"
    needs = ("networks", "solarwinds", "mapping")

    def fields(self, session):
        usable = [device for device in preview(session)["devices"] if not device["blocking"]]
        options = tuple(
            (d["name"], f"{d['name']}  {d['address']}  {d['model']}  {d['site']}")
            for d in sorted(usable, key=lambda d: (d["site"], d["name"]))
        )
        chosen = [str(name) for name in session.setting("start_with") or []]
        return [Field("names", "Devices", "many", options=options, default=chosen)]

    def run(self, session, answers):
        names = list(answers.get("names") or [])
        usable = {d["name"] for d in preview(session)["devices"] if not d["blocking"]}
        if unknown := sorted(set(names) - usable):
            return Result(f"cannot be imported: {', '.join(unknown)}", ok=False)
        if not usable:
            return Result("No device can be imported yet; go back to Match the fields", ok=False)
        session.keep(start_with=sorted(names) or None)
        return Result(f"{len(names) or len(usable)} devices will be imported.")


def chosen(session):
    """The devices the import will create, as placed."""
    with proposed(session) as file:
        only = onboard.start_with(file)
    return [device for device in preview(session, only)["devices"] if not device["blocking"]]


# --- 5 and 6 ---------------------------------------------------------------------------------------------------------

# Netdisco's container reads over the network the polls will use, with the same SNMP library.
SNMP = r"""
use SNMP;
my %login = $ENV{COMMUNITY} ? (Version => 2, Community => $ENV{COMMUNITY}) : (Version => 3, SecLevel => "authPriv",
  SecName => $ENV{SNMP_USER}, AuthProto => $ENV{AUTH}, AuthPass => $ENV{AUTH_PASS}, PrivProto => $ENV{PRIV}, PrivPass => $ENV{PRIV_PASS});
my @how = (DestHost => $ENV{ADDRESS}, Timeout => 3000000, Retries => 1, UseNumeric => 1, %login);
my $s = SNMP::Session->new(@how) or die "login not usable\n";
my $v = SNMP::VarList->new([".1.3.6.1.2.1.1.5", 0], [".1.3.6.1.2.1.1.1", 0]);
my ($name, $about) = $s->get($v);
die(($s->{ErrorStr} || "no answer") . "\n") if $s->{ErrorNum} || !defined $name;
$about =~ s/\s+/ /g;
my $vlans = "";
if ($ENV{PER_VLAN}) {
  # Cisco keeps one MAC table per VLAN and shows it in the context vlan-N; VLAN 1 always exists.
  my $one = SNMP::Session->new(@how, Context => "vlan-1");
  $one->get(SNMP::VarList->new([".1.3.6.1.2.1.17.1.2", 0]));
  # It answered a moment ago: silence now is a refusal, too.
  $vlans = "no" if $one->{ErrorStr} =~ /authorization|no ?access|context|timeout/i;
}
print "$name\t$about\t$vlans\n";
"""
SSH = r"""
umask 077
d=$(mktemp -d)
printf '#!/bin/sh\nprintf "%%s\\n" "$LOGIN_PASSWORD"\n' > "$d/ask"
chmod 700 "$d/ask"
printf '%s\n' "${KNOWN:-}" > "$d/known" # keys already known: a switch that shows another one is refused
# One sign-in by one method: given two, ssh sends a wrong password twice.
method=password
sign_in() {
  SSH_ASKPASS_REQUIRE=force SSH_ASKPASS="$d/ask" timeout 40 ssh -T -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$d/known" \
    -o PreferredAuthentications=$method -o NumberOfPasswordPrompts=1 -o ConnectTimeout=8 \
    -o HostKeyAlgorithms=+ssh-rsa -o KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1 \
    -o Ciphers=+aes128-cbc,aes256-cbc -l "$LOGIN_USER" "$ADDRESS" "$1" 2> "$d/now" < /dev/null || true
  # The methods the switch names when it refuses.
  takes=$(sed -n 's/^\([^ ]*@[^ ]*: \)\{0,1\}Permission denied (\(.*\)).*/,\2,/p' "$d/now" | tail -n 1)
}
while read -r command; do
  echo "== $command"
  sign_in "$command"
  case $takes in
    ''|*,password,*) ;;
    # It does not take the method "password", so none was sent yet.
    *) [ "$method" != password ] || { method=keyboard-interactive; sign_in "$command"; } ;;
  esac
  cat "$d/now" >> "$d/said"
  # A refused password is never sent again, and a switch that does not answer is not asked for the rest.
  [ -z "$takes" ] && ! grep -qE '^(ssh: |Connection (timed out|closed by|reset by)|.*Too many authentication failures)' "$d/now" || break
done << LIST
$COMMANDS
LIST
echo "== ssh said"
cat "$d/said"
rm -rf "$d"
"""
# All that the read-only login runs on a switch, {} being a port. docs/start.md prints it for whoever limits that login.
# First what a backup needs (Oxidized's model of the platform); a login that may not run it is not stored. Then what plans
# and Show port add: the terminal settings and comparisons of Ansible's collections, netops.firmware, netops.actions.SHOW.
READS = {
    "ios": (
        (
            *("terminal length 0", "terminal width 0", "show version", "show vtp status"),
            *("show inventory", "show running-config"),
        ),
        ("terminal width 512", "show startup-config", "dir flash:", *SHOW["ios"]),
    ),
    "nxos": (
        ("terminal length 0", "show version", "show inventory all", "show running-config"),
        ("terminal width 511", "show inventory", "show startup-config"),
    ),
    "eos": (
        ("show inventory | no-more", "show running-config | no-more | exclude ! Time:"),
        (
            *("terminal length 0", "terminal width 512", "show version", "show version | json"),
            *(
                "show hostname | json",
                "show configuration sessions",
                "show startup-config",
                "dir flash:",
            ),
            *SHOW["eos"],
        ),
    ),
}
# Not every model knows these, and what it does not know a switch calls invalid.
SOME = {"show vtp status", "show inventory all", *SHOW["ios"], *SHOW["eos"]}


def try_snmp(address, login, per_vlan=False):
    """[name, description, "no" when the login may not read the MAC tables], or None without an answer."""
    done = inside(
        *("nd-backend", "/home/netdisco/bin/netdisco-env", "perl", "-e", SNMP + "\n1;"),
        env={"ADDRESS": address, "PER_VLAN": "1" if per_vlan else "", **login},
        check=False,
        timeout=60,
    )
    return done.strip("\n").split("\t") if "\t" in done else None


def one_first(attempt, items, accepts):
    """[attempt(item)], in order. `accepts(result)`: True or False once an item judged the login, else None.

    One at a time until an item accepts the login, then four. A refusal before that ends it and the rest is None: a
    mistyped password must not lock the account on the login server."""
    done, items = [], list(items)
    for item in items:
        done.append(attempt(item))
        accepted = accepts(done[-1])
        if accepted:
            with ThreadPoolExecutor(4) as pool:
                return done + list(pool.map(attempt, items[len(done) :]))
        if accepted is False:
            break
    return done + [None] * (len(items) - len(done))


REFUSED = "SSH refused the login"
SIGNED_IN = "signed in, but may not "


def _accepts(problem):
    """For one_first, from the first value of try_ssh: a switch that did not answer says nothing about the login."""
    if problem == REFUSED:
        return False
    return True if not problem or problem.startswith(SIGNED_IN) else None


def try_ssh(address, user, secret, platform="", also=False):
    """(what is wrong or "", hostname from the configuration, the commands of plans and Show port it may not run). The last
    are only tried with `also`: every command is a sign-in of its own."""
    backup, more = READS.get(platform, (("show version", "show running-config"), ()))
    answers, said = ssh_answers(address, user, secret, backup)
    problem, name = read_ssh(answers, said)
    if problem or not also:
        return problem, name, []
    ports = re.findall(r"^interface (\S+)", _config(answers), re.M)
    port = next(filter(PHYSICAL.fullmatch, ports), "")
    asked = {command.format(port): command for command in more if port or "{}" not in command}
    answers, _ = ssh_answers(address, user, secret, asked)
    return "", name, [asked[each] for each in asked if _denied(asked[each], answers.get(each, ""))]


def _config(answers):
    return next((text for name, text in answers.items() if name.startswith("show running-config")), "")


def _denied(command, answer):
    """Whether the switch says that this login may not run the command."""
    words = "authoriz|denied" if command in SOME else "authoriz|denied|invalid"
    return re.search(rf"^\s*(?:%.*(?:{words})|Command authorization failed)", answer, re.M | re.I)


def ssh_answers(address, user, secret, commands, known=""):
    """({command: what the switch printed}, what ssh itself said)"""
    given = {
        "ADDRESS": address,
        "LOGIN_USER": user,
        "LOGIN_PASSWORD": secret,
        "COMMANDS": "\n".join(commands),
        "KNOWN": known,
    }
    # A container of its own: a runner's ends with the job it has at the moment.
    text = compose(
        *("run", "--rm", "--no-deps", "-T", *(part for key in given for part in ("-e", key))),
        *("--user", "semaphore", "--entrypoint", "sh", "runner", "-c", SSH),
        env=given,
        check=False,
        timeout=300,
    )
    answers, _, said = text.partition("== ssh said\n")
    parts = re.split(r"^== (.+)\n", answers, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True)), said


def refused(answers, said):
    """Whether the switch turned the login down. Some just hang up on a wrong password: before the key exchange none was sent
    yet, and a switch that answered a command had taken it."""
    if re.search(r"^(?:\S+@\S+: )?Permission denied", said, re.M):
        return True
    hung_up = re.search(r"^Connection (?:closed|reset) by|Too many authentication failures", said, re.M)
    early = "kex_exchange_" in said or any(text.strip() for text in answers.values())
    return bool(hung_up) and not early


def read_ssh(answers, said):
    """What the output of SSH means. A configuration or banner may contain any word, so only ssh's own lines count."""
    if name := re.search(r"^\s*(?:hostname|switchname) \"?([^\s\"]+)", _config(answers), re.M):
        for command, answer in answers.items():
            if _denied(command, answer):
                return f"{SIGNED_IN}run: {command}", ""
        return "", name[1]
    if re.search(r"^Unable to negotiate .*", said, re.M):
        offer = re.search(r"Their offer: (\S+)", said)
        return f"the switch only offers old SSH methods ({offer[1] if offer else 'unknown'})", ""
    if refused(answers, said):
        return REFUSED, ""
    if re.search(r"^(?:ssh: |kex_exchange_|Connection |Received disconnect)", said, re.M):
        return "no SSH connection", ""
    return f"{SIGNED_IN}read the configuration (show running-config)", ""


class CloudVision(Step):
    id = "cloudvision"
    title = "Arista CloudVision"
    optional = True
    intro = (
        "If CloudVision manages your Arista switches, their configurations can be read from it instead of logging in to each "
        "switch. It needs a service account token with a view-only role. Skip this to read every Arista switch by SSH."
    )
    action = "Sign in and save"
    needs = ("networks", "devices")

    def fields(self, session):
        return [
            Field(
                "server",
                "CloudVision",
                help="your server, or the service's address, for example www.arista.io",
            ),
            Field("token", "Service account token", "secret"),
            Field(
                "switches",
                "Read from it",
                default="all",
                help="all, or names of sites and switches; the others are read by SSH",
            ),
            *_trust_field(session, "CloudVision"),
            *([_account()] if "import" in session.done else []),
        ]

    def run(self, session, answers):
        server, token = ((answers.get(name) or "").strip() for name in ("server", "token"))
        # Names of sites can hold spaces, so only commas separate.
        listed = [part.strip() for part in (answers.get("switches") or "").split(",") if part.strip()]
        if not server or not token or not listed:
            return Result("Enter the address, the token, and all or the names", ok=False)
        if "import" in session.done:
            services.set_proposer(answers.get("account") or "")
        url = (server if "://" in server else "https://" + server).rstrip("/")
        trusted = _trusted(session, answers, url, "CloudVision")
        login = {"CLOUDVISION_URL": url, "CLOUDVISION_TOKEN": token, "CLOUDVISION_FINGERPRINT": trusted}
        try:
            with variables(**login, **_trust()):
                fields = cloudvision.load_mapping(ROOT / "inventory" / "mappings")
                found = cloudvision.records(cloudvision.read(fields)[0], fields)
        except requests.exceptions.SSLError:
            return _unverified(session, url, "CloudVision")
        except requests.exceptions.RequestException as problem:
            return Result(f"{url} did not answer properly: {type(problem).__name__}", ok=False)
        except (ValueError, RuntimeError) as problem:
            return Result(str(problem), ok=False)
        # After a restart this asks SolarWinds again, so before anything is written.
        switches = [device for device in chosen(session) if device["platform"] == "eos"]
        choice = {"read_from_cloudvision": True if listed == ["all"] else listed}
        with proposed(session, **choice) as file:
            wanted = onboard.read_from_cloudvision(file)
        rows, missing = [], 0
        for device in switches:
            if not wanted(device["name"], device["site"]):
                rows.append((device["name"], "by SSH", "", "", ""))
                continue
            try:
                known = cloudvision.named(found, device["name"])
                rows.append(
                    (
                        device["name"],
                        "by CloudVision",
                        known["model"],
                        known["serial"],
                        known["version"],
                    )
                )
            except ValueError as problem:
                missing += 1
                rows.append((device["name"], f"NO: {problem}", "", "", ""))
        if missing and missing == len(rows):
            return Result(
                "Signed in, but CloudVision has none of the chosen switches. Nothing was saved.",
                ok=False,
                columns=("Switch", "Read", "Model", "Serial number", "EOS"),
                rows=rows,
            )
        stored = {"url": url, "token": token} | ({"fingerprint": trusted} if trusted else {})
        Vault().put("cloudvision/read", **stored)
        session.keep(**choice)
        save(
            OXIDIZED / "cloudvision",
            "".join(f"export {key}={shlex.quote(value)}\n" for key, value in login.items() if value),
        )
        compose("restart", "oxidized", "oxidized-trigger")  # reads its login files once, at start
        if "import" in session.done:
            publish(session, "Read from CloudVision")
        return Result(
            f"Signed in. CloudVision knows {len(found)} devices. The token is stored in OpenBao.",
            columns=("Switch", "Read", "Model", "Serial number", "EOS"),
            rows=rows,
        )


class Connect(Step):
    id = "connect"
    title = "Connect your switches"
    intro = (
        "The SNMP and syslog lines a switch in use needs before this platform can read it, to paste into it. They come "
        "from NetBox (NetOps > Start > Connect a switch) and only add: no login, no aaa line, no port. The SSH account is "
        "the one your TACACS+ server knows. Repeat this step for every kind of switch. Skip it if they are read already."
    )
    action = "Show the lines"
    optional = True

    def fields(self, session):
        stored = Vault().get("templates/write")
        if all(stored.get(name) for name in connect.PASSWORDS):
            about = "stored already. Empty: it stays. A new one counts for switches you paste it into from now on"
        else:
            about = "8 or more letters and digits. Empty: a strong one is made"
        return [
            Field(
                "kind",
                "Kind of switch",
                "choice",
                default=next(iter(CONNECT)),
                options=tuple(CONNECT.items()),
            ),
            Field(
                "vrf", "VRF", help="where the switch reaches this server, e.g. Mgmt-vrf. Empty: none"
            ),
            Field(
                "server",
                "This server",
                help="its address, as the switches see it",
                default=settings.get("EDGE_LAN_ADDRESS"),
            ),
            Field("auth", "SNMP password", "secret", help=about),
            Field("priv", "SNMP encryption password", "secret", help=about),
        ]

    def run(self, session, answers):
        given = {
            name: answers.get(key) or ""
            for name, key in zip(connect.PASSWORDS, ("auth", "priv"), strict=True)
        }
        if any(value and not re.fullmatch(r"[A-Za-z0-9]{8,64}", value) for value in given.values()):
            return Result("Use 8 to 64 letters and digits: every kind of switch takes those", ok=False)
        kind, vrf = answers["kind"], (answers.get("vrf") or "").strip()
        parts = connect.lines(kind, vrf, (answers.get("server") or "").strip())
        connect.store(given)
        command = shlex.join(["sh", "setup.sh", "connect-config", kind, *([vrf] if vrf else [])])
        return Result(
            f"{parts['note']}\n1. Look first at what the switch has:\n\n{parts['look']}\n"
            f"2. Paste this. With the passwords in it, from another window of this server: {command}\n\n{parts['add']}\n"
            f"3. Look at this, and save when it is right:\n\n{parts['check']}\n"
            f"To take the lines away again:\n\n{parts['remove']}\n"
            "Try one switch of every kind before the others. The next step reads them."
        )


class Logins(Step):
    id = "logins"
    title = "Switch logins"
    intro = (
        "Read-only accounts that already exist on the switches: SNMP for ports, neighbors and MAC addresses, SSH for "
        "configuration backups. Both are tried on the devices you chose, SSH on one switch first: if that one refuses the "
        "password, no other gets it. No login here can change a switch."
    )
    action = "Try and save"
    needs = ("networks", "devices")

    def fields(self, session):
        v3 = ("snmp", "v3")
        connected = f"empty: the one of Connect your switches, for {CONNECT_USER}"
        return [
            Field(
                "snmp",
                "SNMP version",
                "choice",
                default="v3",
                options=(("v3", "SNMPv3"), ("v2c", "v2c community")),
            ),
            Field("snmp_user", "SNMPv3 user", when=v3, default=CONNECT_USER),
            Field(
                "auth",
                "Authentication",
                "choice",
                default="SHA",
                options=_pairs("SHA", "SHA-256", "SHA-512", "MD5"),
                when=v3,
            ),
            Field("auth_password", "Authentication password", "secret", when=v3, help=connected),
            Field(
                "priv",
                "Encryption",
                "choice",
                default="AES",
                options=_pairs("AES", "AES-256", "DES"),
                when=v3,
            ),
            Field("priv_password", "Encryption password", "secret", when=v3, help=connected),
            Field("community", "v2c community", "secret", when=("snmp", "v2c")),
            Field("ssh_user", "SSH username"),
            Field("ssh_password", "SSH password", "secret"),
        ]

    def run(self, session, answers):
        if answers.get("snmp") == "v2c":
            login = {"COMMUNITY": answers.get("community")}
        else:
            login = {
                "SNMP_USER": answers.get("snmp_user"),
                "AUTH": (answers.get("auth") or "SHA").replace("SHA-", "SHA"),
                "AUTH_PASS": answers.get("auth_password"),
                "PRIV": (answers.get("priv") or "AES").replace("AES-", "AES"),
                "PRIV_PASS": answers.get("priv_password"),
            }
            if login["SNMP_USER"] == CONNECT_USER and not (login["AUTH_PASS"] and login["PRIV_PASS"]):
                made = Vault().get("templates/write")
                login["AUTH_PASS"] = login["AUTH_PASS"] or made.get("snmp-auth")
                login["PRIV_PASS"] = login["PRIV_PASS"] or made.get("snmp-priv")
        user, secret = answers.get("ssh_user"), answers.get("ssh_password")
        if not all(login.values()) or bool(user) != bool(secret):
            return Result("Fill in the SNMP and the SSH login", ok=False)
        if len(login.get("AUTH_PASS", "12345678")) < 8 or len(login.get("PRIV_PASS", "12345678")) < 8:
            return Result("SNMPv3 passwords have at least 8 characters", ok=False)
        if user and user == Vault().get("devices/write").get("username"):
            return Result(
                "This is the login for changes. Give a read-only account here, so that backups and plans can never change a switch",
                ok=False,
            )
        # One switch may not have the account yet: tried again, another one comes first.
        refusing = session.memory.setdefault("refusing", set())
        devices = [device for device in chosen(session) if device["address"]]
        devices.sort(key=lambda device: device["name"] in refusing)
        with proposed(session) as file:
            by_cloudvision = onboard.read_from_cloudvision(file)

        def by_ssh(device):
            """Whether its backup comes over SSH."""
            if not PLATFORMS[device["platform"]].switch or device["role"] not in SWITCH_ROLES:
                return False
            return device["platform"] != "eos" or not by_cloudvision(device["name"], device["site"])

        needed = any(by_ssh(device) for device in devices)
        if needed and not user:
            return Result("Fill in the SNMP and the SSH login", ok=False)
        # Ten at most, and first one of every kind: a login is stored only where a switch took it.
        first = list({(d["platform"], by_ssh(d)): d for d in reversed(devices)}.values())
        first.sort(key=lambda device: device["name"] in refusing)
        devices = [*first, *(device for device in devices if device not in first)][:10]

        def attempt(device):
            session.say(f"Trying {device['name']}")
            cisco = device["platform"] in ("ios", "nxos") and "SNMP_USER" in login
            # Two ways to make an AES-256 key exist; Cisco uses its own. Netdisco gets both.
            both = [login, login | {"PRIV": "AES256C"}] if login.get("PRIV") == "AES256" else [login]
            snmp = next(filter(None, (try_snmp(device["address"], one, cisco) for one in both)), None)
            if not by_ssh(device):
                return snmp, None
            return snmp, try_ssh(
                device["address"], user, secret, device["platform"], also=device in first
            )

        def accepts(result):
            if not result[1]:
                return None
            return _accepts(result[1][0])

        tried = one_first(attempt, devices, accepts)
        rows, works, blind, limited = [], 0, [], []
        for device, result in zip(devices, tried, strict=True):
            snmp, ssh = result or (None, None)
            if not result:
                named = "NO: not tried, another one refused the login"
            elif ssh:
                named = "NO: " + ssh[0] if ssh[0] else ssh[1]
            else:
                named = "not read by SSH"
            unread = "NO: no answer with this login" if result else ""
            rows.append(
                (
                    device["name"],
                    device["address"],
                    snmp[0] if snmp else unread,
                    named,
                    snmp[1][:60] if snmp else "",
                )
            )
            works += bool(snmp) and not named.startswith("NO:")
            if snmp and snmp[2]:
                blind.append(device["name"])
            if ssh and ssh[2]:
                limited.append(f"{device['name']}: {', '.join(ssh[2])}".replace("{}", "PORT"))
        columns = ("Device", "Address", "Name by SNMP", "Name by SSH", "It says it is")
        taken = any(result and result[1] and not result[1][0] for result in tried)
        no = [
            device["name"]
            for device, result in zip(devices, tried, strict=True)
            if result and result[1] and result[1][0] == REFUSED
        ]
        refusing.update(no)
        if not works or needed and not taken:
            again = (
                f" If the password is right and only {no[0]} refuses it, try again: another switch comes first."
                if no and None in tried
                else ""
            )
            return Result(
                "Neither login was saved: no device accepted both. Check the logins, and that the switches allow this "
                f"server in their SNMP and SSH access lists.{again}",
                ok=False,
                columns=columns,
                rows=rows,
            )
        kept = self.store(session, login, (user, secret) if needed else None)
        text = f"{'Both logins work' if needed else 'The SNMP login works'} on {works} of {len(rows)} devices"
        text += " and are saved." if needed else " and is saved."
        if works < len(rows):
            text += " The others are read as soon as they accept these logins too."
        if user and not needed:
            text += " No switch here is read by SSH, so the SSH login was not tried and not saved."
        if kept:
            text += f" Kept from before: {', '.join(kept)} (docs/server.md, SNMP settings by hand)."
        if limited:
            text += (
                " Backups work, but the switch refused what plans and Show port also run. Whoever limits the login can add "
                f"it (docs/start.md, chapter 2). {'; '.join(limited)}."
            )
        if blind:
            text += (
                f" But {', '.join(blind)} would show no connected devices: the SNMPv3 group cannot read the MAC table of "
                "each VLAN. Add to the switch: snmp-server group GROUP v3 priv context vlan- match prefix read VIEW"
            )
        return Result(text, columns=columns, rows=rows)

    def store(self, session, login, ssh):
        """`ssh`: (user, password), or None to leave that login alone. Returns the SNMP logins that stay beside this one."""
        if ssh:
            known = (
                Vault().get("devices/read").get("known_hosts")
                or "# sh automation/openbao.sh known-hosts FILE\n"
            )
            Vault().put("devices/read", username=ssh[0], password=ssh[1], known_hosts=known)
            save(OXIDIZED / "device-user", ssh[0])
            save(OXIDIZED / "device-password", ssh[1])
        # Only this form's own entries are replaced. During a change, switches with the old SNMP login still need it.
        ours = ("snmpv3", "snmpv3-cisco")
        polling = {"discover_no": []} | json.loads(settings.get("NETDISCO_WITH_CONFIGURATION") or "{}")
        old, community = polling.get("device_auth") or [], settings.get("NETDISCO_RO_COMMUNITY")
        if v2c := login.get("COMMUNITY"):
            kept = [f"SNMPv3 user {entry.get('user')}" for entry in old]
        else:
            new = [
                {
                    "tag": tag,
                    "user": _escaped(login["SNMP_USER"]),
                    "auth": {"proto": login["AUTH"], "pass": _escaped(login["AUTH_PASS"])},
                    "priv": {"proto": cipher, "pass": _escaped(login["PRIV_PASS"])},
                }
                for tag, cipher in (("snmpv3", login["PRIV"]), ("snmpv3-cisco", "AES256C"))
                if tag == "snmpv3" or login["PRIV"] == "AES256"
            ]
            others = [entry for entry in old if entry.get("tag") not in ours]
            polling["device_auth"] = new + others
            kept = [f"SNMP login {entry.get('tag') or entry.get('user')}" for entry in others]
            kept += ["the v2c community"] if community else []
        settings.set(
            NETDISCO_RO_COMMUNITY=_escaped(v2c) if v2c else community,
            NETDISCO_WITH_CONFIGURATION=json.dumps(
                services.netdisco_scope(contacted(), polling), separators=(",", ":")
            ),
        )
        session.say("Restarting the poller and the backups with the new logins")
        compose("up", "-d", "--wait", "--wait-timeout", "180", "nd-backend")
        if ssh:  # its login files are read once, at start
            compose("restart", "oxidized", "oxidized-trigger")
        return kept


def _escaped(value):
    """Compose expands $ in compose.env."""
    return value.replace("$", "$$")


def _pairs(*values):
    return tuple((value, value) for value in values)


# --- 7 ---------------------------------------------------------------------------------------------------------------


class Ion(Step):
    id = "ion"
    title = "Palo Alto SD-WAN (ION)"
    optional = True
    intro = (
        "A service account with a read-only Prisma SD-WAN role. The routers are read through Palo Alto's cloud, never "
        "contacted from here. Skip this if you have none."
    )

    def fields(self, session):
        return [
            Field("client_id", "Client ID"),
            Field("client_secret", "Client secret", "secret"),
            Field("tsg_id", "Tenant (TSG) ID"),
            Field("url", "API address", help="empty for Palo Alto's normal one"),
            Field("auth_url", "Login address", help="empty for Palo Alto's normal one"),
        ]

    def run(self, session, answers):
        given = {
            name: (answers.get(name) or "").strip() for name in ("client_id", "client_secret", "tsg_id")
        }
        if not all(given.values()):
            return Result(
                "Client ID, client secret and TSG ID belong together; enter all three", ok=False
            )
        given |= {
            name: answers[name].strip()
            for name in ("url", "auth_url")
            if (answers.get(name) or "").strip()
        }
        try:
            with variables(**_ion_login(given)):
                fields = ion.load_mapping(ROOT / "inventory" / "mappings")
                rows, _ = ion.read(fields)
                routers = ion.records(rows, fields)
        except (ValueError, RuntimeError, requests.exceptions.RequestException) as problem:
            return Result(str(problem) or type(problem).__name__, ok=False)
        Vault().put("ion/read", **given)
        return Result(
            f"Signed in. {len(routers)} routers found. The login is stored in OpenBao.",
            columns=("Name", "Model", "Site"),
            rows=[(r["name"], r["model"], r["site"] or "") for r in routers],
        )


def _ion_login(given):
    names = {"ION_URL": None, "ION_AUTH_URL": None}
    return names | {f"ION_{name.upper()}": value for name, value in given.items()} | _trust()


# --- 8 ---------------------------------------------------------------------------------------------------------------


class Meraki(Step):
    id = "meraki"
    title = "Cisco Meraki"
    optional = True
    intro = (
        "A dashboard API key of an account with read-only organization access. The devices are read from Meraki's cloud, "
        "never contacted from here. Skip this if you have none."
    )

    def fields(self, session):
        return [
            Field("api_key", "API key", "secret"),
            Field("url", "Dashboard address", help="empty for Meraki's normal one"),
        ]

    def run(self, session, answers):
        given = {name: (answers.get(name) or "").strip() for name in ("api_key", "url")}
        if not given["api_key"]:
            return Result("Enter the API key", ok=False)
        try:
            with variables(MERAKI_API_KEY=given["api_key"], MERAKI_URL=given["url"], **_trust()):
                fields = meraki.load_mapping(ROOT / "inventory" / "mappings")
                devices = meraki.records(meraki.read(fields)[0], fields)
        except (ValueError, RuntimeError, requests.exceptions.RequestException) as problem:
            return Result(str(problem) or type(problem).__name__, ok=False)
        Vault().put("meraki/read", **{name: value for name, value in given.items() if value})
        return Result(
            f"Signed in. This key sees {len(devices)} devices. It is stored in OpenBao.",
            columns=("Name", "Model", "Site"),
            rows=[(d["name"] or d["id"], d["model"] or "", d["site"] or "") for d in devices],
        )


# --- 9 ---------------------------------------------------------------------------------------------------------------


class ClearPass(Step):
    id = "clearpass"
    title = "ClearPass"
    optional = True
    intro = (
        "ClearPass knows what a device is: a camera, a phone, a printer. It can send that here by syslog, and NetBox shows "
        "it next to the switch port. ClearPass is never asked anything, so this needs no login. Where a device is "
        "plugged in comes from the switches either way. Skip this if you do not use ClearPass."
    )
    action = "Save and listen"
    wait = 150  # ClearPass sends every two minutes at most

    def reference(self, session):
        server = settings.get("PUBLIC_NAME") or settings.get("EDGE_LAN_ADDRESS") or "this server"
        return ("In ClearPass", "Administration > External Servers"), [
            ("Syslog Targets", f"{server}, port 5140, UDP or TCP"),
            ("Syslog Export Filters", "Export Template: Insight Logs"),
            ("", "Event Format: CEF"),
            ("", "Predefined Field Group: Endpoints"),
            ("Selected Columns", "MAC-Address, MAC-Vendor, Status,"),
            ("", "Device-Category, Device-Name"),
        ]

    def fields(self, session):
        return [
            Field(
                "senders",
                "Sent from",
                help="the address of every ClearPass server, or of the SIEM that passes it on; nobody else is listened to",
            )
        ]

    def run(self, session, answers):
        senders = []
        for text in words(answers["senders"]):
            try:
                senders.append(ipaddress.IPv4Address(text))
            except ValueError:
                return Result(f"{text} is not an IPv4 address", ok=False)
        if not senders or any(address.is_unspecified for address in senders):
            return Result("Enter the address the messages come from", ok=False)
        profiles = settings.get("COMPOSE_PROFILES").split(",")
        settings.set(
            # A filter for syslog/syslog-ng.conf; the outer quotes make Compose take it literally.
            SYSLOG_FROM="'" + " or ".join(f'netmask("{address}/32")' for address in senders) + "'",
            COMPOSE_PROFILES=",".join(dict.fromkeys([*profiles, "syslog"])),
        )
        session.say("Starting the receiver")
        compose("up", "-d", "--wait", "syslog")
        session.say("Listening for up to two and a half minutes")
        deadline = time.monotonic() + self.wait
        while not (lines := self.received()) and time.monotonic() < deadline:
            time.sleep(5)
        if not lines:
            return Result(
                "Saved, and listening. Nothing has arrived yet: ClearPass only sends when an endpoint appears or changes. "
                "Go on with the next step, and open this one again later to see what came."
            )
        rows = [row for line in lines if (row := clearpass.parse(line))]
        if not rows:
            return Result(
                "Messages arrive, but they are not endpoint messages in CEF format. Compare the export filter with the "
                "table above.",
                ok=False,
            )
        fields = clearpass.load_mapping(ROOT / "inventory" / "mappings")
        types = Counter(r["category"] or "not known" for r in clearpass.records(rows, fields))
        return Result(
            f"It works: {len(rows)} of the last {len(lines)} messages say what an endpoint is. NetBox shows it within "
            "minutes, for every device that is on a switch port.",
            columns=("Type", "Messages"),
            rows=types.most_common(12),
        )

    @staticmethod
    def received():
        text = inside(
            "syslog", "sh", "-c", "tail -qn 500 /srv/syslog/clearpass* 2>/dev/null", check=False
        )
        return [line for line in text.splitlines() if "Endpoint" in line]


# --- 10 --------------------------------------------------------------------------------------------------------------

# The sources a scheduled job imports from: what its records are called, and the job.
IMPORTS = {
    "solarwinds": ("SolarWinds", "onboard"),
    "ion": ("ION", "onboard_ion"),
    "meraki": ("Meraki", "onboard_meraki"),
}


class Import(Step):
    id = "import"
    title = "Import and compare"
    intro = (
        "Puts the chosen devices into NetBox, has each one read and backed up, and shows what SolarWinds says next to what "
        "the device itself says. No device is changed. An import writes only while the source shows as many records as you "
        "expect: say how many, from what you know about your network. "
        "First your answers become settings, and a second person approves them in Gitea, twice: the proposal in "
        "network/settings, then the one in network/blueprint. This screen waits up to 25 minutes for each. When it stops "
        "waiting, run it again after the approval: it goes on with the same proposal. The rest takes about ten minutes."
    )
    action = "Import and read"
    needs = ("networks", "solarwinds", "mapping", "devices", "logins", "ion", "meraki")
    wait = 900

    def fields(self, session):
        store, kept = Vault(), session.setting("import_bounds") or {}
        return [
            Field(
                f"bounds_{source}",
                f"{label}: fewest, most",
                help="every record this login sees, before any filter; for example 1900, 2100",
                default=", ".join(map(str, kept.get(source, ()))),
            )
            for source, (label, _) in IMPORTS.items()
            if store.get(f"{source}/read")
        ] + [_account()]

    def run(self, session, answers):
        devices = chosen(session)
        bounds = dict(session.setting("import_bounds") or {})
        try:
            for asked in self.fields(session):
                if asked.name == "account":
                    continue
                given = words(answers.get(asked.name))
                bounds[asked.name.removeprefix("bounds_")] = [int(number) for number in given]
            rows, _ = nodes(session)
            with proposed(session, import_bounds=bounds) as file:
                onboard.check_count(file, "solarwinds", len(rows), writing=True)
        except ValueError as problem:
            return Result(str(problem), ok=False)
        services.set_proposer(answers.get("account") or "")
        session.keep(import_bounds=bounds)
        session.say("Saving your settings in Git; the checks take a minute or two")
        publish(session, "Onboarding: networks, field mapping and first devices", MAPPING)
        jobs = Jobs()
        session.say("Creating sites and devices in NetBox")
        jobs.run("NetOps automatic", "onboard")
        for source in ("ion", "meraki"):
            if source in session.done and Vault().get(f"{source}/read"):
                label, job = IMPORTS[source]
                session.say(f"Creating the {label} devices in NetBox")
                jobs.run("NetOps automatic", job)
        names = {device["name"]: device["address"] for device in devices if device["address"]}
        session.say("Waiting for NetBox to publish its device list (every 3 minutes)")
        self.until(lambda: set(names) <= _listed(), 420)
        session.say("Asking for a first read of every device")
        jobs.run("NetOps", "discover")
        session.say("Reading the devices and fetching their configurations")
        self.until(
            lambda: set(names) <= _backed_up() and set(names.values()) <= set(_polled()), self.wait
        )
        polled, saved = _polled(), _backed_up()
        table, missing, noted = [], 0, 0
        for device in devices:
            seen = polled.get(device["address"]) or {}
            notes = []
            if not seen:
                notes.append("not read by SNMP yet")
            elif onboard.slug(seen["name"].split(".")[0]) != device["name"]:
                notes.append("another name than in SolarWinds")
            if device["name"] not in saved:
                notes.append("no backup yet")
            missing += not seen or device["name"] not in saved
            noted += bool(notes)
            table.append(
                (
                    device["name"],
                    ", ".join(notes) or "ok",
                    device["model"],
                    seen.get("name", ""),
                    " ".join(
                        filter(None, [seen.get("vendor"), seen.get("model"), seen.get("version")])
                    ),
                    seen.get("ports", ""),
                    "yes" if device["name"] in saved else "no",
                )
            )
        text = f"{len(table) - missing} of {len(table)} devices are in NetBox, read and backed up."
        if noted:
            text += " Look at the notes; run this step again after correcting something."
        columns = (
            "Device",
            "Note",
            "SolarWinds says",
            "It calls itself",
            "It says it is",
            "Ports",
            "Backup",
        )
        return Result(text, ok=missing < len(table), columns=columns, rows=table)

    @staticmethod
    def until(ready, seconds):
        deadline = time.monotonic() + seconds
        while not ready() and time.monotonic() < deadline:
            time.sleep(10)


def _listed():
    text = inside("runner", "cat", "/srv/inventory/devices.yml", check=False)
    return {device["name"] for device in yaml.safe_load(text) or []}


def _backed_up():
    text = inside("oxidized", "ls", "/var/lib/oxidized/archive-state", check=False)
    return {name.removesuffix(".json") for name in text.split() if name.endswith(".json")}


def _polled():
    query = """SELECT host(d.ip), coalesce(d.name, ''), coalesce(d.vendor, ''), coalesce(d.model, ''),
        coalesce(d.os_ver, ''), (SELECT count(*) FROM device_port p WHERE p.ip = d.ip) FROM device d"""
    keys = ("name", "vendor", "model", "version", "ports")
    return {row[0]: dict(zip(keys, row[1:], strict=True)) for row in sql("netdisco", query)}


# --- 11 --------------------------------------------------------------------------------------------------------------

SCHEDULES = {
    "hardware": "every hour: fill in exact models, serial numbers, firmware and ports",
    "discover": "every 15 minutes: start reading devices that are new in NetBox",
    "onboard": "every hour: bring new SolarWinds devices into NetBox",
    "onboard_ion": "every hour: the same for SD-WAN routers",
    "onboard_meraki": "every hour: the same for what Meraki manages",
    "backup_api": "every night: back up the SD-WAN routers",
}


class Start(Step):
    id = "start"
    title = "Start"
    intro = (
        "Turns on the recurring jobs, so that from now on a device added in SolarWinds appears here by itself. Netdisco "
        "reads MAC addresses every 10 minutes and Oxidized fetches configurations every hour without any job. "
        "Two programs that write the same records take turns undoing each other. So look first for what is there already: "
        "scripts and imports that write devices, sites, serial numbers or ports into this NetBox, and other tools that poll "
        "these networks for MAC addresses or configurations. "
        "Which jobs run is a setting like the others: the same two approvals in Gitea, and they start after the second."
    )
    action = "Turn on"
    needs = ("import",)

    def wanted(self):
        store = Vault()
        names = ["discover", "hardware"]
        if store.get("solarwinds/read"):
            names.append("onboard")
        if store.get("ion/read"):
            names += ["onboard_ion", "backup_api"]
        if store.get("meraki/read"):
            names.append("onboard_meraki")
        return names

    def reference(self, session):
        return ("Job", "What it does"), [(name, SCHEDULES[name]) for name in self.wanted()]

    def fields(self, session):
        text = "I looked: nothing else writes these records or polls for the same"
        return [Field("alone", text, "confirm", default=False), _account()]

    def run(self, session, answers):
        from .install import schedules

        if answers.get("alone") is not True:
            return Result(
                "Nothing was turned on. Look for other writers and pollers, turn them off or leave these jobs off, then tick "
                "the box: docs/existing-systems.md says how to list them.",
                ok=False,
            )
        names = self.wanted()
        published = (ROOT / ONBOARDING).exists()
        if unbounded := [
            label
            for source, (label, job) in IMPORTS.items()
            if job in names
            and not (published and onboard.reviewed_limits(ROOT / ONBOARDING, source)[0])
        ]:
            return Result(
                f"Nothing was turned on: there is no import_bounds for {', '.join(unbounded)}. Set it in Import and "
                "compare.",
                ok=False,
            )
        services.set_proposer(answers.get("account") or "")
        session.say("Saving which jobs run in Git; the checks take a minute or two")
        schedules(names, SCHEDULES, session.say)
        return Result(
            f"Running: {', '.join(names)}. Every other job waits for a person, except one you turned on yourself."
        )


# --- 12 --------------------------------------------------------------------------------------------------------------


class Safety(Step):
    id = "safety"
    title = "Backups and health"
    intro = (
        "SolarWinds monitors the network. This server reports its own failed jobs, backups and services on the health "
        "page. Email or Teams is optional. Put the backup password below in your password safe: "
        "with it and the folder, an empty server becomes this one again (sh setup.sh restore FOLDER). Without it the "
        "backups cannot be read."
    )
    action = "Save and back up now"

    def reference(self, session):
        return ("Keep outside this server", ""), [("Backup password", settings.get("BACKUP_PASSWORD"))]

    def fields(self, session):
        email, teams = ("alerts", "email"), ("alerts", "teams")
        configured = settings.get("ALERT_SMTP_HOST") or settings.get("ALERT_TEAMS_URL")
        # A folder on the disk of the installation is no better than none.
        when = (
            ()
            if upkeep.same_disk(settings.get("BACKUP_FOLDER") or session.memory.get("folder"))
            else ("folder", "")
        )
        return [
            Field(
                "folder",
                "Backup folder",
                default=settings.get("BACKUP_FOLDER"),
                help="Mounted company share. Local backups are lost with this server.",
            ),
            Field("local", "Allow local-only backups", "confirm", default=False, when=when),
            Field(
                "alerts",
                "Platform notifications",
                "choice",
                default="keep" if configured else "none",
                options=(
                    ("keep", "keep current delivery"),
                    ("none", "health page only"),
                    ("email", "by email"),
                    ("teams", "to a Teams channel"),
                ),
            ),
            Field("to", "To", help="one or more addresses, with commas", when=email),
            Field("sender", "From", when=email),
            Field(
                "server", "Mail server", help="name:port, for example smtp.example.com:587", when=email
            ),
            Field("user", "Mail username", help="empty if the server needs none", when=email),
            Field("password", "Mail password", "secret", when=email),
            Field(
                "url",
                "Teams webhook",
                "secret",
                help="Teams: channel, Workflows, 'Post to a channel when a webhook request is received'",
                when=teams,
            ),
        ]

    def run(self, session, answers):
        given = {key: value.strip() for key, value in answers.items() if isinstance(value, str)}
        kind = given.get("alerts", "keep")
        if kind not in ("keep", "none", "email", "teams"):
            return Result("Choose health page only, email or Teams", ok=False)
        host, _, port = given.get("server", "").partition(":")
        values = dict.fromkeys(
            ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "FROM", "TO", "TEAMS_URL"), ""
        ) | {"SMTP_PORT": "25"}
        if kind == "email":
            if not (host and given.get("to") and given.get("sender")):
                return Result("Fill in To, From and Mail server", ok=False)
            if port and not (port.isdigit() and 0 < int(port) < 65536):
                return Result("Mail server: name:port, with a port from 1 to 65535", ok=False)
            values |= {
                **{"SMTP_HOST": host, "SMTP_PORT": port or "25", "SMTP_USER": given.get("user", "")},
                **{"SMTP_PASSWORD": answers.get("password") or ""},
                **{"FROM": given["sender"], "TO": given["to"]},
            }
        elif kind == "teams":
            if not given.get("url", "").startswith("https://"):
                return Result("Paste the webhook address, https://...", ok=False)
            values["TEAMS_URL"] = given["url"]
        if any("'" in value or "\n" in value for value in values.values()):
            return Result("None of these may contain a single quote (')", ok=False)
        current = settings.get("BACKUP_FOLDER")
        folder = given.get("folder", current)
        if folder and folder != current:
            path = Path(folder)
            if not path.is_absolute() or not path.is_dir():
                return Result(f"There is no folder {folder} on this server", ok=False)
            if path.resolve().is_relative_to(ROOT):
                return Result("Choose a folder outside the installation, or leave it empty", ok=False)
        alone = not folder or upkeep.same_disk(folder)
        if alone and answers.get("local") is not True:
            session.memory["folder"] = folder  # the box is shown for it now
            why = (
                f"{folder} is on the disk of the installation. Is the share mounted? " if folder else ""
            )
            return Result(
                f"{why}Enter a folder on another system, or tick local-only backups: they are lost with this server.",
                ok=False,
            )
        if folder != current and folder:
            upkeep.prepare(folder)
        delivery = {}
        if kind != "keep":
            delivery = {f"ALERT_{k}": f"'{v}'" if v else "" for k, v in values.items()}
        with upkeep.alone(wait=True):
            previous = {key: settings.get(key) for key in delivery}
            complete = False
            try:
                settings.set(BACKUP_FOLDER=folder, **delivery)
                if delivery:
                    compose("up", "-d", "--wait", "health")
                if kind in ("email", "teams") and (problem := self.try_alert()):
                    return Result(f"The test alert could not be sent: {problem}", ok=False)
                session.say("Making the first backup")
                upkeep.backup()
                complete = True
            finally:
                if not complete:
                    settings.set(BACKUP_FOLDER=current, **previous)
                    if delivery:
                        compose("up", "-d", "--wait", "health")
        where = f"in {folder}" if folder else "on this server"
        where += ", so on this server only: choose a folder elsewhere soon" if alone else ""
        sent = (
            "A test alert is on its way; check that it arrived. " if kind in ("email", "teams") else ""
        )
        return Result(f"{sent}The first backup is {where}. The next ones follow every night.")

    @staticmethod
    def try_alert():
        """What the health page says went wrong when it sent one, or ""."""
        for _ in range(15):  # it answers a moment after it started
            if not (problem := upkeep.attempt(lambda: upkeep.report("test", "This is a test"))):
                break
            time.sleep(1)
        else:
            return problem
        time.sleep(8)
        log = compose("logs", "--no-color", "--no-log-prefix", "--tail", "40", "health")
        failed = undelivered(log, "teams-workflows" if settings.get("ALERT_TEAMS_URL") else "email")
        upkeep.report("test", "")
        return "Check the health service delivery settings" if failed else ""


def undelivered(log, kind):
    """Whether Gatus' log says that the test alert did not leave: it failed, or Gatus did not accept the settings. Of
    the way that is not set up it always says the latter."""
    test = [line for line in log.splitlines() if "upkeep_test" in line]
    return any(
        "Failed to send an alert" in line or f"Not sending alert of type={kind} " in line
        for line in test
    )


class Account(Step):
    id = "account"
    title = "Your account"
    intro = (
        "An administrator account for OpenBao, the store that keeps every login, so that you can look at it and change "
        "logins on its web page. Nothing else needs it: the store unlocks itself after a restart, and jobs have logins of "
        "their own. Forgot the password? Do this step again."
    )
    action = "Create"
    optional = True

    def fields(self, session):
        return [
            Field("name", "Administrator name", help="your own; repeat this step for a second person"),
            Field("password", "New password", "secret", help="14 characters or more"),
            Field("again", "The same again", "secret"),
        ]

    def run(self, session, answers):
        name, secret = (answers.get("name") or "").strip(), answers.get("password") or ""
        if secret != answers.get("again"):
            return Result("The two passwords differ", ok=False)
        Vault().add_administrator(name, secret)
        return Result(f"{name} can sign in at OpenBao's web page (method: Username).")


STEPS = (
    Networks(),
    SolarWinds(),
    Mapping(),
    Devices(),
    CloudVision(),
    Connect(),
    Logins(),
    Ion(),
    Meraki(),
    ClearPass(),
    Import(),
    Start(),
    Safety(),
    Account(),
)


def unattended(given):
    """Run the onboarding from {"step": {"field": value}} and print every result; stops at the first problem."""
    session = Session(say=lambda text: print("   ", text, flush=True))
    unknown = given.keys() - {step.id for step in STEPS}
    if unknown:
        raise Stopped(f"unknown steps: {', '.join(sorted(unknown))}")
    for step in STEPS:
        if step.id not in given:
            continue
        print(f"== {step.title}", flush=True)
        fields = step.fields(session)
        answers = {f.name: f.default for f in fields} | given[step.id]
        result = step.run(session, answers)
        if result.rows:
            widths = [
                max(len(str(row[i])) for row in [result.columns, *result.rows])
                for i in range(len(result.columns))
            ]
            for row in [result.columns, *result.rows]:
                print(
                    "   ",
                    "  ".join(
                        str(cell).ljust(width) for cell, width in zip(row, widths, strict=True)
                    ).rstrip(),
                )
        print("ok  " if result.ok else "NO  ", result.message, flush=True)
        if not result.ok:
            return 1
        session.finish(step, answers, fields)
    return 0


def problem_text(error):
    """What to show for an unexpected failure of a step."""
    if isinstance(error, (Stopped, ValueError)):
        return str(error)
    if isinstance(error, subprocess.TimeoutExpired):
        return f"took longer than {error.timeout:.0f} seconds"
    return f"{type(error).__name__}: {error}"
