"""Merging a branch is the approval of a change to switches: by default somebody else has to do it than the people who
made it (netops_inventory.approval). Applies to every merge, from the page or through the API; undoing one is free.
"""

import os
from pathlib import Path

from django.utils.translation import gettext as _

from netops_inventory import approval

from . import device_list

ACCESS = Path(os.getenv("NETOPS_ACCESS", "/srv/automation/access.yml"))


def _refusal(branch, user):
    authors = set(branch.get_unmerged_changes().values_list("user_name", flat=True).distinct())
    try:
        return approval.refusal(authors, user.username, device_list.SETTINGS, ACCESS)
    except (OSError, ValueError) as problem:
        return f"cannot tell who may approve: {problem}"


def shown(branch):
    """For the merge page: says it before the button is pressed (plugins.py `merge_validators`)."""
    from netbox.context import current_request
    from netbox_branching.utilities import BranchActionIndicator

    request = current_request.get()
    # In the background job there is no person behind the request; `_merging` decides there.
    if request is None or not getattr(request, "user", None) or not request.user.is_authenticated:
        return BranchActionIndicator(True)
    why = _refusal(branch, request.user)
    return BranchActionIndicator(not why, _(why) if why else "")


def _merging(branch, user, **kwargs):
    if why := _refusal(branch, user):
        raise PermissionError(why)


def connect():
    from netbox_branching.signals import pre_merge

    pre_merge.connect(_merging, dispatch_uid="netops_approval")
