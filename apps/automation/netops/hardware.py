"""Complete what NetBox knows of a switch from what the switch says itself: model, serial number, firmware and ports.

An import only has the name a source gives a model ("Cisco Catalyst 9300"), which often says neither the variant nor the
ports. Oxidized reads the exact part number and serial number at every backup (observed-state, facts/<device>.yml) and
Netdisco the port names. This fills in what is empty, and replaces only the firmware and a model that is no more than the
source's text for it. Where NetBox has another serial number or model, a person decides, so it is reported.
"""

import re
from collections import Counter
from datetime import date, timedelta

from netops_inventory.onboard import slug

from . import catalog, collectors
from .netbox import every
from .sections import MANAGED

RECENT = timedelta(days=7)
CHANNEL = re.compile(r"port-channel\d+", re.I)


def ports_of(row, seen):
    """[interface] a switch should have in NetBox. `seen`: the names it reports; without them, those of its model."""
    known = {
        item["name"].replace("{vc_position:1}", "1"): item for item in (row or {}).get("interfaces", [])
    }
    result = []
    for name in seen or known:
        item = known.get(name, {})
        kind = "lag" if CHANNEL.fullmatch(name) else item.get("type", "other")
        result.append({"name": name, "type": kind, "mgmt_only": bool(item.get("mgmt_only"))})
    return result


def _from_source(row, vendor):
    """Whether this device type is only the text a source had for it (netops.onboarding), so nobody chose it."""
    text = (row.get("custom_fields") or {}).get("orion_model")
    return bool(text) and row["device_type"]["slug"] == slug(f"{vendor} {text}")


class Completion:
    def __init__(self, nb, library, today=None):
        self.nb, self.library, self.today = nb, library, today or date.today()
        self.report = {"completed": [], "differences": [], "not_read_yet": []}
        self.unknown = Counter()

    def run(self, devices, facts, ports):
        """`devices`: netops_inventory.model.Device; `facts`: {name: facts/<name>.yml}; `ports`: {address: [name]}."""
        every_row = every(self.nb, "dcim/devices")
        # A name counts once per site: a planned or retired device may have the one of a switch that runs elsewhere.
        rows = {(row["name"], row["site"]["slug"]): row for row in every_row}
        serials = {row["serial"]: row for row in every_row if row.get("serial")}
        have = {}
        for item in every(self.nb, "dcim/interfaces", fields="id,name,device"):
            have.setdefault(item["device"]["id"], set()).add(item["name"])
        for device in devices:
            row = rows.get((device.name, device.site))
            if row is None or row["status"]["value"] != "active" or not collectors.switch(device):
                continue
            said = facts.get(device.name)
            if not said or not self.today - RECENT <= date.fromisoformat(said["checked"]) <= self.today:
                self.report["not_read_yet"].append(device.name)
                continue
            owner = serials.setdefault(said["serial"], row)
            if owner["id"] != row["id"]:
                where = f"already on {owner['name']} ({owner['site']['slug']})"
                self.differs(device, "serial number", where, said["serial"])
                continue
            if row.get("serial") and row["serial"] != said["serial"]:
                # Another switch answers at this address. Its model and ports are not this record's.
                self.differs(device, "serial number", row["serial"], said["serial"])
                continue
            self.complete(device, row, said, ports.get(device.address, []), have.get(row["id"], set()))
        return self.report | {"models_not_in_the_library": dict(sorted(self.unknown.items()))}

    def differs(self, device, what, netbox, switch):
        self.report["differences"].append(
            {"device": device.name, "what": what, "netbox": netbox, "switch": switch}
        )

    def complete(self, device, row, said, seen, have):
        vendor = catalog.vendor(device.platform)
        found = catalog.exact(self.library, device.platform, said["model"])
        if found is None:
            self.unknown[said["model"]] += 1
        change = {}
        if not row.get("serial"):
            change["serial"] = said["serial"]
        if (row.get("custom_fields") or {}).get("firmware") != said["firmware"]:
            change["custom_fields"] = {"firmware": said["firmware"]}
        wanted = found["slug"] if found else slug(f"{vendor} {said['model']}")
        if row["device_type"]["slug"] != wanted:
            if _from_source(row, vendor):
                change["device_type"] = self.nb.hardware(found) if found else self.plain(vendor, said)
            elif found:
                self.differs(device, "model", row["device_type"]["model"], said["model"])
        # A push takes a switch's ports from NetBox, so on those only a merged branch adds any.
        if MANAGED in {tag["slug"] for tag in row.get("tags") or []}:
            missing = []
        else:
            typed = found if "device_type" in change or row["device_type"]["slug"] == wanted else None
            missing = [
                port | {"device": row["id"]}
                for port in ports_of(typed, seen)
                if port["name"] not in have
            ]
        if change:
            self.nb.write("PATCH", f"dcim/devices/{row['id']}", change)
        if missing:
            self.nb.write("POST", "dcim/interfaces", missing)
        if missing or set(change) - {"custom_fields"}:
            self.report["completed"].append(
                {"device": device.name, "model": said["model"], "new_ports": len(missing)}
            )

    def plain(self, vendor, said):
        """A device type with the exact part number and no ports: the community library has none."""
        maker = self.nb.ensure(
            "dcim/manufacturers", {"name": vendor, "slug": slug(vendor)}, slug=slug(vendor)
        )["id"]
        key = slug(f"{vendor} {said['model']}")
        body = {"manufacturer": maker, "model": said["model"], "slug": key}
        return self.nb.ensure("dcim/device-types", body, slug=key)["id"]
