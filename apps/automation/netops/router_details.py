"""What a vendor's cloud knows about a router, as NetBox objects: interfaces with addresses, prefixes, circuits.

Input is in our terms (a connector's `details`):
  interfaces  name, kind (NetBox interface type), enabled, description, mtu, addresses
  networks    name, prefix
  circuits    name, provider, kind, down_kbps, up_kbps
The cloud owns these fields. Creates and updates, never deletes: what the cloud no longer has is reported.
"""

from netops_inventory.onboard import slug

FIELDS = ("enabled", "description", "mtu")


class Details:
    def __init__(self, nb, every):
        self.nb, self.every = nb, every
        self.changes, self.notes = 0, []

    def write(self, method, path, body):
        self.changes += 1
        return self.nb.write(method, path, body)

    def run(self, device, network):
        if device["id"] < 0:
            return  # planned only: NetBox does not have it yet
        name, site = device["name"], device["site"]["id"]
        self.interfaces(device, network["interfaces"])
        for lan in network["networks"]:
            self.each(f"{name}: network {lan['prefix']}", self.prefix, site, lan)
        for link in network["circuits"]:
            self.each(f"{name}: circuit {link['name']}", self.circuit, name, site, link)

    def each(self, what, action, *args):
        """One object NetBox refuses must not cost the router the others."""
        try:
            return action(*args)
        except (RuntimeError, ValueError) as error:
            self.notes.append(f"{what}: {error}")

    def prefix(self, site, lan):
        if self.nb.one("ipam/prefixes", prefix=lan["prefix"]) is None:
            self.write(
                "POST",
                "ipam/prefixes",
                {
                    "prefix": lan["prefix"],
                    "status": "active",
                    "description": lan["name"][:200],
                    "scope_type": "dcim.site",
                    "scope_id": site,
                },
            )

    def interfaces(self, device, ports):
        existing = {
            row["name"]: row for row in self.every(self.nb, "dcim/interfaces", device_id=device["id"])
        }
        seen = set()
        for port in ports:
            # The cloud calls the socket "1", the hardware catalog "Port 1".
            found = existing.get(port["name"]) or existing.get(f"Port {port['name']}")
            found = self.each(f"{device['name']}: port {port['name']}", self.port, device, found, port)
            if found is None:
                continue
            seen.add(found["name"])
            for address in port["addresses"]:
                self.each(
                    f"{device['name']} {found['name']}: {address}", self.address, device, found, address
                )
        gone = sorted(
            n for n, row in existing.items() if n not in seen and row["type"]["value"] == "virtual"
        )
        if gone:
            self.notes.append(f"{device['name']}: not in the cloud any more: {', '.join(gone)}")

    def port(self, device, found, port):
        wanted = {field: port[field] for field in FIELDS}
        if found is None:
            return self.write(
                "POST",
                "dcim/interfaces",
                {"device": device["id"], "name": port["name"], "type": port["kind"], **wanted},
            )
        changed = {field: value for field, value in wanted.items() if found.get(field) != value}
        if changed:
            self.write("PATCH", f"dcim/interfaces/{found['id']}", changed)
        return found

    def address(self, device, interface, address):
        found = self.nb.one("ipam/ip-addresses", address=address)
        if found is None:
            self.write(
                "POST",
                "ipam/ip-addresses",
                {
                    "address": address,
                    "status": "active",
                    "assigned_object_type": "dcim.interface",
                    "assigned_object_id": interface["id"],
                },
            )
        elif found.get("assigned_object_id") != interface["id"]:
            self.notes.append(f"{device['name']}: {address} belongs to another interface in NetBox")

    def circuit(self, name, site, link):
        provider = self.named("circuits/providers", link["provider"])
        cid = f"{name} {link['name']}"[:100]
        body = {"commit_rate": link["down_kbps"]}
        found = self.nb.one("circuits/circuits", cid=cid, provider_id=provider)
        if found is None:
            kind = self.named("circuits/circuit-types", link["kind"])
            found = self.write(
                "POST",
                "circuits/circuits",
                {"cid": cid, "provider": provider, "type": kind, "status": "active", **body},
            )
            self.write(
                "POST",
                "circuits/circuit-terminations",
                {
                    "circuit": found["id"],
                    "term_side": "A",
                    "termination_type": "dcim.site",
                    "termination_id": site,
                    "port_speed": link["down_kbps"],
                    "upstream_speed": link["up_kbps"],
                },
            )
        elif found.get("commit_rate") != link["down_kbps"]:
            self.write("PATCH", f"circuits/circuits/{found['id']}", body)

    def named(self, path, name):
        key = slug(name) or "unknown"
        found = self.nb.one(path, slug=key)
        return (found or self.write("POST", path, {"name": name[:100], "slug": key}))["id"]
