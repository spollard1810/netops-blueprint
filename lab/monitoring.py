"""Lab-only control plane. These operations are deliberately NOT Orion verbs."""

from copy import deepcopy

from netops.change import authorize, digest


class Monitoring:
    def __init__(self, assets):
        self.assets = deepcopy(assets)
        self.parents = {}
        self.history = []
        self.receipts = {}

    def snapshot(self):
        return {"assets": self.assets, "parents": self.parents, "history": self.history}

    def dispatch(self, action, body):
        if action == "Snapshot":
            return self.snapshot()
        if action == "Alerts":
            down = set(body["down"])
            if not down <= self.assets.keys():
                raise ValueError("unknown node")
            visible = {n for n in down if self.assets[n]["active"]}
            suppressed = {n for n in visible if self.parents.get(n) in visible}
            return {"notify": sorted(visible - suppressed), "suppressed": sorted(suppressed)}
        if action != "Commit":
            raise ValueError("unknown simulation action")
        proposal = body["plan"]
        authorize(proposal, body["approval"])
        ticket = proposal["ticket"]
        if ticket in self.receipts:
            if self.receipts[ticket] != body["approval"]:
                raise ValueError("ticket already used")
            return {"status": "replayed", "events": len(self.history)}
        if proposal["before"] != digest(self.snapshot()):
            raise ValueError("state changed since review")
        kind = proposal["action"]
        if kind == "dependencies":
            for child, parent in proposal["add"].items():
                if child in self.parents or not all(self.assets[n]["active"] for n in (child, parent)):
                    raise ValueError("conflicting or inactive dependency")
            self.parents.update(proposal["add"])
        else:
            name = proposal["asset"]
            old = self.assets[name]
            if not old["active"] or old["serial"] != proposal["serial"]:
                raise ValueError("identity changed")
            if kind == "replace":
                new = proposal["replacement"]
                if any(a["serial"] == new for a in self.assets.values()) or any(
                    h.get("serial") == new for h in self.history
                ):
                    raise ValueError("serial already used")
                self.assets[name] = dict(old, serial=new, version=proposal["version"])
            elif kind == "retire":
                if name in self.parents.values():
                    raise ValueError("migrate dependents first")
                self.assets[name] = dict(old, active=False)
                self.parents.pop(name, None)
            else:
                raise ValueError("unrecognized lifecycle action")
        self.history.append(proposal)
        self.receipts[ticket] = body["approval"]
        return {"status": "recorded", "events": len(self.history)}
