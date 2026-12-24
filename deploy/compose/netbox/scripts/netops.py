"""NetOps scripts (Customization > Scripts > netops). Who may run which is NetBox permissions (gitops/netbox/access.yml).

  Branch preview   inside a branch: for every switch the branch changes, the lines a push would send (from the last
                   observed config; no device login). Run it before merging. Without a branch: where any switch differs
                   from NetBox.
  Plan push        on main, for one switch, many, or all a merged branch changed: the push job reads each live switch with the
                   read-only login and prints the exact lines and one SHA256. Nothing is sent. Links to Push. It takes ports
                   and VLANs, or the chosen blocks of the standard (NTP, SNMP, ...).
  Push             on main, privileged accounts only: the push job re-plans, requires the same SHA256, then changes one switch
                   after another: sends only those lines, reads the switch back, saves running to startup.
  Refresh endpoints  ask Netdisco to read one switch now and show what is plugged in where. Changes nothing on it.
  Compare with the network  where NetBox and what Netdisco read disagree; documents reported cables if asked.

  Show port        what the switch says about one port right now. Changes nothing.
  Port action      describe a port, restart it, restart what it powers, test its cable; privileged accounts only. No plan:
                   the rules are in the job (docs/actions.md).

  New template     make lines of one switch part of the configuration standard: opens a pull request.
  Check templates  how every switch meets the standard, also the one on an unmerged branch.

  Starting configuration  the whole configuration of a new switch, for its console (docs/new-switch.md).

Plan and Push run the catalog job `intent` in Semaphore (projects NetOps / NetOps write), Refresh the job `refresh`;
the history is there too.
Baked into the NetBox image; registered by netops_netbox/migrations.
"""

from urllib.parse import urlencode

from dcim.models import Device, Interface
from django.conf import settings
from django.urls import reverse
from extras.models import ConfigContext, ConfigTemplate
from extras.models import Script as ScriptRow
from extras.scripts import (
    BooleanVar,
    ChoiceVar,
    MultiChoiceVar,
    MultiObjectVar,
    ObjectVar,
    Script,
    StringVar,
)
from netbox_branching.models import Branch
from netops_netbox import compare, home, jobs, preview, sections, semaphore

CONFIG = settings.PLUGINS_CONFIG["netops_netbox"]
SWITCHES = {"platform": ["eos", "ios"]}
LONGEST = 1200  # seconds; longer than semaphore.run waits (NetBox ends a script after 300 by default)


def _active_branch():
    from netbox_branching.contextvars import active_branch

    return active_branch.get()


class BranchPreview(Script):
    class Meta:
        name = "Branch preview"
        description = "Lines a push would send for each switch the active branch changes; without a branch, for every switch"
        commit_default = False
        scheduling_enabled = False

    device = ObjectVar(
        model=Device,
        required=False,
        query_params=SWITCHES,
        description="Only this switch (default: every switch the active branch changes, or every one without a branch)",
    )

    def run(self, data, commit):
        branch = _active_branch()
        if data.get("device"):
            devices = [data["device"]]
        elif branch is not None:
            devices = preview.devices_changed(branch)
        else:
            devices = Device.objects.filter(status="active", tags__slug=sections.MANAGED)
        where = f"branch **{branch}**" if branch else "**main**"
        if not devices:
            self.log_info(f"Nothing in {where} changes a pushed section (interfaces, VLANs).")
            return ""
        out = []
        for device in devices:
            result = preview.preview(device, CONFIG["observed_source"])
            if "error" in result:
                self.log_failure(f"{device}: {result['error']}", obj=device)
                continue
            if not result["send"]:
                self.log_success(f"{device}: nothing to send", obj=device)
                continue
            self.log_warning(
                f"{device}: {len(result['send'].splitlines())} lines (against its last backup; last change there "
                f"{result['observed']:%Y-%m-%d %H:%M} UTC)",
                obj=device,
            )
            out.append(
                f"! {device} ({where}): send\n{result['send']}! {device}: rollback\n{result['rollback']}"
            )
        return "\n".join(out)


def _offered():
    """The blocks of the standard that may be pushed on request (`offer` in standards/platforms/*.yml)."""
    found = {}
    for data in ConfigContext.objects.values_list("data", flat=True):
        standard = data.get("standard") if isinstance(data, dict) else None
        found |= dict.fromkeys((standard or {}).get("offer", []))
    return [(name, name) for name in found]


class PlanPush(Script):
    class Meta:
        name = "Plan push"
        description = "Read the switches and show the exact lines a push would send. Changes nothing"
        job_timeout = LONGEST
        commit_default = False
        scheduling_enabled = False

    device = MultiObjectVar(
        model=Device, required=False, query_params=SWITCHES, label="Switches", description="One or more"
    )
    branch = ObjectVar(
        model=Branch,
        required=False,
        query_params={"status": "merged"},
        label="Or a merged branch",
        description="Every switch whose ports or VLANs it changed",
    )
    blocks = MultiChoiceVar(
        choices=_offered,
        required=False,
        label="What to push",
        description="Choose nothing for ports and VLANs, or parts of the configuration standard",
    )
    first = ObjectVar(
        model=Device,
        required=False,
        query_params=SWITCHES,
        label="Start with",
        description="Of many switches: this one is changed first and watched for a minute before the others follow",
    )
    passwords = BooleanVar(
        label="Send passwords again",
        default=False,
        description="After one was changed in OpenBao: a switch does not show whether it has the new one",
    )

    def run(self, data, commit):
        if _active_branch() is not None:
            self.log_failure("Plan uses merged intent: deactivate the branch (main) and run it again.")
            return ""
        devices = {device.name for device in data["device"] or ()}
        if data["branch"]:
            changed = preview.devices_changed(data["branch"])
            managed = Device.objects.filter(
                pk__in=[device.pk for device in changed], tags__slug=sections.MANAGED
            )
            devices |= set(managed.values_list("name", flat=True))
        if not devices:
            self.log_failure("No switch chosen, or the branch changed none that NetBox pushes to.")
            return ""
        first = {data["first"].name} if data["first"] else set()
        names = [*sorted(devices & first), *sorted(devices - first)]
        answers = {"switches": ",".join(names)}
        if data["blocks"]:
            answers["blocks"] = ",".join(data["blocks"])
        if data["passwords"]:
            answers["passwords"] = "again"
        user = self.request.user.username if self.request else "unknown"
        what = names[0] if len(names) == 1 else f"{len(names)} switches"
        self.log_info(f"Planning {what} in Semaphore (project NetOps, template `intent plan`)...")
        result = semaphore.run("NetOps", "intent plan", answers, f"NetBox {user}: plan {what}")
        plan = semaphore.said(result["output"], "Publish the plan and the digest the push must supply")
        if not plan:
            why = semaphore.reason(result["output"]) or result["status"]
            self.log_failure(f"Plan failed: {why}; task {result['task']}: {result['url']}")
            return "\n".join(result["output"][-40:])
        rows = {device.name: device for device in Device.objects.filter(name__in=names)}
        for name, why in plan["refused"].items():
            self.log_failure(f"{name}: {why}", obj=rows[name])
        send = {name: lines for name, lines in plan["switches"].items() if not lines["converged"]}
        for name in plan["switches"].keys() - send.keys():
            self.log_success(f"{name} already matches NetBox", obj=rows[name])
        if plan["refused"]:
            self.log_warning(
                "Nothing can be pushed like this: correct these switches, or leave them out."
            )
        elif send:
            for name, lines in send.items():
                self.log_info(f"{name}: {len(lines['send'])} lines", obj=rows[name])
            push = ScriptRow.objects.filter(module__file_path="netops.py", name="Push").first()
            url = reverse("extras:script", kwargs={"pk": push.pk})
            query = urlencode(answers | {"approval": plan["sha256"]})
            self.log_warning(
                f"Review the lines below, then [Push to {what}]({url}?{query}) (privileged account)."
            )
        return "\n".join(
            f"! {name}: send\n{_text(lines['send'])}! {name}: rollback\n{_text(lines['rollback'])}"
            for name, lines in send.items()
        )


def _text(lines):
    return "".join(f"{line}\n" for line in lines)


class StartingConfiguration(Script):
    class Meta:
        name = "Starting configuration"
        description = (
            "Everything an empty switch needs, from the standard and what NetBox knows about it"
        )
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device, query_params=SWITCHES)

    def run(self, data, commit):
        device = data["device"]
        if device.primary_ip4 is None:
            self.log_failure(f"Give {device} its management address first (primary IPv4).", obj=device)
            return ""
        if device.primary_ip4.address.prefixlen == 32:
            self.log_failure(
                f"{device.primary_ip4} has no network: enter it with its mask, for example /24.",
                obj=device,
            )
            return ""
        template = ConfigTemplate.objects.filter(name="Starting configuration").first()
        if template is None:
            self.log_failure("The template is not here yet: sh setup.sh apply on the server.")
            return ""
        context = device.get_config_context() | {"device": device, "for_push": True}
        text = template.render(context=context)
        self.log_info(
            f"Passwords show only their name. With them, on the server: sh setup.sh starting-config {device}",
            obj=device,
        )
        return text


class RefreshEndpoints(Script):
    class Meta:
        name = "Refresh endpoints"
        description = (
            "Read one switch now and show what is plugged in where (nothing changes on the switch)"
        )
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device)

    def run(self, data, commit):
        device = data["device"]
        user = self.request.user.username if self.request else "unknown"
        self.log_info(
            f"Asking Netdisco to read {device} (Semaphore, project NetOps, template `refresh`)..."
        )
        result = semaphore.run(
            "NetOps", "refresh", {"asset": device.name}, f"NetBox {user}: refresh {device.name}", 240
        )
        if result["status"] != "success":
            self.log_failure(
                f"Refresh failed ({result['status']}); task {result['task']}: {result['url']}"
            )
            return "\n".join(result["output"][-40:])
        changes = ", ".join(f"{count} {kind}" for kind, count in jobs.run().items() if count)
        self.log_success(f"{device} is up to date: {changes or 'nothing changed'}", obj=device)
        return "\n".join(
            f"{e.port:<28} {e.mac}  {e.status:<8} VLAN {e.vlan or '-':<5} {e.ip or '-'}  {e.hostname}"
            for e in device.netops_endpoints.order_by("interface___name", "mac")
        )


def _port_job(script, job, port, **answers):
    """Run one of the port jobs; the lines it printed, or None after saying why it did not work."""
    user = script.request.user.username if script.request else "unknown"
    result = semaphore.run(
        "NetOps actions",
        job,
        {"asset": port.device.name, "interface": port.name, **answers},
        f"NetBox {user}: {job} {port.device.name} {port.name}",
        600,
    )
    if result["status"] != "success":
        why = semaphore.reason(result["output"]) or f"{result['status']}, see {result['url']}"
        script.log_failure(f"{port}: {why}", obj=port)
        return None
    return result["output"]


class ShowPort(Script):
    class Meta:
        name = "Show port"
        description = "State, errors, MAC addresses, 802.1X, power and neighbor of one port, read from the switch now"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device, query_params=SWITCHES)
    port = ObjectVar(model=Interface, query_params={"device_id": "$device"})

    def run(self, data, commit):
        output = _port_job(self, "port_show", data["port"])
        if output is None:
            return ""
        self.log_success(f"{data['port']} read", obj=data["port"])
        return semaphore.printed(output, "Show the port")


class PortAction(Script):
    class Meta:
        name = "Port action"
        description = "Describe a port, restart it, restart the device it powers, test its cable"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device, query_params=SWITCHES)
    port = ObjectVar(model=Interface, query_params={"device_id": "$device"})
    action = ChoiceVar(
        choices=(
            ("description", "Set the description"),
            ("bounce", "Restart the port: off for 5 seconds"),
            ("poe", "Restart the device: power off for 10 seconds"),
            ("cable", "Test the cable (Catalyst; the link can drop for a moment)"),
        )
    )
    text = StringVar(
        label="Description",
        required=False,
        regex=r"^[!->@-z|~][ ->@-z|~]{0,199}$",
        description="Only for Set the description. Without ? { }",
    )

    def run(self, data, commit):
        port, action = data["port"], data["action"]
        if not commit:
            self.log_info("Not committed: nothing was started.")
            return ""
        if action == "description" and not data["text"]:
            self.log_failure("Which description?")
            return ""
        answers = {"text": data["text"]} if action == "description" else {}
        output = _port_job(self, f"port_{action}", port, **answers)
        if output is None:
            return ""
        self.log_success(f"{port}: done. It is noted in the port's journal.", obj=port)
        return semaphore.printed(output, "Show the port") if action == "cable" else ""


class CompareNetwork(Script):
    class Meta:
        name = "Compare with the network"
        description = "Where NetBox and the devices disagree: serial numbers, ports, neighbors. Can document the cables they report"
        commit_default = False
        scheduling_enabled = False
        job_timeout = LONGEST

    device = ObjectVar(model=Device, required=False, description="Only this device (default: all)")
    cables = BooleanVar(
        label="Create the suggested cables",
        default=False,
        description="Review them first, then run again with this and Commit changes ticked",
    )

    def run(self, data, commit):
        user = self.request.user if self.request else None
        create = commit and data["cables"]
        if create and not (user and user.has_perm("dcim.add_cable")):
            self.log_failure(
                "You may not create cables; a privileged account can. Nothing was changed."
            )
            return ""
        notes, cables = compare.run(data.get("device"))
        for device, lines in sorted(notes.items(), key=lambda item: str(item[0] or "")):
            for line in lines:
                self.log_warning(line, obj=device)
        for device, line in compare.wireless(data.get("device")):
            self.log_info(f"Wireless bridge: {line}", obj=device)
        if not any(notes.values()):
            self.log_success("NetBox and the network agree.")
        if create:
            compare.connect(cables)
            self.log_success(f"{len(cables)} cables documented")
        elif cables:
            self.log_info(
                f"{len(cables)} cables are reported by the devices and not documented yet; see the output"
            )
        return "\n".join(f"{a.device} {a.name}  <->  {b.device} {b.name}" for a, b in cables)


def _netops(script, job, answers):
    """Run a catalog job and return what it printed; says why when it did not work."""
    user = script.request.user.username if script.request else "unknown"
    result = semaphore.run("NetOps", job, answers, f"NetBox {user}: {job}", 600)
    found = semaphore.result(result["output"]) if result["status"] == "success" else None
    if found is None:
        why = semaphore.reason(result["output"]) or f"{result['status']}, see {result['url']}"
        script.log_failure(f"Did not work: {why}")
    return found


def _blocks(script, blocks):
    """Log each block of the standard and return its differing lines as text."""
    lines = []
    for name, block in blocks.items():
        said = f"{name}: {block['same']} switches meet it, {block['different']} do not"
        (script.log_warning if block["different"] else script.log_success)(said)
        for line, switches in block["lines"].items():
            lines.append(f"{name:<18} {line}\n{'':<18}   {', '.join(switches)}")
    return "\n".join(lines)


class NewTemplate(Script):
    class Meta:
        name = "New template"
        description = (
            "Make lines of one switch part of the standard. Opens a proposal; changes no switch"
        )
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(
        model=Device, query_params=SWITCHES, label="Copy from", description="A switch that has it right"
    )
    lines = StringVar(
        label="Lines that start with",
        regex=r"^[A-Za-z][A-Za-z0-9 ._/-]{1,60}$",
        description="For example: ntp server",
    )
    block = StringVar(
        label="Name of the template", regex=r"^[a-z][a-z0-9_]{0,30}$", description="For example: ntp"
    )
    rule = ChoiceVar(
        choices=(
            ("same", "Every switch must have these lines"),
            ("absent", "No switch may have lines that start like this"),
        )
    )

    def run(self, data, commit):
        found = _netops(
            self,
            "template",
            {
                "asset": data["device"].name,
                "starts": data["lines"].strip(),
                "block": data["block"],
                "rule": data["rule"],
            },
        )
        if found is None:
            return ""
        gitea = home.app_url(self.request.META["HTTP_HOST"], "gitea")
        page = found["link"] or f"{gitea}/network/settings/pulls/{found['proposal']}"
        link = f"[proposal {found['proposal']}]({page})"
        self.log_success(f"The {link} is ready. It takes effect when somebody merges it.")
        text = _blocks(self, {data["block"]: found["switches"]})
        return "\n".join(["Template", *found["template"], "", "Switches that differ", text])


class CheckTemplates(Script):
    class Meta:
        name = "Check templates"
        description = "How every switch meets the standard, from the last backups. Changes nothing"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    branch = StringVar(
        required=False,
        regex=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$",
        description="Try a proposal before it is merged: its branch name. Empty: the standard as it is",
    )

    def run(self, data, commit):
        found = _netops(self, "template_check", {"branch": data["branch"]} if data["branch"] else {})
        if found is None:
            return ""
        self.log_info(f"{found['in_standard']} of {found['switches']} switches meet the whole standard")
        if found["not_read_yet"]:
            self.log_info(f"no backup yet: {', '.join(found['not_read_yet'])}")
        text = _blocks(self, found["blocks"])
        for platform, share in found["covered"].items():
            self.log_info(f"{platform}: templates cover {share}% of the lines; the rest is left alone")
        rows = [
            f"{row['platform']:<6} {row['starts']:<40} {row['switches']:>5} {row['lines']:>7}"
            for row in found["not_covered"]
        ]
        head = f"{'':<6} {'Lines no template covers, most common first':<40} switches  lines"
        return "\n".join([text, "", head, *rows])


class Push(Script):
    class Meta:
        name = "Push"
        description = "Send the planned lines, verify, save to startup (privileged accounts). Start it from Plan push"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    switches = StringVar(regex=r"^[a-z0-9_,-]+$", description="Plan push fills in this form")
    blocks = StringVar(required=False, regex=r"^[a-z0-9_,]+$", label="What to push")
    passwords = StringVar(required=False, regex=r"^again$", label="Send passwords again")
    approval = StringVar(
        label="Plan SHA256",
        regex=r"^[0-9a-f]{64}$",
        description="The push refuses if a switch or NetBox changed since the plan",
    )

    def run(self, data, commit):
        if _active_branch() is not None:
            self.log_failure(
                "Push sends merged intent only: deactivate the branch (main) and run it again."
            )
            return ""
        if not commit:
            self.log_info("Not committed: nothing was started. Tick Commit changes to push.")
            return ""
        names = data["switches"].split(",")
        what = names[0] if len(names) == 1 else f"{len(names)} switches"
        user = self.request.user.username if self.request else "unknown"
        self.log_info(f"Pushing to {what} in Semaphore (project NetOps write, template `intent`)...")
        result = semaphore.run(
            "NetOps write",
            "intent",
            {
                name: data[name]
                for name in ("switches", "blocks", "passwords", "approval")
                if data[name]
            },
            f"NetBox {user}: push {what} {data['approval'][:12]}",
            900 if len(names) == 1 else 90,  # many take an hour; nobody needs to wait here
        )
        if result["status"] == "running":
            self.log_warning(
                f"The push to {what} is at work, one switch after another. Follow task {result['task']}: {result['url']}"
            )
            return "\n".join(result["output"][-40:])
        if result["status"] != "success":
            why = semaphore.reason(result["output"]) or result["status"]
            self.log_failure(f"Push failed: {why}; task {result['task']}: {result['url']}")
            return "\n".join(result["output"][-40:])
        self.log_success(f"{what}: as NetBox says, and saved to startup; task {result['task']}")
        return ""
