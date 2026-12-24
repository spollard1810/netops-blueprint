"""Intent changes only inside a branch.

NetBox Branching on its own lets anyone with edit rights change main directly; forcing changes into a branch is
the commercial NetBox Changes plugin (`protect_main`). This closes that one gap for the data NetBox pushes:

  dcim.Interface   name, management only, description, enabled, 802.1Q mode, untagged VLAN, tagged VLANs, port template
  ipam.VLAN        any create, change or delete

Only devices the platform pushes to are covered: a cloud-managed router (Prisma SD-WAN) is changed in its cloud, and
its interfaces here follow it. Outside a branch those are refused with a message, except while Branching merges or reverts a branch (the merge
is the approval). Everything else (new interfaces from device sync with empty values, cables, other fields)
works on main as before.
"""

from contextvars import ContextVar

from django.db.models.signals import m2m_changed, pre_delete, pre_save
from utilities.exceptions import AbortRequest

from netops_inventory.model import PLATFORMS

# A push finds a port by its name, and leaves "Management only" ports out: renaming two ports swaps their intent.
INTERFACE_FIELDS = ("description", "enabled", "mode", "untagged_vlan_id", "name", "mgmt_only")
MESSAGE = (
    "{what} is NetBox intent that a push sends to the switch: change it in a branch "
    "(Branches > create or activate one), then merge the branch."
)
# Set by Branching's pre_merge/pre_revert signals in the process that replays the branch.
replaying = ContextVar("netops_replaying", default=False)
# Set while NetBox takes over what somebody changed on a switch (follow.py): the switch has it already.
following = ContextVar("netops_following", default=False)


def _start(**kwargs):
    replaying.set(True)


def _stop(**kwargs):
    replaying.set(False)


def _on_main():
    """True when a change would land on main without a merge or revert behind it."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.contextvars import active_branch
    from netbox_branching.models import Branch

    if active_branch.get() is not None or following.get():
        return False
    if replaying.get():
        # pre_merge is not always followed by post_merge (an empty or failed merge returns early), so also
        # require that a branch really is being merged or reverted right now.
        busy = (BranchStatusChoices.MERGING, BranchStatusChoices.REVERTING)
        return not Branch.objects.filter(status__in=busy).exists()
    return True


def _cloud(interface):
    platform = interface.device.platform
    return platform is not None and platform.slug in PLATFORMS and PLATFORMS[platform.slug].cloud


def _template(fields):
    return (fields or {}).get("port_template") or None


def _interface_saved(sender, instance, raw=False, **kwargs):
    if raw or _cloud(instance) or not _on_main():
        return
    if instance._state.adding:
        if (
            instance.description
            or not instance.enabled
            or instance.mode
            or instance.untagged_vlan_id
            or _template(instance.custom_field_data)
        ):
            raise AbortRequest(
                MESSAGE.format(what=f"A new interface's description, state or VLANs ({instance})")
            )
        return
    before = (
        sender.objects.filter(pk=instance.pk).values(*INTERFACE_FIELDS, "custom_field_data").first()
    )
    if before and (
        any(before[field] != getattr(instance, field) for field in INTERFACE_FIELDS)
        or _template(before["custom_field_data"]) != _template(instance.custom_field_data)
    ):
        raise AbortRequest(
            MESSAGE.format(
                what=f"The name, description, state, VLANs or port template of {instance.device} {instance}"
            )
        )


def _tagged_vlans_changed(sender, instance, action, pk_set=None, **kwargs):
    if action not in ("pre_add", "pre_remove", "pre_clear") or not _on_main():
        return
    if action == "pre_clear" and not instance.tagged_vlans.exists():
        return
    if action != "pre_clear" and not pk_set:
        return
    raise AbortRequest(MESSAGE.format(what=f"The tagged VLANs of {instance.device} {instance}"))


def _vlan_changed(sender, instance, raw=False, **kwargs):
    if raw or not _on_main():
        return
    raise AbortRequest(MESSAGE.format(what=f"VLAN {instance}"))


def connect():
    from dcim.models import Interface
    from ipam.models import VLAN
    from netbox_branching import signals

    for signal in (signals.pre_merge, signals.pre_revert):
        signal.connect(_start, dispatch_uid=f"netops_guard_start_{id(signal)}")
    for signal in (signals.post_merge, signals.post_revert):
        signal.connect(_stop, dispatch_uid=f"netops_guard_stop_{id(signal)}")
    pre_save.connect(_interface_saved, sender=Interface, dispatch_uid="netops_guard_interface")
    m2m_changed.connect(
        _tagged_vlans_changed, sender=Interface.tagged_vlans.through, dispatch_uid="netops_guard_tagged"
    )
    pre_save.connect(_vlan_changed, sender=VLAN, dispatch_uid="netops_guard_vlan_save")
    pre_delete.connect(_vlan_changed, sender=VLAN, dispatch_uid="netops_guard_vlan_delete")
