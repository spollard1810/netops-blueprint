"""The recorder list (inventory/cameras.yml): check it, or print it with one more recorder. Contacts nothing."""

import argparse
import sys
from ipaddress import ip_address
from pathlib import Path

import yaml

from . import registry as targets
from .model import identifier, inventory, label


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
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    nvr = commands.add_parser(
        "add-nvr", help="print the list with one more recorder, for a pull request"
    )
    nvr.add_argument("registry", type=Path)
    nvr.add_argument("name")
    nvr.add_argument("address")
    nvr.add_argument("serial", nargs="?", help="refuse any other recorder at this address")
    nvr.add_argument("--netbox-id", type=int, help="existing NetBox device ID")
    check = commands.add_parser("check-nvrs", help="check the list")
    check.add_argument("registry", type=Path, nargs="?", default=Path("inventory/cameras.yml"))
    check.add_argument(
        "--devices", type=Path, help="also refuse addresses that belong to these devices"
    )
    args = parser.parse_args()
    try:
        if args.cmd == "check-nvrs":
            entries = targets.read(args.registry, inventory(args.devices) if args.devices else ())
            linked = sum("netbox_id" in item for item in entries["recorders"].values())
            print(
                f"Valid: {len(entries['recorders'])} recorders, {linked} linked to NetBox,"
                f" {len(entries.get('cameras', {}))} cameras with notes"
            )
        else:
            entries = enroll(args.registry, args.name, args.address, args.serial, args.netbox_id)
            print(yaml.safe_dump(entries, sort_keys=False), end="")
        return 0
    except (ValueError, OSError, KeyError, yaml.YAMLError) as error:
        print(str(error) if type(error) is ValueError else "Cannot read the file.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
