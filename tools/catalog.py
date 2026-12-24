"""Fetch the device types of the vendors we know from the NetBox community library (CC0).

    python -m tools.catalog [REVISION]      default: the newest; writes catalog/library/ and catalog/UPSTREAM

One compressed file per vendor instead of two thousand small ones: every job clones this repository. Only what
netops.catalog uses is kept. Types the community lacks go into catalog/own/ as plain files; this never touches them.
"""

import gzip
import io
import json
import re
import sys
import tarfile
from pathlib import Path

import requests
import yaml

from netops.catalog import ATTRIBUTES, COMPONENTS, vendor
from netops_inventory.model import PLATFORMS

CATALOG = Path(__file__).resolve().parents[1] / "catalog"
SOURCE = "https://github.com/netbox-community/devicetype-library"


def rows(archive, wanted):
    """{vendor: [device type]} from the library's tar file."""
    found = {name: [] for name in wanted}
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    for member in archive:
        parts = member.name.split("/")
        if len(parts) != 4 or parts[1] != "device-types" or parts[2] not in found:
            continue
        row = yaml.load(archive.extractfile(member).read(), Loader=loader)
        kept = {key: row[key] for key in ATTRIBUTES if key in row}
        for section, (_, fields) in COMPONENTS.items():
            if row.get(section):
                kept[section] = [
                    {k: item[k] for k in ("name", "label", "description", *fields) if k in item}
                    for item in row[section]
                ]
        found[parts[2]].append(kept)
    return found


def main(argv):
    wanted = {vendor(name) for name in PLATFORMS}
    revision = argv[0] if argv else "HEAD"
    answer = requests.get(f"{SOURCE}/archive/{revision}.tar.gz", timeout=300)
    answer.raise_for_status()
    with tarfile.open(fileobj=io.BytesIO(answer.content)) as archive:
        commit = archive.pax_headers.get("comment", "")
        found = rows(archive, wanted)
    if not re.fullmatch("[0-9a-f]{40}", commit) or not all(found.values()):
        raise SystemExit("this does not look like the device type library; nothing was changed")
    (CATALOG / "library").mkdir(exist_ok=True)
    for name, types in found.items():
        lines = "\n".join(json.dumps(row) for row in sorted(types, key=lambda row: row["slug"]))
        path = CATALOG / "library" / f"{name.lower().replace(' ', '-')}.jsonl.gz"
        path.write_bytes(gzip.compress((lines + "\n").encode(), 9, mtime=0))
        print(f"{name}: {len(types)} models")
    (CATALOG / "UPSTREAM").write_text(f"{SOURCE}\n{commit}\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main(sys.argv[1:])
