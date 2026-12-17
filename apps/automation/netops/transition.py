"""Non-destructive maintenance proposals. Only the disposable simulator consumes these plans."""

import re

from netops_inventory.model import Facts

from . import catalog, change


def plan(state, request, analysis, devices, library):
    action = request["action"]
    ticket = request["ticket"]
    if not re.fullmatch(r"CHG-[0-9]+", ticket):
        raise ValueError("missing change ticket")
    site = {d.name: d for d in devices if d.site == analysis["site"]}
    assets = state["assets"]
    if assets.keys() != site.keys() or any(
        (assets[name]["node_id"], assets[name]["address"], assets[name]["model"])
        != (d.source_id, d.address, d.model)
        for name, d in site.items()
    ):
        raise ValueError("identity conflict")
    result = {
        "before": change.digest(state),
        "action": action,
        "ticket": ticket,
        "site": analysis["site"],
    }
    if action == "dependencies":
        if set(request) != {"ticket", "action"}:
            raise ValueError("unexpected fields")
        parents = analysis["dependencies"]
        if any(parents.get(k) != v for k, v in state["parents"].items()):
            raise ValueError("review existing dependency conflict")
        add = {
            child: parent
            for child, parent in parents.items()
            if child not in state["parents"] and assets[child]["active"] and assets[parent]["active"]
        }
        return result | {"add": add}
    if action not in ("replace", "retire"):
        raise ValueError("unsupported transition")
    keys = {"ticket", "asset", "action", "serial", "backup_revision", "reviewed_impact"}
    if action == "replace":
        keys.update({"replacement", "version"})
    if set(request) != keys or not re.fullmatch(r"[0-9a-f]{40}", request["backup_revision"]):
        raise ValueError("require a pinned final backup")
    name = request["asset"]
    if name != analysis["target"] or request["reviewed_impact"] != change.digest(analysis):
        raise ValueError("review current change impact")
    current = assets[name]
    if not current["active"] or current["serial"] != request["serial"]:
        raise ValueError("retired or mismatched serial")
    if action == "retire":
        if (
            len(analysis["lost_path"]) > 1
            or analysis["at_risk"]
            or analysis["unresolved_site_endpoints"]
            or analysis["alternate_path"]
            or name in state["parents"].values()
        ):
            raise ValueError("migrate dependents before retirement")
    else:
        replacement = request["replacement"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,63}", replacement):
            raise ValueError("invalid replacement serial")
        if any(a["serial"] == replacement for a in assets.values()) or any(
            h.get("serial") == replacement for h in state["history"]
        ):
            raise ValueError("serial already used")
        catalog.definition(
            library, site[name], Facts(site[name].model, replacement, request["version"])
        )
    return result | request | {"prior": current}
