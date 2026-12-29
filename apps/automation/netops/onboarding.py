"""Put the devices a source knows into NetBox: regions, sites, locations, devices (connectors/<source>, onboard.place).

Creates what is missing, links what is already there, deletes nothing. Every device and site is handled on its own: a
problem is reported with its reason and tried again on the next run. A run that would add or move implausibly much
writes nothing.
"""

from collections import Counter, defaultdict

from netops_inventory.onboard import UNPLACED, slug

from . import catalog
from .netbox import every
from .sections import MANAGED

MGMT = "mgmt-logical"  # the management interface of a model without a dedicated one, as in netbox.reconcile
# Source -> the custom field that ties a NetBox device to its record there (gitops/netbox/custom-fields.yml). A device
# has at most one of them: the source that writes its fields.
SOURCES = {"solarwinds": "orion_key", "ion": "ion_element", "meraki": "meraki_serial"}


def _primary(obj):
    ip = obj.get("primary_ip4") or obj.get("primary_ip6")
    return ip["address"].split("/")[0] if ip else None


def _id(value):
    return value["id"] if value else None


def _other_owner(found, field):
    """The link of this NetBox device to another source than the one behind `field`; None when nobody else writes it."""
    custom = found.get("custom_fields") or {}
    return next(
        (
            f"{source} ({other}: {custom[other]})"
            for source, other in SOURCES.items()
            if other != field and custom.get(other)
        ),
        None,
    )


def _sole_owner(found, field):
    if owner := _other_owner(found, field):
        raise ValueError(
            f"NetBox device {found['name']} is linked to {owner}; one source per device: leave it out of one source, "
            "or clear the link that is wrong"
        )


class Import:
    def __init__(
        self,
        nb,
        source,
        library,
        *,
        move=True,
        key="orion_key",
        reviewed_additions=False,
        max_moves=None,
    ):
        # `key`: the custom field that ties a NetBox device to its record in the source. orion_key names the source
        # too (solarwinds:4711); any other field belongs to one source and holds the plain ID.
        self.field, self.prefix = key, f"{source}:" if key == "orion_key" else ""
        self.nb, self.source, self.library, self.move = nb, source, library, move
        # Reviewed settings: the source's records are bounded or picked by name; the most devices one run may move.
        self.reviewed_additions, self.max_moves = reviewed_additions, max_moves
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
                if value in self.keys:
                    raise ValueError(f"{source} quarantined: duplicate source identity in NetBox")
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

    def site(self, site):
        body = {"name": site["name"], "slug": site["slug"], "status": "active"}
        if region := site["region"]:
            body["region"] = self.ensure(
                "dcim/regions", region["slug"], {"name": region["name"], "slug": region["slug"]}
            )
        return self.ensure("dcim/sites", site["slug"], body)

    def sites(self, sites):
        """({(site slug, *location slugs): (site id, location id)}, {the same key: why NetBox has no such place})"""
        places, failed = {}, {}
        for site in sites:
            root = (site["slug"],)
            try:
                places[root] = (self.site(site), None)
            except (ValueError, RuntimeError) as error:
                failed[root] = f"site {site['slug']} could not be created: {error}"
            # Sorted by path, so a parent always comes before its children.
            for location in site["locations"]:
                key = (*root, *location["path"])
                if key[:-1] in failed:
                    failed[key] = failed[key[:-1]]
                    continue
                sid, parent = places[key[:-1]]
                body = {"site": sid, "name": location["name"], "slug": key[-1], "status": "active"}
                if parent is not None:
                    body["parent"] = parent
                try:
                    places[key] = (sid, self.ensure("dcim/locations", (sid, parent, key[-1]), body))
                except (ValueError, RuntimeError) as error:
                    failed[key] = f"location {'/'.join(key)} could not be created: {error}"
        return places, failed

    def hardware(self, device):
        """(device type id, management interface name, whether the type brings that interface)

        A catalog model only when the source names exactly it: a similar variant has other ports. For the others the
        switch itself says it later (netops.hardware).
        """
        vendor, text = catalog.vendor(device["platform"]), device["model"]
        if row := catalog.mentioned(self.library, device["platform"], text):
            ports = [i["name"] for i in row.get("interfaces", []) if i.get("mgmt_only")]
            return self.nb.hardware(row), ports[0] if ports else MGMT, bool(ports)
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
                _sole_owner(found, self.field)
                if address and _primary(found) not in (None, address):
                    raise ValueError(f"NetBox device with this name has address {_primary(found)}")
                # A name alone, with no address on either side, must not adopt a different kind of device.
                platform = (found.get("platform") or {}).get("slug")
                if platform not in (None, device["platform"]) and not (address and _primary(found)):
                    raise ValueError(
                        f"NetBox device with this name has platform {platform} and no matching address"
                    )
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
                self.names[name].append(found)
        else:
            _sole_owner(found, self.field)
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
        self.names[(old or "").lower()].remove(found)
        found["name"] = name
        self.names[name].append(found)
        self.report["renamed"].append({"from": old, "to": name})

    def place(self, found, device, site, location):
        if (_id(found["site"]), _id(found.get("location"))) == (site, location):
            return
        # A push gives a switch its site's VLANs, so a move is a change of its configuration: a person does it.
        pushed = MANAGED in {tag["slug"] for tag in found.get("tags") or []}
        # A source without a site for it says nothing about where it is.
        if device["site"] == slug(UNPLACED):
            return
        if pushed or (not self.move and found["site"]["slug"] != slug(UNPLACED)):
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

    def moves(self, found, device):
        """Whether place() would take the device out of a site or location NetBox has for it. Filling in one is not."""
        old, new = found["site"]["slug"], device["site"]
        if not self.move or slug(UNPLACED) in (old, new):
            return False
        if MANAGED in {tag["slug"] for tag in found.get("tags") or []}:
            return False
        if old != new:
            return True
        if not (location := found.get("location")):
            return False
        parent = None
        for own in device["location"]:
            row = self.index["dcim/locations"].get((found["site"]["id"], parent, own))
            if row is None:
                return True
            parent = row["id"]
        return parent != location["id"]

    def plausible(self, devices, linked):
        """Stop, before any write, a run that would add or move more than anybody reviewed."""
        added, moved = 0, Counter()
        for device in devices:
            found = self.keys.get(f"{self.prefix}{device['id']}")
            if found is None:
                added += not (self.names.get(device["name"]) or self.addresses.get(device["address"]))
            elif not _other_owner(found, self.field) and self.moves(found, device):
                moved[
                    f"{found['site']['slug']} -> {'/'.join([device['site'], *device['location']])}"
                ] += 1
        # A first import has nothing to compare with. Later, unreviewed growth may at most double the inventory.
        limit = max(1, len(linked))
        if linked and not self.reviewed_additions and added > limit:
            raise ValueError(
                f"{self.source} quarantined: would add {added} devices to {len(linked)} active links (limit {limit}); "
                f"no writes. Check the source account's scope; if the growth is real, set import_bounds for "
                f"{self.source} in inventory/onboarding.yml"
            )
        # Without a reviewed limit, the share of the loss rule: one move, or fewer than one in ten.
        total = moved.total()
        limit = self.max_moves if self.max_moves is not None else max(1, (len(linked) - 1) // 10)
        if total > limit:
            largest = ", ".join(f"{change} ({count})" for change, count in moved.most_common(3))
            raise ValueError(
                f"{self.source} quarantined: would move {total} devices of {len(linked)} active links "
                f"(limit {limit}); no writes. Largest: {largest}. Check the source and its site mapping; if the moves "
                f"are real, set import_moves: {{{self.source}: {total}}} in inventory/onboarding.yml"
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
        # Compare identities before even creating sites. Unrelated replacements cannot mask a lost page.
        seen = {f"{self.prefix}{device['id']}" for device in placed["devices"]}
        if len(seen) != len(placed["devices"]) or any(not d["id"] for d in placed["devices"]):
            raise ValueError(f"{self.source} quarantined: missing or duplicate source identity")
        linked = {
            key
            for key, row in self.keys.items()
            if key.startswith(self.prefix) and row["status"]["value"] == "active"
        }
        lost = len(linked - seen)
        if lost > 1 and lost * 10 >= len(linked):
            raise ValueError(
                f"{self.source} quarantined: read {len(seen)}, missing {lost} of {len(linked)} active links; "
                "no writes. Check source health, account scope and pagination before retrying"
            )
        # Only sites a usable device is in: a held-back server must not create a site.
        usable = [device for device in placed["devices"] if not device["blocking"]]
        used = {
            (d["site"], *d["location"][:depth])
            for d in usable
            for depth in range(len(d["location"]) + 1)
        }
        self.plausible(usable, linked)
        places, failed = self.sites(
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
                if reason := failed.get((device["site"], *device["location"])):
                    reasons = [reason]
                else:
                    try:
                        self.device(device, places)
                    except (ValueError, RuntimeError) as error:
                        reasons = [str(error)]
            if reasons:
                self.report["held_back"].append(
                    {"id": device["id"], "name": device["name"], "reasons": reasons}
                )
        self.report["not_in_source"] = sorted(
            row["name"]
            for key, row in self.keys.items()
            if key.startswith(self.prefix) and key not in seen
        )
        return {"read": len(placed["devices"]), "created": dict(self.created), **self.report}
