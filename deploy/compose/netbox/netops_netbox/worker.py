"""NetBox's background worker (services/netbox.yaml): a job that was cut off, or that the queue lost, does not stay away for good.

NetBox plans the next run of a recurring job at the end of the one before, and takes one that is `running`, `scheduled` or `pending`
in its database for one that will come. A worker that was killed, PostgreSQL away for some seconds, or a database that came back
without its queue leave such rows behind. Each queue has one worker here, and between two jobs of it none of its jobs can be at
work: then such rows are closed, whoever started the job is told at the bell, and what recurs is planned again.
"""

import logging
from datetime import timedelta

from core.choices import JobStatusChoices
from core.models import Job
from django.db.models import Q
from django.utils import timezone
from django_rq.utils import reset_db_connections
from netbox.constants import RQ_QUEUE_DEFAULT
from netbox.registry import registry
from rq.job import JobStatus
from utilities.rqworker import NetBoxRQWorker

LOOK = 180  # seconds between two looks, while no job fails
FRESH = timedelta(
    minutes=10
)  # NetBox writes the row first; its task may still be on the way to the queue
CUT_OFF = (
    "Cut off: NetBox's worker was stopped or killed while this ran, or it had no database at its end. What it had started in "
    "Semaphore goes on without it: look there before you start it again."
)
LOST = "Never ran: the queue does not have it any more. Start it again."
log = logging.getLogger("netops.worker")


def put_right(queues):
    """Close what cannot be at work or come any more in `queues`, and plan the recurring jobs again. Only for their one worker,
    between two jobs."""
    there = Job.objects.filter(queue_name__in=queues)
    for job in there.filter(status=JobStatusChoices.STATUS_RUNNING):
        _close(job, CUT_OFF)
    waiting = Q(status__in=(JobStatusChoices.STATUS_PENDING, JobStatusChoices.STATUS_SCHEDULED))
    for job in there.filter(waiting, created__lt=timezone.now() - FRESH):
        if not job._rq_job_is_live():
            _close(job, LOST)
    if RQ_QUEUE_DEFAULT in queues:
        _release()
        for runner, when in registry["system_jobs"].items():
            runner.enqueue_once(**when)


def _release():
    """A branch whose merge was cut off says that it is being merged until NetBox Branching looks for such ones, within the hour. The
    next merge would count it as done (follow.py), and a push then send NetBox's old value over what somebody typed on a switch.
    Whether it was written after all, follow.py asks the database."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch

    busy = (BranchStatusChoices.MERGING, BranchStatusChoices.REVERTING)
    for branch in Branch.objects.filter(status__in=busy):
        log.warning("%s was cut off while %s, and is %s", branch, branch.status, branch.force_recover())


def _close(job, why):
    from . import proposals

    log.warning("%s (%s) is closed. %s", job, job.pk, why)
    job.terminate(status=JobStatusChoices.STATUS_ERRORED, error=why)
    proposals.clear(job)


class Worker(NetBoxRQWorker):
    def __init__(self, *args, **kwargs):
        # It looks for new jobs at least once a minute, so that `LOOK` is kept when there are none.
        super().__init__(*args, **kwargs | {"worker_ttl": 75, "maintenance_interval": LOOK})

    def run_maintenance_tasks(self):
        """At its start, and from then on between two jobs."""
        super().run_maintenance_tasks()
        self._put_right()

    def execute_job(self, job, queue):
        super().execute_job(job, queue)
        if job.get_status() != JobStatus.FINISHED:
            self._put_right()

    def _put_right(self):
        try:
            put_right(self.queue_names())
        except Exception:
            log.exception(
                "The jobs that were cut off could not be looked at; tried again in %s seconds", LOOK
            )
        finally:
            reset_db_connections()  # every job runs in a copy of this process
