"""Tell the flows in Node-RED (docs/flows.md) what happened to endpoints, as webhooks. Off while FLOWS_URL is empty.

  new, moved, missing   from the endpoint sync, in the run that noticed it
  neighbor              a port leads to an access point or another switch and its description does not say so

Each message has the port's description and, when there is a better one, a `suggestion`. A flow decides what happens then.
Nothing is kept for later: when Node-RED is down, the messages of that moment are lost and the endpoints are still right.
"""

import json
import logging
import os
import urllib.request
from collections import Counter

from dcim.models import Interface
from django.core.cache import cache

from netops_inventory import descriptions, onboard

from .models import Endpoint, EndpointStatusChoices

SETTINGS = "/srv/settings/onboarding.yml"
LIMIT = 200  # messages per run; more is an outage or a new site, nothing to act on one by one
DAY = 24 * 3600
log = logging.getLogger("netops.events")


def on():
    return bool(os.getenv("FLOWS_URL"))


def _send(messages):
    if len(messages) > LIMIT:
        log.warning("%s messages for the flows in one run; only %s are sent", len(messages), LIMIT)
    for message in messages[:LIMIT]:
        request = urllib.request.Request(
            os.environ["FLOWS_URL"],
            method="POST",
            data=json.dumps(message).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.environ['FLOWS_TOKEN']}",
            },
        )
        try:
            urllib.request.urlopen(request, timeout=5).close()
        except OSError as problem:
            log.warning(
                "Node-RED did not take a message (%s); the rest of this run is dropped", problem
            )
            return


def _with_suggestion(message, text, interface, words):
    """`text`: what the port should be called."""
    now = interface.description if interface else ""
    fits = text and now != text and descriptions.replaceable(now, words)
    return message | {"description": now, "suggestion": text if fits else None}


def endpoints(happened):
    """`happened`: [(event, Endpoint, {"switch", "port"} from before or None)]"""
    words = onboard.placeholder_descriptions(SETTINGS)
    names = {endpoint.switch for _, endpoint, _ in happened}
    active = Endpoint.objects.filter(switch__in=names, status=EndpointStatusChoices.ACTIVE)
    crowd = Counter(active.values_list("switch", "port"))
    shared = {(switch, port) for switch, port, *_ in _neighbors()}
    messages = []
    for event, endpoint, before in happened:
        name = endpoint.asset.name if endpoint.asset else endpoint.hostname.split(".")[0]
        place = (endpoint.switch, endpoint.port)
        text = None
        # Behind a phone, a small switch or an access point several devices share a port: none of them names it.
        if event != "missing" and crowd[place] == 1 and place not in shared:
            text = descriptions.suggest(descriptions.mark(endpoint.kind, endpoint.category), name)
        message = {
            "event": event,
            "mac": str(endpoint.mac).lower(),
            "name": name,
            "kind": endpoint.kind,
            "category": endpoint.category,
            "switch": endpoint.switch,
            "port": endpoint.port,
            "vlan": endpoint.vlan,
            "ip": str(getattr(endpoint.ip, "ip", endpoint.ip) or "").split("/")[0],
            "previous": before,
        }
        messages.append(_with_suggestion(message, text, endpoint.interface, words))
    _send(messages)


def _neighbors():
    """[(switch, port, mark, name of the neighbor, its port)], with the switches' names in NetBox."""
    from connectors.netdisco import connector

    from .jobs import switch_names

    names = switch_names(connector.topology()["switches"])
    return [
        (names[switch], port, mark, names.get(remote, name), remote_port)
        for switch, port, mark, remote, name, remote_port in connector.neighbors()
        if switch in names
    ]


def neighbors():
    """Once a day per port at most, so that a refused description is not asked for every three minutes."""
    words = onboard.placeholder_descriptions(SETTINGS)
    found = {(switch, port): rest for switch, port, *rest in _neighbors()}
    messages = []
    ports = Interface.objects.filter(device__name__in={switch for switch, _ in found})
    for interface in ports.select_related("device"):
        place = (interface.device.name, interface.name)
        if place not in found:
            continue
        mark, name, remote_port = found[place]
        name = str(name or "").split(".")[0]
        text = descriptions.suggest(mark, name, remote_port if mark == descriptions.SWITCH else "")
        message = _with_suggestion(
            {
                "event": "neighbor",
                "kind": "switch" if mark == descriptions.SWITCH else "access point",
                "name": name,
                "switch": place[0],
                "port": place[1],
            },
            text,
            interface,
            words,
        )
        if message["suggestion"] and cache.add(f"netops-neighbor-{interface.pk}-{text}", 1, DAY):
            messages.append(message)
    _send(messages)
