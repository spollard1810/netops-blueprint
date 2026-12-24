"""Standard compliance follows its inputs.

netbox-config-diff's ConfigDiffScript fills Config Compliances only when it runs. It runs here, for every switch it
can check, whenever what it compares changes:

  * NetBox synced the "Observed state" data source (Oxidized published a switch's config) or the "Standards" data
    source (a standards/ pull request was merged);
  * a branch was merged or reverted (the ports and VLANs the standard renders changed).

One switch fetch makes one sync, and Oxidized may publish many switches in a row, so at most one run waits: a run
that is still queued reads the newest data when it starts. No timer and no schedule.
"""

from django.conf import settings
from django.db.models import Q

SCRIPT = ("config_diff.py", "ConfigDiffScript")
STATUS = "active"


def _settings():
    return settings.PLUGINS_CONFIG["netops_netbox"]


def refresh():
    """Queue one ConfigDiffScript run over every checkable switch unless one is already waiting."""
    from core.choices import JobStatusChoices
    from core.models import DataSource, Job, ObjectType
    from dcim.models import Device
    from extras.jobs import ScriptJob
    from extras.models import Script

    config = _settings()
    script = Script.objects.filter(module__file_path=SCRIPT[0], name=SCRIPT[1]).first()
    source = DataSource.objects.filter(name=config["observed_source"]).first()
    if script is None or source is None:
        return None
    waiting = Job.objects.filter(
        object_type=ObjectType.objects.get_for_model(Script),
        object_id=script.pk,
        status=JobStatusChoices.STATUS_PENDING,
    )
    if waiting.exists():
        return None
    # The switches ConfigDiffScript itself accepts: a platform with a PlatformSetting and a primary IP.
    devices = Device.objects.filter(status=STATUS, platform__platform_setting__isnull=False).exclude(
        Q(primary_ip4__isnull=True) & Q(primary_ip6__isnull=True)
    )
    if not devices.exists():
        return None
    return ScriptJob.enqueue(
        instance=script,
        name=script.name,
        user=None,
        data={
            "site": None,
            "role": None,
            "devices": devices,
            "status": STATUS,
            "data_source": source,
            "custom_field": None,
            "name_template": config["compliance_name_template"],
        },
        commit=True,
        job_timeout=script.python_class.job_timeout,
    )


def contexts(source):
    """Config contexts take the merged content of their files. NetBox does this by itself for config templates only."""
    from extras.models import ConfigContext

    changed = 0
    for context in ConfigContext.objects.filter(data_source=source).select_related("data_file"):
        file = context.data_file
        if file and (context.data_synced is None or context.data_synced < file.last_updated):
            context.sync(save=True)
            changed += 1
    return changed


def _synced(sender, instance, **kwargs):
    config = _settings()
    if instance.name == config["standards_source"]:
        contexts(instance)
    if instance.name in (config["observed_source"], config["standards_source"]):
        refresh()


def _branch_applied(sender, **kwargs):
    refresh()


def connect():
    from core.signals import post_sync
    from netbox_branching import signals

    post_sync.connect(_synced, dispatch_uid="netops_compliance_sync")
    for signal in (signals.post_merge, signals.post_revert):
        signal.connect(_branch_applied, dispatch_uid=f"netops_compliance_{id(signal)}")
