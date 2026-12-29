"""Run the real lock for switch sessions in isolation, without any task that reads a login or a switch.

Every playbook under automation/write/ is cut off right behind its first task, which has to be the lock
(automation/_lock.yml). Then runs start side by side: the way Semaphore starts a job, through automation/job.yml, and by the
playbook's own name, which whoever may start a job can also give.
"""

import fcntl
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from lab.recovery_check import _empty_guest
from lab.release_evidence import publish

LOCK = Path("/var/lib/semaphore/netops-writer.lock")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def locked():
    with LOCK.open("r") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def shortened(folder):
    """automation/ again, but a playbook that changes switches ends after the lock; with `hold` it says so and stays."""
    there = folder / "automation"
    (there / "write").mkdir(parents=True)
    for name in ("job.yml", "catalog.yml", "_lock.yml"):
        (there / name).symlink_to(Path("automation", name).resolve())
    (there / "run.yml").write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False}]))
    hold = [
        {"ansible.builtin.file": {"path": str(folder / "reached"), "state": "touch"}},
        {"ansible.builtin.wait_for": {"path": str(folder / "finish"), "timeout": 120}},
    ]
    for path in sorted(Path("automation/write").glob("[!_]*.yml")):
        play = yaml.safe_load(path.read_text())[0]
        lock = play["tasks"][0]
        require(
            lock.get("ansible.builtin.include_tasks") == "../_lock.yml" and "when" not in lock,
            f"{path} does not begin with the lock",
        )
        play["tasks"] = [lock, *({**task, "when": "hold is defined"} for task in hold)]
        (there / "write" / path.name).write_text(yaml.safe_dump([play]))
    return there


def exercise(folder):
    there = shortened(folder)
    reached = folder / "reached"

    def run(playbook, *answers):
        return ["ansible-playbook", "-i", "localhost,", there / playbook, *answers]

    digest = ("-e", "approval=" + "a" * 64)
    changes = {
        "push": run("job.yml", "-e", "operation=intent", *digest),
        "push by its playbook's name": run("write/intent.yml", "-e", "operation=intent", *digest),
        "port restart": run("job.yml", "-e", "operation=port_bounce"),
        "hostname": run("job.yml", "-e", "operation=identity", *digest),
    }
    reads = {
        "plan": run("job.yml", "-e", "operation=intent"),
        "show": run("job.yml", "-e", "operation=port_show"),
    }
    other = {"job that opens no switch": run("job.yml", "-e", "operation=onboard_check")}
    for name, holder in (changes | reads).items():
        reached.unlink(missing_ok=True)
        with subprocess.Popen(
            [*holder, "-e", "hold=yes"], start_new_session=True, stdout=subprocess.DEVNULL
        ) as first:
            try:
                deadline = time.monotonic() + 30
                while not reached.exists():
                    require(
                        first.poll() is None and time.monotonic() < deadline, f"{name}: never got in"
                    )
                    time.sleep(0.1)
                require(locked(), f"{name}: the lock was released before the run ended")
                for peer, command in (changes | reads | other).items():
                    result = subprocess.run(command, capture_output=True, timeout=30)
                    if peer in changes or (peer in reads and name in changes):
                        require(
                            result.returncode
                            and b"another job holds the switch session lock" in result.stdout,
                            f"{peer} was let in beside {name}",
                        )
                    else:
                        require(result.returncode == 0, f"{peer} was kept out by {name}")
                require(first.poll() is None and locked(), f"{name}: another run took its lock away")
            finally:
                if first.poll() is None:
                    os.killpg(first.pid, signal.SIGTERM)
                first.wait(timeout=10)
        deadline = time.monotonic() + 5
        while locked():
            require(time.monotonic() < deadline, f"{name}: the lock outlived the run")
            time.sleep(0.1)


def main():
    _empty_guest()
    require(not LOCK.parent.exists(), "needs an empty runner directory")
    subprocess.run(
        ["sudo", "install", "-d", "-m", "700", "-o", str(os.getuid()), LOCK.parent], check=True
    )
    try:
        with tempfile.TemporaryDirectory() as directory:
            exercise(Path(directory))
    finally:
        LOCK.unlink(missing_ok=True)
        subprocess.run(["sudo", "rmdir", LOCK.parent], check=True)
    publish(
        {
            "excluded_both_orders": True,
            "by_name_too": True,
            "reads_continue": True,
            "released_on_stop": True,
        }
    )
    print("WRITER EXCLUSION PASSED")


if __name__ == "__main__":
    main()
