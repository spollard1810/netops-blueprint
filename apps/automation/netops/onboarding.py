"""Put the devices a source knows into NetBox: regions, sites, locations, devices (connectors/<source>, onboard.place).

Creates what is missing, links what is already there, deletes nothing. Every device is handled on its own: a problem
is reported with its reason and tried again on the next run.
"""

import re
from collections import Counter, defaultdict

from netops_inventory.model import PLATFORMS
from netops_inventory.onboard import UNPLACED, slug

from .catalog import models
from .sections import MANAGED

MGMT = "mgmt-logical"  # the management interface of a model without a dedicated one, as in netbox.reconcile


def every(nb, path, **params):
    rows = []
    while True:
        page = nb.api("GET", path, params={**params, "limit": 500, "offset": len(rows)})
        rows += page["results"]
        if not page["next"]:
            return rows


def _primary(obj):
    ip = obj.get("primary_ip4") or obj.get("primary_ip6")
    return ip["address"].split("/")[0] if ip else None


def _id(value):
    return value["id"] if value else None


class Import:
    def __init__(self, nb, source, library, *, move=True, key="orion_key"):
        # `key`: the custom field that ties a NetBox device to its record in the source. orion_key names the source
        # too (solarwinds:4711); any other field belongs to one source and holds the plain ID.
        self.field, self.prefix = key, f"{source}:" if key == "orion_key" else ""
        self.nb, self.source, self.library, self.move = nb, source, library, move
        self.created = Counter()
        self.report = {
            "linked": [],
            "moved": [],
            "renamed": [],
            "differences": [],
            "held_back": [],
            "not_in_source": [],
        }
        self.index = {
            "dcim/regions": {row["slug"]: row for row in every(nb, "dcim/regions")},
            "dcim/sites": {row["slug"]: row for row in every(nb, "dcim/sites")},
            "dcim/locations": {
                (_id(row["site"]), _id(row["parent"]), row["slug"]): row
                for row in every(nb, "dcim/locations")
            },
        }
        self.keys, self.names, self.addresses = {}, defaultdict(list), {}
        for row in every(nb, "dcim/devices"):
            if value := (row.get("custom_fields") or {}).get(key):
                self.keys[value] = row
            self.names[(row["name"] or "").lower()].append(row)
            if address := _primary(row):
                self.addresses[address] = row

    def ensure(self, path, key, body):
        """The object with this slug, whatever its display name is; created when absent."""
        index = self.index.setdefault(path, {})
        if key not in index and path not in ("dcim/regions", "dcim/sites", "dcim/locations"):
            if found := self.nb.one(path, slug=key):
                index[key] = found
        if key not in index:
            index[key] = self.nb.write("POST", path, body)
            self.created[path.removeprefix("dcim/")] += 1
        return index[key]["id"]

    def sites(self, sites):
        """{(site slug, *location slugs): (site id, location id)}"""
        places = {}
        for site in sites:
            body = {"name": site["name"], "slug": site["slug"], "status": "active"}
            if region := site["region"]:
                body["region"] = self.ensure(
                    "dcim/regions", region["slug"], {"name": region["name"], "slug": region["slug"]}
                )
            sid = self.ensure("dcim/sites", site["slug"], body)
            places[(site["slug"],)] = (sid, None)
            # Sorted by path, so a parent always comes before its children.
            for location in site["locations"]:
                *above, own = location["path"]
                parent = places[(site["slug"], *above)][1]
                body = {"site": sid, "name": location["name"], "slug": own, "status": "active"}
                if parent is not None:
                    body["parent"] = parent
                lid = self.ensure("dcim/locations", (sid, parent, own), body)
                places[(site["slug"], *location["path"])] = (sid, lid)
        return places

    def hardware(self, device):
        """(device type id, management interface name, whether the type brings that interface)

        A catalog model only when the source names exactly it: a similar variant has other ports.
        """
        vendor = PLATFORMS[device["platform"]].vendor
        vendor = "HPE" if vendor == "Aruba" else vendor
        text = device["model"]
        rows = [
            row for found in models(self.library / "device-types" / vendor).values() for row in found
        ]
        matches = [
            row
            for row in rows
            if any(
                name and re.search(rf"(?<![\w+-]){re.escape(name)}(?![\w+-])", text, re.I)
                for name in (row["model"], row.get("part_number"))
            )
        ]
        if len(matches) == 1:
            ports = [i["name"] for i in matches[0].get("interfaces", []) if i.get("mgmt_only")]
            return self.nb.hardware(matches[0]), ports[0] if ports else MGMT, bool(ports)
        maker = self.ensure("dcim/manufacturers", slug(vendor), {"name": vendor, "slug": slug(vendor)})
        key = slug(f"{vendor} {text}")
        return (
            self.ensure(
                "dcim/device-types", key, {"manufacturer": maker, "model": text[:100], "slug": key}
            ),
            MGMT,
            False,
        )

    def platform(self, device):
        name = device["platform"]
        return self.ensure("dcim/platforms", name, {"name": name, "slug": name})

    def device(self, device, places):
        key = f"{self.prefix}{device['id']}"
        site, location = places[(device["site"], *device["location"])]
        name, address = device["name"], device["address"]
        found = self.keys.get(key)
        port, templated = MGMT, False
        if found is None:
            same = self.names[name]
            if len(same) > 1:
                raise ValueError("several NetBox devices have this name")
            holder = self.addresses.get(address) if address else None
            if holder and holder not in same:
                raise ValueError(f"address belongs to NetBox device {holder['name']}")
            if same:
                found = same[0]
                other = (found.get("custom_fields") or {}).get(self.field)
                if other:
                    raise ValueError(f"NetBox device with this name is linked to {other}")
                if address and _primary(found) not in (None, address):
                    raise ValueError(f"NetBox device with this name has address {_primary(found)}")
                self.nb.write(
                    "PATCH", f"dcim/devices/{found['id']}", {"custom_fields": {self.field: key}}
                )
                self.report["linked"].append(name)
                self.keys[key] = found
            else:
                kind, port, templated = self.hardware(device)
                body = {
                    "name": name,
                    "site": site,
                    "device_type": kind,
                    "role": self.ensure(
                        "dcim/device-roles",
                        device["role"],
                        {"name": device["role"], "slug": device["role"]},
                    ),
                    "platform": self.platform(device),
                    "status": "active",
                    "custom_fields": {self.field: key}
                    | ({"orion_ip": address, "orion_model": device["model"]} if self.prefix else {}),
                }
                if location is not None:
                    body["location"] = location
                found = self.nb.write("POST", "dcim/devices", body)
                self.created["devices"] += 1
                self.keys[key] = found
        else:
            self.rename(found, name)
            for label, ours, theirs in (
                ("name", found["name"], name),
                ("address", _primary(found) or address, address),
            ):
                if theirs and (ours or "").lower() != theirs:
                    self.report["differences"].append(
                        {"device": found["name"], "what": label, "netbox": ours, self.source: theirs}
                    )
            self.place(found, device, site, location)
        # Without a platform it would never be polled or backed up. A platform somebody set stays.
        if not found.get("platform"):
            self.nb.write("PATCH", f"dcim/devices/{found['id']}", {"platform": self.platform(device)})
        # Also finishes a device whose earlier run stopped half way.
        if address and _primary(found) is None:
            self.address(found, address, port, templated)

    def rename(self, found, name):
        """The source owns the name as it owns the site. An old name would stop the backups: they check the hostname."""
        old = found["name"]
        if not self.move or not name or (old or "").lower() == name or self.names[name]:
            return
        self.nb.write("PATCH", f"dcim/devices/{found['id']}", {"name": name})
        found["name"] = name
        self.report["renamed"].append({"from": old, "to": name})

    def place(self, found, device, site, location):
        if (_id(found["site"]), _id(found.get("location"))) == (site, location):
            return
        # A push gives a switch its site's VLANs, so a move is a change of its configuration: a person does it.
        pushed = MANAGED in {tag["slug"] for tag in found.get("tags") or []}
        # A source without a site for it says nothing about where it is.
        if device["site"] == slug(UNPLACED):
            return
        if (pushed or not self.move) and found["site"]["slug"] != slug(UNPLACED):
            self.report["differences"].append(
                {
                    "device": found["name"],
                    "what": "site",
                    "netbox": found["site"]["slug"],
                    self.source: device["site"],
                }
            )
            return
        self.nb.write("PATCH", f"dcim/devices/{found['id']}", {"site": site, "location": location})
        self.report["moved"].append(
            {
                "device": found["name"],
                "from": found["site"]["slug"],
                "to": "/".join([device["site"], *device["location"]]),
            }
        )

    def address(self, found, address, port, templated):
        planned = found["id"] < 0
        interface = {"id": found["id"]} if planned and templated else None
        interface = interface or self.nb.one("dcim/interfaces", device_id=found["id"], name=port)
        interface = interface or self.nb.write(
            "POST",
            "dcim/interfaces",
            {"device": found["id"], "name": port, "type": "virtual", "mgmt_only": True},
        )
        self.nb.management(found, address, interface["id"])

    def run(self, placed):
        if not placed["devices"]:
            raise ValueError(f"{self.source} returned no devices; check the account's limitations")
        # Only sites a usable device is in: a held-back server must not create a site.
        usable = [device for device in placed["devices"] if not device["blocking"]]
        used = {
            (d["site"], *d["location"][:depth])
            for d in usable
            for depth in range(len(d["location"]) + 1)
        }
        places = self.sites(
            [
                {
                    **site,
                    "locations": [
                        place for place in site["locations"] if (site["slug"], *place["path"]) in used
                    ],
                }
                for site in placed["sites"]
                if (site["slug"],) in used
            ]
        )
        for device in placed["devices"]:
            reasons = device["blocking"]
            if not reasons:
                try:
                    self.device(device, places)
                except (ValueError, RuntimeError) as error:
                    reasons = [str(error)]
            if reasons:
                self.report["held_back"].append(
                    {"id": device["id"], "name": device["name"], "reasons": reasons}
                )
        seen = {f"{self.prefix}{device['id']}" for device in placed["devices"]}
        self.report["not_in_source"] = sorted(
            row["name"]
            for key, row in self.keys.items()
            if key.startswith(self.prefix) and key not in seen
        )
        return {"read": len(placed["devices"]), "created": dict(self.created), **self.report}
