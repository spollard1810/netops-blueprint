"""NetBox going on by itself, inside a throwaway NetBox: `manage.py shell < lab/worker_check.py`. Never on a database in use.

What a job leaves behind that was cut off, open branches after an upgrade, who may delete a branch, trying a merge, and a large
export. No switch is contacted.
"""

import json
import os
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import django_rq
import yaml
from core.models import DataSource, Job, ObjectChange
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from extras.models import ConfigContext, JournalEntry, Notification, ScriptModule, Tag
from netbox.registry import registry
from netbox_branching.jobs import MergeBranchJob, ProvisionBranchJob
from netbox_branching.models import Branch
from netbox_branching.utilities import activate_branch
from netops_netbox import approval, device_list, follow, guard, proposals, sections, semaphore, worker
from netops_netbox.jobs import EndpointSync
from netops_netbox.models import Endpoint, SwitchPorts
from rq.job import _job_stack

from lab.netbox_api import expect, groups

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")
folder = Path(tempfile.mkdtemp())
approval.ACCESS, device_list.SETTINGS = folder / "access.yml", folder / "onboarding.yml"
approval.ACCESS.write_text(
    "people:\n  ana: {operator: ana, privileged: ana-adm}\n  bo: {operator: bo, privileged: bo-adm}\n"
)
device_list.SETTINGS.write_text("management_networks: [192.0.2.0/24]\n")
people = {
    name: get_user_model().objects.create_user(name, password="x")
    for name in ("ana", "bo", "ana-adm", "bo-adm")
}
rights = groups()
for name, user in people.items():
    user.groups.add(rights["netops-privileged" if name.endswith("-adm") else "netops-operators"])
site = Site.objects.create(name="Harbor", slug="harbor")
switch = Device.objects.create(
    name="access-1",
    site=site,
    role=DeviceRole.objects.create(name="Access", slug="access"),
    device_type=DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Cisco", slug="cisco"),
        model="C9300",
        slug="c9300",
    ),
)
port = Interface.objects.create(device=switch, name="GigabitEthernet1/0/1", type="1000base-t")
long_ago = timezone.now() - timedelta(hours=2)
default = django_rq.get_queue("default")

# --- what a job leaves behind that was cut off ----------------------------------------------------------------------------

Job.objects.all().delete()  # what making this database left
worker.put_right(["default"])
recurring = {runner.name for runner in registry["system_jobs"]}
waiting = Job.objects.filter(status__in=("scheduled", "pending"))
expect("what recurs is planned", set(waiting.values_list("name", flat=True)), recurring)
planned = set(waiting.values_list("pk", flat=True))
Job.objects.update(created=long_ago)
worker.put_right(["default"])
expect("what will come stays", set(waiting.values_list("pk", flat=True)), planned)

cut = Job.objects.get(name=EndpointSync.name)
Job.objects.filter(pk=cut.pk).update(status="running", started=long_ago)
other = Job.objects.create(
    name="A form", status="running", queue_name="scripts", user=people["ana"], job_id=uuid4()
)
default.empty()
for queued in list(default.scheduled_job_registry.get_job_ids()):
    default.scheduled_job_registry.remove(queued, delete_job=True)
worker.put_right(["default"])
cut.refresh_from_db()
expect("one that was cut off is closed", (cut.status, cut.error[:7]), ("errored", "Cut off"))
again = waiting.filter(name=EndpointSync.name)
expect("and comes again", [job._rq_job_is_live() for job in again], [True])
expect(
    "so does what the queue lost, planned for later",
    {job.name for job in waiting if job._rq_job_is_live()},
    recurring,
)
expect("nothing stays that never comes", waiting.count(), len(recurring))
other.refresh_from_db()
expect("a form of the other worker goes on", other.status, "running")
worker.put_right(["scripts"])
other.refresh_from_db()
told = Notification.objects.filter(user=people["ana"], object_id=other.pk).count()
expect("that worker closes it, and says so", (other.status, told), ("errored", 1))

lost = Job.objects.create(
    name="Lost",
    status="pending",
    queue_name="scripts",
    job_id=uuid4(),
)
worker.put_right(["scripts"])
lost.refresh_from_db()
expect("one just made may be on its way", lost.status, "pending")
Job.objects.filter(pk=lost.pk).update(created=long_ago)
worker.put_right(["scripts"])
lost.refresh_from_db()
expect("later it is closed", (lost.status, lost.error[:9]), ("errored", "Never ran"))

# --- the branch of a form that was cut off --------------------------------------------------------------------------------


def job_of(user):
    return Job.objects.create(
        name="Baseline", status="running", queue_name="scripts", user=user, job_id=uuid4()
    )


def left(job, name="Baseline Harbor", **more):
    branch = Branch(name=f"{name} {timezone.localdate()} #{job.pk}", owner=job.user, **more)
    branch.save(provision=False)
    return branch


job = job_of(people["ana"])
branch = left(job)
during = {}


def provision(user):
    during["name"] = Job.objects.get(pk=job.pk).name
    during["found"] = branch.jobs.filter(name=ProvisionBranchJob.name).count()


with proposals._provisions(job, branch):
    provision(None)
expect("while it is made nobody calls it stuck", during, {"name": ProvisionBranchJob.name, "found": 1})
job.refresh_from_db()
expect("the job has its name again", (job.name, job.object_id), ("Baseline", None))
branch.provision(user=people["ana"])
Job.objects.filter(pk=job.pk).update(object_type=None)
worker.put_right(["scripts"])
expect("an empty branch goes", Branch.objects.filter(pk=branch.pk).exists(), False)
expect("its job stays", Job.objects.get(pk=job.pk).status, "errored")

job = job_of(people["ana"])
mine, theirs = left(job), left(job_of(people["bo"]), "Another")
mine.provision(user=people["ana"])
mine.refresh_from_db()
with activate_branch(mine), proposals.event_tracking(proposals._request(people["ana"], mine)):
    inside = Interface.objects.get(pk=port.pk)
    inside.snapshot()
    inside.description = "printer"
    inside.save()
proposals.clear(job)
expect("one with work in it stays", Branch.objects.filter(pk=mine.pk).exists(), True)
expect("and that of somebody else", Branch.objects.filter(pk=theirs.pk).exists(), True)

# --- open branches after an upgrade ---------------------------------------------------------------------------------------

Branch.objects.filter(pk=mine.pk).update(status="pending-migrations")
worked = django_rq.get_worker("default")
with patch.object(proposals.time, "sleep", lambda _: worked.work(burst=True)):
    expect("they come along", proposals.bring_along(), [])
mine.refresh_from_db()
expect("and can be used", mine.status, "ready")
Branch.objects.filter(pk=mine.pk).update(status="pending-migrations")
with patch.object(proposals.time, "sleep", lambda _: time.monotonic()):
    found = proposals.bring_along(patience=0)
expect("one that does not is named", [name for name, _ in found], [str(mine)])
Branch.objects.filter(pk=mine.pk).update(status="ready")
mine.refresh_from_db()

# --- trying a merge -------------------------------------------------------------------------------------------------------


class Task:
    func = MergeBranchJob.handle

    def __init__(self, branch, commit):
        self.kwargs = {"job": Job(object_id=branch.pk), "commit": commit}


def merges(branch, user, commit):
    _job_stack.push(Task(branch, commit))
    try:
        approval._merging(branch, user)
    except Exception as refused:
        return str(refused) or type(refused).__name__
    finally:
        _job_stack.pop()
    return "allowed"


expect("ana may not merge her own", merges(mine, people["ana-adm"], True) == "allowed", False)
expect("trying it is no merge", merges(mine, people["ana-adm"], False), "allowed")
expect("and is for that branch only", merges(mine, people["ana-adm"], None) == "allowed", False)

# --- who may delete what ----------------------------------------------------------------------------------------------------


def deletes(name, path):
    client = Client(headers={"host": "localhost"})
    client.force_login(people[name])
    return client.post(path, {"confirm": "true"}).status_code


page = "/plugins/branching/branches/{}/delete/"
expect("not another person's", deletes("bo", page.format(mine.pk)), 404)
expect("one's own", deletes("ana", page.format(mine.pk)), 302)
expect("is gone", Branch.objects.filter(pk=mine.pk).exists(), False)
merged = Branch(name="done", owner=people["ana"])
merged.save(provision=False)
Branch.objects.filter(pk=merged.pk).update(status="merged")
expect(
    "a merged one stays",
    [deletes(name, page.format(merged.pk)) for name in ("ana", "bo-adm")],
    [404, 404],
)
expect("an approver anybody's", deletes("bo-adm", page.format(theirs.pk)), 302)
vlan1 = Interface.objects.create(device=switch, name="Vlan1", type="virtual")
gone = "/dcim/interfaces/{}/delete/"
expect("no port of a switch without a baseline", deletes("ana", gone.format(port.pk)), 404)
with (
    proposals.event_tracking(proposals._request(people["ana"])),
    patch.object(guard, "_on_main", lambda: False),
):
    switch.tags.add(Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED))
ConfigContext.objects.create(
    name="ios",
    data=yaml.safe_load(Path("/src/standards/platforms/ios.yml").read_text(encoding="utf-8")),
)
switch = Device.objects.get(pk=switch.pk)
call_command("rebuild_config_context_cache", verbosity=0)
expect("nor one that no push knows", deletes("ana", gone.format(vlan1.pk)), 404)
deletes("ana", gone.format(port.pk))
expect("a port stays outside a branch", Interface.objects.filter(pk=port.pk).exists(), True)
spare = Branch(name="spare port", owner=people["ana"])
spare.save(provision=False)
spare.provision(user=people["ana"])
spare.refresh_from_db()
deletes("ana", f"/dcim/interfaces/{port.pk}/delete/?_branch={spare.schema_id}")
with activate_branch(spare):
    expect("in a branch it goes", Interface.objects.filter(pk=port.pk).exists(), False)
expect("only there", Interface.objects.filter(pk=port.pk).exists(), True)
note = JournalEntry.objects.create(assigned_object=switch, created_by=people["bo"], comments="seen")
seen = Client(headers={"host": "localhost"})
seen.force_login(people["ana"])
expect("what somebody noted is seen", seen.get(f"/extras/journal-entries/{note.pk}/").status_code, 200)
expect("what was changed too", seen.get("/core/changelog/").status_code, 200)
with proposals.event_tracking(proposals._request(people["bo"])):
    DataSource.objects.create(
        name="x", type="git", source_url="https://x/", parameters={"password": "p4ss"}
    )
    site.snapshot()
    site.description = "at the pier"
    site.save()
logged = {row.changed_object_type.model: row.pk for row in ObjectChange.objects.order_by("pk")}
expect(
    "but not on what they may not see",
    [seen.get(f"/core/changelog/{logged[kind]}/").status_code for kind in ("site", "datasource")],
    [200, 404],
)

# --- what a form says about its task in Semaphore ------------------------------------------------------------------------------


def reads(ended, **answer):
    script = ScriptModule.objects.get(file_path="netops.py").module_scripts["RefreshEndpoints"]()
    script.request = proposals._request(people["ana"])
    output = [f'    "outcome.stdout": {json.dumps(json.dumps(answer))}'] if answer else []
    done = {"status": ended, "output": output, "task": 7, "url": "https://semaphore/7"}
    with (
        patch("netops_netbox.semaphore.run", return_value=done),
        patch("netops_netbox.jobs.run", return_value={"moved": 12}),
        patch("netops_netbox.follow.read_now", return_value=""),
    ):
        script.run({"device": switch}, True)
    return script.messages[-1]["status"], script.messages[-1]["message"]


os.environ.pop("NETDISCO_DSN", None)
expect("without Netdisco", "not part of this installation" in reads("success")[1], True)
os.environ["NETDISCO_DSN"] = "stand-in"
level, said = reads("success", status="done", last_success_age_s=5)
expect("only what changed on this switch counts", said.endswith("up to date: nothing changed"), True)
level, said = reads("running")
expect("one that takes long did not fail", (level, "https://semaphore/7" in said), ("warning", True))
level, said = reads(semaphore.UNKNOWN)
expect("nor does anybody know", semaphore.UNKNOWN in said and "before you try again" in said, True)

# --- a preview of every switch looks only at those that may wait for a push -------------------------------------------------------


def waits(**noted):
    SwitchPorts.objects.update_or_create(
        device=switch, defaults={"digest": "x", "differences": []} | noted
    )
    return follow.awaiting(Device.objects.all()).exists()


SwitchPorts.objects.all().delete()
expect("one nobody looked at", follow.awaiting(Device.objects.all()).exists(), True)
expect("not one that has it all", waits(), False)
for state, wanted in (("netbox", True), ("both", True), ("switch", False)):
    expect(f"changed in or on: {state}", waits(differences=[{"state": state}]), wanted)
expect("a merge that is not noted yet", waits(under_way={"1": {}}), True)

# --- a large export -------------------------------------------------------------------------------------------------------------

Endpoint.objects.bulk_create(
    Endpoint(
        mac=f"02:00:00:00:{n // 256:02x}:{n % 256:02x}",
        device=switch,
        interface=port,
        switch=switch.name,
        port=port.name,
        first_seen=long_ago,
        since=long_ago,
        observed=long_ago,
    )
    for n in range(1200)
)
boss = get_user_model().objects.create_superuser("boss", password="x")
seen.force_login(boss)
answer = seen.get("/plugins/netops/endpoints/?export=table")
lines = b"".join(answer.streaming_content).decode().splitlines() if answer.streaming else []
expect("an export is sent while it is made", (answer.streaming, len(lines)), (True, 1201))
expect("with the switch", "access-1" in lines[1], True)
print("WORKER PASSED")
