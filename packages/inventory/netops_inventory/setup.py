"""Host-side onboarding. No passwords in command arguments, HTTP responses or AWX definitions."""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from defusedxml import ElementTree

from . import registry as targets
from .model import identifier, inventory, label

# First tuple: plain fields. Second: password fields. AWX supplies the encrypted store.
BINDINGS = {
    "SolarWinds": (("SWIS_URL", "SWIS_USER"), ("SWIS_PASSWORD",)),
    "Switch": (("DEVICE_USER",), ("DEVICE_PASSWORD",)),
    "PAN-OS": ((), ("PANOS_API_KEY",)),
    "ION": (("ION_URL",), ("ION_TOKEN",)),
    "NetBox": (("NETBOX_URL",), ("NETBOX_TOKEN",)),
    "Diode": (("DIODE_URL", "DIODE_CLIENT_ID"), ("DIODE_CLIENT_SECRET",)),
    "Netdisco": ((), ("NETDISCO_DSN",)),
    "Netdisco queue": (("NETDISCO_URL",), ("NETDISCO_API_KEY",)),
    "Refresh inbox": ((), ("REFRESH_INBOX_DSN",)),
    "Camera updater": ((), ("UPDATER_DSN",)),
    "Archive": (("BACKUP_REMOTE", "AGE_RECIPIENTS"), ()),
    "Archive review": (("BACKUP_REMOTE",), ("AGE_IDENTITY_FILE",)),
}


def recorder_keys(path):
    return {name: targets.prefix(name) for name in targets.read(path)["recorders"]}


def credential_types(registry=None):
    bindings = BINDINGS.copy()
    if registry:
        for name, prefix in recorder_keys(registry).items():
            bindings["AXIS " + name] = ((prefix + "_USER",), (prefix + "_PASSWORD",))
    types = []
    for name, (plain, hidden) in bindings.items():
        fields = []
        env = {}
        for key in (*plain, *hidden):
            field = key.lower()
            fields.append(
                {"id": field, "label": key.replace("_", " "), "type": "string", "secret": key in hidden}
            )
            env[key] = "{{ " + field + " }}"
        injectors = {"env": env}
        if name == "Archive review":
            fields[-1]["multiline"] = True
            injectors["file"] = {"template": "{{ age_identity_file }}"}
            env["AGE_IDENTITY_FILE"] = "{{ tower.filename }}"
        if name == "Switch":
            fields.append(
                {
                    "id": "known_hosts",
                    "label": "Verified SSH known_hosts",
                    "type": "string",
                    "multiline": True,
                }
            )
            injectors["file"] = {"template": "{{ known_hosts }}"}
            env["KNOWN_HOSTS"] = "{{ tower.filename }}"
        types.append(
            {
                "name": "NetOps | " + name,
                "kind": "cloud",
                "inputs": {"fields": fields, "required": [f["id"] for f in fields]},
                "injectors": injectors,
            }
        )
    return types


def write_private(path, values, replace):
    if path.exists() and not replace:
        raise ValueError("file exists; use --replace for intentional rotation")
    if any(not value or any(c in value for c in "\r\n\0") for value in values.values()):
        raise ValueError("all fields must be non-empty single lines")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        for key, value in values.items():
            # AXIS env_file uses Compose raw format, including literal dollar signs and quotes.
            if key.startswith("AXIS_"):
                stream.write(f"{key}={value}\n")
            else:
                quoted = value.replace("'", "\\'")
                stream.write(f"{key}='{quoted}'\n")
    try:
        if replace:
            temporary.replace(path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def axis(registry):
    if not sys.stdin.isatty():
        raise ValueError("use an interactive terminal or provision the credential file from your vault")
    values = {}
    for name, prefix in recorder_keys(registry).items():
        values[prefix + "_USER"] = input(f"{name} · read account: ").strip()
        password = getpass.getpass(f"{name} · password (hidden): ")
        if not password or password != getpass.getpass("Confirm password: "):
            raise ValueError("password missing or confirmation did not match")
        values[prefix + "_PASSWORD"] = password
    if not values:
        raise ValueError("no recorders configured")
    return values


def host(value):
    if not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value
    ) or value.endswith(".invalid"):
        raise ValueError("expected a production DNS name without scheme or path")
    return value


def okta(metadata, sso):
    host(sso)
    root = ElementTree.parse(metadata).getroot()
    providers = root.findall(".//{*}IDPSSODescriptor")
    if len(providers) != 1:
        raise ValueError("expected metadata for one Okta SAML application")
    provider = providers[0]
    urls = {
        e.attrib["Location"]
        for e in provider.findall("{*}SingleSignOnService")
        if e.get("Binding") == "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
    }
    certs = {
        "".join(e.text.split())
        for k in provider.findall("{*}KeyDescriptor")
        if k.get("use", "signing") == "signing"
        for e in k.findall(".//{*}X509Certificate")
        if e.text
    }
    if len(urls) != 1 or len(certs) != 1:
        raise ValueError(
            "expected one HTTP-POST endpoint and one signing certificate; review rollover manually"
        )
    url = urls.pop()
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.fragment
        or not url.isprintable()
    ):
        raise ValueError("invalid IdP endpoint")
    cert = certs.pop()
    pem = "-----BEGIN CERTIFICATE-----\n" + cert + "\n-----END CERTIFICATE-----\n"
    check = subprocess.run(
        ["openssl", "x509", "-checkend", "0", "-noout", "-fingerprint", "-sha256"],
        input=pem,
        text=True,
        capture_output=True,
    )
    if check.returncode:
        raise ValueError("invalid or expired signing certificate")
    print("IdP:", parsed.hostname, check.stdout.splitlines()[0])
    return {"SSO_HOST": sso, "OKTA_SSO_URL": url, "OKTA_CERT": cert}


def enroll(path, name, address, serial, netbox_id=None):
    entries = targets.read(path) if path.exists() else {"recorders": {}, "cameras": {}}
    if identifier(name) in entries["recorders"]:
        raise ValueError("recorder already registered")
    entry = {"address": str(ip_address(address))}
    if serial:
        entry["serial"] = label(serial)
    if netbox_id is not None:
        entry["netbox_id"] = netbox_id
    entries["recorders"][name] = entry
    targets.validate(entries)
    return entries


def main():
    parser = argparse.ArgumentParser(
        description="Configure one integration at a time. No live operations."
    )
    commands = parser.add_subparsers(dest="cmd", required=True)
    awx = commands.add_parser("awx", help="emit secret-free AWX credential types as JSON")
    awx.add_argument("--registry", type=Path)
    nvr = commands.add_parser(
        "add-nvr", help="emit a candidate registry for Git review; no device access"
    )
    nvr.add_argument("registry", type=Path)
    nvr.add_argument("name")
    nvr.add_argument("address")
    nvr.add_argument("--netbox-id", type=int, help="existing NetBox device ID")
    check = commands.add_parser("check-nvrs", help="validate the Git registry offline")
    check.add_argument("registry", type=Path, nargs="?", default=Path("inventory/cameras.yml"))
    check.add_argument("--devices", type=Path, help="reject collisions with managed switch IPs")
    nvr.add_argument(
        "serial", nargs="?", help="optional serial pin; requires Basic Device Information access"
    )
    for name in ("axis", "okta"):
        command = commands.add_parser(name)
        command.add_argument("--output", type=Path, default=Path("/etc/netops") / (name + ".env"))
        command.add_argument("--replace", action="store_true")
        if name == "axis":
            command.add_argument("registry", type=Path)
        else:
            command.add_argument("metadata", type=Path)
            command.add_argument("--sso", required=True)
    args = parser.parse_args()
    try:
        if args.cmd == "check-nvrs":
            entries = targets.read(args.registry, inventory(args.devices) if args.devices else ())
            recorders = entries["recorders"]
            linked = sum("netbox_id" in item for item in recorders.values())
            print(
                f"Valid registry: {len(recorders)} recorders, {linked} NetBox references, {len(entries.get('cameras', {}))} annotations"
            )
            return 0
        if args.cmd == "add-nvr":
            print(
                yaml.safe_dump(
                    enroll(args.registry, args.name, args.address, args.serial, args.netbox_id),
                    sort_keys=False,
                ),
                end="",
            )
            return 0
        if args.cmd == "awx":
            print(json.dumps(credential_types(args.registry), indent=2))
            return 0
        if args.output.exists() and not args.replace:
            raise ValueError("output exists; use --replace only to rotate this integration")
        values = axis(args.registry) if args.cmd == "axis" else okta(args.metadata, args.sso)
        write_private(args.output, values, args.replace)
        print("Saved", args.output, "— no service restarted.")
        return 0
    except yaml.YAMLError:
        print("Invalid YAML; check the registry syntax.", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, ElementTree.ParseError, EOFError) as exc:
        print(
            str(exc)
            if type(exc) is ValueError
            else "Check file permissions, metadata, registry and OpenSSL.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
