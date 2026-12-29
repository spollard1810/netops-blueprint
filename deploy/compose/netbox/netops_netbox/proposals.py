"""Branches NetBox makes for a person: the baseline of a switch, what somebody changed on switches since, and port descriptions.

A branch is made in the name of whoever asked for it, so somebody else merges it, like every other (approval.py). No switch is
touched by it. Jobs, because each branch gets a copy of NetBox's tables first; they are listed under Operations > Jobs.
"""

import json
import time
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from core.exceptions import JobFailed
from core.models import Job, ObjectType
from dcim.models import Device, Interface
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import router, transaction
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from extras.models import JournalEntry, Tag
from ipam.models import VLAN
from netbox.context_managers import event_tracking
from netbox.jobs import JobRunner
from netbox.plugins import get_plugin_config
from utilities.exceptions import AbortRequest

from . import events, follow, preview, sections
from .compare import typed
from .models import SwitchPorts

SWITCH, NETBOX = "switch", "netbox"  # whose value somebody chose
BY_HAND = ("switch", "both")  # states of a difference that somebody made on the switch
DESCRIPTIONS = "Port descriptions"
MOST = 500  # ports in one branch with descriptions: what a person can still look through
RECENT = timedelta(days=2)  # a baseline needs a backup this new; they come at least once a day
UNUSED = 20  # VLANs a trunk allows and nobody has. NetBox would need each of them, and `allowed vlan 2-4094` is no plan


def by_head(notes, states=BY_HAND):
    """{first line of a port or VLAN: its differences}"""
    found = {}
    for note in notes:
        if note["state"] in states:
            found.setdefault(note["on"], []).append(note)
    return found


def shown(notes):
    """Names what somebody saw: when that changed since, the button they pressed does nothing."""
    values = [[note["state"], note["switch"], note["netbox"]] for note in notes]
    return sha256(json.dumps(values).encode()).hexdigest()[:16]


def waiting(devices, branches):
    """{(device's primary key, first line): the one of these branches that takes it over already}"""
    from netbox_branching.choices import BranchStatusChoices

    found = {}
    for branch in branches.filter(tags__slug=sections.FOUND, status__in=BranchStatusChoices.WORKING):
        for device in set(devices) & set(preview.devices_changed(branch)):
            found |= {(device.pk, head): branch for head in preview.heads(branch, device)}
    return found


def _source():
    return settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]


def _found_tag():
    """gitops/netbox/tags.yml has it; without that step it is made here."""
    return Tag.objects.get_or_create(slug=sections.FOUND, defaults={"name": sections.FOUND})[0]


def _request(user, branch=None):
    """What NetBox records changes with. With the branch they are made in, so that a webhook does not take them for main's."""
    request = RequestFactory().get(reverse("home"))
    request.id, request.user, request.active_branch = uuid4(), user, branch
    if branch:
        request.COOKIES["active_branch"] = branch.schema_id
    return request


@contextmanager
def _together():
    """All or nothing, in the active branch and in the list of its changes, which NetBox keeps outside of it."""
    with transaction.atomic(using=router.db_for_write(Interface)), transaction.atomic():
        yield


def _refused(step):
    """Do one step inside the branch. Returns why NetBox did not take it; then nothing of it is left."""
    try:
        with _together():
            step()
    except (ValidationError, AbortRequest) as why:
        return "; ".join(getattr(why, "messages", None) or [str(why)])
    return ""


def _save(user, item):
    """As in NetBox's own forms: only what this person may change, before it and after it."""
    action = "change" if item.pk else "add"
    allowed = type(item).objects.restrict(user, action)
    if may := not item.pk or allowed.filter(pk=item.pk).exists():
        item.full_clean()
        item.save()
    if not may or not allowed.filter(pk=item.pk).exists():
        raise ValidationError(f"you may not {action} this {item._meta.verbose_name} in NetBox")


@contextmanager
def _provisions(job, branch):
    """NetBox Branching looks for a job of this name on a branch that is being made. Without one it calls the branch stuck, and
    offers everybody to give it up."""
    from netbox_branching.jobs import ProvisionBranchJob

    row, kind = Job.objects.filter(pk=job.pk), ObjectType.objects.get_for_model(branch)
    row.update(name=ProvisionBranchJob.name, object_type=kind, object_id=branch.pk)
    try:
        yield
    finally:
        # Also because NetBox deletes a branch together with its jobs.
        row.update(name=job.name, object_type=None, object_id=None)


def clear(job):
    """A job that was cut off (worker.py) may leave the branch it was making (`propose`), with nothing in it: nobody can merge that,
    so it goes."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch, ChangeDiff

    if job.user is None:
        return
    made = rf" [0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} #{job.pk}$"
    for branch in Branch.objects.filter(owner=job.user, comments="", name__regex=made):
        if ChangeDiff.objects.filter(branch=branch).exists():
            continue
        Job.objects.filter(pk=job.pk).update(object_type=None, object_id=None)
        branch.recover()
        if branch.status in (
            BranchStatusChoices.NEW,
            BranchStatusChoices.READY,
            BranchStatusChoices.FAILED,
        ):
            with event_tracking(_request(job.user)):
                branch.delete()


def bring_along(patience=900):
    """After an upgrade NetBox lets nobody use an open branch until its tables were changed like those of main. Do that for all of
    them, by the worker, and return [(branch, its status)] of those that are not ready `patience` seconds later."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.jobs import MigrateBranchJob
    from netbox_branching.models import Branch

    old = list(Branch.objects.filter(status=BranchStatusChoices.PENDING_MIGRATIONS))
    for branch in old:
        MigrateBranchJob.enqueue(instance=branch)
    left = Branch.objects.filter(pk__in=[branch.pk for branch in old]).exclude(
        status=BranchStatusChoices.READY
    )
    until = time.monotonic() + patience
    while left.exclude(status=BranchStatusChoices.FAILED).exists() and time.monotonic() < until:
        time.sleep(2)
    return [(str(branch), branch.get_status_display()) for branch in left.order_by("pk")]


def propose(job, name, description, write, tags=()):
    """The branch with what `write()` changes in it, or None when that is nothing. `write` returns lines for whoever reviews
    it. The branch belongs to the person who started the job."""
    from netbox_branching.models import Branch, ChangeDiff
    from netbox_branching.utilities import activate_branch

    branch = Branch(
        name=f"{name} {timezone.localtime():%Y-%m-%d} #{job.pk}",
        owner=job.user,
        description=description[:200],
    )
    lines = []
    with event_tracking(_request(job.user)):
        branch.full_clean()
        branch.save(provision=False)
        branch.tags.add(*tags)
    try:
        with _provisions(job, branch):
            branch.provision(user=job.user)
        branch.refresh_from_db()
        with activate_branch(branch), event_tracking(_request(job.user, branch)), _together():
            lines = write()
        if lines and not ChangeDiff.objects.filter(branch=branch).exists():
            job.logger.info("NetBox says so already.")
            lines = []
    finally:
        with event_tracking(_request(job.user)):
            branch.refresh_from_db()
            if lines:
                branch.snapshot()
                branch.comments = "\n".join(f"- {line}" for line in lines)
                branch.save()
            else:
                branch.delete()
    if not lines:
        return None
    job.object = branch
    job.save(update_fields=["object_type", "object_id"])  # NetBox itself saves only how the job went
    return branch


class _MakesBranch(JobRunner):
    @classmethod
    def enqueue(cls, *args, **kwargs):
        # As long as Branching gives its own jobs.
        kwargs.setdefault("job_timeout", get_plugin_config("netbox_branching", "job_timeout"))
        return super().enqueue(*args, **kwargs)


def _makes(site, vid):
    """Another branch, not merged yet, that makes this VLAN of the site: with both the site would have it twice."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.contextvars import active_branch
    from netbox_branching.models import ChangeDiff

    diffs = ChangeDiff.objects.filter(
        branch__status__in=BranchStatusChoices.WORKING,
        object_type__app_label="ipam",
        object_type__model="vlan",
        action="create",
        modified__site=site,
        modified__vid=vid,
    )
    diff = diffs.exclude(branch=active_branch.get()).select_related("branch").first()
    return diff.branch if diff else None


class _Vlans:
    """The VLANs of a site inside the branch. One that is missing is made when a switch turns out to have it."""

    def __init__(self, user):
        self.user = user
        self.named = {}  # {(site's primary key, VLAN): the name this branch gives it}
        self.renamed = set()  # VLANs that got another name because of the switch `of` was called for

    def of(self, device, names):
        """From now on for `device`; `names`: {VLAN: its name on the switch}"""
        self.device, self.names, self.renamed = device, names, set()
        self.read()
        return self

    def read(self):
        """What the site has now; again after a step was undone."""
        site = self.device.site_id
        self.known = {vlan.vid: vlan for vlan in VLAN.objects.filter(site=site).order_by("-pk")}
        for vid in [vid for place, vid in self.named if place == site]:
            if vid not in self.known or self.known[vid].name != self.named[site, vid]:
                del self.named[site, vid]

    def get(self, vid):
        if vid not in self.known:
            if other := _makes(self.device.site_id, vid):
                raise ValidationError(
                    f"the branch {other} makes VLAN {vid} for this site already: accept this after its merge"
                )
            name = self.names.get(vid) or ("default" if vid == 1 else f"VLAN{vid:04d}")
            vlan = VLAN(site=self.device.site, vid=vid, name=name)
            _save(self.user, vlan)
            vlan.tags.add(_found_tag())
            self.known[vid], self.named[self.device.site_id, vid] = vlan, name
        return self.known[vid]

    def unused(self, vids, have):
        """How many VLANs of a trunk neither the switch nor NetBox has, when that are too many to make them all.
        `have`: {VLAN: the one the port has in NetBox}"""
        unused = set(vids) - {1, *have, *self.known, *self.names}
        return len(unused) if len(unused) > UNUSED else 0

    def trunk(self, vids, have):
        """The VLANs of a trunk; `have` as above."""
        return [have.get(vid) or self.get(vid) for vid in vids]

    def rename(self, vid, name):
        """Returns what follows from that for others."""
        place = self.device.site_id, vid
        if self.named.get(place, name) != name:
            raise ValidationError(
                f"another switch you chose calls it {self.named[place]}, and a site has one name for it: choose one of them"
            )
        vlan = self.known[vid]
        if vlan.name == name:
            return []
        vlan.snapshot()
        vlan.name = name
        _save(self.user, vlan)
        self.named[place] = name
        self.renamed.add(vid)
        others = [row.seen.get("vlans", {}).get(str(vid)) for row in self.others()]
        count = sum(other is not None and other != name for other in others)
        return (
            [f"{count} other switches of the site call it something else, and keep that"]
            if count
            else []
        )

    def others(self):
        """The other switches of the site NetBox pushes to."""
        rows = SwitchPorts.objects.filter(device__site=self.device.site_id, agreed__gt="")
        return rows.exclude(device=self.device.pk).select_related("device").order_by("device__name")

    def leave(self, vid):
        """It is gone from this switch, but it is the site's. From then on it is for the switches that have or use it, so not while
        somebody's new VLAN still waits for one."""
        head = f"vlan {vid}"
        waits = [
            str(row.device)
            for row in self.others().filter(differences__contains=[{"on": head, "state": "netbox"}])
        ]
        if waits:
            more = f" and {len(waits) - 3} more" if len(waits) > 3 else ""
            raise ValidationError(
                f"it still waits for a push to {', '.join(waits[:3])}{more}: push it there first"
            )
        vlan = self.known[vid]
        vlan.snapshot()
        _save(self.user, vlan)
        vlan.tags.add(_found_tag())
        return ["stays in NetBox for the switches of the site that have or use it"]


def _before_and_now(before, now, heads):
    """{first line of a port or VLAN: [what `before` has about it, what `now` has]}, for follow.took_over."""
    was, says = (sections.rendered_blocks(text, heads) for text in (before, now))
    return {head: [was[head], says[head]] for head in heads}


class _TakesOver(_MakesBranch):
    """Inside a branch NetBox gets the values a switch has."""

    def take(self, device, notes, agreed, vlans, first=False):
        """`notes`: {first line of a port or VLAN: its differences}. Returns the first lines NetBox took. `first`: nobody has
        compared the switch with NetBox yet, so NetBox keeps a description and a VLAN name the switch has not."""
        from netbox_branching.contextvars import active_branch

        device = Device.objects.get(pk=device.pk)  # as the branch has it
        running, _ = preview.observed(device, _source())
        intended, context = preview.rendered(device)
        what = device.platform.slug, context["standard"], running
        found = sections.accept(*what, intended, agreed, set(notes))
        vlans.of(device, found["switch"]["vlans"])
        templates, taken = follow.templates(device, context), {}
        for head in sorted(notes, key=lambda head: not head.startswith("vlan ")):
            more = taken[head] = []
            kind, name = head.split(" ", 1)

            def step(kind=kind, name=name, more=more):
                if kind == "vlan":
                    more += self._vlan(int(name), found, vlans, first)
                else:
                    more += self._port(device, name, found, vlans, templates, first)

            if why := _refused(step):
                vlans.read()
                del taken[head]
                self.logger.error(f"{device} {head}: not accepted: {why}")
            for line in more if head in taken else ():
                self.logger.info(f"{device} {head}: {line}")
        was = intended
        intended, _ = preview.rendered(Device.objects.get(pk=device.pk))
        if (
            blocks := _before_and_now(was, intended, sections.differing(what[1], was, intended))
        ) and not first:
            follow.took_over(device, active_branch.get(), blocks)
        # Nor does another switch of the site get a VLAN's new name because of this one.
        for row in vlans.others() if vlans.renamed else ():
            other = Device.objects.get(pk=row.device_id)
            (says, _), main = preview.rendered(other), preview.on_main(other)
            named = _before_and_now(main, says, {f"vlan {vid}" for vid in vlans.renamed})
            follow.took_over(row.device, active_branch.get(), {h: b for h, b in named.items() if b[1]})
        names = sections.compared(*what)
        left = by_head(sections.compare(*what, intended, agreed, names)["notes"])
        for note in [note for head in taken if head in left for note in left[head]]:
            self.logger.warning(f"{device}: this stays different: {sections.in_words(note)}")
        return taken

    def _vlan(self, vid, found, vlans, first):
        before, now = (found[side]["vlans"].get(vid) for side in ("was", "says"))
        if now == before:
            return []
        if now is None:
            return vlans.leave(vid)
        if before is None:
            vlans.get(vid)
            return []
        return [] if first else vlans.rename(vid, now)

    def _port(self, device, name, found, vlans, templates, first):
        before, now = (found[side]["ports"].get(name) for side in ("was", "says"))
        if name not in found["switch"]["ports"]:
            raise ValidationError(
                "the switch does not have this port. If it is gone for good, delete it in a branch"
            )
        if first and before:
            now["description"] = now["description"] or before["description"]
        port = Interface.objects.filter(device=device, name=name).first()
        if port is None:
            port = Interface(device=device, name=name, type="other")
        elif before is None:
            raise ValidationError("it is Management only in NetBox, so it is left to the switch")
        else:
            port.snapshot()
        have = {vlan.vid: vlan for vlan in port.tagged_vlans.all()} if port.pk else {}
        more = []
        if unused := vlans.unused(now["tagged"], have):
            nothing = {"mode": None, "untagged": None, "tagged": []}
            now |= {key: (before or nothing)[key] for key in nothing}
            more.append(
                f"its trunk allows {unused} VLANs that neither the switch nor NetBox has, so its mode and VLANs are left to the "
                "switch, and stay in the list"
            )
        changed = {key for key in now if before is None or now[key] != before[key]}
        if not changed:
            if first:
                return []
            raise ValidationError(
                more[0]
                if more
                else "NetBox has no word for it, so it stays on the switch and in the list"
            )
        for field in changed & {"description", "enabled"}:
            setattr(port, field, now[field])
        moved = changed & {"mode", "untagged", "tagged"}
        if moved:
            port.mode = now["mode"]
            if port.untagged_vlan is None or port.untagged_vlan.vid != now["untagged"]:
                # Without a VLAN is VLAN 1, for NetBox as for the switch.
                port.untagged_vlan = (
                    vlans.get(now["untagged"]) if now["untagged"] not in (None, 1) else None
                )
        if moved and name in found["switch"]["dynamic"]:
            more.append(
                "NetBox has no word for its mode, so it says none: its mode and VLANs are left to the switch"
            )
        if before and "lines" in changed:
            old = port.custom_field_data.get("port_template")
            new = follow.matching(set(now["lines"]), templates)
            port.custom_field_data["port_template"] = new
            kept = (
                f"it is {new} now" if new else "it has none now, so those lines are left to the switch"
            )
            more.append(f"has not what its port template {old} says; {kept}")
        _save(self.job.user, port)
        if moved:
            port.tagged_vlans.set(vlans.trunk(now["tagged"], have))
        return more


class Baseline(_TakesOver):
    """The first day of a switch: NetBox says what it has, all its ports and VLANs. Once that is merged, what somebody changes
    in NetBox can be pushed to it (tag netbox-managed)."""

    class Meta:
        name = "Baseline of switches"

    def run(self, devices, **kwargs):
        """`devices`: primary keys"""
        ready = {}
        chosen = Device.objects.restrict(self.job.user, "view").filter(pk__in=devices).order_by("name")
        for device in chosen:
            try:
                ready[device] = self._checked(device)
            except ValueError as why:
                self.logger.error(f"{device}: {why}")
        if not ready:
            raise JobFailed
        tag = Tag.objects.get_or_create(slug=sections.MANAGED, defaults={"name": sections.MANAGED})[0]
        vlans = _Vlans(self.job.user)
        branch = propose(
            self.job,
            "Baseline",
            f"Ports and VLANs as they are on {', '.join(map(str, ready))}",
            lambda: [self._whole(device, read, vlans, tag) for device, read in ready.items()],
        )
        self.logger.info(
            f"The branch {branch} is ready: somebody else looks through it and merges it. No switch is changed by that. After it "
            "a change in NetBox can be pushed to these switches."
        )

    def _checked(self, device):
        """When its configuration was read, if NetBox may push to it."""
        from netbox_branching.choices import BranchStatusChoices
        from netbox_branching.models import ChangeDiff

        if device.platform is None or device.platform.slug not in sections.HIER_OS:
            raise ValueError("NetBox does not push to its platform")
        ports = Interface.objects.filter(device=device, mgmt_only=False)
        mine = Interface.objects.restrict(self.job.user, "change").filter(device=device)
        if ports.exclude(pk__in=mine).exists():
            raise ValueError("you may not change its ports in NetBox")
        if device.tags.filter(slug=sections.MANAGED).exists():
            raise ValueError(
                "has its baseline already. What was changed on it since is on NetOps > Changed on switches"
            )
        for diff in ChangeDiff.objects.filter(
            branch__status__in=BranchStatusChoices.WORKING,
            object_type__app_label="dcim",
            object_type__model="device",
            object_id=device.pk,
        ).select_related("branch"):
            if sections.MANAGED in ((diff.modified or {}).get("tags") or []):
                raise ValueError(f"its baseline waits in the branch {diff.branch}")
        standard = device.get_config_context().get("standard") or {}
        if not standard.get("push"):
            raise ValueError("its standard pushes nothing")
        running, _ = preview.observed(device, _source())
        about = preview.facts(device, _source())
        read = about["read"]
        if read is None or timezone.now() - read > RECENT:
            day = f"{timezone.localtime(read):%Y-%m-%d}" if read else "an unknown day"
            raise ValueError(f"its last backup is from {day}: see on Start why no newer one comes")
        if about["serial"] and not device.serial:
            raise ValueError(
                "NetBox has no serial number for it yet. The job `hardware` fills it in within the hour; if not, its output "
                "says why"
            )
        if about["serial"] != device.serial:
            raise ValueError(
                f"its backup came from serial number {about['serial'] or '(unknown)'}, NetBox has {device.serial or 'none'}"
            )
        if sections.cloudvision(device.platform.slug, running):
            raise ValueError(sections.CLOUDVISION)
        ports = sections.owned(running, standard, ["interfaces"])
        if not sections.parse(device.platform.slug, ports)["ports"]:
            raise ValueError("no ports in its backup")
        return read

    def _whole(self, device, read, vlans, tag):
        inside = Device.objects.get(pk=device.pk)
        running, _ = preview.observed(inside, _source())
        intended, context = preview.rendered(inside)
        what = inside.platform.slug, context["standard"], running
        if sections.hides_vlans(what[0], running):
            self.logger.warning(
                f"{device}: it is a VTP server or client, so its configuration names no VLANs and none were taken. A push of "
                "VLANs needs `vtp mode transparent` on it"
            )
        agreed = sections.settle(*what, intended, "")
        notes = sections.compare(*what, intended, agreed, sections.compared(*what))["notes"]
        taken = self.take(device, by_head(notes), agreed, vlans, first=True)
        inside.snapshot()
        inside.tags.add(tag)
        return f"{device}: as it was on {timezone.localtime(read):%Y-%m-%d %H:%M}, {len(taken)} ports and VLANs differed"


class AcceptChanges(_TakesOver):
    """NetBox says what the switch has, in the ports and VLANs somebody chose on NetOps > Changed on switches."""

    class Meta:
        name = "Accept changes made on switches"

    def run(self, wanted, choice=SWITCH, **kwargs):
        """`wanted`: {device's primary key: {first line of a port or VLAN: `shown` of its differences}}"""
        follow.run(set(wanted))
        chosen, refused = self._still(wanted)
        if chosen and choice == NETBOX:
            self._send(chosen)
        elif chosen:
            self._accept(chosen)
        elif refused:
            raise JobFailed

    def _still(self, wanted):
        """({device: {first line: its differences}} of what is still as somebody saw it, whether something else was refused)"""
        from netbox_branching.models import Branch

        chosen, refused = {}, False
        devices = Device.objects.restrict(self.job.user, "view").filter(pk__in=wanted).order_by("name")
        already = waiting(devices, Branch.objects)
        for device in devices:
            row = SwitchPorts.objects.filter(device=device).first()
            if row is None or preview.before_push(row, preview.facts(device, _source())):
                self.logger.error(
                    f"{device}: its last backup is from before the end of the last push. Try again after the next one."
                )
                refused = True
                continue
            now = by_head(row.differences)
            for head, saw in wanted[device.pk].items():
                if head not in now:
                    self.logger.info(f"{device} {head}: the switch and NetBox have the same now.")
                    continue
                if branch := already.get((device.pk, head)):
                    why = f"is in the branch {branch} already"
                elif shown(now[head]) != saw:
                    why = "changed again since you looked"
                else:
                    chosen.setdefault(device, {})[head] = now[head]
                    continue
                self.logger.error(f"{device} {head}: {why}. Nothing was done with it.")
                refused = True
        return chosen, refused

    def _may(self, device, head):
        """Who puts NetBox's value over the one somebody typed needs the right to change it, as for accepting."""
        kind, name = head.split(" ", 1)
        model, which = (
            (VLAN, {"site": device.site_id, "vid": name})
            if kind == "vlan"
            else (Interface, {"device": device, "name": name})
        )
        return model.objects.restrict(self.job.user, "change").filter(**which).exists()

    def _send(self, chosen):
        """The next push sends NetBox's value where both sides changed it, or where only NetBox has a description."""
        sent = False
        for device, notes in chosen.items():
            asked = {head: list(filter(sections.may_send, found)) for head, found in notes.items()}
            for head, found in list(asked.items()):
                if found and self._may(device, head):
                    continue
                why = "only the switch was changed, so it stays. Accept it, or change it in NetBox."
                if found:
                    why = "you may not change it in NetBox, so you cannot choose NetBox's either."
                del asked[head]
                self.logger.error(f"{device} {head}: {why}")
            if not asked:
                continue
            follow.decide(device, set(asked))
            said = [sections.in_words(note) for found in asked.values() for note in found]
            with event_tracking(_request(self.job.user)):
                JournalEntry.objects.create(
                    assigned_object=device,
                    created_by=self.job.user,
                    comments="NetBox's is sent with the next push:\n\n"
                    + "\n".join(f"- {typed(words)}" for words in said),
                )
            for words in said:
                self.logger.info(f"{device}: NetBox's is sent with the next push. {words}")
            sent = True
        if not sent:
            raise JobFailed

    def _accept(self, chosen):
        vlans = _Vlans(self.job.user)
        branch = propose(
            self.job,
            "Changed on switches",
            f"{sum(map(len, chosen.values()))} ports and VLANs as they are on {', '.join(map(str, chosen))}",
            lambda: [
                line for device, notes in chosen.items() for line in self._taken(device, notes, vlans)
            ],
            [_found_tag()],
        )
        if branch is None:
            self.logger.error("NetBox could take none of it.")
            raise JobFailed
        self.logger.info(
            f"The branch {branch} is ready: somebody else merges it. No switch is changed by that."
        )

    def _taken(self, device, notes, vlans):
        """The lines for whoever reviews it."""
        agreed = SwitchPorts.objects.get(device=device.pk).agreed
        lines = []
        for head, more in self.take(device, notes, agreed, vlans).items():
            lines += [f"{device}: {typed(sections.in_words(note))}" for note in notes[head]]
            lines += [f"{device} {head}: {line}" for line in more]
        return lines


class DescribePorts(_MakesBranch):
    """One branch with descriptions for the ports that have none, from what is plugged in (events.suggestions)."""

    class Meta:
        name = "Suggest port descriptions"

    def run(self, site=None, **kwargs):
        """`site`: primary key; without it every site"""
        from netbox_branching.choices import BranchStatusChoices
        from netbox_branching.models import Branch

        before = Branch.objects.filter(
            name__startswith=f"{DESCRIPTIONS} ", status__in=BranchStatusChoices.WORKING
        ).first()
        if before:
            self.logger.error(
                f"The branch {before} by {before.owner} is still open: it has to be merged or deleted first."
            )
            raise JobFailed
        found = events.suggestions(site)
        if not found:
            self.logger.info("No port without a description where it is clear what is plugged in.")
            return
        user = self.job.user

        def write():
            lines = []
            ports = Interface.objects.filter(pk__in=found).select_related("device")
            for port in ports.order_by("device__name", "_name")[:MOST]:

                def step(port=port):
                    port.snapshot()
                    port.description = found[port.pk]
                    _save(user, port)

                before = port.description
                if why := _refused(step):
                    self.logger.error(f"{port.device} {port}: {why}")
                    continue
                lines.append(
                    f"{port.device} {port}: {typed(port.description)}"
                    + (f", before {typed(before)}" if before else "")
                )
            return lines

        branch = propose(
            self.job,
            DESCRIPTIONS,
            "Descriptions for ports without one, from what is plugged in now",
            write,
        )
        if branch is None:
            self.logger.error("NetBox could take none of it.")
            raise JobFailed
        if len(found) > MOST:
            self.logger.warning(f"{len(found) - MOST} more ports: run this again after the merge.")
        self.logger.info(
            f"The branch {branch} is ready: take out what is wrong; somebody else merges it. The descriptions go to the switches "
            "with the next push."
        )
