"""Neighbors and MAC history from Netdisco, reviewed cables and site diagrams in NetBox."""

import time
from pathlib import Path

import yaml

from netops_inventory import netdisco, source
from netops_inventory.model import load

from .. import netbox, site_map, topology
from . import emit, reviewed

NAMES = ("site-source", "site-image", "mac", "neighbors", "diagram", "cables")


def register(job):
    job("site-source").add_argument("directory", type=Path)
    job("site-image", write=True).add_argument("directory", type=Path)
    cmd = job("mac", sample=True)
    cmd.add_argument("value")
    cmd.add_argument("--watch", action="store_true")
    job("neighbors", sample=True).add_argument("--site")
    cmd = job("diagram")
    cmd.add_argument("links", type=Path)
    cmd.add_argument("layout", type=Path)
    job("cables", write=True).add_argument("links", type=Path)


def run(args, devices, device):
    match args.cmd:
        case "site-source":
            print(site_map.render(devices, args.directory), end="")
        case "site-image":
            emit(site_map.publish(netbox.NetBox(), devices, args.directory, args.approve))
        case "mac":
            while True:
                emit(netdisco.history(args.value, devices, args.sample))
                if not args.watch:
                    break
                time.sleep(15)
        case "neighbors":
            scope = [d for d in devices if not args.site or d.site == args.site]
            if not scope:
                raise ValueError("unknown site")
            print(yaml.safe_dump(netdisco.neighbors(scope, args.sample), sort_keys=False), end="")
        case "diagram":
            print(topology.diagram(devices, load(args.links), load(args.layout)))
        case "cables":
            links = load(args.links)
            plan = {
                "links": links,
                "url": source.endpoint("NETBOX_URL"),
                "actions": topology.cables(devices, links),
            }
            if reviewed(args, plan):
                emit(topology.cables(devices, links, apply=True, expected=plan["actions"]))
    return 0
