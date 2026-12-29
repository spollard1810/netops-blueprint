"""Tell the flows in Node-RED (docs/flows.md) what happened to endpoints, as webhooks. Off while FLOWS_URL is empty.

  new, moved, missing   from the endpoint sync, in the run that noticed it
  neighbor              a port leads to an access point or another switch and its description does not say so

Each message has the port's description and, when it has none, a `suggestion`. A flow cannot write it: descriptions come from
NetBox, where the script Suggest port descriptions puts them all into one branch (`suggestions`, proposals.py).
Nothing is kept for later: when Node-RED is down, the endpoint messages of that moment are lost, one warning counts them,
and the endpoints are still right. A message that may have arrived is never sent again.
"""

import json
import logging
import os
import socket
import urllib.request
from collections import Counter
from http.client import HTTPException
from urllib.error import HTTPError

from dcim.models import Interface
from django.core.cache import cache

from netops_inventory import descriptions, onboard

from . import follow, sections
from .models import READ, Endpoint, EndpointStatusChoices

SETTINGS = "/srv/settings/onboarding.yml"
LIMIT = 200  # messages per run; more is an outage or a new site, nothing to act on one by one
DAY = 24 * 3600
RETRY = 3600  # a neighbor message that certainly did not arrive is due again after this
log = logging.getLogger("netops.events")


class _Stay(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: following it would hand the token to another address."""

    def redirect_request(self, *args):
        return None


_open = urllib.request.build_opener(_Stay).open


def on():
    return bool(os.getenv("FLOWS_URL"))


def _send(messages):
    """Post each message once and stop at the first failure. Return from which one on they certainly did not arrive.

    One warning tells the counts and the kind of failure, never what came back: that may repeat the token that was sent.
    """
    if len(messages) > LIMIT:
        log.warning("%s messages for the flows in one run; only %s are sent", len(messages), LIMIT)
    for number, message in enumerate(messages[:LIMIT]):
        try:
            request = urllib.request.Request(
                os.environ["FLOWS_URL"],
                method="POST",
                data=json.dumps(message).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {os.environ['FLOWS_TOKEN']}",
                },
            )
            _open(request, timeout=5).close()
        except (OSError, HTTPException, ValueError) as problem:
            status = problem.code if isinstance(problem, HTTPError) else None
            # Not sent at all, or turned away before any flow saw it.
            refused = (
                isinstance(problem, ValueError)
                or status in (401, 404)
                or isinstance(
                    getattr(problem, "reason", None), (ConnectionRefusedError, socket.gaierror)
                )
            )
            lost = number if refused else number + 1
            log.warning(
                "Node-RED failed (%s): of %d messages %d delivered, %d unknown, %d not delivered",
                status or type(problem).__name__,
                len(messages),
                number,
                lost - number,
                len(messages) - lost,
            )
            return lost
    return min(len(messages), LIMIT)


def _with_suggestion(message, text, interface, words):
    """`text`: what the port should be called."""
    now = interface.description if interface else ""
    fits = text and now != text and descriptions.replaceable(now, words)
    return message | {"description": now, "suggestion": text if fits else None}


def _name(endpoint):
    """What it is called. A value that is only the last known one is left out: somebody may act on it."""
    return endpoint.asset.name if endpoint.asset else endpoint.fresh("hostname").split(".")[0]


def _text(endpoint):
    """The description its port could have."""
    return descriptions.suggest(
        descriptions.mark(endpoint.kind, endpoint.fresh("category")), _name(endpoint)
    )


def endpoints(happened):
    """`happened`: [(event, Endpoint, {"switch", "port"} from before or None)]"""
    words = onboard.placeholder_descriptions(SETTINGS)
    names = {endpoint.switch for _, endpoint, _ in happened}
    active = Endpoint.objects.filter(switch__in=names).exclude(status=EndpointStatusChoices.MISSING)
    crowd = Counter(active.values_list("switch", "port"))
    shared = {(switch, port) for switch, port, *_ in _neighbors()}
    messages = []
    for event, endpoint, before in happened:
        ip = endpoint.fresh("ip")
        place = (endpoint.switch, endpoint.port)
        # Behind a phone, a small switch or an access point several devices share a port: none of them names it.
        alone = event != "missing" and crowd[place] == 1 and place not in shared
        message = {
            "event": event,
            "mac": str(endpoint.mac).lower(),
            "name": _name(endpoint),
            "kind": endpoint.kind,
            "category": endpoint.fresh("category"),
            "switch": endpoint.switch,
            "port": endpoint.port,
            "vlan": endpoint.vlan,
            "ip": str(getattr(ip, "ip", ip) or "").split("/")[0],
            "previous": before,
        }
        text = _text(endpoint) if alone else None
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


def _link_text(mark, name, remote_port):
    """The description of a port that leads to a switch or an access point."""
    name = str(name or "").split(".")[0]
    return descriptions.suggest(mark, name, remote_port if mark == descriptions.SWITCH else "")


def _named(places):
    """At least the ports `places` names, [(switch, port)], with no more of each than is needed: a large network has tens of
    thousands, and all of every switch, each with a copy of its switch, are more than the worker has memory for."""
    switches, ports = {switch for switch, _ in places}, {port for _, port in places}
    named = Interface.objects.filter(device__name__in=switches, name__in=ports)
    return named.select_related("device").only("name", "description", "device__name")


def suggestions(site=None):
    """{primary key: description} for ports NetBox pushes to that have none, where it is clear what is plugged in: a camera, an
    access point or another switch. Other devices come and go. `site`: primary key; without it every site."""
    words = onboard.placeholder_descriptions(SETTINGS)
    texts = {}  # {(switch, port): what could be there}
    for switch, port, *neighbor in _neighbors():
        texts.setdefault((switch, port), set()).add(_link_text(*neighbor))
    seen = Endpoint.objects.exclude(status=EndpointStatusChoices.MISSING)
    crowd = Counter(seen.values_list("switch", "port"))
    active = seen.filter(status=EndpointStatusChoices.ACTIVE).select_related("asset")
    for endpoint in active.iterator() if cache.get(READ) else ():
        place, text = (endpoint.switch, endpoint.port), _text(endpoint)
        if text and not text.startswith(descriptions.DEVICE) and crowd[place] == 1:
            texts.setdefault(place, set()).add(text)
    ports = _named(texts).filter(device__tags__slug=sections.MANAGED)
    if site is not None:
        ports = ports.filter(device__site=site)
    # What somebody typed on the switch comes first: NetBox does not have it yet (NetOps > Changed on switches).
    by_hand = {
        (row.device_id, note["on"].removeprefix("interface "))
        for row in follow.changed(ports.values("device"))
        for note in row.differences
    }
    found = {}
    for port in ports.iterator():
        could = texts.get((port.device.name, port.name), set())
        text = next(iter(could)) if len(could) == 1 else None
        if (
            text
            and text != port.description
            and descriptions.replaceable(port.description, words)
            and (port.device_id, port.name) not in by_hand
        ):
            found[port.pk] = text
    return found


def neighbors():
    """Once a day per port at most, so that a refused description is not asked for every three minutes."""
    words = onboard.placeholder_descriptions(SETTINGS)
    found = {(switch, port): rest for switch, port, *rest in _neighbors()}
    messages, claims = [], []
    for interface in _named(found).iterator():
        place = (interface.device.name, interface.name)
        if place not in found:
            continue
        mark, name, remote_port = found[place]
        text = _link_text(mark, name, remote_port)
        message = _with_suggestion(
            {
                "event": "neighbor",
                "kind": "switch" if mark == descriptions.SWITCH else "access point",
                "name": str(name or "").split(".")[0],
                "switch": place[0],
                "port": place[1],
            },
            text,
            interface,
            words,
        )
        claim = f"netops-neighbor-{interface.pk}-{text}"
        if message["suggestion"] and cache.add(claim, 1, DAY):
            messages.append(message)
            claims.append(claim)
    for claim in claims[_send(messages) :]:
        cache.set(claim, 1, RETRY)
