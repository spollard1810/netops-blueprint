"""Standard compliance follows its inputs.

netbox-config-diff's ConfigDiffScript fills Config Compliances only when it runs. It runs here, for every switch it
can check, whenever what it compares changes:

  * NetBox synced the "Observed state" data source (Oxidized published a switch's config) or the "Standards" data
    source (a standards/ pull request was merged);
  * a branch was merged or reverted (a switch may have another name, site or role now).

Ports and VLANs are not compared here: they are the switch's own (NetOps > Changed on switches).

One switch fetch makes one sync, and Oxidized may publish many switches in a row, so at most one run waits: a run
that is still queued reads the newest data when it starts. No timer and no schedule.

By itself the script ends at the first switch it cannot render or compare, and then no switch gets a result. `connect`
makes it take one switch after the other: such a switch gets the reason as its result, and the others are compared. It also
compares line by line in order, so both texts are put into one form first (`_one_form`).
"""

import logging
import traceback

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from rq.timeouts import JobTimeoutException

from . import sections

log = logging.getLogger("netops.compliance")
SCRIPT = ("config_diff.py", "ConfigDiffScript")
STATUS = "active"
# The one file whose config context counts for every switch, and what the others are assigned to (tools/standards.py).
GLOBAL = "standards/contexts/global.yml"
ASSIGNED = ("platforms", "device_types", "sites", "roles")
ONLY_A_HINT = "! Do not paste this: it also takes away what somebody typed on this switch. NetBox changes a switch with Plan push."


def _settings():
    return settings.PLUGINS_CONFIG["netops_netbox"]


def refresh():
    """Queue one ConfigDiffScript run over every checkable switch unless one is already waiting."""
    from core.choices import DataSourceStatusChoices, JobStatusChoices
    from core.models import DataSource, Job, ObjectType
    from dcim.models import Device
    from extras.jobs import ScriptJob
    from extras.models import Script

    config = _settings()
    script = Script.objects.filter(module__file_path=SCRIPT[0], name=SCRIPT[1]).first()
    source = DataSource.objects.filter(name=config["observed_source"]).first()
    if script is None or source is None:
        return None
    if source.status in (DataSourceStatusChoices.QUEUED, DataSourceStatusChoices.SYNCING):
        return None  # the script would refuse to run, and the end of that sync comes back here
    waiting = Job.objects.filter(
        object_type=ObjectType.objects.get_for_model(Script),
        object_id=script.pk,
        status=JobStatusChoices.STATUS_PENDING,
    )
    # One the queue lost, when PostgreSQL was away as it was due, never comes. The worker closes it (worker.py).
    if any(job._rq_job_is_live() for job in waiting):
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
        # Not on the worker of the forms people start (plugins.py): with many switches it takes minutes.
        queue_name="default",
    )


def _one_by_one(script, data):
    """In place of ConfigDiffBase.run_script: the same steps for each switch by itself."""
    from netbox_config_diff.models import ConplianceDeviceDataClass

    for device in script.validate_data(data):
        try:
            with transaction.atomic():
                rows = list(script.get_devices_with_rendered_configs([device]))
                for row in rows:
                    _observed(script, row, data["data_source"])
                    if row.error is None:
                        _one_form(row, data["data_source"])
                script.get_diff(rows)
                for row in rows:
                    if row.patch:
                        row.patch = f"{ONLY_A_HINT}\n{row.patch}"
                script.update_in_db(rows)
        except JobTimeoutException:
            raise  # the time of the whole run is over
        except Exception:
            nothing = dict.fromkeys(("mgmt_ip", "platform", "command", "username", "password"))
            failed = ConplianceDeviceDataClass(
                pk=device.pk, name=device.name, device=device, error=traceback.format_exc(), **nothing
            )
            script.update_in_db([failed])


def _observed(script, row, source):
    """What the switch has. A file without a line is a switch that has nothing of the standard; the plugin takes it for a broken
    one. What went wrong before stays the reason."""
    from core.models import DataFile

    why = row.error
    script.get_actual_configs([row])
    if DataFile.objects.filter(source=source, path=f"standard/{row.name}.cfg", size=0).exists():
        row.actual_config, row.error = "", None
    row.error = why or row.error


def _one_form(row, source):
    """What would make a switch that meets the standard look different: the order of its servers, and its name written in another
    way."""
    for name, text in (
        ("rendered_config", row.rendered_config),
        ("actual_config", sections.spelled(row.actual_config, row.device.name)),
    ):
        setattr(row, name, "\n".join(sections.comparable(text)))


def contexts(source):
    """The config contexts of the standard follow their files, and first the profile that says which values there are
    (tools/standards.py makes both). NetBox does this by itself for config templates only.

    A context whose file is gone no longer counts, and counts again when the file is back. One whose site, role or model is gone
    no longer counts either: without an assignment it would for every switch. Returns how many objects changed.
    What does not fit the profile is not taken: the values from before stay, the others go on, and a SyncError at the end
    says which file and why. NetBox then shows the data source as failed, and that text in the log of the sync.
    """
    from core.exceptions import SyncError
    from extras.models import ConfigContext, ConfigContextProfile

    changed, refused = 0, []
    for model in (ConfigContextProfile, ConfigContext):
        for item in model.objects.filter(data_source=source).select_related("data_file"):
            file, why = item.data_file or item.resolve_data_file(), f"its file {item.data_path} is gone"
            if model is ConfigContext and item.data_path != GLOBAL:
                if not any(getattr(item, kind).exists() for kind in ASSIGNED):
                    file, why = None, "what it was assigned to is gone"
            if file and item.data_file and item.data_synced and item.data_synced >= file.last_updated:
                continue
            item.snapshot()
            if file:
                if item.data_file is None and model is ConfigContext:
                    item.is_active = True
                item.data_file = file
            elif model is ConfigContext and item.is_active:
                item.is_active = False
                log.warning("%s no longer counts: %s", item, why)
            else:
                continue
            try:
                with transaction.atomic():
                    if file:
                        item.sync()
                        item.full_clean()
                    item.save()
            except JobTimeoutException:
                raise
            except Exception as error:
                said = error.messages if isinstance(error, ValidationError) else [str(error)]
                refused.append(f"{item.data_path} is not taken: {' '.join(' '.join(said).split())}")
                continue
            changed += 1
    if refused:
        raise SyncError("\n".join(("The values from before stay.", *refused)))
    return changed


def _synced(sender, instance, **kwargs):
    config = _settings()
    try:
        if instance.name == config["standards_source"]:
            contexts(instance)
    finally:
        if instance.name in (config["observed_source"], config["standards_source"]):
            refresh()


def _branch_applied(sender, **kwargs):
    refresh()


def connect():
    from core.signals import post_sync
    from netbox_branching import signals
    from netbox_config_diff.compliance.base import ConfigDiffBase

    ConfigDiffBase.run_script = _one_by_one
    post_sync.connect(_synced, dispatch_uid="netops_compliance_sync")
    for signal in (signals.post_merge, signals.post_revert):
        signal.connect(_branch_applied, dispatch_uid=f"netops_compliance_{id(signal)}")
