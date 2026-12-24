"""Background jobs of the NetBox worker, every few minutes: Endpoint sync keeps NetOps > Endpoints current from what
Netdisco knows; Endpoint types adds what ClearPass says a device is; Changes made on switches takes over ports and VLANs (follow.py); Device list writes which devices the other services may contact (device_list.py).

No service of its own and no switch contact. Runs are listed under Operations > Jobs; without NETDISCO_DSN the endpoint sync does nothing.
"""

import os
from importlib import import_module

from dcim.models import Device
from netbox.jobs import JobRunner, system_job

from . import device_list, events, follow, sync
from .models import Endpoint

SOURCE = "netdisco"
TYPES = "clearpass"  # only adds to what SOURCE found; without it nothing else changes
# Netdisco reads the switches every 10 minutes (deploy/compose/netdisco/deployment.yml): worst case about 13.
MINUTES = 3


def switch_names(switches):
    """{management address: name}: NetBox's own name for that address, else the name Netdisco has."""
    names = {
        address: info["name"].split(".")[0] if info["name"] else address
        for address, info in switches.items()
    }
    for name, ip4, ip6 in Device.objects.exclude(primary_ip4=None, primary_ip6=None).values_list(
        "name", "primary_ip4__address", "primary_ip6__address"
    ):
        for ip in (ip4, ip6):
            if ip and str(ip.ip) in names:
                names[str(ip.ip)] = name
    return names


def run():
    connector = import_module(f"connectors.{SOURCE}.connector")
    fields = connector.load_mapping()
    records = connector.records(connector.read(fields)[0], fields)
    topology = connector.topology()
    names = switch_names(topology["switches"])
    # Switches removed from Netdisco: nothing will ever be read from them again, so nothing on them is current.
    removed = (
        set(Endpoint.objects.values_list("switch", flat=True).distinct()) - set(names.values())
        if names
        else set()
    )
    return sync.apply(
        [
            record | {"switch": names[record["switch"]]}
            for record in records
            if record["switch"] in names
        ],
        **{
            kind: {(names[switch], port) for switch, port in topology[kind] if switch in names}
            for kind in ("uplinks", "doubtful")
        },
        own=topology["own"],
        polled=removed
        | {names[address] for address, info in topology["switches"].items() if info["fresh"]},
        tell=events.endpoints if events.on() else None,
    )


@system_job(interval=MINUTES)
class EndpointSync(JobRunner):
    class Meta:
        name = "Endpoint sync"

    def run(self, *args, **kwargs):
        if not os.getenv("NETDISCO_DSN"):
            self.logger.info("NETDISCO_DSN is not set; nothing to do")
            return
        self.logger.info(", ".join(f"{count} {kind}" for kind, count in run().items()))
        if events.on():
            events.neighbors()


def types():
    """{"found", "changed"}, and the mapped fields that never came; None when nothing was received yet."""
    connector = import_module(f"connectors.{TYPES}.connector")
    fields = connector.load_mapping()
    rows, absent = connector.read(fields)
    return (sync.identify(connector.records(rows, fields)), absent) if rows else None


@system_job(interval=MINUTES)
class EndpointTypes(JobRunner):
    class Meta:
        name = "Endpoint types"

    def run(self, *args, **kwargs):
        if not (result := types()):
            self.logger.info("no syslog from ClearPass; nothing to do")
            return
        counts, absent = result
        self.logger.info(f"{counts['found']} endpoints known to ClearPass, {counts['changed']} changed")
        if absent:
            self.logger.warning(f"ClearPass does not send: {', '.join(absent)}")


@system_job(interval=MINUTES)
class SwitchChanges(JobRunner):
    class Meta:
        name = "Changes made on switches"

    def run(self, *args, **kwargs):
        done = follow.run()
        for name, result in done.items():
            if result["taken"]:
                self.logger.info(f"{name}: took over {', '.join(result['taken'])}")
            if result["kept"]:
                self.logger.warning(
                    f"{name}: changed on the switch and in NetBox; NetBox keeps its value: "
                    f"{', '.join(result['kept'])}"
                )
        if not done:
            self.logger.info("nobody changed a port or a VLAN")


@system_job(interval=MINUTES)
class DeviceList(JobRunner):
    class Meta:
        name = "Device list"

    def run(self, *args, **kwargs):
        if not device_list.SETTINGS.exists():
            self.logger.warning(
                "inventory/onboarding.yml is missing, so no device may be contacted; copy examples/onboarding.yml"
            )
            return
        count, left_out, changed = device_list.write()
        self.logger.info(f"{count} devices, {'list updated' if changed else 'unchanged'}")
        for name, reason in sorted(left_out.items()):
            self.logger.info(f"left out {name}: {reason}")
