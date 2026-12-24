"""Write observed endpoints to NetBox: only rows that changed, in bulk, in one transaction.

A move is recorded in NetBox's change log (old and new port). Coming, going, VLAN, IP and name updates are not: they
would fill the log without helping anyone find a device.
"""

import uuid
from datetime import timedelta
from functools import partial

from core.choices import ObjectChangeActionChoices
from dcim.models import Device, Interface
from django.db import connection, transaction
from django.utils import timezone
from netbox.search.backends import search_backend

from netops_inventory import endpoints

from .models import Endpoint, EndpointKindChoices, EndpointStatusChoices

BATCH = 1000
LOCK = 0x6E65746F  # one run at a time, whoever starts it
FORGET = timedelta(
    days=90
)  # missing this long is dropped, like Netdisco's expire_nodes; known cameras stay
USER_NAME = "netdisco-sync"
IDENTITY = ("category", "maker", "product", "access")  # written by `identify` only
STORED = (
    "id",
    "mac",
    "switch",
    "port",
    "vlan",
    "ip",
    "hostname",
    "status",
    "kind",
    "asset_id",
    "device_id",
    "interface_id",
)
WRITTEN = (
    "status",
    "kind",
    "switch",
    "port",
    "device",
    "interface",
    "vlan",
    "ip",
    "hostname",
    "asset",
    "since",
    "moved",
    "missing_since",
    "last_updated",
)


def cameras():
    """{mac: device id} of the cameras NetBox knows (custom field cam_mac, docs/cameras.md)."""
    rows = Device.objects.filter(custom_field_data__cam_mac__isnull=False).values_list(
        "pk", "custom_field_data"
    )
    return {mac: pk for pk, data in rows if (mac := endpoints.normalize(data.get("cam_mac")))}


def kind(asset, category):
    """A camera is one NetBox has a record of, or one the access control system recognizes."""
    camera = asset or category == endpoints.CAMERA
    return EndpointKindChoices.CAMERA if camera else EndpointKindChoices.OTHER


def _known():
    result = {}
    for row in Endpoint.objects.values(*STORED):
        row["mac"] = endpoints.normalize(row["mac"])
        row["ip"] = str(row["ip"].ip) if row["ip"] else None
        result[row["mac"]] = row
    return result


def _links(located):
    """NetBox devices and interfaces for the reported names; absent ones stay unlinked."""
    names = {s["switch"] for s in located.values()}
    devices = dict(Device.objects.filter(name__in=names).values_list("name", "pk"))
    ports = {
        (device, name): pk
        for device, name, pk in Interface.objects.filter(device__in=devices.values()).values_list(
            "device_id", "name", "pk"
        )
    }
    return {
        mac: (devices.get(s["switch"]), ports.get((devices.get(s["switch"]), s["port"])))
        for mac, s in located.items()
    }


def _one_at_a_time():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])


@transaction.atomic
def identify(records):
    """Store what each MAC is (netops_inventory.endpoints.IDENTITY); return how many of them NetBox has, and changed.

    Only adds to what Netdisco found: it never creates an endpoint and says nothing about where one is. An empty value
    is no change: the last known one is kept.
    """
    _one_at_a_time()
    records = {record["mac"]: record for record in records}
    room = {name: Endpoint._meta.get_field(name).max_length for name in IDENTITY}
    found, changed = 0, []
    for endpoint in Endpoint.objects.all():
        if not (record := records.get(endpoints.normalize(endpoint.mac))):
            continue
        found += 1
        new = {name: (record[name] or getattr(endpoint, name))[: room[name]] for name in IDENTITY}
        new["kind"] = kind(endpoint.asset_id, new["category"])
        if any(getattr(endpoint, name) != value for name, value in new.items()):
            for name, value in new.items():
                setattr(endpoint, name, value)
            endpoint.last_updated = timezone.now()
            changed.append(endpoint)
    Endpoint.objects.bulk_update(changed, (*IDENTITY, "kind", "last_updated"), batch_size=BATCH)
    return {"found": found, "changed": len(changed)}


@transaction.atomic
def apply(sightings, *, uplinks=(), doubtful=(), own=(), polled=(), now=None, tell=None):
    """Store where every MAC is now; return how many rows each kind of change touched. `tell` gets what happened, once it is
    stored (events.endpoints); not on the very first run, when everything is new."""
    _one_at_a_time()
    now = now or timezone.now()
    located = endpoints.locate(sightings, set(uplinks), set(own), set(doubtful))
    known, polled = _known(), set(polled)
    result = endpoints.compare(known, located, polled)
    links, assets = _links(located), cameras()
    # The same port of the same device under another name: the switch was renamed, nothing was replugged.
    renamed = {
        mac
        for mac in result["moved"]
        if known[mac]["device_id"]
        and (known[mac]["device_id"], known[mac]["port"]) == (links[mac][0], located[mac]["port"])
    }
    result["moved"] = [mac for mac in result["moved"] if mac not in renamed]
    result["changed"].extend(renamed)

    touched = {mac for macs in result.values() for mac in macs}
    for mac, before in known.items():
        link = links.get(mac, (before["device_id"], before["interface_id"]))
        # A switch, port or camera added to NetBox later, or a camera whose record went away.
        if mac not in touched and (
            (before["device_id"], before["interface_id"]) != link
            or before["asset_id"] != assets.get(mac)
        ):
            result["changed"].append(mac)

    def fill(endpoint, mac):
        endpoint.asset_id = assets.get(mac)
        endpoint.kind = kind(endpoint.asset_id, endpoint.category)
        endpoint.last_updated = now
        if mac not in located:
            return endpoint
        sighting = located[mac]
        fresh = sighting["switch"] in polled
        endpoint.status = EndpointStatusChoices.ACTIVE if fresh else EndpointStatusChoices.STALE
        endpoint.missing_since = None
        endpoint.switch, endpoint.port = sighting["switch"], sighting["port"]
        endpoint.device_id, endpoint.interface_id = links[mac]
        endpoint.vlan = sighting.get("vlan")
        # Keep the last known address and name when this run has none.
        endpoint.ip = sighting.get("ip") or endpoint.ip
        endpoint.hostname = sighting.get("hostname") or endpoint.hostname
        return endpoint

    new = [
        fill(Endpoint(mac=mac, formats=endpoints.formats(mac), first_seen=now, since=now), mac)
        for mac in result["new"]
    ]
    Endpoint.objects.bulk_create(new, batch_size=BATCH)

    stored = Endpoint.objects.in_bulk(
        [known[mac]["id"] for mac in (*result["moved"], *result["changed"])]
    )
    moves, updates, request = [], [], uuid.uuid4()
    for mac in result["moved"]:
        endpoint = stored[known[mac]["id"]]
        endpoint.snapshot()
        fill(endpoint, mac)
        endpoint.since = endpoint.moved = now
        change = endpoint.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        change.user_name, change.request_id = USER_NAME, request
        moves.append(change)
        updates.append(endpoint)
    updates.extend(fill(stored[known[mac]["id"]], mac) for mac in result["changed"])
    Endpoint.objects.bulk_update(updates, WRITTEN, batch_size=BATCH)
    if moves:
        type(moves[0]).objects.bulk_create(moves, batch_size=BATCH)
    Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["missing"]]).update(
        status=EndpointStatusChoices.MISSING, missing_since=now, last_updated=now
    )
    Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["stale"]]).update(
        status=EndpointStatusChoices.STALE, last_updated=now
    )
    if tell and known:
        gone = Endpoint.objects.filter(pk__in=[known[mac]["id"] for mac in result["missing"]])
        moved = [(stored[known[mac]["id"]], known[mac]) for mac in result["moved"]]
        happened = [("new", endpoint, None) for endpoint in new]
        happened += [("moved", e, {"switch": k["switch"], "port": k["port"]}) for e, k in moved]
        happened += [("missing", endpoint, None) for endpoint in gone]
        if happened:
            transaction.on_commit(partial(tell, happened))
    old = Endpoint.objects.filter(status=EndpointStatusChoices.MISSING, missing_since__lt=now - FORGET)
    result["forgotten"] = list(old.filter(asset=None).values_list("mac", flat=True))
    old.filter(asset=None).delete()
    # Bulk writes send no signals, so refresh the search index for these rows here.
    search_backend.cache(new, remove_existing=False)
    search_backend.cache(updates)
    return {kind: len(macs) for kind, macs in result.items()}
