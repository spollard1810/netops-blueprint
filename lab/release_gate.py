"""Run one mandatory check, or verify the whole release. Only safe measurements cross guests.

python -m lab.release_gate GATE     in a guest with the candidate: runs it and writes results/GATE.json
python -m lab.release_gate report   in a last guest, from the judge folder of lab/release.sh: writes results/release.json
"""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lab.release_evidence import publish

RESULTS = Path.home() / "results"
CANDIDATE = Path.home() / "netops"
SHELL = {
    **{
        key: ("automation/validate.sh", key)
        for key in (
            "pins",
            "ruff",
            "shell",
            "yaml",
            "ansible",
            "unit",
            "domain",
            "tofu",
            "compose",
            "syslog",
        )
    },
    "receiver": ("lab/syslog_check.sh",),
    "flows": ("lab/flows_check.sh",),
    "netbox": ("lab/netbox_checks.sh",),
    "write": ("lab/write_check.sh",),
    "ci": ("-c", "exec python -m lab.ci_check"),
}
MARKERS = {
    "receiver": "SYSLOG PASSED",
    "flows": "FLOWS PASSED",
    "netbox": "NETBOX CHECKS PASSED",
    "write": "WRITES PASSED",
    "ci": "CI PASSED",
}
MODULES = {
    **{key: (key,) for key in ("export", "credentials", "capacity", "sources", "controller", "lock")},
    **{key: ("integration", key) for key in ("browser", "integration")},
    **{key: ("recovery", key) for key in ("origin", "spare")},
    **{key: ("install", key) for key in ("before", "after")},
}
GATES = (*SHELL, *MODULES)
P0 = (
    "browser integration controller",
    "browser integration",
    "browser",
    "integration",
    "browser integration controller",
    "credentials",
    "credentials",
    "credentials",
    "credentials",
    "integration credentials",
    "integration",
    "integration",
    "integration",
    "export browser integration controller",
    "integration",
    "credentials",
    "credentials browser integration controller",
)
TRUE = {
    "browser": "imported rename locked excluded learned_ip_refused",
    "integration": "lookup_refused output_swap source_swap version_refused count_drop",
    "credentials": "rotated revoked suspended alerted recovered",
    "lock": "excluded_both_orders by_name_too reads_continue released_on_stop",
    "controller": "reviewed controller history_checked denied remap_reviewed rollback_verified",
    "sources": "proxy ca recovery cold_build",
    "before": "docker_installed installed interrupted resumed repeated",
    "after": "rebooted upgraded rollback roles_reconciled",
}
POSITIVE = {
    "unit": "tests",
    "export": "files catalogue_files objects ci_workflows negative_cases installation_files_excluded",
    "origin": "databases elapsed_seconds",
    "spare": "databases elapsed_seconds rollback_seconds",
    "controller": "job_id publication_seconds end_to_end_seconds",
    "browser": "seconds access_events",
    "before": "services credentials volumes resume_seconds repeat_seconds",
    "after": "services credentials independent_approvals upgrade_seconds rollback_seconds",
    "credentials": "ttl_seconds alerts expiry_wait_seconds surfaces_searched markers_searched independent_records_during_outage",
    "capacity": "backup_bytes worker_jobs worker_drain_s wal_bytes restore_s database_bytes disk_free_bytes",
}
EXACT = {
    "capacity": {
        "switches": 1300,
        "endpoints": 62400,
        "rounds": 36,
        "stalled": 7800,
        "coverage": 1.0,
        "remaining": 0,
        "restored_switches": 1300,
        "restored_endpoints": 62400,
        "worker_remaining": 0,
    },
    "browser": {"mapped": 5},
    "integration": {"delivered": 2, "replay_duplicates": 0, "leaks": 0},
    "credentials": {"leaks": 0, "expired_after_page": 1, "requests_while_suspended": 0},
    "origin": {"phase": "origin"},
    "spare": {"phase": "spare"},
}
HEX = {
    "integration": "definition_sha256",
    "controller": "definition_sha256",
    "origin": "snapshot",
    "spare": "snapshot",
    "export": "bundle_sha256",
}


# Ubuntu's packages that decide what a result means.
PACKAGES = (
    *("docker.io", "docker-buildx", "docker-compose-v2", "git"),
    *("openssl", "python3", "restic", "shellcheck"),
)


class NotRun(ValueError):
    """The check could not be made. That is no failure of the candidate, and never a pass."""


def need(ok):
    if not ok:
        raise ValueError("incomplete or inconsistent gate evidence")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def positive(number):
    return type(number) in (int, float) and math.isfinite(number) and number > 0


def validate(name, obs):
    need(name in GATES and type(obs) is dict and obs)
    need(not set(obs).intersection({"waived", "skipped", "unresolved", "failed"}))
    for key in TRUE.get(name, "").split():
        need(obs[key] is True)
    for key in POSITIVE.get(name, "").split():
        need(positive(obs[key]))
    for key, value in EXACT.get(name, {}).items():
        need(type(obs[key]) is type(value) and obs[key] == value)
    if name in HEX:
        need(re.fullmatch("[0-9a-f]{64}", obs[HEX[name]]))
    if name in ("credentials", "integration"):
        need(re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", obs["transaction_id"]))
    if name in SHELL:
        need(
            obs["marker"] == MARKERS.get(name, "validate: ok")
            and re.fullmatch("[0-9a-f]{64}", obs["output_sha256"])
        )
    elif name == "export":
        for key in ("source_commit", "commit", "tree"):
            need(re.fullmatch("[0-9a-f]{40}", obs[key]))
    elif name == "browser":
        need(obs["seconds"] <= 1800 and obs["access_events"] >= 5)
    elif name in ("origin", "spare"):
        need(re.fullmatch("[0-9a-f]{64}", obs["guest"]))
    elif name == "integration":
        need(obs["quarantines"] >= 2 and obs["trace_stages"] >= 12)
    elif name == "credentials":
        need(obs["ttl_seconds"] <= 60 and obs["alerts"] >= 2)
    elif name == "controller":
        need(obs["publication_seconds"] <= obs["end_to_end_seconds"] <= 1800)
    elif name == "capacity":
        need(obs["worker_queue_age_s"] >= 30)
    elif name == "sources":
        need(obs["collections"] >= 9)


def read_json(path):
    def unique(pairs):
        result = dict(pairs)
        need(len(result) == len(pairs))
        return result

    need(not path.is_symlink() and path.stat().st_size <= 1024 * 1024)
    result = json.loads(path.read_bytes(), object_pairs_hook=unique)
    json.dumps(result, allow_nan=False)
    return result


def identify(folder="."):
    commit, tree = subprocess.check_output(
        ["git", "-C", folder, "rev-parse", "HEAD", "HEAD^{tree}"], text=True
    ).split()
    return {"commit": commit, "tree": tree}


def environment():
    """The guest a gate ran in: Ubuntu's image, and the versions of what was installed on it."""
    build = Path("/etc/cloud/build.info").read_text().splitlines()
    packages = subprocess.run(
        ["dpkg-query", "-W", "-f", "${db:Status-Status} ${Package} ${Version}\n", *PACKAGES],
        capture_output=True,
        text=True,
    ).stdout.split("\n")
    installed = [row.split()[1:] for row in packages if row.startswith("installed ")]
    tools = subprocess.check_output([Path.home() / ".local/bin/pip", "freeze"], text=True).split()
    return {
        "image": dict(row.split(": ", 1) for row in build)["serial"],
        "kernel": os.uname().release,
        "packages": dict(installed) | dict(row.split("==") for row in tools),
    }


def provenance(folder):
    """What is judged and by what: the archive every guest came from, their Ubuntu image, and the scripts of the lab host."""
    archive = folder / "source.tar"
    with archive.open("rb") as stream:
        commit = subprocess.check_output(["git", "get-tar-commit-id"], stdin=stream, text=True).strip()
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["tar", "-xf", archive, "-C", temp], check=True)
        for args in (["init", "-q"], ["add", "-f", "."]):
            subprocess.run(["git", "-C", temp, *args], check=True)
        tree = subprocess.check_output(["git", "-C", temp, "write-tree"], text=True).strip()
    file, release, checksum = (folder / "image").read_text().split()
    return {
        "source": {"commit": commit, "tree": tree, "archive_sha256": digest(archive)},
        "image": {"file": file, "release": release, "sha256": checksum},
        "judge": {
            path.relative_to(folder).as_posix(): digest(path)
            for path in sorted(folder.glob("lab/*"))
            if path.is_file()
        },
    }


def settings_only(paths):
    """An installation puts its own settings on top of the code. Any other changed file makes it another candidate."""
    from tools.setup.yours import SEED

    return all(path.startswith(SEED) for path in paths)


def check_output(name, data):
    marker = MARKERS.get(name, "validate: ok")
    text = data.decode(errors="replace")
    left_out = re.search(r"(?m)^(?:NOT RUN|SKIP:|OK \(skipped=)", text)
    if left_out and not re.search(r"(?m)^FAILED \(", text):
        raise NotRun("a part of this check was left out")
    need(text.rstrip().endswith(marker))
    obs = {"output_sha256": hashlib.sha256(data).hexdigest(), "marker": marker}
    if name == "unit":
        matches = re.findall(r"(?m)^Ran (\d+) tests? in .*?s\s+OK$", text)
        # What NetBox runs too is tested a second time on its Python version.
        need(matches and len(matches) == len(re.findall(r"(?m)^Ran ", text)))
        obs["tests"] = sum(map(int, matches))
    elif name not in MARKERS:
        need(f"== {name}" in text.splitlines())
    return obs


def _source_failure(result, output):
    """True when the approved source of the Ansible collections did not answer."""
    for line in output.splitlines():
        if line.startswith(b"GALAXY SOURCE BLOCKED "):
            record = json.loads(line.removeprefix(b"GALAXY SOURCE BLOCKED "))
            if (
                re.fullmatch("[a-z_]{1,40}", record["classification"])
                and type(record["http_status"]) is int
            ):
                result.update(
                    stage="approved_source",
                    classification=record["classification"],
                    http_status=record["http_status"],
                )
            return True
    return False


def execute(name):
    if name in SHELL:
        command = ["sh", *SHELL[name]]
    else:
        module, *args = MODULES[name]
        command = [sys.executable, "-m", "lab.release_" + module, *args]
    start = time.monotonic()
    candidate = identify()
    if name in ("after", "controller", "ci"):
        # The installation adds its settings in a child commit.
        if read_json(RESULTS / "before.json")["status"] != "passed":
            os.environ["NETOPS_GATE_RESULT"] = str(RESULTS / (name + ".json"))
            publish(
                {"gate": name, "status": "not_run", "candidate": candidate, "failure": "install_failed"}
            )
            return False
        original = read_json(RESULTS / "before.json")["candidate"]
        subprocess.run(["git", "merge-base", "--is-ancestor", original["commit"], "HEAD"], check=True)
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", "-z", original["commit"], "HEAD"], text=True
        )
        need(settings_only(changed.split("\0")[:-1]))
        candidate = original
    result = {"gate": name, "status": "failed", "candidate": candidate}
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "observation.json"
        env = dict(os.environ, NETOPS_GATE_RESULT=str(path), PYTHONNOUSERSITE="1")
        try:
            if name in ("controller", "ci") and read_json(RESULTS / "after.json")["status"] != "passed":
                raise NotRun("the installation did not come through its own gate")
            if name == "ansible":
                # Do not start repeated collection downloads when the reviewed server itself is down.
                source = subprocess.run(
                    ["sh", "automation/galaxy.sh", "check"], capture_output=True, timeout=90
                )
                if source.returncode:
                    result["stage"] = "approved_source"
                    result["exit"] = source.returncode
                    _source_failure(result, source.stderr)
                    raise NotRun("the approved source of the collections does not answer")
            if name in ("browser", "controller"):
                local = Path.home() / ".local/bin"
                for setup in (
                    ["sudo", local / "playwright", "install-deps", "chromium"],
                    [local / "playwright", "install", "chromium", "--only-shell"],
                ):
                    subprocess.run(setup, check=True, capture_output=True, timeout=600)
            if name == "controller":
                from lab.release_integration import repeat_browser

                started = time.monotonic()
                repeat_browser(Path(temp))
            run = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=5400,
                check=False,
            )
            result["exit"] = run.returncode
            if run.returncode:
                # No command output crosses the guest boundary. Only fixed stage names and source locations.
                frames = re.findall(rb'File "[^"\n]*/(release_[a-z_]+\.py)", line (\d+)', run.stdout)
                if frames:
                    file, line = frames[-1]
                    result["stage"] = file.decode().removesuffix(".py") + "_" + line.decode()
                if name in ("before", "after"):
                    stages = re.findall(rb"(?m)^\[(\d+)/\d+\] ", run.stdout)
                    if stages:
                        result["stage"] = "setup_" + stages[-1].decode()
                    if _source_failure(result, run.stdout):
                        raise NotRun("the approved source of the collections does not answer")
            if name == "sources" and run.returncode:
                for line in run.stdout.splitlines():
                    if line.startswith((b"RELEASE SOURCES BLOCKED ", b"RELEASE SOURCES FAILED ")):
                        record = json.loads(line.split(b" ", 3)[3])
                        for key in ("stage", "classification", "http_status"):
                            if key in record and re.fullmatch("[A-Za-z0-9_]{1,40}", str(record[key])):
                                result[key] = record[key]
                        if line.startswith(b"RELEASE SOURCES BLOCKED "):
                            raise NotRun("a server outside the lab does not answer")
            obs = check_output(name, run.stdout) if name in SHELL else None
            need(run.returncode == 0)
            obs = obs or read_json(path)
            if name == "controller":
                obs["end_to_end_seconds"] = round(obs.pop("published_at") - started, 3)
            validate(name, obs)
            result.update(status="passed", observations=obs)
        except NotRun:
            result["status"] = "not_run"
        except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
            result["failure"] = type(error).__name__ if result.get("exit", 0) == 0 else "command_failed"
    result["elapsed_seconds"] = round(time.monotonic() - start, 3)
    result["environment"] = environment()
    os.environ["NETOPS_GATE_RESULT"] = str(RESULTS / (name + ".json"))
    publish(result)
    print(name, result["status"], result.get("failure", ""))
    return result["status"] == "passed"


def verdict(directory, candidate, basis):
    """`basis`: provenance() of the judge folder. A gate without a result, or whose result says so, was not run."""
    checks = {}
    failed, not_run = set(), set()
    row_keys = {
        *("gate", "candidate", "status", "elapsed_seconds"),
        *("exit", "observations", "environment"),
    }
    for name in GATES:
        row, path = None, directory / (name + ".json")
        if not path.exists():
            not_run.add(name)
            checks[name] = {"gate": name, "status": "not_run"}
            continue
        try:
            row = read_json(path)
            need(not (directory / (name + ".failed")).exists())
            need(set(row) == row_keys)
            need("release-" + row["environment"]["image"] == basis["image"]["release"])
            need(
                row["gate"] == name
                and row["status"] == "passed"
                and type(row["exit"]) is int
                and row["exit"] == 0
                and positive(row["elapsed_seconds"])
            )
            obs = row["observations"]
            validate(name, obs)
            if name == "export":
                need(
                    row["candidate"]["commit"] == obs["source_commit"]
                    and all(obs[key] == value for key, value in candidate.items())
                    and digest(directory.parent / "candidate.bundle") == obs["bundle_sha256"]
                    # What was exported is the archive of the reviewed commit, file for file.
                    and candidate["tree"] == basis["source"]["tree"]
                )
            else:
                need(row["candidate"] == candidate)
            checks[name] = row
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            own = isinstance(row, dict) and row.get("gate") == name
            left_out = own and row.get("status") == "not_run"
            (not_run if left_out else failed).add(name)
            checks[name] = {"gate": name, "status": "not_run" if left_out else "failed"}
            if own:
                for key in ("failure", "exit", "stage", "classification", "http_status"):
                    if key in row and re.fullmatch("[A-Za-z0-9_-]{1,40}", str(row[key])):
                        checks[name][key] = row[key]

    def observation(gate):
        return checks[gate]["observations"]

    open_gates = failed | not_run
    if not open_gates.intersection(("origin", "spare")):
        origin, spare = observation("origin"), observation("spare")
        if origin["guest"] == spare["guest"] or any(
            origin[k] != spare[k] for k in ("snapshot", "databases")
        ):
            failed.add("spare")
    if not open_gates.intersection(("browser", "controller", "integration")):
        if (
            observation("browser")["seconds"] + observation("controller")["publication_seconds"] > 1800
            or observation("controller")["definition_sha256"]
            != observation("integration")["definition_sha256"]
        ):
            failed.add("controller")
    for name in failed:
        checks[name]["status"] = "failed"

    def result(gates):
        if failed.intersection(gates):
            return "failed"
        return "not_run" if not_run.intersection(gates) else "passed"

    scenarios = {
        str(i): {"gates": deps.split(), "status": result(deps.split())} for i, deps in enumerate(P0, 1)
    }
    need(len(scenarios) == 17)
    return {
        "schema": 2,
        "scope": "synthetic-software-only",
        **basis,
        "candidate": candidate,
        "status": "failed" if failed or not_run else "passed",
        "failed": sorted(failed),
        "not_run": sorted(not_run),
        "gates": checks,
        "p0": scenarios,
    }


def main():
    need(__debug__ and not os.environ.get("PYTHONOPTIMIZE") and len(sys.argv) == 2)
    name = sys.argv[1]
    need(
        Path("/var/lib/cloud/data/instance-id").read_text().strip() == "netops-24.04"
        and subprocess.check_output(["systemd-detect-virt"], text=True).strip() == "kvm"
    )
    if name == "report":
        report = verdict(RESULTS, identify(CANDIDATE), provenance(Path.cwd()))
        os.environ["NETOPS_GATE_RESULT"] = str(RESULTS / "release.json")
        publish(report)
        print("Release:", report["status"], "of commit", report["source"]["commit"])
        for state in ("failed", "not_run"):
            print(f"{state}:", *(report[state] or ["none"]))
        return report["status"] == "passed"
    need(name in GATES)
    return execute(name)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
