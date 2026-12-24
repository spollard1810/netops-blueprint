"""Baseline for NetBox intent: write what switches have today (their pushed sections) into a new NetBox branch.

`python -m tools.intent_baseline BRANCH DEVICE...`, run by automation/intent-baseline.sh. Environment:
NETBOX_INTERNAL, NETBOX_TOKEN (may create branches and edit ports and VLANs), GITEA_INTERNAL, GITEA_TOKEN (read
access to network/observed-state).

Source: configs/<device>.cfg in the observed-state repository (what Oxidized last fetched, secrets stripped), cut
to the blocks the platform standard pushes (netops.sections). Nothing touches a switch and nothing lands on main:
the branch is a proposal. Review it in NetBox (the branch's changes, then Branch preview on each switch: nothing to
send means NetBox now matches the switch) and merge it; that merge is the approval.

VLANs are site data. A VLAN becomes a site VLAN only when every listed switch of that site has it, with the same
name; any other VLAN is reported as out of standard (a push would remove it). A port that uses such a VLAN is
refused: decide on the VLAN first. So is a port in a `dynamic` mode. A switch CloudVision manages is refused.
The branch also gives each device the tag that allows Plan and Push (sections.MANAGED). Ports the switch has and NetBox lacks are created (type "other"); NetBox ports
the switch lacks are reported.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from netops import intent, sections
from netops_inventory.model import inventory

INVENTORY = Path("/srv/inventory/devices.yml")


def _call(base, auth, method, path, body=None, headers=None, raw=False):
    request = urllib.request.Request(
        base.rstrip("/") + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        | (headers or {}),
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read()
            return data.decode() if raw else json.loads(data or b"null")
    except urllib.error.HTTPError as error:
        raise SystemExit(f"{method} {path}: HTTP {error.code} {error.read()[:400]!r}") from None


class NetBox:
    def __init__(self):
        token = os.environ["NETBOX_TOKEN"]
        self.auth = ("Bearer " if token.startswith("nbt_") else "Token ") + token
        self.base = os.environ["NETBOX_INTERNAL"]
        self.branch = {}

    def __call__(self, method, path, body=None):
        return _call(self.base, self.auth, method, "/api/" + path, body, self.branch)

    def all(self, path, **query):
        query["limit"] = 1000
        return self("GET", f"{path}/?{urllib.parse.urlencode(query, doseq=True)}")["results"]


def observed(device):
    token = os.environ["GITEA_TOKEN"]
    path = f"/api/v1/repos/network/observed-state/raw/configs/{urllib.parse.quote(device)}.cfg?ref=main"
    return _call(os.environ["GITEA_INTERNAL"], f"token {token}", "GET", path, raw=True)


def parse(owned):
    """{vlans: {vid: name}, ports: {name: {description, enabled, mode, untagged, tagged}}, dynamic: [port], implicit:
    [port]} from owned blocks. dynamic: the switch negotiates the mode, which NetBox cannot express. implicit: an
    access VLAN without a mode line, so a push would add `switchport mode access` (IOS)."""
    dynamic, implicit = [], []
    vlans, ports = {}, {}
    for block in sections.heads(owned.get("vlans", [])):
        vid = int(block[0].split()[1])
        names = [line.split(None, 1)[1] for line in block[1:] if line.strip().startswith("name ")]
        vlans[vid] = names[0] if names else f"VLAN{vid:04d}"
    for block in sections.heads(owned.get("interfaces", [])):
        lines = [line.strip() for line in block[1:]]
        value = {
            "description": next(
                (line.split(None, 1)[1] for line in lines if line.startswith("description ")), ""
            ),
            "enabled": "shutdown" not in lines,
            "mode": None,
            "untagged": None,
            "tagged": [],
        }
        settings = {
            m.group(1): m.group(2)
            for line in lines
            if (m := re.match(r"switchport (.+?) (\S+)$", line))
        }
        if settings.get("mode") == "trunk":
            allowed = settings.get("trunk allowed vlan")
            value["mode"] = "tagged" if allowed is not None else "tagged-all"
            value["tagged"] = sections.vlan_ids(allowed) if allowed is not None else []
            value["untagged"] = (
                int(settings["trunk native vlan"]) if "trunk native vlan" in settings else None
            )
        elif "access vlan" in settings or settings.get("mode") == "access":
            # IOS prints `switchport mode access` alone for an access port in VLAN 1 (NetBox: no untagged VLAN).
            value["mode"] = "access"
            value["untagged"] = int(settings["access vlan"]) if "access vlan" in settings else None
        name = block[0].split()[1]
        if any(line.startswith("switchport mode dynamic") for line in lines):
            dynamic.append(name)
        elif "access vlan" in settings and "mode" not in settings:
            implicit.append(name)
        ports[name] = value
    return {"vlans": vlans, "ports": ports, "dynamic": dynamic, "implicit": implicit}


def main(argv):
    if len(argv) < 2 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", argv[0]):
        raise SystemExit("usage: python -m tools.intent_baseline BRANCH DEVICE...")
    branch_name, names = argv[0], argv[1:]
    devices = {d.name: d for d in inventory(INVENTORY)}
    nb = NetBox()
    found, problems = {}, []
    for name in names:
        if name not in devices:
            raise SystemExit(f"{name} is not in {INVENTORY}")
        nb_device = nb.all("dcim/devices", name=name)
        if not nb_device:
            raise SystemExit(f"{name} is not in NetBox")
        standard = intent.standard(devices[name].platform)
        config = observed(name)
        if sections.cloudvision(devices[name].platform, config):
            raise SystemExit(
                f"CloudVision manages {name} (daemon TerminAttr): it cannot be pushed from here"
            )
        owned = sections.owned(config, standard, standard["push"])
        found[name] = {"netbox": nb_device[0], **parse(owned)}
        if ports := found[name]["dynamic"]:
            raise SystemExit(
                f"{name}: these ports negotiate their mode; set `switchport mode access` or `trunk` on the switch "
                f"first: {', '.join(ports)}"
            )
        if devices[name].platform == "ios" and (ports := found[name]["implicit"]):
            problems.append(
                f"{name}: no mode line on the switch, the first push adds `switchport mode access`: {', '.join(ports)}"
            )

    by_site = {}
    for name, item in found.items():
        by_site.setdefault(item["netbox"]["site"]["id"], []).append(name)
    site_vlans = {}
    for site, members in by_site.items():
        common = set.intersection(*(set(found[m]["vlans"].items()) for m in members))
        site_vlans[site] = dict(common)
        for member in members:
            for vid, vname in sorted(set(found[member]["vlans"].items()) - common):
                problems.append(
                    f"{member}: VLAN {vid} ({vname}) is not on every listed switch of its site: out of "
                    "standard, a push would remove it"
                )
            for port, value in found[member]["ports"].items():
                missing = sorted(
                    {value["untagged"], *value["tagged"]} - set(site_vlans[site]) - {None, 1}
                )
                if missing:
                    raise SystemExit(
                        f"{member} {port} uses VLAN {missing} that is not a site VLAN: decide on it "
                        "first (add it to every switch of the site, or move the port)"
                    )

    # The tag itself means nothing; giving it to a device happens in the branch, so the merge decides.
    tag = nb.all("extras/tags", slug=sections.MANAGED) or [
        nb("POST", "extras/tags/", {"name": sections.MANAGED, "slug": sections.MANAGED})
    ]
    branch = nb(
        "POST",
        "plugins/branching/branches/",
        {
            "name": branch_name,
            "description": "Intent baseline: "
            + ", ".join(names)
            + " (tools/intent_baseline.py, from observed configs)",
        },
    )
    for _ in range(120):
        branch = nb("GET", f"plugins/branching/branches/{branch['id']}/")
        if branch["status"]["value"] == "ready":
            break
        time.sleep(2)
    else:
        raise SystemExit(f"branch {branch_name} did not become ready")
    nb.branch = {"X-NetBox-Branch": branch["schema_id"]}

    vlan_ids, writes = {}, 0
    for site, wanted in site_vlans.items():
        have = {v["vid"]: v for v in nb.all("ipam/vlans", site_id=site)}
        for vid, vname in sorted(wanted.items()):
            if vid == 1:
                continue
            if vid not in have:
                have[vid] = nb(
                    "POST", "ipam/vlans/", {"site": site, "vid": vid, "name": vname, "status": "active"}
                )
                writes += 1
            elif have[vid]["name"] != vname:
                nb("PATCH", f"ipam/vlans/{have[vid]['id']}/", {"name": vname})
                writes += 1
            vlan_ids[(site, vid)] = have[vid]["id"]
    for name, item in found.items():
        site, did = item["netbox"]["site"]["id"], item["netbox"]["id"]
        tags = {row["id"] for row in item["netbox"].get("tags") or []}
        if tag[0]["id"] not in tags:
            nb("PATCH", f"dcim/devices/{did}/", {"tags": sorted(tags | {tag[0]["id"]})})
            writes += 1
        have = {i["name"]: i for i in nb.all("dcim/interfaces", device_id=did)}
        for port, value in item["ports"].items():
            body = {
                "description": value["description"],
                "enabled": value["enabled"],
                "mode": value["mode"],
                "untagged_vlan": vlan_ids.get((site, value["untagged"])),
                "tagged_vlans": [vlan_ids[(site, v)] for v in value["tagged"] if v != 1],
            }
            if port not in have:
                nb("POST", "dcim/interfaces/", {"device": did, "name": port, "type": "other", **body})
            else:
                nb("PATCH", f"dcim/interfaces/{have[port]['id']}/", body)
            writes += 1
        prefix = re.compile(sections_owns(devices[name].platform))
        for extra in sorted(set(have) - set(item["ports"])):
            if prefix.match(f"interface {extra}") and not have[extra].get("mgmt_only"):
                problems.append(
                    f"{name}: NetBox has {extra}, the switch does not (a push refuses until fixed)"
                )
    for problem in problems:
        print("note:", problem)
    print(
        f"Branch {branch_name!r} ({branch['schema_id']}): {writes} writes. In NetBox: Branches > {branch_name} "
        "> Changes; activate it and run Branch preview on each switch (nothing to send = NetBox matches); merge."
    )
    return 0


def sections_owns(platform):
    return intent.standard(platform)["blocks"]["interfaces"]["owns"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
