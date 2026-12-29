"""Background jobs of the NetBox worker, every few minutes: Endpoint sync keeps NetOps > Endpoints current from what
Netdisco knows; Endpoint types adds what ClearPass says a device is; Changes made on switches finds what somebody
changed by hand (follow.py); Switch states says which switch is ready (states.py); Device list writes which devices the other services may contact (device_list.py).

No service of its own and no switch contact. Runs are listed under Operations > Jobs; without NETDISCO_DSN nothing is read
and no endpoint stays shown as current.
"""

import logging
import os
import time
from collections import Counter
from importlib import import_module

from core.exceptions import JobFailed
from dcim.models import Device
from django.core.cache import cache
from netbox.jobs import JobRunner, system_job

from netops_inventory import endpoints

from . import device_list, events, follow, states, sync
from .models import READ, Endpoint, EndpointStatusChoices, SwitchPorts

SOURCE = "netdisco"
TYPES = "clearpass"  # only adds to what SOURCE found; without it nothing else changes
# Netdisco reads the switches every 10 minutes (deploy/compose/netdisco/deployment.yml): worst case about 13.
MINUTES = 3
# A switch that answered but lacks most of what was there may have handed over only part of its MAC table: nothing on it
# is called missing until its readings have stayed that way for HOLD. A few devices do go at once, so not below DROP_FLOOR.
DROP_FLOOR = 10
HOLD = 24 * 3600
HELD = "netops-endpoints-held"  # in the cache: {switch: when its readings began to lack most of its endpoints}
log = logging.getLogger("netops.jobs")


def switch_names(switches):
    """{management address: name}: NetBox's own name for that address, else the short name Netdisco has. A name that
    could mean several switches or NetBox devices is not used: that switch goes by its address and is linked to nothing."""
    matched = {}  # {address: (NetBox device, its name)}
    for pk, name, ip4, ip6 in Device.objects.exclude(primary_ip4=None, primary_ip6=None).values_list(
        "pk", "name", "primary_ip4__address", "primary_ip6__address"
    ):
        for ip in (ip4, ip6):
            if name and ip and str(ip.ip) in switches:
                matched[str(ip.ip)] = pk, name
    short = {
        address: info["name"].split(".")[0]
        for address, info in switches.items()
        if address not in matched and info["name"]
    }
    owners = {}  # {name: the NetBox devices that have it by address}
    for pk, name in matched.values():
        owners.setdefault(name, set()).add(pk)
    guessed = Counter(short.values())
    known = Counter(
        Device.objects.filter(name__in=owners.keys() | guessed.keys()).values_list("name", flat=True)
    )
    names = {address: address for address in switches}
    names |= {
        address: name
        for address, (_, name) in matched.items()
        if len(owners[name]) == 1 and known[name] == 1
    }
    names |= {
        address: name
        for address, name in short.items()
        if name not in owners and guessed[name] == 1 and known[name] <= 1
    }
    return names


def incomplete(polled, present):
    """The switches of `polled` whose reading lacks more than half of their endpoints, for less than HOLD so far.
    `present`: the MACs this reading has on an edge port of any switch, so one that only moved is not lacking."""
    before, lacking = Counter(), Counter()
    rows = Endpoint.objects.filter(switch__in=polled).exclude(status=EndpointStatusChoices.MISSING)
    for switch, mac in rows.values_list("switch", "mac"):
        before[switch] += 1
        lacking[switch] += endpoints.normalize(mac) not in present
    now, held = time.time(), cache.get(HELD) or {}
    held = {
        switch: held.get(switch, now)
        for switch, count in before.items()
        if count >= DROP_FLOOR and lacking[switch] * 2 > count
    }
    cache.set(HELD, held, None)
    return {switch for switch, since in held.items() if now - since < HOLD}


def mapped(source, say):
    """The connector of `source` and its mapping. Says so when this company's own lines are on top of the shipped ones."""
    connector = import_module(f"connectors.{source}.connector")
    fields = connector.load_mapping()
    if fields.local:
        say(f"Field mapping: {fields.local}")
    return connector, fields


def run(warn=log.warning, say=log.info):
    """Read SOURCE once and store what changed; `warn` is told about readings not taken at their word."""
    happened = []
    try:
        connector, fields = mapped(SOURCE, say)
        records = connector.records(connector.read(fields)[0], fields)
        topology = connector.topology()
        names = switch_names(topology["switches"])
        # Losing a switch from the inventory is not a successful empty MAC poll.
        records = [
            record | {"switch": names[record["switch"]]}
            for record in records
            if record["switch"] in names
        ]
        links = {
            kind: {(names[switch], port) for switch, port in topology[kind] if switch in names}
            for kind in ("uplinks", "doubtful")
        }
        polled = {names[address] for address, info in topology["switches"].items() if info["fresh"]}
        present = {
            record["mac"]
            for record in records
            if (record["switch"], record["port"]) not in links["uplinks"]
            and record["mac"] not in topology["own"]
        }
        if held := incomplete(polled, present):
            warn(
                f"Most endpoints are absent from the MAC table of {', '.join(sorted(held))}: not called missing "
                f"unless that lasts {HOLD // 3600} hours"
            )
        result = sync.apply(
            records,
            source=SOURCE,
            **links,
            own=topology["own"],
            polled=polled,
            held=held,
            tell=happened.extend if events.on() else None,
        )
    except Exception:
        # A short outage changes nothing. After as long as a silent switch gets, nothing is shown as current.
        if not cache.get(READ):
            sync.unconfirmed()
        raise
    cache.set(READ, True, int(os.getenv("NETDISCO_MAX_AGE", "2400")))
    # Outside the `try`: the reading is stored, so a flow that cannot be told says nothing about it.
    if happened:
        events.endpoints(happened)
    return result


@system_job(interval=MINUTES)
class EndpointSync(JobRunner):
    class Meta:
        name = "Endpoint sync"

    @classmethod
    def enqueue(cls, *args, **kwargs):
        # It stores all or nothing. NetBox stops a job after 5 minutes: not enough when every endpoint changes on a busy server.
        kwargs.setdefault("job_timeout", 900)
        return super().enqueue(*args, **kwargs)

    def run(self, *args, **kwargs):
        if not os.getenv("NETDISCO_DSN"):
            # Switched off or lost: nothing will read these again, so none of them stays current.
            cache.delete(READ)
            if count := sync.unconfirmed(endpoints.UNCONFIGURED):
                self.logger.warning(
                    f"NETDISCO_DSN is not set: {count} endpoints are no longer shown as current"
                )
            else:
                self.logger.info("NETDISCO_DSN is not set; nothing to do")
            return
        counts = run(self.logger.warning, self.logger.info)
        self.logger.info(", ".join(f"{count} {kind}" for kind, count in counts.items()))
        if events.on():
            events.neighbors()


def types(say=log.info):
    """{"found", "changed"}, and the mapped fields that never came; None when nothing was received and nothing that was
    stored before had to be marked stale."""
    connector, fields = mapped(TYPES, say)
    rows, absent = connector.read(fields)
    records = [
        record | proof
        for record, proof in zip(
            connector.records(rows, fields), connector.provenance(rows, fields), strict=True
        )
    ]
    counts = sync.identify(records, source=TYPES)
    return (counts, absent) if rows or counts["changed"] else None


@system_job(interval=MINUTES)
class EndpointTypes(JobRunner):
    class Meta:
        name = "Endpoint types"

    def run(self, *args, **kwargs):
        if not (result := types(self.logger.info)):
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
        done, failed = follow.run()
        new = 0
        for row in SwitchPorts.objects.filter(device__name__in=done).select_related("device"):
            if not row.agreed:
                new += 1
                continue
            what = done[row.device.name]
            heads = {f"interface {name}" for name in what["ports"]} | {
                f"vlan {vid}" for vid in what["vlans"]
            }
            heads |= {
                f"{kind} {name}" for name in what["no_longer_seen"] for kind in ("interface", "vlan")
            }
            by_hand = {n["on"] for n in row.differences if n["state"] in ("switch", "both")} & heads
            if by_hand:
                self.logger.warning(
                    f"{row.device}: changed on the switch, and it stays so. NetBox says what it said until somebody accepts it "
                    f"(NetOps > Changed on switches): {', '.join(sorted(by_hand))}"
                )
        if new:
            self.logger.info(
                f"{new} switches without a baseline were read. They are compared with NetBox once they have one (button Baseline)"
            )
        for name, reason in failed.items():
            self.logger.error(f"{name}: not observed, the last observation is kept: {reason}")
        if failed:
            raise JobFailed
        if not done:
            self.logger.info("no new port or VLAN differences reported")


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


@system_job(interval=MINUTES)
class SwitchStates(JobRunner):
    class Meta:
        name = "Switch states"

    def run(self, *args, **kwargs):
        if not device_list.SETTINGS.exists():
            self.logger.warning("inventory/onboarding.yml is missing, so no switch may be contacted")
            return
        counts, changed, problems = states.run()
        for problem in problems:
            self.logger.warning(problem)
        if counts:
            shown = ", ".join(f"{count} {name}" for name, count in counts.items())
            self.logger.info(f"{shown}; {changed} changed")
