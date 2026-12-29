"""Durable state of one API integration run: a per-profile lock, a suspension hold and a safe trace.

`python -m netops.api_runtime trace UUID --directory DIR` shows one transaction.
`python -m netops.api_runtime resume PROFILE --transaction UUID --by NAME --directory DIR` is the profile owner's
decision to clear the hold that this transaction set; nothing clears a hold by itself. The files are private to the
runner account, so both commands are for runner administrators only.

A trace line holds fixed words, numbers, record keys, digests of reviewed files and installed code, and who started a run
or cleared a hold: never any other provider value or the text of an error. Its IDs link the lines of these local files
only; nothing is sent to a tracing service or to the provider.
"""

import argparse
import functools
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

import requests

from netops import api_fetch, api_mapping
from netops_inventory import source

TRACE_VERSION = "1.0"  # of the fields of a line: examples/api/trace.schema.json
STAGES = frozenset(
    {
        "ingress",
        "authentication",
        "collection",
        "mapping",
        "normalization",
        "validation",
        "reconciliation",
        "receipt",
        "output",
        "downstream_execution",
        "failure_handling",
        "replay",
    }
)
OUTCOMES = frozenset({"succeeded", "failed", "rejected", "uncertain"})
CODES = frozenset(
    {
        "auth_denied",
        "credential_expired",
        "provider_unavailable",
        "rate_limited",
        "timeout",
        "connection_failed",
        "http_error",
        "schema_invalid",
        "mapping_invalid",
        "relationship_missing",
        "internal",
        "count_drop",
        "ids_missing",
        # Set only by this module.
        "run_busy",
        "suspension_unreadable",
        "alert_unconfigured",
        "hold_resumed",
    }
)
# What ties a line to its source, reviewed files and schema; a reopened or resumed transaction keeps it.
LINEAGE = (
    "source",
    "integration",
    "version",
    "definition_sha256",
    "profile",
    "profile_sha256",
    "api_version",
    "data_schema",
)
# Where a denied login can stop a run: at its first request, or at a later page.
DENIED_STAGES = ("authentication", "collection")
RECORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
# Names this platform chooses: destinations and entities.
DESTINATION = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
SPAN = re.compile(r"[0-9a-f]{16}")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_NO_LINK = getattr(os, "O_NOFOLLOW", 0)


def _digest(document):
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


@functools.cache
def _installed_code():
    """The digest of the netops sources that run here, and their release when this file is the installed one."""
    module = Path(__file__).resolve()
    digest = hashlib.sha256()
    for path in sorted(module.parent.rglob("*.py")):
        digest.update(path.relative_to(module.parent).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    identity = {"code_revision": f"sha256:{digest.hexdigest()}"}
    try:
        installed = metadata.distribution("netops-blueprint")
    except metadata.PackageNotFoundError:
        return identity
    # A release installed elsewhere on this system does not name the code of a source checkout.
    if Path(installed.locate_file(f"netops/{module.name}")).resolve() == module:
        identity["release"] = installed.version
    return identity


def _code():
    """_installed_code() and, where the job's working directory is a Git checkout, the commit at its HEAD."""
    environment = {name: item for name, item in os.environ.items() if not name.startswith("GIT_")}
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return _installed_code()
    return _installed_code() | ({"git_head": head} if COMMIT.fullmatch(head) else {})


def _line(transaction_id, lineage, code_identity, span, parent, stage, outcome, **fields):
    """One trace line; absent values are left out."""
    line = {
        "schema_version": TRACE_VERSION,
        "transaction_id": transaction_id,
        "correlation_id": transaction_id,
        "trace_id": uuid.UUID(transaction_id).hex,
        "span_id": span,
        "parent_span_id": parent,
        "time": _now(),
        "stage": stage,
        "outcome": outcome,
        **lineage,
        **code_identity,
        **fields,
    }
    return {name: item for name, item in line.items() if item is not None}


def _check_transaction(transaction_id):
    """Only the canonical spelling: it is also a file name."""
    try:
        canonical = str(uuid.UUID(transaction_id)) if isinstance(transaction_id, str) else None
    except ValueError:
        canonical = None
    if canonical is None or canonical != transaction_id:
        raise ValueError("transaction id must be a UUID")


def _check_profile_id(profile_id):
    if not (isinstance(profile_id, str) and api_fetch.ID.fullmatch(profile_id)):
        raise ValueError("invalid API profile id")


def _check_person(name):
    """An account in Semaphore, or whoever an administrator names: one line of text."""
    if not (isinstance(name, str) and name.strip() and len(name) <= 255 and name.isprintable()):
        raise ValueError("invalid name of a person")


def _now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _trace_path(directory, transaction_id):
    return Path(directory) / "traces" / f"{transaction_id}.jsonl"


def _hold_path(directory, profile_id):
    return Path(directory) / "holds" / f"{profile_id}.json"


def _private(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def _sync_directory(directory):
    """Make a new, replaced or removed name in `directory` survive a power loss."""
    if os.name == "posix":
        handle = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _append(path, lines):
    """Add the lines and flush them to disk together."""
    data = "".join(
        json.dumps(line, separators=(",", ":"), allow_nan=False) + "\n" for line in lines
    ).encode()
    try:
        _private(path.parent)
        created = not path.exists()
        handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NO_LINK, 0o600)
        with os.fdopen(handle, "ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if created:
            _sync_directory(path.parent)
            _sync_directory(path.parent.parent)
    except OSError:
        raise ValueError("trace could not be written") from None


def trace(directory, transaction_id):
    """Every recorded event of one transaction, oldest first."""
    _check_transaction(transaction_id)
    path = _trace_path(directory, transaction_id)
    try:
        if path.is_symlink():
            raise ValueError("trace is unreadable")
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    except FileNotFoundError:
        raise ValueError("transaction not found") from None
    except (OSError, ValueError):
        raise ValueError("trace is unreadable") from None
    if not events or not all(
        isinstance(event, dict) and event.get("transaction_id") == transaction_id for event in events
    ):
        raise ValueError("trace is unreadable")
    return events


def _root_span(events):
    """The first span of a trace, after checking that every line belongs to the one correlated trace."""
    transaction_id = events[0]["transaction_id"]
    linked = (transaction_id, uuid.UUID(transaction_id).hex)
    root = events[0].get("span_id")
    if not (isinstance(root, str) and SPAN.fullmatch(root)) or any(
        (event.get("correlation_id"), event.get("trace_id")) != linked for event in events
    ):
        raise ValueError("transaction has no matching trace")
    return root


def _hold(directory, profile_id):
    """The hold of a profile, None without one, or {} for one that cannot be read: still a hold."""
    try:
        data = _hold_path(directory, profile_id).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        hold = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    required = {*LINEAGE, "code", "stage", "owner", "transaction_id"} - {"api_version"}
    if not (isinstance(hold, dict) and required <= hold.keys()):
        return {}
    if not (isinstance(hold["code"], str) and hold["code"] in CODES):
        return {}
    return hold


def held(directory, profile_id):
    """The safe code of the hold on a profile, or None; reads only."""
    _check_profile_id(profile_id)
    hold = _hold(directory, profile_id)
    return None if hold is None else hold.get("code", "suspension_unreadable")


def _lock(directory, profile_id):
    """An open, exclusively locked descriptor of the profile's lock file, or None while another run has it."""
    import fcntl  # the runner is Linux; the editor imports this module's users on any system

    path = Path(directory) / "locks" / f"{profile_id}.lock"
    try:
        _private(path.parent)
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | _NO_LINK, 0o600)
    except OSError:
        raise ValueError("run lock is unavailable") from None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(handle)
        return None
    except OSError:
        os.close(handle)
        raise ValueError("run lock is unavailable") from None
    return handle


def _alert(text):
    """Post one message to the runtime's Teams webhook: (safe failure code or None, HTTP status or None).

    It leaves like the other HTTPS calls of the jobs: through the company's web proxy where there is one, with the same
    trust. No redirect is followed and no netrc setting is read.
    """
    url = os.environ.get("NETOPS_API_ALERT_URL", "")
    try:
        parts = urlsplit(url)
        _ = parts.port  # ValueError when it is no number
    except ValueError:
        return "alert_unconfigured", None
    if not (
        parts.scheme == "https"
        and parts.hostname
        and parts.username is None
        and parts.password is None
        and url.isascii()
        and url.isprintable()
        and " " not in url
    ):
        return "alert_unconfigured", None
    card = {
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [{"type": "TextBlock", "text": text, "wrap": True}],
    }
    message = {
        "type": "message",
        "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
    }
    try:
        return None, source.request("POST", url, json=message).status_code
    except source.Refusal as refusal:
        return "http_error", refusal.status
    except requests.Timeout:
        return "timeout", None
    except (OSError, ValueError):
        return "connection_failed", None


class Run:
    """One transaction of an integration; `with` holds its profile's lock and refuses a suspended profile.

    `directory` is the runner's trusted output folder. `transaction_id` reopens the trace of an earlier run of the
    same definition and profile, for work that follows from it. `task` is the run in Semaphore and `by` the account that
    started it, empty for a schedule: its first line keeps both.
    """

    def __init__(self, directory, definition, profile, *, transaction_id=None, task="", by=""):
        integration, profile_id, owner = definition["id"], profile["id"], profile["owner"]
        _check_profile_id(profile_id)
        if not (
            api_mapping.NAME.fullmatch(integration)
            and definition["profile"] == profile_id
            and api_fetch.OWNER.fullmatch(owner)
        ):
            raise ValueError("definition does not match its approved API profile")
        if task and not (task.isascii() and task.isdecimal()):
            raise ValueError("invalid task")
        if by:
            _check_person(by)
        self._started = {"task": int(task) if task else None, "by": by or None}
        self.directory = Path(directory)
        self.lineage = {
            "source": profile_id,
            "integration": integration,
            "version": definition["version"],
            "definition_sha256": _digest(definition),
            "profile": profile_id,
            "profile_sha256": _digest(profile),
            "data_schema": f"sha256:{_digest(api_mapping._schema())}",
        }
        if api_version := definition["operation"].get("api_version"):
            self.lineage["api_version"] = api_version
        # A reopened trace continues below its first span.
        self._parent = None
        if transaction_id is None:
            transaction_id = str(uuid.uuid4())
        else:
            events = trace(self.directory, transaction_id)
            if any(event.get(name) != item for event in events for name, item in self.lineage.items()):
                raise ValueError("transaction has no matching trace")
            self._parent = _root_span(events)
        self.transaction_id = transaction_id
        self._code = _code()
        self._span = None
        self._owner = owner
        self._handle = None
        self._last = time.monotonic()

    def __enter__(self):
        profile_id = self.lineage["profile"]
        handle = _lock(self.directory, profile_id)
        if handle is None:
            self.event("ingress", "rejected", code="run_busy")
            raise ValueError("another run of this integration profile is in progress")
        code = held(self.directory, profile_id)
        if code:
            os.close(handle)
            self.event("ingress", "rejected", code=code)
            raise ValueError("integration profile is suspended; its owner must resume it")
        self._handle = handle
        return self

    def __exit__(self, *exception):
        os.close(self._handle)  # releases the lock
        self._handle = None

    def event(
        self,
        stage,
        outcome="succeeded",
        *,
        code=None,
        status=None,
        record=None,
        entity=None,
        destination=None,
        retry=0,
        count=None,
    ):
        """Append one stage to the transaction's trace and flush it to disk, or raise ValueError.

        `record` is the source's key of one record; a key that could be free text is kept as its digest.
        """
        line = self._build(
            self._span or self._parent,
            stage,
            outcome,
            code=code,
            status=status,
            record=record,
            entity=entity,
            destination=destination,
            retry=retry,
            count=count,
        )
        self._write([line])

    def records(self, stage, entries, outcome="succeeded"):
        """One event for each (record key, entity) of `entries`, all flushed to disk at once."""
        lines = []
        for record, entity in entries:
            parent = self._span or (lines[0]["span_id"] if lines else self._parent)
            lines.append(self._build(parent, stage, outcome, record=record, entity=entity))
        if lines:
            self._write(lines)

    def _write(self, lines):
        _append(_trace_path(self.directory, self.transaction_id), lines)
        self._span = self._span or lines[0]["span_id"]

    def _build(
        self,
        parent,
        stage,
        outcome,
        *,
        code=None,
        status=None,
        record=None,
        entity=None,
        destination=None,
        retry=0,
        count=None,
    ):
        if not (
            stage in STAGES
            and outcome in OUTCOMES
            and (code is None or code in CODES)
            and (status is None or type(status) is int and 100 <= status <= 599)
            and (record is None or (type(record) is int and record >= 0) or isinstance(record, str))
            and all(
                name is None or (isinstance(name, str) and DESTINATION.fullmatch(name))
                for name in (entity, destination)
            )
            and type(retry) is int
            and 0 <= retry <= 1000
            and (count is None or type(count) is int and count >= 0)
        ):
            raise ValueError("invalid trace event")
        if isinstance(record, str) and not RECORD.fullmatch(record):
            record = f"sha256:{hashlib.sha256(record.encode(errors='surrogatepass')).hexdigest()}"
        now = time.monotonic()
        duration, self._last = round((now - self._last) * 1000), now
        return _line(
            self.transaction_id,
            self.lineage,
            self._code,
            secrets.token_hex(8),
            parent,
            stage,
            outcome,
            duration_ms=duration,
            code=code,
            status=status,
            record=record,
            entity=entity,
            destination=destination,
            retries=retry,
            count=count,
            **(self._started if stage == "ingress" else {}),
        )

    def suspend(self, code, *, stage):
        """Hold the profile until its owner resumes it, then alert that owner to the stage that failed.

        The hold is on disk before the alert is tried, and a failed alert leaves it there. The first cause stays.
        """
        if code not in CODES or stage not in DENIED_STAGES:
            raise ValueError("invalid suspension")
        profile_id = self.lineage["profile"]
        if _hold(self.directory, profile_id) is not None:
            return
        self._write_hold(
            {
                **self.lineage,
                "code": code,
                "stage": stage,
                "owner": self._owner,
                "transaction_id": self.transaction_id,
                "time": _now(),
            }
        )
        failure, status = _alert(
            f"NetOps suspended an API profile. Owner: {self._owner}. Profile: {profile_id}. "
            f"Integration: {self.lineage['integration']}. Stage: {stage}. Reason: {code}. "
            f"Transaction: {self.transaction_id}. Its runs are refused until the owner resumes it."
        )
        self.event("failure_handling", code=code)
        self.event(
            "failure_handling",
            "failed" if failure else "succeeded",
            code=failure,
            status=status,
            destination="owner_alert",
        )

    def _write_hold(self, hold):
        path = _hold_path(self.directory, self.lineage["profile"])
        try:
            _private(path.parent)
            handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".hold-")  # mode 0600
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(json.dumps(hold, separators=(",", ":")).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            _sync_directory(path.parent)
            _sync_directory(self.directory)
        except OSError:
            raise ValueError("API profile suspension could not be recorded") from None


def resume(directory, profile_id, transaction_id, *, by):
    """Clear the hold that exactly this transaction set, after recording in its trace who decided that."""
    _check_profile_id(profile_id)
    _check_transaction(transaction_id)
    _check_person(by)
    handle = _lock(directory, profile_id)
    if handle is None:
        raise ValueError("another run of this integration profile is in progress")
    try:
        hold = _hold(directory, profile_id)
        if hold is None:
            raise ValueError("integration profile is not suspended")
        if not hold:
            raise ValueError("suspension record is unreadable; a runner administrator must examine it")
        if hold["transaction_id"] != transaction_id:
            raise ValueError("another transaction suspended this integration profile")
        line = _line(
            transaction_id,
            {name: hold[name] for name in LINEAGE if name in hold},
            _code(),
            secrets.token_hex(8),
            _root_span(trace(directory, transaction_id)),
            "failure_handling",
            "succeeded",
            code="hold_resumed",
            owner=hold["owner"],
            by=by,
        )
        _append(_trace_path(directory, transaction_id), [line])
        path = _hold_path(directory, profile_id)
        try:
            path.unlink()
            _sync_directory(path.parent)
        except OSError:
            raise ValueError("suspension could not be cleared") from None
    finally:
        os.close(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m netops.api_runtime", description="Search and resume API integration runs."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("trace", help="every recorded stage of one transaction")
    search.add_argument("transaction")
    clear = commands.add_parser("resume", help="the profile owner's decision to run it again")
    clear.add_argument("profile")
    clear.add_argument("--transaction", required=True, help="the transaction that suspended it")
    clear.add_argument("--by", required=True, metavar="NAME", help="the person who decided it")
    for command in (search, clear):
        command.add_argument("--directory", type=Path, required=True, help="the runner's output folder")
    args = parser.parse_args(argv)
    try:
        if args.command == "trace":
            for event in trace(args.directory, args.transaction):
                print(json.dumps(event, separators=(",", ":")))
        else:
            resume(args.directory, args.profile, args.transaction, by=args.by)
            print(f"profile {args.profile} resumed after transaction {args.transaction}")
    except ValueError as error:
        # Every ValueError raised here has a fixed message.
        print(f"refused: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
