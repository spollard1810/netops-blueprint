"""NetOps scripts (Customization > Scripts > netops). Who may run which is NetBox permissions (gitops/netbox/access.yml).

  Baseline         write what switches have today into a branch. Once somebody else merged it, changes in NetBox can be pushed
                   to them. Changes no switch.
  Branch preview   inside a branch: for every switch the branch changes, the lines a push would send (from the last
                   observed config; no device login). Run it before merging. Without a branch: what waits to be pushed.
  Plan push        on main, for one switch, many, or what a merged branch changed: the push job reads each live switch with the
                   read-only login and prints the exact lines and one SHA256. Nothing is sent. Links to Push. It takes ports
                   and VLANs, or the chosen blocks of the standard (NTP, SNMP, ...). What somebody changed on a switch by hand
                   is listed and stays (NetOps > Changed on switches).
  Push             on main, privileged accounts only: the push job re-plans, requires the same SHA256, then changes one switch
                   after another: sends only those lines, reads the switch back, saves running to startup.
  Check now        start a job that only reads and show its answer: what an import would do, the tunnels of an SD-WAN router.
  Read a switch now  Netdisco reads what is plugged in where, the backup its configuration: what somebody changed on it by hand
                   shows without waiting for the next round. Changes nothing on it.
  Compare with the network  where NetBox and what Netdisco read disagree; documents reported cables if asked.

  Show port        what the switch says about one port right now. Changes nothing.
  Port action      restart a port, restart what it powers, test its cable; privileged accounts only. No plan: the rules are in
                   the job (docs/actions.md).
  Suggest port descriptions  a branch with a description for every port without one, from what is plugged in.

  New template     make lines of one switch part of the configuration standard: opens a pull request.
  Check templates  how every switch meets the standard, also the one on an unmerged branch; or the values of one switch and
                   the file each one comes from.

  Connect a switch  the SNMP and syslog lines that let the platform read a switch in use, to paste into it (docs/start.md).
  Starting configuration  the whole configuration of a new switch, for its console (docs/new-switch.md).

Plan and Push run the catalog job `intent` in Semaphore (projects NetOps / NetOps write), Read a switch now the job `refresh`;
the history is there too.
Baked into the NetBox image; registered by netops_netbox/migrations.
"""

import os
import time
from urllib.parse import urlencode

import yaml
from core.models import DataFile
from dcim.models import Device, Interface, Site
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
from netops_netbox import compare, events, follow, home, jobs, preview, proposals, sections, semaphore
from netops_netbox.models import EndpointStatusChoices

CONFIG = settings.PLUGINS_CONFIG["netops_netbox"]
SWITCHES = {"platform": ["eos", "ios"]}
COMPARED = {"platform": ["eos", "ios", "nxos"]}  # with the standard; a push knows only SWITCHES
LONGEST = 1500  # seconds; longer than semaphore.run waits (NetBox ends a script after 300 by default)
PATIENCE = 600  # seconds a preview of many switches may keep the forms of others waiting


def _active_branch():
    from netbox_branching.contextvars import active_branch

    return active_branch.get()


def _goes_on(script, result, what):
    """Says so when nobody can tell yet how a task went: it is at work, or Semaphore stopped answering after its start. That is no
    failure, and it may still do what it was asked."""
    where = f"task {result['task']}: {result['url']}"
    if result["status"] == semaphore.UNKNOWN:
        script.log_failure(f"{what} {semaphore.UNKNOWN}. Look at {where} before you try again.")
    elif result["status"] in semaphore.RUNNING:
        script.log_warning(f"{what} is still at work. This form does not wait longer: follow {where}")
    else:
        return False
    return True


def _no_netdisco(script):
    """Says so when there is nothing to ask."""
    if os.getenv("NETDISCO_DSN"):
        return False
    script.log_failure(
        "Netdisco is not part of this installation, so nobody knows what is plugged in where."
    )
    return True


def _by_hand(device):
    """The page with what somebody changed on this switch by hand."""
    return f"{reverse('plugins:netops_netbox:changed_on_switches')}?device={device.pk}"


def _why(result, otherwise):
    """Why a job did not work. It can quote what a switch answered, so it is shown as plain text."""
    said = semaphore.reason(result["output"])
    return compare.typed(said) if said else otherwise


class Baseline(Script):
    class Meta:
        name = "Baseline"
        description = (
            "Write what switches have today into a branch. Once somebody else merged it, changes in NetBox can be "
            "pushed to them. Changes no switch"
        )
        commit_default = True
        scheduling_enabled = False

    device = MultiObjectVar(model=Device, query_params=SWITCHES, label="Switches")

    def run(self, data, commit):
        devices = [device.pk for device in data["device"]]
        if not commit:
            self.log_info("Not committed: nothing was started.")
            return ""
        proposals.Baseline.enqueue(user=self.request.user, devices=devices)
        self.log_success(
            f"A branch with what {len(devices)} switches have is being made. NetBox tells you at the bell when it is ready: "
            "somebody else looks through it and merges it."
        )
        return ""


class BranchPreview(Script):
    class Meta:
        name = "Branch preview"
        description = "Lines a push would send for each switch the active branch changes; without a branch, what waits everywhere"
        job_timeout = LONGEST
        commit_default = False
        scheduling_enabled = False

    device = ObjectVar(
        model=Device,
        required=False,
        query_params=SWITCHES,
        description="Only this switch (default: every switch the active branch changes; without a branch, every one that waits)",
    )

    def run(self, data, commit):
        branch = _active_branch()
        if data.get("device"):
            devices = [data["device"]]
        elif branch is not None:
            devices = preview.devices_changed(branch)
        else:
            devices = follow.awaiting(
                Device.objects.filter(status="active", tags__slug=sections.MANAGED)
            )
        where = f"branch **{branch}**" if branch else "**main**"
        if not devices:
            self.log_info(f"Nothing in {where} waits to be pushed (interfaces, VLANs).")
            return ""
        out, end = [], time.monotonic() + PATIENCE
        for number, device in enumerate(devices):
            if time.monotonic() > end:
                self.log_warning(
                    f"This took {PATIENCE // 60} minutes, and others wait for their forms: {len(devices) - number} of "
                    f"{len(devices)} switches were not looked at, from {device} on. Choose one switch to see it."
                )
                break
            result = preview.preview(device, CONFIG["observed_source"])
            if "error" in result:
                self.log_failure(f"{device}: {compare.typed(result['error'])}", obj=device)
                continue
            for line in result["know"]:
                self.log_warning(f"{device}: {compare.typed(line)}", obj=device)
            if left := result.get("left"):
                self.log_info(
                    f"{device}: {len(left)} changes made on the switch by hand [stay as they are]({_by_hand(device)})",
                    obj=device,
                )
            if result["waiting"]:
                self.log_info(
                    f"{device}: changed in NetBox before, not part of this branch: {', '.join(result['waiting'])}",
                    obj=device,
                )
            if result["older"]:
                self.log_warning(
                    f"{device}: its last backup is from before the last push, so these lines are out of date",
                    obj=device,
                )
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
        description="The ports and VLANs it changed, on every switch of it, or on those chosen above",
    )
    blocks = MultiChoiceVar(
        choices=_offered,
        required=False,
        label="What to push",
        description="Choose nothing for ports and VLANs, or parts of the configuration standard",
    )
    exact = BooleanVar(
        label="Exactly like the standard",
        default=False,
        description="Only for chosen parts: also takes away what a switch has more than the standard. The plan shows every line",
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
        if data["exact"] and not data["blocks"]:
            self.log_failure(
                "Exactly like the standard is only for chosen parts of it: ports and VLANs are never put back."
            )
            return ""
        if data["branch"] and data["blocks"]:
            self.log_failure(
                "A branch changes ports and VLANs: leave What to push empty, or the branch."
            )
            return ""
        devices = {device.name for device in data["device"] or ()}
        if data["branch"]:
            changed = preview.devices_changed(data["branch"])
            managed = Device.objects.filter(
                pk__in=[device.pk for device in changed], tags__slug=sections.MANAGED
            )
            of_branch = set(managed.values_list("name", flat=True))
            devices = devices & of_branch if devices else of_branch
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
        if data["exact"]:
            answers["exact"] = "yes"
        if data["branch"]:
            answers["change"] = str(data["branch"].pk)
        user = self.request.user.username if self.request else "unknown"
        what = names[0] if len(names) == 1 else f"{len(names)} switches"
        self.log_info(f"Planning {what} in Semaphore (project NetOps, template `intent plan`)...")
        result = semaphore.run("NetOps", "intent plan", answers, f"NetBox {user}: plan {what}")
        plan = semaphore.said(result["output"], "Publish the plan and the digest the push must supply")
        if not plan and _goes_on(self, result, f"The plan for {what}"):
            return ""
        if not plan:
            why = _why(result, result["status"])
            self.log_failure(f"Plan failed: {why}; task {result['task']}: {result['url']}")
            return "\n".join(result["output"][-40:])
        rows = {device.name: device for device in Device.objects.filter(name__in=names)}
        for name, why in plan["refused"].items():
            self.log_failure(f"{name}: {compare.typed(why)}", obj=rows[name])
        send = {name: lines for name, lines in plan["switches"].items() if not lines["converged"]}
        for name in plan["switches"].keys() - send.keys():
            self.log_success(f"{name}: nothing to send", obj=rows[name])
        for name, lines in plan["switches"].items():
            for line in lines.get("know", ()):
                self.log_warning(f"{name}: {compare.typed(line)}", obj=rows[name])
            for line in lines.get("look at", ()):
                self.log_info(
                    f"{name}: [stays as it is]({_by_hand(rows[name])}): {compare.typed(line)}",
                    obj=rows[name],
                )
        if plan["refused"]:
            self.log_warning(
                "Nothing can be pushed like this: correct these switches, or leave them out."
            )
        elif send:
            for name, lines in send.items():
                self.log_info(f"{name}: {len(lines['send'])} lines", obj=rows[name])
                for merge in lines.get("approved in NetBox", ()):
                    self.log_info(
                        f"{name}: approved by {compare.typed(merge['by'])} in branch "
                        f"{compare.typed(merge['name'])}: {', '.join(merge['on'])}",
                        obj=rows[name],
                    )
                if window := lines.get("window"):
                    self.log_info(
                        f"{name}: {window['ticket']}, {window['owner']}, "
                        f"{window['start']} to {window['end']}",
                        obj=rows[name],
                    )
                if countdown := lines.get("countdown"):
                    self.log_info(
                        f"{name}: the switch undoes it by itself after {countdown}", obj=rows[name]
                    )
            if closed := [name for name, lines in send.items() if "window" not in lines]:
                self.log_warning(
                    f"Nothing can be sent yet: no change window for {', '.join(closed)} (inventory/intent-windows.yml in "
                    "network/settings). Plan again once it is merged."
                )
            else:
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

    device = ObjectVar(model=Device, query_params=SWITCHES | {"status": ["planned", "staged"]})

    def run(self, data, commit):
        device = data["device"]
        archived = DataFile.objects.filter(
            source__name=CONFIG["observed_source"], path__iexact=f"configs/{device.name}.cfg"
        ).exists()
        tags = set(device.tags.values_list("slug", flat=True))
        if why := sections.not_empty(device.status, tags, archived):
            self.log_failure(
                f"No starting configuration for {device}: {why}. The last configuration of a switch is in the archive "
                "(docs/server.md, Read an archived configuration).",
                obj=device,
            )
            return ""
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
        if lines := sections.example_lines(text):
            self.log_failure(
                "The standard still has values from its examples. Put yours into standards/contexts first "
                f"(docs/new-switch.md): {'; '.join(lines)}"
            )
            return ""
        self.log_info(
            f"Passwords show only their name. With them, on the server: sh setup.sh starting-config {device}",
            obj=device,
        )
        return text


class ConnectSwitch(Script):
    class Meta:
        name = "Connect a switch"
        description = "The SNMP and syslog lines that let the platform read a switch in use, to paste into it. Contacts no switch"
        commit_default = True
        scheduling_enabled = False

    kind = ChoiceVar(choices=tuple(sections.CONNECT.items()), label="Kind of switch")
    what = ChoiceVar(
        choices=(("add", "Connect it"), ("remove", "Take those lines away again")),
        label="What for",
        default="add",
    )
    vrf = StringVar(
        required=False,
        label="VRF",
        description="Where the switch reaches this platform, for example Mgmt-vrf. Empty: the normal routing table",
    )
    server = StringVar(
        required=False,
        label="Address of this platform",
        description="Empty: start.server of the standard (standards/contexts/global.yml)",
    )
    user = StringVar(default=sections.CONNECT_USER, label="SNMPv3 user")

    def run(self, data, commit):
        template = ConfigTemplate.objects.filter(name="Connect a switch").first()
        if template is None:
            self.log_failure("The template is not here yet: sh setup.sh apply on the server.")
            return ""
        standard = ConfigContext.objects.filter(name="Standard - global").first()
        values = (standard.data if standard else None) or {}
        server = data["server"] or (values.get("start") or {}).get("server") or ""
        try:
            parts = sections.connect(
                lambda about: template.render(context=about),
                data["kind"],
                server,
                data["vrf"],
                data["user"],
            )
        except ValueError as problem:
            self.log_failure(
                f"{compare.typed(str(problem))}. Fill in the field, or correct the standard."
            )
            return ""
        if data["what"] == "remove":
            self.log_warning(
                "From then on the platform no longer reads this switch. Save it when it is right."
            )
            return parts["remove"]
        self.log_warning(f"Know before:\n\n{parts['note']}")
        self.log_info(f"First look at what the switch has:\n```\n{parts['look']}```")
        self.log_info(f"After pasting, look at:\n```\n{parts['check']}```\nSave it when it is right.")
        self.log_info(
            "Passwords show only their name. With them, on the server: "
            f"sh setup.sh connect-config {data['kind']}{' ' + data['vrf'] if data['vrf'] else ''}"
        )
        return parts["add"]


# Jobs people start again and again (automation/catalog.yml, project NetOps). None of them changes anything.
CHECKS = {
    "onboard_check": "Import from SolarWinds: what it would do, and every device left out with the reason",
    "onboard_ion_check": "Import from Prisma SD-WAN: the same",
    "onboard_meraki_check": "Import from Meraki: the same",
    "ion_status": "One SD-WAN router: its BGP and VPN state now",
}
OF_ONE_DEVICE = ("ion_status",)


class Check(Script):
    class Meta:
        name = "Check now"
        description = "Start a job that only reads, and see what it says. Changes nothing"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    what = ChoiceVar(choices=tuple(CHECKS.items()), label="What")
    device = ObjectVar(
        model=Device,
        required=False,
        query_params={"platform": ["ion"]},
        label="SD-WAN router",
        description="Only for the check of one router",
    )

    def run(self, data, commit):
        job, device = data["what"], data.get("device")
        if job in OF_ONE_DEVICE and device is None:
            self.log_failure("Choose the router too.")
            return ""
        answers = {"asset": device.name} if job in OF_ONE_DEVICE else {}
        user = self.request.user.username if self.request else "unknown"
        result = semaphore.run("NetOps", job, answers, f"NetBox {user}: {job}", 600)
        if _goes_on(self, result, f"The job {job}"):
            return ""
        found = semaphore.result(result["output"])
        if found is None:
            why = _why(result, f"{result['status']}, see {result['url']}")
            self.log_failure(f"Did not work: {why}")
            return ""
        if result["status"] != "success":
            self.log_warning("Something in this needs a person.")
        return yaml.safe_dump(found, sort_keys=False, allow_unicode=True, width=200)


class RefreshEndpoints(Script):
    class Meta:
        name = "Read a switch now"
        description = "What is plugged in where, and what somebody changed by hand (nothing changes on the switch)"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device)

    def run(self, data, commit):
        device = data["device"]
        user = self.request.user.username if self.request else "unknown"
        if problem := follow.read_now(device):
            self.log_warning(f"Its configuration is not read now: {problem}", obj=device)
        elif not device.tags.filter(slug=sections.MANAGED).exists():
            self.log_info(
                "Its configuration is being read. NetBox does not list what somebody changed on it by hand yet: it has no merged "
                "baseline (form Baseline).",
                obj=device,
            )
        else:
            self.log_info(
                f"Its configuration is being read. What somebody changed on it by hand shows in a minute or two: "
                f"[Changed on switches]({_by_hand(device)})",
                obj=device,
            )
        if _no_netdisco(self):
            return ""
        before = _places(device)
        self.log_info(
            f"Asking Netdisco to read {device} (Semaphore, project NetOps, template `refresh`)..."
        )
        result = semaphore.run(
            "NetOps", "refresh", {"asset": device.name}, f"NetBox {user}: refresh {device.name}", 240
        )
        if _goes_on(self, result, f"Reading {device}"):
            return ""
        if result["status"] != "success":
            self.log_failure(
                f"Refresh failed: {_why(result, result['status'])}; task {result['task']}: {result['url']}"
            )
            return "\n".join(result["output"][-40:])
        jobs.run()
        changes = _differ(before, _places(device))
        self.log_success(f"{device} is up to date: {changes}", obj=device)
        return "\n".join(
            f"{e.port:<28} {e.mac}  {e.status:<8} VLAN {e.vlan or '-':<5} {e.shown_ip or '-'}  {e.shown_hostname}"
            for e in device.netops_endpoints.order_by("interface___name", "mac")
        )


def _places(device):
    """{MAC address: (port, whether it is there)} of what is or was plugged into this switch"""
    rows = device.netops_endpoints.values_list("mac", "port", "status")
    return {mac: (port, status != EndpointStatusChoices.MISSING) for mac, port, status in rows}


def _differ(before, now):
    """What changed between two `_places`, in words."""
    here = {mac for mac, (_, there) in now.items() if there}
    was = {mac for mac, (_, there) in before.items() if there}
    counts = {
        "new": len(here - was),
        "on another port": sum(now[mac][0] != before[mac][0] for mac in here & was),
        "gone": len(was - here),
    }
    return ", ".join(f"{count} {what}" for what, count in counts.items() if count) or "nothing changed"


def _port_job(script, job, port):
    """Run one of the port jobs; the lines it printed, or None after saying why it did not work."""
    user = script.request.user.username if script.request else "unknown"
    result = semaphore.run(
        "NetOps actions",
        job,
        {"asset": port.device.name, "interface": port.name},
        f"NetBox {user}: {job} {port.device.name} {port.name}",
        600,
    )
    if _goes_on(script, result, f"The job {job} for {port.device} {port}"):
        return None
    if result["status"] != "success":
        why = _why(result, f"{result['status']}, see {result['url']}")
        script.log_failure(f"{port}: {why}", obj=port)
        return None
    return result["output"]


class ShowPort(Script):
    class Meta:
        name = "Show port"
        description = "State, errors, MAC addresses, 802.1X, neighbor and (Catalyst) power of one port, read from the switch now"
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
        description = "Restart a port, restart the device it powers, test its cable"
        job_timeout = LONGEST
        commit_default = True
        scheduling_enabled = False

    device = ObjectVar(model=Device, query_params=SWITCHES)
    port = ObjectVar(model=Interface, query_params={"device_id": "$device"})
    action = ChoiceVar(
        choices=(
            ("bounce", "Restart the port: off for 5 seconds"),
            ("poe", "Restart the device: power off for 10 seconds"),
            ("cable", "Test the cable (Catalyst; the link can drop for a moment)"),
        )
    )

    def run(self, data, commit):
        port, action = data["port"], data["action"]
        if not commit:
            self.log_info("Not committed: nothing was started.")
            return ""
        output = _port_job(self, f"port_{action}", port)
        if output is None:
            return ""
        self.log_success(f"{port}: done. It is noted in the port's journal.", obj=port)
        return semaphore.printed(output, "Show the port") if action == "cable" else ""


class SuggestDescriptions(Script):
    class Meta:
        name = "Suggest port descriptions"
        description = (
            "For ports without a description that lead to a camera, an access point or a switch: a branch "
            "to look through. Changes no switch"
        )
        commit_default = True

    site = ObjectVar(model=Site, required=False, description="Only this site (default: all)")

    def run(self, data, commit):
        if _no_netdisco(self):
            return ""
        site = data["site"].pk if data["site"] else None
        found = events.suggestions(site)
        if not found:
            self.log_success(
                "No port without a description where it is clear what is plugged in. Ports of switches without a merged "
                "baseline are not looked at."
            )
            return ""
        if commit:
            proposals.DescribePorts.enqueue(user=self.request.user, site=site)
            self.log_success(
                f"A branch with {min(len(found), proposals.MOST)} descriptions is being made. NetBox tells you at the bell when "
                "it is ready: look through it, and somebody else merges it."
            )
        ports = Interface.objects.filter(pk__in=found).select_related("device")
        return "\n".join(
            f"{port.device.name:<24} {port.name:<28} {found[port.pk]}"
            for port in ports.order_by("device__name", "_name")
        )


class CompareNetwork(Script):
    class Meta:
        name = "Compare with the network"
        description = "Where NetBox and the devices disagree: serial numbers, ports, neighbors. Can document the cables both ends report"
        commit_default = False
        scheduling_enabled = False
        job_timeout = LONGEST

    device = ObjectVar(model=Device, required=False, description="Only this device (default: all)")
    cables = BooleanVar(
        label="Create the suggested cables",
        default=False,
        description="Review them first, then run again with this and Commit changes ticked",
    )
    reviewed = StringVar(
        label="Reviewed cable SHA256",
        required=False,
        description="Copy from the output after reviewing the proposed pairs",
    )

    def run(self, data, commit):
        if _no_netdisco(self):
            return ""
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
            self.log_info(f"Wireless bridge (inferred, never cabled): {line}", obj=device)
        if not any(notes.values()):
            self.log_success("NetBox and the network agree.")
        if create:
            if not cables or data.get("reviewed") != compare.digest(cables):
                self.log_failure("Missing or changed cable preview. Review again; nothing was created.")
                return ""
            compare.connect(cables)
            self.log_success(f"{len(cables)} cables documented")
        elif cables:
            self.log_info(
                f"{len(cables)} cables are reported by both ends and not documented yet; see the output"
            )
        pairs = [f"{a.device} {a.name}  <->  {b.device} {b.name}" for a, b in cables]
        if cables and not create:
            pairs.append(f"Reviewed cable SHA256: {compare.digest(cables)}")
        return "\n".join(pairs)


def _netops(script, job, answers):
    """Run a catalog job and return what it printed; says why when it did not work."""
    user = script.request.user.username if script.request else "unknown"
    result = semaphore.run("NetOps", job, answers, f"NetBox {user}: {job}", 600)
    if _goes_on(script, result, f"The job {job}"):
        return None
    found = semaphore.result(result["output"]) if result["status"] == "success" else None
    if found is None:
        why = _why(result, f"{result['status']}, see {result['url']}")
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
        model=Device, query_params=COMPARED, label="Copy from", description="A switch that has it right"
    )
    lines = StringVar(
        label="Lines that start with",
        regex=r"^[A-Za-z][A-Za-z0-9 ._/-]{1,60}$",
        description="For example: clock timezone",
    )
    block = StringVar(
        label="Name of the template", regex=r"^[a-z][a-z0-9_]{0,30}$", description="For example: clock"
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
        self.log_success(
            f"The {link} is ready. After the merge there and in network/blueprint the comparison has it. Until the next backup of a "
            "switch, within the hour, its comparison misses these lines."
        )
        if found.get("first"):
            self.log_info(
                f"It is the first template for {data['device'].platform}: after the merge also run `sh setup.sh apply` on the server."
            )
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
    device = ObjectVar(
        model=Device,
        required=False,
        query_params=COMPARED,
        label="Values of one switch",
        description="Only show its values, and the file and line each one comes from. Empty: compare all switches",
    )

    def run(self, data, commit):
        device = data.get("device")
        answers = {"branch": data["branch"]} if data["branch"] else {}
        found = _netops(
            self, "template_check", answers | ({"values_of": device.name} if device else {})
        )
        if found is None:
            return ""
        if found.get("note"):
            self.log_info(found["note"])
        if device:
            return "\n".join(found["values"])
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
    exact = StringVar(required=False, regex=r"^yes$", label="Exactly like the standard")
    change = StringVar(required=False, regex=r"^[0-9]{1,9}$", label="Number of the merged branch")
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
                for name in ("switches", "blocks", "passwords", "exact", "change", "approval")
                if data[name]
            },
            f"NetBox {user}: push {what} {data['approval'][:12]}",
            900 if len(names) == 1 else 90,  # many take an hour; nobody needs to wait here
        )
        if _goes_on(self, result, f"The push to {what}"):
            return "\n".join(result["output"][-40:])
        if result["status"] != "success":
            why = _why(result, result["status"])
            self.log_failure(f"Push failed: {why}; task {result['task']}: {result['url']}")
            return "\n".join(result["output"][-40:])
        left = semaphore.unsaved(result["output"])
        for switch in left:
            self.log_warning(f"Not saved: {compare.typed(switch)}")
        saved = "" if left else ", and saved to startup"
        self.log_success(f"{what}: the planned lines are there{saved}; task {result['task']}")
        return ""
