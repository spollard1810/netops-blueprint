"""Camera registry checks, recorder (NVR) inventory and the camera projection into NetBox."""

from pathlib import Path

from connectors.netdisco import connector as netdisco
from netops_inventory import cameras, connectivity, registry
from netops_inventory.endpoints import SHARED

from .. import camera_sync, change, netbox, recorders
from . import emit

NAMES = ("cameras", "nvr-check", "camera-preflight", "camera-sync", "camera-http", "nvr-pull")


def register(job):
    job("cameras", sample=True).add_argument("registry", type=Path)
    job("nvr-check").add_argument("registry", type=Path)
    for operation in ("camera-preflight", "camera-sync"):
        cmd = job(operation, write=operation == "camera-sync")
        cmd.add_argument("registry", type=Path)
        cmd.add_argument("recorder")
    cmd = job("camera-http")
    cmd.add_argument("registry", type=Path)
    cmd.add_argument("annotation")
    cmd = job("nvr-pull")
    cmd.add_argument("registry", type=Path)
    cmd.add_argument("recorder")


def run(args, devices, device):
    match args.cmd:
        case "camera-http":
            emit(connectivity.diagnostic(devices, args.registry, args.annotation))
        case "camera-preflight":
            report = camera_sync.preflight(
                netbox.NetBox(), devices, registry.read(args.registry, devices), args.recorder
            )
            emit(report)
            if report["blocked"]:
                return 2
        case "camera-sync":
            api = netbox.NetBox()
            data = camera_sync.plan(api, devices, registry.read(args.registry, devices), args.recorder)
            document = {"url": api.url, **data}
            if args.approve:
                camera_sync.publish(api, document, args.approve)
                emit({k: len(v) for k, v in data.items() if isinstance(v, list)})
            else:
                if data.get("missing"):
                    emit({"blocked": True, "missing": data["missing"]})
                    return 2
                emit({"plan": document, "sha256": change.digest(document)})
        case "nvr-check":
            report = recorders.verify(registry.read(args.registry, devices)["recorders"])
            emit(report)
            if report["conflicts"]:
                return 2
        case "nvr-pull":
            emit(cameras.pull(args.registry, args.recorder))
        case "cameras":
            rows = cameras.report(devices, args.registry, args.sample, netdisco)
            emit(rows)
            # A camera behind a small switch is where it belongs: nothing to look at.
            if any(set(r["issues"]) - {SHARED} for r in rows):
                return 2
    return 0
