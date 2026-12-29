"""Merging a branch is the approval of a change to switches: somebody else has to do it than the people who made it
(netops_inventory.approval), and it covers what was in the branch when they looked. Applies to every merge, from the page or
through the API; undoing one is free, because nothing goes to a switch by that (follow.py).
"""

import os
from pathlib import Path

import yaml
from core.models import Job
from django.core.cache import cache
from django.utils.translation import gettext as _
from rq import get_current_job

from netops_inventory import approval

from . import device_list

ACCESS = Path(os.getenv("NETOPS_ACCESS", "/srv/automation/access.yml"))
OPEN = 86400  # seconds a merge page may stay open
CHANGED = (
    "Somebody worked in this branch after you opened its merge page, or that page is older than a day. Look at the changes "
    "again, then merge."
)


def _refusal(branch, user):
    authors = set(branch.get_unmerged_changes().values_list("user_name", flat=True).distinct())
    try:
        why = approval.refusal(authors, getattr(user, "username", ""), device_list.SETTINGS, ACCESS)
    except (OSError, ValueError, yaml.YAMLError) as problem:
        return f"cannot tell who may approve: {problem}"
    return why or _overtaken(branch)


# What a push sends of a port and of a VLAN, as NetBox names it in the list of a branch's changes.
PUSHED = {
    "interface": {
        "description": "description",
        "enabled": "enabled",
        "mode": "mode",
        "untagged_vlan": "VLAN",
        "tagged_vlans": "VLANs",
        "mgmt_only": "Management only",
        "name": "name",
        "custom_fields": "port template",
    },
    "vlan": {"name": "name", "vid": "number", "site": "site", "role": "role"},
}


def _overtaken(branch):
    """Why this branch would take back what NetBox got since it was made, perhaps from a switch. NetBox Branching writes the
    branch's value over it, and of a port the whole VLAN list. It would also give a site the same VLAN twice."""
    from ipam.models import VLAN
    from netbox_branching.models import ChangeDiff
    from netbox_branching.utilities import deactivate_branch

    diffs = ChangeDiff.objects.filter(branch=branch).select_related("object_type")
    made = {
        diff.object_id: diff.modified or {}
        for diff in diffs.filter(
            object_type__app_label="ipam", object_type__model="vlan", action="create"
        )
    }

    def words(field, value):
        if field == "custom_fields":
            return (value or {}).get("port_template") or "none"
        if field in ("untagged_vlan", "tagged_vlans"):
            keys = set(value if isinstance(value, list) else [value] if value else [])
            numbers = {pk: made[pk].get("vid") for pk in keys & made.keys()}
            numbers |= dict(VLAN.objects.filter(pk__in=keys).values_list("pk", "vid"))
            return ", ".join(str(vid) for vid in sorted(filter(None, numbers.values()))) or "none"
        return str(value) if value not in (None, "") else "none"

    with deactivate_branch():
        for diff in diffs.filter(conflicts__isnull=False, object_type__app_label__in=("dcim", "ipam")):
            fields = PUSHED.get(diff.object_type.model, {})
            for field in [field for field in diff.conflicts if field in fields]:
                here, now = (
                    words(field, (side or {}).get(field)) for side in (diff.modified, diff.current)
                )
                if here == now:
                    continue
                item = diff.get_object()
                what = f"{item.device} {item}" if hasattr(item, "device") else f"VLAN {item}"
                return (
                    f"{what} was changed in NetBox since this branch was made, and merging it would take that back: "
                    f"{fields[field]} {now} there, {here} here. Sync the branch, then make its own change again where it is still "
                    "wanted: a sync drops it."
                )
        for vlan in made.values():
            if VLAN.objects.filter(site=vlan.get("site") or 0, vid=vlan.get("vid") or 0).exists():
                return (
                    f"This branch makes VLAN {vlan['vid']}, and its site has one with that number since. Delete the branch and "
                    "make its change again with the VLAN that is there."
                )
    return ""


def _newest(branch):
    """The last change in the branch, as a number: with another one it is not what somebody looked at."""
    return branch.get_unmerged_changes().order_by("-pk").values_list("pk", flat=True).first() or 0


def _page(branch, user):
    return f"netops-merge-page-{branch.pk}-{user.pk}"


def shown(branch):
    """For the merge page: says it before the button is pressed (plugins.py `merge_validators`)."""
    from netbox.context import current_request
    from netbox_branching.utilities import BranchActionIndicator

    request = current_request.get()
    # In the background job there is no person behind the request; `_merging` decides there.
    if request is None or not getattr(request, "user", None) or not request.user.is_authenticated:
        return BranchActionIndicator(True)
    why = _refusal(branch, request.user)
    if request.method == "GET":
        cache.set(_page(branch, request.user), _newest(branch), OPEN)
    elif not why and cache.get(_page(branch, request.user)) != _newest(branch):
        why = CHANGED
    return BranchActionIndicator(not why, _(why) if why else "")


def _looked(branch, user):
    """Whether the branch is still what `user` saw on its merge page, or had when they asked for the merge through the API."""
    from netbox_branching.jobs import MergeBranchJob

    if (seen := cache.get(_page(branch, user))) is not None:
        return seen == _newest(branch)
    asked = Job.objects.filter(
        name=MergeBranchJob.name, object_id=branch.pk, user=user, status="running"
    ).first()
    return asked is None or not branch.get_unmerged_changes().filter(time__gt=asked.created).exists()


def _dry_run(branch):
    """Whether this process only tries the merge: it approves nothing, and Branching takes everything back at its end. The merge
    page offers that to somebody who may not merge, too."""
    from netbox_branching.jobs import MergeBranchJob

    work = get_current_job()
    if work is None or work.func != MergeBranchJob.handle:
        return False
    return work.kwargs.get("commit") is False and work.kwargs["job"].object_id == branch.pk


def _merging(branch, user, **kwargs):
    if _dry_run(branch):
        return
    if why := _refusal(branch, user) or ("" if _looked(branch, user) else CHANGED):
        raise PermissionError(why)


def connect():
    from netbox_branching.signals import pre_merge

    pre_merge.connect(_merging, dispatch_uid="netops_approval")
