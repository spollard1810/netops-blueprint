"""Where jobs run: the runner containers (deploy/runner, services/runner.yaml), how foundation.sh turns them on, and what every
job does before its own work (automation/_lock.yml, automation/_secrets.yml)."""

import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import yaml

from lab.https import server
from netops import api_runtime
from tools import credentials
from tools.setup import upkeep, yours

ROOT = Path(__file__).resolve().parents[1]
LINUX = unittest.skipUnless(sys.platform == "linux", "needs Linux")
ANSIBLE = unittest.skipUnless(shutil.which("ansible-playbook"), "needs the locked ansible-core")


def text(name):
    return (ROOT / name).read_text(encoding="utf-8")


def services(name):
    return yaml.safe_load(text(f"deploy/compose/services/{name}.yaml"))["services"]


def tool(folder, name, body):
    """A program that comes first on PATH when `folder` does."""
    file = Path(folder, name)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"#!/bin/sh\n{body}\n")
    file.chmod(0o755)


def exactly(body, *swaps):
    """`body` with every pair replaced, each of which is in it exactly once."""
    for old, new in swaps:
        if body.count(old) != 1:
            raise AssertionError(f"{body.count(old)} times: {old}")
        body = body.replace(old, new)
    return body


def play(folder, *tasks, answers=None, **more):
    """One play on this machine, as Semaphore starts it: its answers are a file, not words of the command."""
    Path(folder, "answers.json").write_text(json.dumps(answers or {}))
    head = {"hosts": "localhost", "gather_facts": False}
    interpreter = {"ansible_python_interpreter": "{{ ansible_playbook_python }}"}
    Path(folder, "play.yml").write_text(
        json.dumps([head | {"vars": interpreter, "tasks": list(tasks)}])
    )
    return subprocess.Popen(
        [
            *("ansible-playbook", "-i", "localhost ansible_connection=local,"),
            *("-e", "@answers.json", "play.yml"),
        ],
        cwd=folder,
        env=os.environ | {"ANSIBLE_HOME": f"{folder}/home", "ANSIBLE_NOCOLOR": "1"} | more,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


class Containers(unittest.TestCase):
    RUNNERS = services("runner")
    IMAGE = text("deploy/runner/Dockerfile")

    def test_as_many_as_jobs_can_run_at_once_and_each_takes_one(self):
        terraform = text("gitops/semaphore/main.tf")
        projects = re.search(r"\n  projects = \{\n(.*?)\n  \}", terraform, re.S)[1].splitlines()
        self.assertIn("max_parallel_tasks = 1\n", terraform)
        self.assertEqual(len(self.RUNNERS), len(projects))
        for service in self.RUNNERS.values():
            self.assertEqual(service["environment"]["SEMAPHORE_RUNNER_MAX_PARALLEL_TASKS"], "1")

    def test_no_two_have_the_same_identity(self):
        """Semaphore gives a job to an identity: two processes with the same one could both run it."""
        folder = str(Path(self.RUNNERS["runner"]["environment"]["SEMAPHORE_RUNNER_TOKEN_FILE"]).parent)
        names, volumes = set(), set()
        for service in self.RUNNERS.values():
            names.add(service["environment"]["SEMAPHORE_RUNNER_NAME"])
            volumes |= {v for v in service["volumes"] if str(v).endswith(f":{folder}")}
        self.assertEqual((len(names), len(volumes)), (len(self.RUNNERS), len(self.RUNNERS)))
        self.assertLessEqual({v.split(":")[0] for v in volumes}, set(upkeep.VOLUMES))

    def test_only_the_lock_and_the_files_of_the_api_jobs_are_shared(self):
        lock = yaml.safe_load(text("automation/_lock.yml"))[0]["ansible.builtin.command"]["argv"][-2]
        for service in self.RUNNERS.values():
            kept = [
                v
                for v in service["volumes"]
                if not (v.endswith(":ro") if isinstance(v, str) else v["read_only"])
            ]
            self.assertEqual(len(kept), 2)
            self.assertEqual(kept[1], f"runner:{Path(lock).parent}", "the volume of older versions")

    def test_nothing_else_a_job_writes_is_left(self):
        """A container ends with its job, and Docker starts it again."""
        self.assertEqual(services("base")["runtime"]["restart"], "unless-stopped")
        for service in self.RUNNERS.values():
            self.assertNotIn("restart", service)
            self.assertIs(service["read_only"], True)
            memory = dict(each.split(":") for each in service["tmpfs"])
            self.assertEqual(set(memory), {"/tmp", service["environment"]["HOME"]})
        self.assertRegex(self.IMAGE, r'\nCMD \["/usr/local/bin/start\.sh"\]\n$')

    def test_nobody_takes_the_moment_between_two_jobs_for_a_failure(self):
        """With a health check Docker calls a container that starts again unhealthy, and `up --wait` stops at that."""
        for service in self.RUNNERS.values():
            self.assertNotIn("healthcheck", service)

    def test_a_job_is_not_the_user_its_runner_is(self):
        """It could read what the runner signs in with, and with that get the next job and its login."""
        user = re.search(r"useradd --uid (\d+) .* semaphore ", self.IMAGE)[1]
        self.assertIn("install -d -m 0700 /var/lib/runner ", self.IMAGE)
        for service in self.RUNNERS.values():
            env = service["environment"]
            self.assertEqual(service["user"], "0:0")
            self.assertEqual(env["SEMAPHORE_PROCESS_UID"], user)
            # Semaphore starts a job as its own user when one of the two is 0 (util/config_sysproc.go).
            self.assertGreater(int(env["SEMAPHORE_PROCESS_GID"]), 0)
            self.assertEqual(env["SEMAPHORE_RUNNER_TOKEN_FILE"], "/var/lib/runner/token")
            self.assertEqual(service["cap_add"], ["CHOWN", "KILL", "SETGID", "SETUID"])
            home = next(each for each in service["tmpfs"] if each.startswith(env["HOME"]))
            self.assertIn(f"mode=0700,uid={user}", home)

    def test_a_job_gets_the_variables_it_reads_and_nothing_of_the_runner(self):
        """Semaphore starts a job with an empty environment and what SEMAPHORE_FORWARDED_ENV_VARS names."""
        base = services("base")
        outbound = base["built"]["build"]["args"] | base["outbound"]["environment"]
        terraform = text("gitops/semaphore/main.tf")
        project = set(re.findall(r"^    (\w+) += |name = \"(\w+)\", type = \"env\"", terraform, re.M))
        project = {name for names in project for name in names}
        # Set by nobody: a run that finds one refuses to go on.
        debug = {
            f"ANSIBLE_{name}" for name in ("DEBUG", "PERSISTENT_LOG_MESSAGES", "KEEP_REMOTE_FILES")
        }
        lookup = re.compile(r"lookup\('ansible\.builtin\.env', '(\w+)'")
        read = {
            name
            for file in (ROOT / "automation").rglob("*.yml")
            for name in lookup.findall(file.read_text(encoding="utf-8"))
        }
        self.assertIn("NETOPS_API_ALERT_URL", read)
        for service in self.RUNNERS.values():
            named = json.loads(service["environment"]["SEMAPHORE_FORWARDED_ENV_VARS"])
            self.assertEqual(read - debug - project - set(named), set())
            self.assertLessEqual(
                set(base["built"]["build"]["args"]), set(named), "the company's web proxy"
            )
            self.assertLessEqual(set(named), set(outbound) | set(service["environment"]))
            self.assertEqual([name for name in named if name.startswith("SEMAPHORE")], [])

    def test_whoever_runs_something_in_the_image_is_the_user_of_the_jobs(self):
        """In a container of its own, because a runner's ends with its job; and not as root, whose files no job could change."""
        for name in ("automation", "tools", "lab"):
            for file in sorted((ROOT / name).rglob("*")):
                if file.suffix not in (".sh", ".py"):
                    continue
                for run in re.findall(
                    r'"?run"?,? "?--rm"?,?(?:(?!"?run"? ).){0,900}?\W"?runner\b[" ]',
                    file.read_text(encoding="utf-8"),
                    re.S,
                ):
                    if "--no-deps" in run and "runner_token" not in run:
                        with self.subTest(file.name):
                            self.assertRegex(run, r'--user"?,? "?(semaphore|\$\(id -u\))')


@LINUX
class Start(unittest.TestCase):
    """deploy/runner/start.sh with a stand-in for Semaphore's runner."""

    TAKEN = 'time="x" level=info msg="Task enqueued" task_id={}'
    DONE = 'time="x" level=info msg="Task removed from running list" task_id={}'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.token = self.root / "token"
        self.token.write_text("identity")

    def start(self, *lines, then="exec /bin/sleep 60", lasts=3):
        """(exit code, what it printed), for a container whose job is done `lasts` seconds after its start."""
        script = exactly(
            text("deploy/runner/start.sh"),
            # In a container it ends every process there is. Here that would be all of this user's.
            ("kill -9 -1 ", f'kill -9 "$(cat {self.root}/runner.pid)" '),
            ("messages=/tmp/runner", f"messages={self.root}/messages"),
        )
        (self.root / "start.sh").write_text(script)
        (self.root / "lines").write_text("".join(f"{line}\n" for line in lines))
        tool(
            self.root,
            "bin/runner-wrapper",
            f"echo $$ > {self.root}/runner.pid; cat {self.root}/lines >&2; {then}",
        )
        clock = f"{self.root}/began"
        tool(self.root, "bin/date", f"[ -e {clock} ] && echo {1000 + lasts} || echo 1000 | tee {clock}")
        tool(self.root, "bin/sleep", f'echo "$1" > {self.root}/waited')
        done = subprocess.run(
            ["sh", self.root / "start.sh"],
            env={
                "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                "SEMAPHORE_RUNNER_TOKEN_FILE": str(self.token),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        return done.returncode, done.stdout.splitlines()

    def test_it_ends_with_the_job_and_so_does_everything_the_job_started(self):
        lines = ["Runner connected", self.TAKEN.format(1), "something else", self.DONE.format(1)]
        code, said = self.start(*lines)
        self.assertEqual((code, said), (0, lines))
        self.assertFalse(Path("/proc", (self.root / "runner.pid").read_text().strip()).exists())
        self.assertTrue(self.token.exists())

    def test_no_container_ends_so_early_that_docker_waits_longer_every_time(self):
        """One that ran for less than ten seconds is started later and later, up to a minute (Docker's restart policy)."""
        job = (self.TAKEN.format(1), self.DONE.format(1))
        self.start(*job, lasts=3)
        self.assertEqual((self.root / "waited").read_text().strip(), "8")
        for name in ("waited", "began", "messages"):
            (self.root / name).unlink()
        self.start(*job, lasts=60)
        self.assertFalse((self.root / "waited").exists())

    def test_two_jobs_at_the_same_moment_are_both_finished(self):
        lines = [self.TAKEN.format(1), self.TAKEN.format(2), self.DONE.format(2), self.DONE.format(1)]
        self.assertEqual(self.start(*lines), (0, lines))

    def test_a_job_can_neither_say_that_it_is_done_nor_hide_that(self):
        self.start(self.TAKEN.format(1), self.DONE.format(1))
        self.assertEqual((self.root / "messages").stat().st_mode & 0o777, 0o600)

    def test_a_runner_that_ends_by_itself_is_a_failure(self):
        self.assertEqual(self.start("no route to host", then="exit 3"), (1, ["no route to host"]))
        self.assertTrue(self.token.exists())

    def test_a_runner_that_semaphore_no_longer_knows_registers_again(self):
        said = 'level=error msg="server returned an error: 404: Runner not found" status_code=404'
        self.assertEqual(self.start(said), (0, [said]))
        self.assertFalse(self.token.exists())


class Code(unittest.TestCase):
    """The netops code is in the image, the playbooks come from Git: deploy/runner/code_digest.py says whether they fit."""

    LIST = "deploy/runner/Dockerfile.dockerignore"

    def digests(self, folder):
        done = subprocess.run(
            [sys.executable, ROOT / "deploy/runner/code_digest.py", folder],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.splitlines()

    def test_every_change_of_the_code_shows_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, content in (
                (self.LIST, "*\n!uv.lock\n!code\n**/__pycache__\n"),
                ("uv.lock", "one\n"),
                ("code/a.py", "a = 1\nb = 2\n"),
                ("code/README.md", "words\n"),
                ("other.py", "not in the image\n"),
            ):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(content)
            before = self.digests(folder)
            self.assertEqual([line.split()[1] for line in before], ["code/a.py", "uv.lock"])
            (root / "code/README.md").write_text("other words\n")
            (root / "other.py").write_text("changed\n")
            (root / "code/__pycache__").mkdir()
            (root / "code/__pycache__/a.pyc").write_text("compiled")
            (root / "code/a.py").write_bytes(b"a = 1\r\nb = 2\r\n")
            self.assertEqual(self.digests(folder), before)
            (root / "code/a.py").write_text("a = 1\nb = 3\n")
            changed = self.digests(folder)
            self.assertEqual((changed[0] != before[0], changed[1]), (True, before[1]))
            (root / "code/new.py").write_text("")
            self.assertEqual(len(self.digests(folder)), 3)

    def test_it_covers_what_decides_and_nothing_that_settings_may_replace(self):
        """Settings reach the checkout without a new image, so a job would call them a difference (tools/setup/yours.py)."""
        names = [line.split()[1] for line in self.digests(ROOT)]
        for name in (
            *("uv.lock", "automation/collections.yml", "apps/automation/netops/sections.py"),
            *("packages/inventory/netops_inventory/model.py", "connectors/netdisco/connector.py"),
        ):
            self.assertIn(name, names)
        self.assertEqual([name for name in names if yours.YOURS.fullmatch(name)], [])

    def test_the_image_holds_the_digests_of_what_was_copied_into_it(self):
        self.assertIn("code-digest /src > /etc/netops/code\n", text("deploy/runner/Dockerfile"))
        self.assertIn("\n!deploy/runner/Dockerfile.dockerignore\n", text(self.LIST))


class Lock(unittest.TestCase):
    """automation/_lock.yml: one run at a time changes switches."""

    def test_every_playbook_that_opens_a_switch_session_takes_it_first(self):
        """A launch through Semaphore's API may name any playbook of the repository."""
        seen = 0
        for file in sorted((ROOT / "automation/write").glob("*.yml")):
            plays = yaml.safe_load(file.read_text(encoding="utf-8"))
            if "hosts" not in plays[0]:
                continue  # tasks that a playbook includes
            with self.subTest(file.name):
                seen += 1
                first = plays[0]["tasks"][0]
                self.assertEqual(first.keys(), {"name", "ansible.builtin.include_tasks"})
                self.assertEqual(first["ansible.builtin.include_tasks"], "../_lock.yml")
                self.assertFalse({"pre_tasks", "roles"} & plays[0].keys())
        self.assertGreaterEqual(seen, 2)

    @LINUX
    @ANSIBLE
    def test_a_change_is_alone_and_reads_are_not(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "_lock.yml").write_text(
                exactly(
                    text("automation/_lock.yml"),
                    ("/var/lib/semaphore/netops-writer.lock", f"{folder}/lock"),
                )
            )
            take = {"ansible.builtin.include_tasks": "_lock.yml"}
            wait = 'touch "$0.in"; while [ ! -e "$0.go" ]; do sleep 0.1; done'

            def run(name, plan):
                hold = {"ansible.builtin.command": {"argv": ["sh", "-c", wait, f"{folder}/{name}"]}}
                # Twice: a playbook that job.yml starts may include it again.
                going = play(folder, take, take, hold, answers={"secrets_plan": plan})
                self.addCleanup(going.communicate)
                self.addCleanup(going.kill)
                end = time.monotonic() + 60
                while going.poll() is None and not Path(folder, f"{name}.in").exists():
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.05)
                return going

            def end(name, going):
                Path(folder, f"{name}.go").touch()
                said = going.communicate(timeout=60)[0]
                self.assertEqual(going.returncode, 0, said)

            change = run("change", False)
            for plan in (True, False):
                refused = run("refused", plan).communicate(timeout=60)[0]
                self.assertIn("another job holds the switch session lock", refused)
                self.assertFalse(Path(folder, "refused.in").exists())
            end("change", change)
            one, other = run("one", True), run("other", True)
            self.assertIn(
                "another job holds", run("refused", False).communicate(timeout=60)[0], "beside a read"
            )
            end("one", one)
            end("other", other)
            end("last", run("last", False))


@LINUX
@ANSIBLE
class Logins(unittest.TestCase):
    """automation/_secrets.yml as a job runs it. OpenBao's two modules are stand-ins, everything else is real."""

    IMAGE = "/etc/netops/code"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.secrets = credentials.load()
        for name in ("automation", "tools"):
            shutil.copytree(
                ROOT / name, self.root / name, ignore=shutil.ignore_patterns("setup", "__pycache__")
            )
        # A few of the files the image is built from.
        for name in (Code.LIST, "uv.lock", "apps/automation/netops/sections.py"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, self.root / name)
        self.image = self.root / "image"
        tasks = self.root / "automation/_secrets.yml"
        tasks.write_text(exactly(tasks.read_text("utf-8"), (self.IMAGE, str(self.image))))
        tool(
            self.root,
            "bin/code-digest",
            f'exec {sys.executable} "{ROOT}/deploy/runner/code_digest.py" "$1"',
        )
        digests = ["sh", "-c", f"bin/code-digest . > {self.image}"]
        subprocess.run(digests, cwd=self.root, check=True)
        self.asked = self.root / "asked"
        values = {
            path: {
                field.split("@")[0]: f"MARKER-{field.split('@')[0]}"
                for field in fields.values()
                if field != "*"
            }
            for path, fields in self.secrets["paths"].items()
        }
        for name, result in (
            ("vault_login", 'changed=True, login={"auth": {"client_token": "MARKER-token"}}'),
            ("vault_kv2_get", f"secret={values!r}[module.params['path']]"),
        ):
            file = (
                self.root
                / f"collections/ansible_collections/community/hashi_vault/plugins/modules/{name}.py"
            )
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(
                "from ansible.module_utils.basic import AnsibleModule\n"
                "options = 'url ca_cert auth_method role_id secret_id token engine_mount_point path'\n"
                "module = AnsibleModule({name: {'no_log': 'id' in name} for name in options.split()}\n"
                "    | {'validate_certs': {'type': 'bool'}})\n"
                f"open({str(self.asked)!r}, 'a').write({name!r} + chr(10))\n"
                f"module.exit_json({result})\n"
            )
        # What a job's command sees: its own environment, and what every account can read of it and of those above it.
        (self.root / "look.py").write_text(
            "import json, os, pathlib\n"
            "lines, pid = [], os.getpid()\n"
            "while pid:\n"
            "    lines.append(pathlib.Path(f'/proc/{pid}/cmdline').read_text().replace(chr(0), ' '))\n"
            "    pid = int(pathlib.Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[1])\n"
            "files = pathlib.Path(os.environ['TMPDIR']).glob('netops-secrets-*/**/*')\n"
            "print(json.dumps({'env': dict(os.environ), 'lines': lines,\n"
            "    'files': {str(f): oct(f.stat().st_mode & 0o777) for f in files}}))\n"
        )

    def run_job(self, job, plan=False, **answers):
        """What the job printed, and what its command saw (None: it never came to that)."""

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):  # noqa: N805
                self.returned.append((handler.path, handler.headers["X-Vault-Token"]))
                handler.send_response(204)
                handler.end_headers()

            def log_message(handler, *args):  # noqa: N805
                pass

        self.returned = []
        (self.root / "tmp").mkdir(exist_ok=True)
        login = {"secrets_job": job, "secrets_plan": plan}
        look = '{{ job_login + [ansible_playbook_python, "look.py"] }}'
        tasks = [
            {"ansible.builtin.include_tasks": "automation/_secrets.yml", "vars": login},
            {"ansible.builtin.command": {"argv": look}, "register": "seen"},
            {"ansible.builtin.copy": {"content": "{{ seen.stdout }}", "dest": f"{self.root}/seen"}},
            {"ansible.builtin.include_tasks": "automation/_secrets_clean.yml"},
        ]
        with server(Handler) as (url, certificate):
            said = play(
                self.root,
                *tasks,
                answers={"automation_dir": f"{self.root}/automation"} | answers,
                PATH=f"{self.root}/bin:{os.environ['PATH']}",
                TMPDIR=f"{self.root}/tmp",
                ANSIBLE_COLLECTIONS_PATH=f"{self.root}/collections",
                BAO_ADDR=url,
                BAO_CACERT=certificate,
                BAO_ROLE_ID="MARKER-role",
                BAO_SECRET_ID="MARKER-secret-id",
            ).communicate(timeout=120)[0]
        seen = self.root / "seen"
        return said, json.loads(seen.read_text()) if seen.exists() else None

    def test_a_login_reaches_the_command_and_no_process_list(self):
        said, seen = self.run_job("onboard_check")
        self.assertIsNotNone(seen, said)
        given = {
            name: f"MARKER-{field.split('@')[0]}"
            for path in self.secrets["jobs"]["onboard_check"]
            for name, field in self.secrets["paths"][path].items()
            if not field.endswith("@file")
        }
        self.assertGreater(len(given), 2)
        self.assertEqual({name: seen["env"].get(name) for name in given}, given)
        self.assertIn("ansible-playbook", " ".join(seen["lines"]), "those above it are in the list")
        self.assertNotIn("MARKER", "\n".join(seen["lines"]))
        self.assertNotIn("MARKER", said)
        # The command cannot fetch the logins of the project's other jobs.
        self.assertFalse({"BAO_ROLE_ID", "BAO_SECRET_ID"} & seen["env"].keys())
        self.assertEqual(self.returned, [("/v1/auth/token/revoke-self", "MARKER-token")])
        self.assertTrue(seen["files"])
        self.assertEqual(set(seen["files"].values()), {"0o600"})
        self.assertEqual(list((self.root / "tmp").glob("netops-secrets-*")), [], "nothing is left")

    def test_no_task_puts_a_login_on_a_command_line(self):
        """Ansible writes the values of `environment` in front of the command it starts."""

        def tasks(node):
            if isinstance(node, dict):
                yield node
            for value in node.values() if isinstance(node, dict) else node:
                if isinstance(value, dict | list):
                    yield from tasks(value)

        seen = 0
        for file in sorted((ROOT / "automation").rglob("*.yml")):
            for task in tasks(yaml.safe_load(file.read_text(encoding="utf-8")) or []):
                if "environment" in task:
                    seen += 1
                    with self.subTest(file.name, task=task.get("name")):
                        self.assertNotRegex(json.dumps(task["environment"]), "job_env|secrets_env")
        self.assertTrue(seen)

    def test_the_process_that_reads_a_provider_cannot_sign_in_to_openbao(self):
        tasks = yaml.safe_load(text("automation/fetch-api.yml"))[0]["tasks"]
        started = [
            task
            for each in tasks
            for task in each.get("block", [each])
            if "netops.api_job" in json.dumps(task)
        ]
        self.assertEqual(len(started), 2, "the check and the run")
        for task in started:
            for name in ("BAO_ROLE_ID", "BAO_SECRET_ID", "BAO_TOKEN", "VAULT_TOKEN"):
                self.assertEqual(task["environment"][name], "", name)

    def test_a_merge_that_is_not_installed_stops_changes_and_no_reading(self):
        missing = "not the merged one"
        said, seen = self.run_job("onboard_check")
        self.assertIsNotNone(seen, said)
        self.assertNotIn(missing + ":", said)
        code = self.root / "apps/automation/netops/sections.py"
        code.write_text(code.read_text("utf-8") + "# merged since\n")
        for job, answers in (
            ("onboard_check", {}),
            ("intent", {"secrets_plan": True}),  # a plan
        ):
            (self.root / "seen").unlink()
            said, seen = self.run_job(job, plan=bool(answers))
            self.assertIn(
                f"{missing}: apps/automation/netops/sections.py. Reads and imports go on", said
            )
            self.assertIsNotNone(seen, said)
        for job, answers in (("intent", {"approval": "a" * 64}), ("port_bounce", {})):
            (self.root / "seen").unlink(missing_ok=True)
            self.asked.unlink(missing_ok=True)
            said, seen = self.run_job(job, **answers)
            self.assertIn("refused: nothing is changed while", said)
            self.assertIsNone(seen)
            self.assertFalse(self.asked.exists(), "and no login was read")


@LINUX
class Foundation(unittest.TestCase):
    """automation/foundation.sh with stand-ins for Docker and for Semaphore."""

    SCRIPT = text("automation/foundation.sh")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        state = self.root / "state/foundation"
        state.mkdir(parents=True)
        project = f"COMPOSE_PROJECT_NAME=netops-poc-{'0' * 16}"
        (state / "compose.env").write_text(f"{project}\nCOMPOSE_PROFILES=jobs\n")
        (self.root / "automation").mkdir()
        (self.root / "automation/foundation.sh").write_text(self.SCRIPT)
        tool(self.root, "bin/sleep", "")
        tool(self.root, "bin/curl", "")  # the check runner of an older version has none

    def foundation(self, *words, compose=""):
        """(exit code, what it printed, the last call of Docker Compose)"""
        cases = f'"context "*) echo unix:///run/docker.sock ;;\n{compose}'
        tool(self.root, "bin/docker", f'echo "$*" >> calls\ncase "$*" in\n{cases}\nesac')
        done = subprocess.run(
            ["sh", "automation/foundation.sh", *words],
            cwd=self.root,
            env={"PATH": f"{self.root}/bin:{os.environ['PATH']}"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout, (self.root / "calls").read_text().splitlines()[-1]

    def test_what_a_person_runs_in_a_runner_runs_as_its_jobs_do(self):
        for service, words in (
            ("runner", "--user semaphore runner id"),
            ("runner-3", "--user semaphore runner-3 id"),
            ("gitea", "gitea id"),
        ):
            with self.subTest(service):
                call = self.foundation("exec", service, "id")[2]
                self.assertEqual(call.partition("compose.yaml exec -T ")[2], words)

    def test_a_runner_between_two_jobs_is_running_and_one_that_never_stays_is_not(self):
        listed = json.dumps({"services": {"runner-2": {"restart": "unless-stopped"}}})
        for looks, code in ((3, 0), (99, 1)):
            with self.subTest(looks=looks):
                (self.root / "looks").write_text("")
                state = f'[ "$(wc -l < looks)" -lt {looks} ] && state=restarting || state=running'
                rows = f'echo >> looks; {state}; echo "runner-2|$state||0"'
                compose = f'*" config "*) echo \'{listed}\' ;;\n*".State}}}}|"*) {rows} ;;'
                done, said, _ = self.foundation("status", compose=compose)
                self.assertEqual(done, code, said)
                self.assertIn("unhealthy: runner-2" if code else "All enabled services", said)

    def test_no_runner_is_replaced_while_its_job_changes_a_switch(self):
        """Cut off, the switch would put back what it had before, also what an engineer typed since."""
        step = re.search(r"\nhold_jobs\(\) \{\n.*?\n\}\n", self.SCRIPT, re.S)[0] + "hold_jobs\ndc up"
        for before in (r"\n  down\)", r"\n  park\)", r"\n  idle\) shift;", r"dc build; fi [^\n]*"):
            self.assertRegex(self.SCRIPT, before + r"\s+hold_jobs\b")
        lock = Path(
            yaml.safe_load(text("automation/_lock.yml"))[0]["ansible.builtin.command"]["argv"][-2]
        )
        self.assertIn(f"/lock/{lock.name};", step)
        head = (
            'set -eu; project=p; enabled() { :; }; fail() { echo "$*"; exit 1; }\n'
            'dc() { echo "dc $*" >> calls; [ "$1" != ps ] || echo "$THERE"; }\n'
        )
        for there, after, code in (("", 9, 0), ("c1", 3, 0), ("c1", 9, 1)):
            with self.subTest(there=there, after=after):
                (self.root / "calls").write_text("")
                # The lock is free after `after` looks; whoever waits for it gives up after five.
                tool(
                    self.root,
                    "bin/docker",
                    'echo "docker $*" >> calls; looks=$(grep -c "docker logs" calls)\ncase "$*" in\n'
                    f'logs*) [ "$looks" -lt {after} ] || echo held ;;\n'
                    '"inspect p-hold") [ "$looks" -lt 5 ] ;;\nesac',
                )
                env = {"PATH": f"{self.root}/bin:{os.environ['PATH']}", "THERE": there}
                done = subprocess.run(["sh", "-c", head + step], cwd=self.root, env=env, timeout=30)
                calls = (self.root / "calls").read_text().splitlines()
                self.assertEqual((done.returncode, "dc up" in " ".join(calls)), (code, not code), calls)
                if there:
                    self.assertEqual(
                        calls[-1], "docker rm -f p-hold", "given back, also after a failure"
                    )
                    self.assertTrue(any("-v p_runner:/lock " in call for call in calls))

    def test_only_the_runners_of_this_installation_are_turned_on(self):
        """Semaphore gives jobs to active default runners. One that somebody else registered could be anywhere."""
        on = {"active": True, "is_default": True, "max_parallel_tasks": 1}
        rows = [
            {"id": 1, "name": "netops-runner-1", **on, "active": False, "is_default": False},
            {"id": 2, "name": "netops-runner-2", **on},
            {"id": 3, "name": "netops-runner-3", **on, "max_parallel_tasks": 5},
            {"id": 4, "name": "somebody-else", **on, "active": False},
        ]
        changed = []

        class Semaphore(BaseHTTPRequestHandler):
            def do_GET(self):
                self.answer(rows)

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                changed.append(body["name"])
                rows[body["id"] - 1] = body
                self.answer(None)

            def answer(self, body):
                self.send_response(200 if self.headers["Authorization"] == "Bearer t" else 401)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        listener = HTTPServer(("127.0.0.1", 0), Semaphore)
        self.addCleanup(listener.server_close)
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        self.addCleanup(listener.shutdown)
        code = exactly(
            re.search(r" \$runners <<'PY'\n(.*?)\nPY\n", self.SCRIPT, re.S)[1],
            ("http://127.0.0.1:3001", f"http://127.0.0.1:{listener.server_port}"),
            ("range(60)", "range(2)"),
        )
        (self.root / "token").write_text("t\n")

        def turn_on(*numbers):
            named = [f"netops-runner-{n}=runner-{n}" for n in numbers]
            done = subprocess.run(
                [sys.executable, "-c", code, self.root / "token", *named],
                capture_output=True,
                text=True,
            )
            return done.returncode, done.stdout.split("\n")[:-1], done.stderr

        ours = ["activated netops-runner-1", "activated netops-runner-3"]
        self.assertEqual(turn_on(1, 2, 3), (0, ours, ""))
        self.assertEqual(turn_on(1, 2, 3), (0, [], ""), "nothing is left to do")
        self.assertEqual(changed, ["netops-runner-1", "netops-runner-3"])
        self.assertEqual([row | on == row for row in rows], [True, True, True, False])
        code, _, said = turn_on(1, 9)
        self.assertEqual(code, 1)
        self.assertIn("runner netops-runner-9.", said)
        self.assertIn("foundation.sh logs runner-9", said)

    def test_the_runner_of_an_older_version_signs_off(self):
        """It had no name. Left behind it would be an active default runner that never answers."""
        old = self.root / "runner_token.txt"
        steps = exactly(
            re.search(r"--entrypoint sh runner -c '(old=.*?)'\n    fi", self.SCRIPT, re.S)[1],
            ("/var/lib/semaphore/runner_token.txt", str(old)),
        )
        for there, answer in ((False, 0), (True, 0), (True, 1)):
            with self.subTest(there=there, answer=answer):
                calls = self.root / "said"
                calls.write_text("")
                if there:
                    old.write_text("identity")
                # Semaphore's own command removes the file. Refused: Semaphore does not know this runner any more.
                known = f'echo "$SEMAPHORE_RUNNER_TOKEN_FILE $*" >> {calls}; exit {answer}'
                tool(self.root, "bin/semaphore", known)
                path = f"{self.root}/bin:{os.environ['PATH']}"
                subprocess.run(["sh", "-c", steps], env={"PATH": path}, check=True)
                self.assertEqual(
                    calls.read_text(), f"{old} runner unregister --no-config\n" if there else ""
                )
                self.assertEqual(old.exists(), there and not answer)


class Elsewhere(unittest.TestCase):
    def test_upkeep_takes_no_runner_between_two_jobs_for_a_fault(self):
        listed = json.dumps({"services": {"runner-2": {"restart": "unless-stopped"}}})
        for always, said in ((False, ""), (True, "runner-2 is restarting")):
            looks = []

            def compose(*args, looks=looks, always=always, **kwargs):
                if args[0] == "config":
                    return listed
                looks.append(args)
                return f"runner-2 {'restarting' if always or len(looks) == 1 else 'running'} \n"

            with (
                self.subTest(always=always),
                patch.object(upkeep, "compose", compose),
                patch.object(upkeep.time, "sleep"),
            ):
                self.assertEqual(upkeep.heal({}, datetime(2030, 5, 1, tzinfo=UTC)), said)

    @LINUX
    def test_the_alert_of_an_api_job_takes_the_companys_web_proxy(self):
        """Like every other call of a job: behind a proxy there usually is no other way out."""
        asked, posted = [], []

        class Proxy(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                asked.append(self.path)
                host, port = self.path.split(":")
                self.send_response(200)
                self.end_headers()
                with socket.create_connection((host, int(port)), 10) as there:
                    ways = {self.connection: there, there: self.connection}
                    while data := (come := select.select(ways, [], [], 10)[0]) and come[0].recv(9999):
                        ways[come[0]].sendall(data)
                self.close_connection = True

            def log_message(self, *args):
                pass

        class Teams(BaseHTTPRequestHandler):
            def do_POST(self):
                posted.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        proxy = HTTPServer(("127.0.0.1", 0), Proxy)
        self.addCleanup(proxy.server_close)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.shutdown)
        with server(Teams) as (url, certificate):
            given = {
                "NETOPS_API_ALERT_URL": f"{url}/hook",
                "HTTPS_PROXY": f"http://127.0.0.1:{proxy.server_port}",
                "REQUESTS_CA_BUNDLE": certificate,
            }
            with patch.dict(os.environ, given):
                for name in ("https_proxy", "NO_PROXY", "no_proxy"):
                    os.environ.pop(name, None)
                self.assertEqual(api_runtime._alert("suspended"), (None, 202))
        self.assertEqual((asked, posted), ([url.removeprefix("https://")], ["/hook"]))
