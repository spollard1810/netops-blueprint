"""Release gate: the browser gate's export becomes a reviewed job of this installation, and runs.

    .venv/bin/python -m lab.release_controller    in a disposable lab/vm.sh 24.04 guest, after lab.release_install

Takes ~/browser-export/approved_lab.json, proposal.yml, renamed.json and renamed.yml exactly as the editor wrote them.
A synthetic author proposes the definition to network/settings and the enrollment (profile, job, login grant) to
network/blueprint. Gitea must refuse the author alone and take the approval of the synthetic reviewer
(lab.release_review) for exactly that content. The job then runs in Semaphore, with its login from OpenBao, against a
synthetic HTTPS source on this guest. The source here has another address than the browser gate's, so the enrollment
pins this profile (profile_sha256) in the same reviewed change; the definitions and their digests stay as exported.

The source then renames a field: the job holds the old snapshot until the remapped definition and its digest are
reviewed, publishes the same records, and the reviewed way back does so from the original source, all with the same
job objects. A later move of the profile does not merge on an approval of an earlier commit, and once reviewed the job
refuses the stale pin before it reads any login.
"""

import json
import operator
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from base64 import b64decode, b64encode
from contextlib import chdir, contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import yaml

from lab import release_review
from lab.https import server
from lab.release_evidence import publish
from netops import api_fetch, api_job
from tools.setup.services import (
    BLUEPRINT,
    FOUNDATION,
    ROOT,
    STATE,
    Jobs,
    Vault,
    check_state,
    compose,
    follow,
    git,
    gitea,
    inside,
    reviewed,
    run,
    script,
    settings,
)
from tools.setup.upkeep import alone
from tools.setup.yours import REPOSITORY as SETTINGS
from tools.setup.yours import STATUS

EXPORT = Path.home() / "browser-export"
AUTHOR = "lab-author"
NAME = "approved_lab"
PROFILE = "inventory_read"
JOB = f"api_{NAME}"
LOGIN = "api-inventory-read/read"
DEFINITION = f"inventory/integrations/{NAME}.json"
PROFILES = "automation/api-profiles.json"
CATALOG = "automation/catalog.yml"
SECRETS = "automation/secrets.yml"
JOBS_PAGE = "docs/jobs.md"
PROJECT = "NetOps automatic"
RUNNER_FILES = "/var/lib/semaphore/netops-api"


def require(condition, failure):
    if not condition:
        raise SystemExit(f"release_controller failed: {failure}")


def passed(label):
    print("ok  ", label, flush=True)


def wait(label, test, limit=1500):
    deadline = time.monotonic() + limit
    while not test():
        require(time.monotonic() < deadline, f"{label}: not in time")
        time.sleep(5)
    passed(label)


def guard():
    release_review.guard()
    require(release_review.INSTANCE.read_text().strip() == "netops-24.04", "not the 24.04 lab guest")
    require((STATE / "installed").is_file(), "the platform is not installed")
    evidence = Path(os.environ.get("NETOPS_GATE_RESULT", ""))
    require(
        evidence.is_absolute() and not evidence.exists(),
        "NETOPS_GATE_RESULT must name a new absolute file",
    )
    with alone(wait=True):
        require(not git("status", "--porcelain"), "the checkout has uncommitted changes")
        follow()
    for repository in (BLUEPRINT, SETTINGS):
        rule = gitea().call("GET", f"/repos/{repository}/branch_protections/main")
        require(
            rule["required_approvals"] >= 1 and rule["dismiss_stale_approvals"],
            "independent review is not enforced",
        )


def artifacts():
    """[(definition bytes, proposal text)] of the first and the remapped export, as the browser gate wrote them."""
    pairs = [
        (EXPORT / f"{NAME}.json", EXPORT / "proposal.yml"),
        (EXPORT / "renamed.json", EXPORT / "renamed.yml"),
    ]
    require(
        all(path.is_file() and not path.is_symlink() for pair in pairs for path in pair),
        "the browser gate's export is missing",
    )
    return [(data.read_bytes(), proposal.read_text(encoding="utf-8")) for data, proposal in pairs]


def profile_for(url):
    """The browser gate's profile, at this guest's source: the definition names it and stays as exported."""
    return {
        "id": PROFILE,
        "url": url,
        "path": "/devices",
        "auth": "bearer",
        "owner": "synthetic-network",
        "management_sources": ["IPAddress"],
        "timeout": 10,
        "rate": 2,
        "max_pages": 3,
        "api_version": "2.0",
        "query": {},
        "headers": {},
    }


def bound(data, exported, profile):
    """(definition, proposal) for this profile: the export with only its profile pin renewed, or nothing."""
    with tempfile.TemporaryDirectory() as temp, chdir(temp):
        # Validation reads the contract from the checkout: give it the reviewed one.
        schema = Path("examples/canonical.schema.json")
        schema.parent.mkdir()
        shutil.copyfile(ROOT / schema, schema)
        Path(DEFINITION).parent.mkdir(parents=True)
        Path(DEFINITION).write_bytes(data)
        Path(PROFILES).parent.mkdir()
        Path(PROFILES).write_text(json.dumps({PROFILE: profile}), encoding="utf-8")
        definition = api_job.load(NAME)
        require(
            definition["profile"] == PROFILE
            and definition["operation"]["records"] == "data.devices"
            and definition["request"]["pagination"] == {"mode": "link", "max_pages": 3},
            "the export is not the qualified definition",
        )
        api_fetch.check_binding(definition, profile)
        proposal = api_job.proposal(definition)
    pins = re.findall(r'profile_sha256: "([0-9a-f]{64})"', exported)
    require(
        len(pins) == 1 and proposal == exported.replace(pins[0], api_job.digest(profile)),
        "the exported proposal does not enroll the definition",
    )
    return definition, proposal


def input_only(original, exported, renamed, renamed_exported):
    """Stops unless the remap changes the renamed source field and the digest that pins it, nothing for consumers."""
    before, after = api_job.digest(original), api_job.digest(renamed)
    require(
        before != after and renamed_exported == exported.replace(before, after),
        "the remap proposal changes more than the definition digest",
    )
    expected = [
        mapping | {"source": "DeviceName"} if mapping["source"] == "Caption" else mapping
        for mapping in original["mappings"]
    ]
    destination = operator.itemgetter("destination")
    require(
        sorted(renamed["mappings"], key=destination) == sorted(expected, key=destination)
        and all(renamed[key] == original[key] for key in ("id", "profile", "request")),
        "the remap changes more than the renamed source field",
    )


def enrollment(base, proposal, definition, profile):
    """The release files with exactly the proposal's lines and the profile added."""

    def line(prefix):
        found = [row for row in proposal.splitlines() if row.startswith(prefix)]
        require(len(found) == 1, "unexpected proposal layout")
        return found[0]

    catalog = base[CATALOG].rstrip("\n") + f"\n{line(f'  {JOB}: {{')}\n"
    grants = base[SECRETS].replace("\njobs:\n", f"\n{line(f'  {LOGIN}: ')}\njobs:\n", 1)
    grants = grants.rstrip("\n") + f"\n{line(f'  {JOB}: [')}\n"
    entry = {
        "access": "read",
        "scope": "one-approved-api-profile",
        "output": "private-canonical-snapshot",
        "approval": "reviewed-policy-file",
        "api_profile": PROFILE,
        "survey": [],
        "playbook": api_job.PLAYBOOK,
        "definition_sha256": api_job.digest(definition),
        "profile_sha256": api_job.digest(profile),
    }
    old, new = yaml.safe_load(base[CATALOG]), yaml.safe_load(catalog)
    require(
        JOB not in old["jobs"] and new == old | {"jobs": old["jobs"] | {JOB: entry}},
        "the catalog change is not exactly the reviewed job",
    )
    old, new = yaml.safe_load(base[SECRETS]), yaml.safe_load(grants)
    require(
        LOGIN not in old["paths"]
        and new
        == old
        | {
            "paths": old["paths"] | {LOGIN: {"NETOPS_API_TOKEN": "token"}},
            "jobs": old["jobs"] | {JOB: [LOGIN]},
        },
        "the login grant is not exactly the profile's",
    )
    profiles = json.loads(base[PROFILES])
    require(PROFILE not in profiles, "the profile is registered already")
    page = base[JOBS_PAGE] + f"\n`{JOB}` reads the synthetic collection of the release gate.\n"
    texts = {
        PROFILES: json.dumps(profiles | {PROFILE: profile}, indent=2) + "\n",
        CATALOG: catalog,
        SECRETS: grants,
        JOBS_PAGE: page,
    }
    return {path: text.encode() for path, text in texts.items()}


def blob(path):
    found = gitea().call("GET", f"/repos/{BLUEPRINT}/contents/{path}?ref=main")
    return b64decode(found["content"]).decode()


def commit(author, repository, files, branch, new_branch=None):
    """The commit that puts {path: bytes} on `branch`, or on `new_branch` started from it."""
    rows = []
    for path, data in files.items():
        now = author.call("GET", f"/repos/{repository}/contents/{path}?ref={branch}", missing=True)
        row = {"path": path, "content": b64encode(data).decode()}
        rows.append(
            row | ({"operation": "update", "sha": now["sha"]} if now else {"operation": "create"})
        )
    body = {"branch": branch, "message": "Lab release gate", "files": rows}
    if new_branch:
        body["new_branch"] = new_branch
    return author.call("POST", f"/repos/{repository}/contents", body)["commit"]["sha"]


def propose(author, repository, files):
    """(number, head commit, branch) of a pull request by the synthetic author."""
    branch = "lab-" + secrets.token_hex(4)
    head = commit(author, repository, files, "main", branch)
    body = {"head": branch, "base": "main", "title": f"Lab release gate: {', '.join(files)}"}
    pull = author.call("POST", f"/repos/{repository}/pulls", body)
    require(pull["head"]["sha"] == head, "the pull request is not at the proposed commit")
    return pull["number"], head, branch


def ask(author, path, body):
    """The reply to one write as the author, once Gitea has finished working out whether it can merge."""
    for _ in range(12):
        reply = author.session.post(author.base + path, json=body, timeout=60)
        if "try again later" not in reply.text.lower():
            break
        time.sleep(5)
    return reply


def refused_alone(author, repository, number, head):
    """Gitea takes neither the author's own approval nor their merge, and the platform's not without somebody else's approval."""
    path = f"/repos/{repository}/pulls/{number}"
    own = ask(author, f"{path}/reviews", {"event": "APPROVED", "commit_id": head})
    require(
        own.status_code == 422 and "approve" in own.text.lower(), "the author approved their own change"
    )
    for who, why in ((author, "not allowed to merge"), (gitea(), "approv")):
        merging = ask(who, f"{path}/merge", {"Do": "merge", "head_commit_id": head})
        require(
            merging.status_code == 405 and why in merging.text.lower(),
            f"the merge was not refused with: {why}",
        )
    require(not gitea().call("GET", path)["merged"], "the unapproved change was merged")
    passed(f"{repository} #{number}: denied to the author alone")


def merge(repository, number, head):
    """Nobody presses Merge: the settings timer does it, within a minute after the approval."""
    path = f"/repos/{repository}/pulls/{number}"
    wait(f"{repository} #{number}: merged by the platform", lambda: gitea().call("GET", path)["merged"])
    require(gitea().call("GET", path)["head"]["sha"] == head, "another commit was merged")


def checked(commit_, context=None):
    """True once the required check accepts a commit; stops when it refuses it."""
    if context is None:
        state = check_state(commit_)
    else:
        found = gitea().call("GET", f"/repos/{SETTINGS}/commits/{commit_}/status", missing=True) or {}
        state = next(
            (s["status"] for s in found.get("statuses") or [] if s["context"] == context), "pending"
        )
    require(state not in ("failure", "error"), "the required check refused the change")
    return state == "success"


def publish_definition(author, data):
    """The definition is a setting: reviewed in network/settings, then on top of the code by the settings timer."""
    files = {DEFINITION: data}
    number, head, _ = propose(author, SETTINGS, files)
    wait("the settings proposal passes its check", lambda: checked(head, STATUS))
    refused_alone(author, SETTINGS, number, head)
    release_review.approve(SETTINGS, number, head, files)
    # The timer puts it on the code by a second pull request, which needs its own approval of the same content.
    with release_review.reviewing(files):
        merge(SETTINGS, number, head)
        path = ROOT / DEFINITION
        wait(
            "the reviewed definition is live",
            lambda: path.is_file() and path.read_bytes() == data,
            2400,
        )


def publish_release(author, files):
    """A protected change of the release: checked, refused to its author alone, reviewed, merged."""
    number, head, _ = propose(author, BLUEPRINT, files)
    wait("the release change passes its check", lambda: checked(head), 2400)
    refused_alone(author, BLUEPRINT, number, head)
    release_review.approve(BLUEPRINT, number, head, files)
    merge(BLUEPRINT, number, head)
    with alone(wait=True):
        follow()


def publish_enrollment(author, proposal, definition, profile):
    base = {path: blob(path) for path in (PROFILES, CATALOG, SECRETS, JOBS_PAGE)}
    publish_release(author, enrollment(base, proposal, definition, profile))


def publish_remap(author, data, replaced, definition):
    """The new definition as a setting, then only its digest in the job catalog, which raw settings cannot move."""
    publish_definition(author, data)
    catalog, before = blob(CATALOG), api_job.digest(replaced)
    require(catalog.count(before) == 1, "the job catalog does not pin the replaced definition")
    publish_release(author, {CATALOG: catalog.replace(before, api_job.digest(definition)).encode()})


def apply_enrollment(token):
    """What an operator does after the merge: policies, the synthetic login, the job templates."""
    script("openbao.sh", "policies")
    Vault().put(LOGIN, token=token)
    reviewed("semaphore-objects.sh", lambda *shown: None)
    passed("the job is enrolled in the existing projects")


def job(semaphore):
    """(task id, status, output) of one run of the job in project NetOps automatic."""
    base = f"/project/{semaphore.project(PROJECT)}"
    template = next(
        t["id"] for t in semaphore.http.call("GET", base + "/templates") if t["name"] == JOB
    )
    body = {"template_id": template, "message": "release gate"}
    task = semaphore.http.call("POST", base + "/tasks", body)["id"]
    deadline = time.monotonic() + 900
    while True:
        status = semaphore.http.call("GET", f"{base}/tasks/{task}")["status"]
        if status in ("success", "error", "stopped"):
            break
        require(time.monotonic() < deadline, "the job did not finish")
        time.sleep(2)
    for _ in range(10):  # the last lines are written a moment after the task has finished
        rows = semaphore.http.call("GET", f"{base}/tasks/{task}/output") or []
        if any("PLAY RECAP" in row["output"] for row in rows):
            break
        time.sleep(1)
    return task, status, "\n".join(row["output"] for row in rows)


def audit():
    return inside("openbao", "cat", "/openbao/logs/audit.log")


def reads():
    """Allowed reads of the profile's login by the automatic project, from OpenBao's audit log."""
    count = 0
    for row in audit().splitlines():
        entry = json.loads(row)
        request, identity = entry.get("request") or {}, entry.get("auth") or {}
        count += (
            entry["type"] == "response"
            and not entry.get("error")
            and request.get("path") == f"netops/data/{LOGIN}"
            and (identity.get("metadata") or {}).get("role_name") == "netops-auto"
        )
    return count


def runner_files(command, *args):
    """In a runner container of its own: one that waits for jobs ends with the next job."""
    flags = ("run", "--rm", "--no-deps", "-T", "--user", "semaphore", "--entrypoint", command)
    return compose(*flags, "runner", *args)


def runner_file(name):
    return runner_files("cat", f"{RUNNER_FILES}/{name}")


def controller_objects(semaphore):
    """Every job template of every project."""
    return {
        (project["id"], template["id"], template["name"])
        for project in semaphore.http.call("GET", "/projects")
        for template in semaphore.http.call("GET", f"/project/{project['id']}/templates")
    }


def business():
    """What consumers read of the snapshot: everything but the lineage of the run that made it."""
    records = json.loads(runner_file(f"{NAME}.json"))
    return [
        {key: record[key] for key in ("device", "endpoint", "vlan", "observation")}
        for record in records
    ]


def published(semaphore, definition, profile):
    """(task id, output) of a run that must publish both records."""
    task, status, output = job(semaphore)
    require(status == "success", "the job failed")
    snapshot_checked(output, definition, profile)
    return task, output


def remapped(author, semaphore, state, profile, first, second):
    """The source renames Caption and back; `first` and `second` are (bytes, definition) before and after.

    Returns the outputs of the three runs.
    """
    (data, definition), (renamed_data, renamed) = first, second
    objects, records = controller_objects(semaphore), business()
    state["field"] = "DeviceName"
    held = runner_file(f"{NAME}.json")
    _, status, broken = job(semaphore)
    require(
        status == "error" and "2 rejected rows" in broken and runner_file(f"{NAME}.json") == held,
        "the renamed source did not hold the snapshot",
    )
    passed("the renamed source is refused and the old snapshot stays")

    publish_remap(author, renamed_data, definition, renamed)
    _, output = published(semaphore, renamed, profile)
    require(business() == records, "the remapped definition changed what consumers read")
    passed("the reviewed remap publishes the same records")

    publish_remap(author, data, renamed, definition)
    state["field"] = "Caption"
    _, restored = published(semaphore, definition, profile)
    require(business() == records, "the way back changed what consumers read")
    require(
        controller_objects(semaphore) == objects, "a changed mapping made or changed controller objects"
    )
    passed("the reviewed way back publishes the same records with the same job")
    return [broken, output, restored]


def snapshot_checked(output, definition, profile):
    """The run published exactly the two records, and its trace shows the authenticated collection."""
    found = re.search(r"2 records, \d+ warnings, transaction ([0-9a-f-]{36}), snapshot written", output)
    require(found, "the job did not publish both records")
    transaction = found[1]
    require(
        len(json.loads(runner_file(f"{NAME}.json"))) == 2, "the snapshot does not hold both records"
    )
    events = [json.loads(row) for row in runner_file(f"traces/{transaction}.jsonl").splitlines()]
    require(
        events
        and all(
            event["transaction_id"] == transaction
            and event["definition_sha256"] == api_job.digest(definition)
            and event["profile_sha256"] == api_job.digest(profile)
            for event in events
        )
        and any(
            event["stage"] == "authentication"
            and event["outcome"] == "succeeded"
            and event.get("status") == 200
            for event in events
        )
        and any(event["stage"] == "output" and event["outcome"] == "succeeded" for event in events),
        "the trace does not show the authenticated run",
    )
    passed("the job published through its OpenBao login")


def deny_profile_change(author, semaphore, profile, url, requests):
    """Moving the profile to `url` needs a current approval, and even then the job refuses the stale pin.

    `requests`: what either source took so far. Returns the output of the refused job.
    """
    note = {
        JOBS_PAGE: (blob(JOBS_PAGE) + "\nThe release gate proposes a profile change next.\n").encode()
    }
    number, approved, branch = propose(author, BLUEPRINT, note)
    release_review.approve(BLUEPRINT, number, approved, note)
    profiles = json.loads(blob(PROFILES))
    profiles[PROFILE] = profile | {"url": url}
    moved = {PROFILES: (json.dumps(profiles, indent=2) + "\n").encode()}
    head = commit(author, BLUEPRINT, moved, branch)
    path = f"/repos/{BLUEPRINT}/pulls/{number}"
    wait(
        "the pull request holds the profile change",
        lambda: gitea().call("GET", path)["head"]["sha"] == head,
    )
    wait("the profile change passes the code's checks", lambda: checked(head), 2400)
    earlier = [
        review
        for review in gitea().call("GET", f"{path}/reviews")
        if review["user"]["login"] == release_review.REVIEWER and review["commit_id"] == approved
    ]
    require(
        earlier and all(review["stale"] or review["dismissed"] for review in earlier),
        "the approval of the earlier commit still counts",
    )
    refused_alone(author, BLUEPRINT, number, head)
    # Even reviewed: the job holds its profile to the reviewed pin before it reads a login.
    release_review.approve(BLUEPRINT, number, head, note | moved)
    merge(BLUEPRINT, number, head)
    with alone(wait=True):
        follow()
    before = [len(taken) for taken in requests], reads(), runner_file(f"{NAME}.json")
    _, status, output = job(semaphore)
    require(
        status == "error" and "profile_sha256" in output, "the job did not refuse the stale profile pin"
    )
    require(
        before == ([len(taken) for taken in requests], reads(), runner_file(f"{NAME}.json")),
        "the refused job reached a source, its login or the snapshot",
    )
    passed("the job refused the moved profile")
    return output


def history_checked(token, output):
    """No retained surface holds the synthetic login or a source value that no mapping selects."""
    logs = subprocess.run(
        ["docker", "compose", "-p", settings.get("COMPOSE_PROJECT_NAME"), "--env-file"]
        + ["state/foundation/compose.env", "-f", "deploy/compose/compose.yaml", "logs", "--no-color"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
        timeout=600,
    ).stdout.decode(errors="replace")
    surfaces = (
        output,
        logs,
        audit(),
        inside("postgres", "pg_dump", "-U", "postgres", "--data-only", "semaphore"),
        runner_files("find", RUNNER_FILES, "-type", "f", "-exec", "cat", "{}", "+"),
    )
    markers = (token, "UNSELECTED-MARKER", "198.51.100.21", "198.51.100.22")
    require(all(surfaces), "a history surface could not be read")
    require(
        not any(marker in text for marker in markers for text in surfaces),
        "a retained history holds the login or an unselected value",
    )
    passed("job history, logs, audit and runner files hold no login and no unselected value")


@contextmanager
def source(address, token):
    """(url, certificate, state) of a two-page HTTPS source that wants this bearer token.

    `state`: the "requests" it took, and the "field" that now holds a device's name.
    """
    devices = json.loads((ROOT / "examples" / "api" / "sample.json").read_bytes())["data"]["devices"]
    state = {"requests": [], "field": "Caption"}

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if self.headers.get_all("Authorization") != [f"Bearer {token}"]:
                self.send_error(401)
                return
            if path != "/devices" or query not in ("", "page=2"):
                self.send_error(404)
                return
            state["requests"].append(self.path)
            rows = [
                {state["field"] if key == "Caption" else key: value for key, value in device.items()}
                for device in (devices[1:] if query else devices[:1])
            ]
            data = json.dumps({"data": {"devices": rows}}).encode()
            self.send_response(200)
            if not query:
                self.send_header("Link", '</devices?page=2>; rel="next"')
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-API-Version", "2.0")
            self.end_headers()
            self.wfile.write(data)

    with server(Endpoint, host=address) as (url, certificate):
        yield url, certificate, state


@contextmanager
def trusted(*certificates):
    """The runner trusts the sources while the block runs; written in place because the file is bind-mounted."""
    bundle = FOUNDATION / "ca-bundle.crt"
    before = bundle.read_bytes()
    bundle.write_bytes(
        before + b"".join(Path(certificate).read_bytes() for certificate in certificates)
    )
    try:
        yield
    finally:
        bundle.write_bytes(before)


def gate():
    guard()
    (data, exported), (renamed_data, renamed_exported) = artifacts()
    network = f"{settings.get('COMPOSE_PROJECT_NAME')}_default"
    # The source listens where the runner's network reaches this guest, and nowhere else.
    address = run(
        "docker", "network", "inspect", network, "--format", "{{(index .IPAM.Config 0).Gateway}}"
    ).strip()
    token = secrets.token_urlsafe(32)
    # The second source is where the denied change would send the job.
    with (
        source(address, token) as (url, certificate, state),
        source(address, token) as (other_url, other_certificate, strayed),
        trusted(certificate, other_certificate),
    ):
        profile = profile_for(url)
        author = release_review.account(AUTHOR, SETTINGS, BLUEPRINT)
        semaphore = Jobs()

        started = time.monotonic()
        definition, proposal = bound(data, exported, profile)
        publish_definition(author, data)
        publish_enrollment(author, proposal, definition, profile)
        apply_enrollment(token)
        before = reads()
        task, status, output = job(semaphore)
        require(status == "success", "the job failed")
        # Monotonic time of this boot: comparable with the start of a browser session on the same guest.
        published_at = time.monotonic()

        snapshot_checked(output, definition, profile)
        require(
            state["requests"] == ["/devices", "/devices?page=2"], "the source was not read as approved"
        )
        require(reads() > before, "the job did not take its login from OpenBao")
        renamed, _ = bound(renamed_data, renamed_exported, profile)
        input_only(definition, exported, renamed, renamed_exported)
        runs = remapped(author, semaphore, state, profile, (data, definition), (renamed_data, renamed))
        taken = state["requests"], strayed["requests"]
        refused = deny_profile_change(author, semaphore, profile, other_url, taken)
        history_checked(token, "\n".join([output, *runs, refused]))
    publish(
        {
            "reviewed": True,
            "controller": True,
            "history_checked": True,
            "denied": True,
            "remap_reviewed": True,
            "rollback_verified": True,
            "job_id": task,
            "definition_sha256": api_job.digest(definition),
            "publication_seconds": round(published_at - started, 3),
            "published_at": published_at,
        }
    )
    print("CONTROLLER PASSED")


def main():
    try:
        gate()
    except Exception as error:
        # An exception's text can quote a response or a job log.
        raise SystemExit(f"release_controller failed: {type(error).__name__}") from None


if __name__ == "__main__":
    main()
