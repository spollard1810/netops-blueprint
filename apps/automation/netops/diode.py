import os

from netops_inventory.source import endpoint


def entities(records):
    from netboxlabs.diode.sdk.ingester import Device, DeviceType, Entity, Interface

    result = []
    for device, facts, row in records:
        kind = DeviceType(manufacturer=row["manufacturer"], model=row["model"], slug=row["slug"])
        parent = Device(
            name=device.name,
            device_type=kind,
            site=device.site,
            role=device.role,
            platform=device.platform,
            serial=facts.serial,
            metadata={
                "version": facts.version,
                "solarwinds_id": device.source_id,
                "management_ip": device.address,
            },
        )
        result.append(Entity(device=parent))
        result.extend(
            Entity(interface=Interface(device=parent, name=name)) for name in facts.interfaces
        )
    return result


def ingest(records):
    from netboxlabs.diode.sdk import DiodeClient

    if os.getenv("DIODE_SKIP_TLS_VERIFY", "false").lower() != "false":
        raise ValueError("TLS verification required")
    with DiodeClient(
        target=endpoint("DIODE_URL"),
        app_name="netops-blueprint",
        app_version="0.1.0",
        client_id=os.environ["DIODE_CLIENT_ID"],
        client_secret=os.environ["DIODE_CLIENT_SECRET"],
    ) as client:
        response = client.ingest(entities=entities(records))
        if response.errors:
            raise RuntimeError("Diode rejected batch; review ingestion logs")
