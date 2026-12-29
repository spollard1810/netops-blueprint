"""Intent changes only inside a branch.

NetBox Branching on its own lets anyone with edit rights change main directly; forcing changes into a branch is
the commercial NetBox Changes plugin (`protect_main`). This closes that one gap for the data NetBox pushes:

  dcim.Interface   name, management only, description, enabled, 802.1Q mode, untagged VLAN, tagged VLANs, port template
  ipam.VLAN        any create, change or delete
  dcim.Device      of a switch NetBox pushes to (tag netbox-managed): its site, whose VLANs it has, its platform, and deleting
                   a port, because one made anew without values would clear that port on the switch

What a push finds by its slug keeps it, in a branch too, because nobody would see there what follows on every switch: the tags
netbox-managed and found-on-switch, and the role of a VLAN (standards/ports/). found-on-switch stays as long as a VLAN has it.

A cloud-managed router (Prisma SD-WAN) is changed in its cloud, and its interfaces here follow it. Outside a branch the others
are refused with a message, except while Branching merges or reverts a branch (the merge is the approval). Everything else (new
interfaces from device sync with empty values, cables, other fields) works on main as before.
"""

import re
from contextvars import ContextVar

from django.db.models import QuerySet
from django.db.models.signals import m2m_changed, pre_delete, pre_save
from utilities.exceptions import AbortRequest

from netops_inventory.model import PLATFORMS

from .sections import FOUND, MANAGED

# A push finds a port by its name, and leaves "Management only" ports out: renaming two ports swaps their intent.
INTERFACE_FIELDS = ("description", "enabled", "mode", "untagged_vlan_id", "name", "mgmt_only")
MESSAGE = (
    "{what} is NetBox intent that a push sends to the switch: change it in a branch "
    "(Branches > create or activate one), then merge the branch."
)
# Set by Branching's pre_merge/pre_revert signals in the process that replays the branch.
replaying = ContextVar("netops_replaying", default=False)


def _start(**kwargs):
    replaying.set(True)


def _stop(**kwargs):
    replaying.set(False)


def _on_main():
    """True when a change would land on main without a merge or revert behind it."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.contextvars import active_branch
    from netbox_branching.models import Branch

    if active_branch.get() is not None:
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


def _one_line(*values):
    if any(value and (not value.isprintable() or "<secret " in value.lower()) for value in values):
        raise AbortRequest("Use a single printable line without password references in switch intent")


def _interface_saved(sender, instance, raw=False, **kwargs):
    if raw or _cloud(instance):
        return
    _one_line(instance.name, instance.description)
    if not _on_main():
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


def _managed(device):
    return device.tags.filter(slug=MANAGED).exists()


def _interface_deleted(sender, instance, origin=None, **kwargs):
    from dcim.models import Device

    whole = origin.model if isinstance(origin, QuerySet) else type(origin)
    if whole is Device or instance.mgmt_only or not _on_main() or not _managed(instance.device):
        return
    blocks = (instance.device.get_config_context().get("standard") or {}).get("blocks", {})
    owns = blocks.get("interfaces", {}).get("owns")
    if owns and re.match(owns, f"interface {instance.name}"):
        raise AbortRequest(MESSAGE.format(what=f"The port {instance.device} {instance}"))


def _device_saved(sender, instance, raw=False, **kwargs):
    if raw or instance._state.adding or not _on_main():
        return
    before = sender.objects.filter(pk=instance.pk).values("site_id", "platform_id").first()
    if before and any(before[field] != getattr(instance, field) for field in before):
        if _managed(instance):
            raise AbortRequest(MESSAGE.format(what=f"The site or platform of {instance}"))


def _tagged_vlans_changed(sender, instance, action, pk_set=None, **kwargs):
    if action not in ("pre_add", "pre_remove", "pre_clear") or _cloud(instance) or not _on_main():
        return
    if action == "pre_clear" and not instance.tagged_vlans.exists():
        return
    if action != "pre_clear" and not pk_set:
        return
    raise AbortRequest(MESSAGE.format(what=f"The tagged VLANs of {instance.device} {instance}"))


def _vlan_changed(sender, instance, raw=False, **kwargs):
    if not raw and kwargs.get("signal") is pre_save:
        _one_line(instance.name)
    if raw or not _on_main():
        return
    raise AbortRequest(MESSAGE.format(what=f"VLAN {instance}"))


def _baseline(sender, instance, action, pk_set=None, **kwargs):
    from dcim.models import Device
    from extras.models import Tag

    # Removing the marker may immediately stop pushes. Adding it authorizes the planned scope.
    if action == "pre_add" and pk_set and isinstance(instance, Device) and _on_main():
        if Tag.objects.filter(pk__in=pk_set, slug=MANAGED).exists():
            raise AbortRequest(MESSAGE.format(what="The managed baseline tag"))


def _found_removed(sender, instance, action, pk_set=None, **kwargs):
    """Also what NetBox itself does before it deletes a tag."""
    from extras.models import Tag
    from ipam.models import VLAN

    if action not in ("pre_remove", "pre_clear") or not isinstance(instance, VLAN) or not _on_main():
        return
    tags = Tag.objects.filter(slug=FOUND, pk__in=instance.tags.values("pk"))
    if (tags if action == "pre_clear" else tags.filter(pk__in=pk_set or ())).exists():
        raise AbortRequest(
            f"Without the tag {FOUND} every switch of the site would get VLAN {instance}: take it off in a branch"
        )


def _slug_changed(sender, instance):
    """The slug it had, when it gets another one."""
    found = sender.objects.filter(pk=instance.pk).exclude(slug=instance.slug) if instance.pk else None
    return found.values_list("slug", flat=True).first() if found is not None else None


def _tag_saved(sender, instance, **kwargs):
    if (was := _slug_changed(sender, instance)) and {was, instance.slug} & {MANAGED, FOUND}:
        raise AbortRequest(
            f"A push goes by the tags {MANAGED} and {FOUND}: their slugs stay as they are"
        )


def _tag_deleted(sender, instance, **kwargs):
    from ipam.models import VLAN

    if instance.slug == FOUND and VLAN.objects.filter(tags=instance.pk).exists():
        raise AbortRequest(
            f"Without the tag {FOUND} every switch of a site would get the VLANs that have it: take it off a VLAN in a branch"
        )


def _role_saved(sender, instance, **kwargs):
    if (was := _slug_changed(sender, instance)) and instance.vlans.exists():
        raise AbortRequest(
            f"Port templates find a VLAN by the slug of its role, and VLANs have the role {was}: its slug stays as it is"
        )


def connect():
    from dcim.models import Device, Interface
    from extras.models import Tag, TaggedItem
    from ipam.models import VLAN, Role
    from netbox_branching import signals

    for signal in (signals.pre_merge, signals.pre_revert):
        signal.connect(_start, dispatch_uid=f"netops_guard_start_{id(signal)}")
    for signal in (signals.post_merge, signals.post_revert):
        signal.connect(_stop, dispatch_uid=f"netops_guard_stop_{id(signal)}")
    pre_save.connect(_interface_saved, sender=Interface, dispatch_uid="netops_guard_interface")
    pre_delete.connect(_interface_deleted, sender=Interface, dispatch_uid="netops_guard_interface_gone")
    pre_save.connect(_device_saved, sender=Device, dispatch_uid="netops_guard_device")
    m2m_changed.connect(_baseline, sender=TaggedItem, dispatch_uid="netops_guard_baseline")
    m2m_changed.connect(_found_removed, sender=TaggedItem, dispatch_uid="netops_guard_found")
    pre_save.connect(_tag_saved, sender=Tag, dispatch_uid="netops_guard_tag")
    pre_delete.connect(_tag_deleted, sender=Tag, dispatch_uid="netops_guard_tag_gone")
    pre_save.connect(_role_saved, sender=Role, dispatch_uid="netops_guard_role")
    m2m_changed.connect(
        _tagged_vlans_changed, sender=Interface.tagged_vlans.through, dispatch_uid="netops_guard_tagged"
    )
    pre_save.connect(_vlan_changed, sender=VLAN, dispatch_uid="netops_guard_vlan_save")
    pre_delete.connect(_vlan_changed, sender=VLAN, dispatch_uid="netops_guard_vlan_delete")
