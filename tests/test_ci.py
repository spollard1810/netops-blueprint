"""The check runner runs code nobody has reviewed yet: what it may reach and read, and what is left for the next run."""

import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from fnmatch import fnmatch
from pathlib import Path
from unittest.mock import patch

import yaml

from tools.setup import install

ROOT = Path(__file__).resolve().parents[1]


def text(name):
    return (ROOT / name).read_text(encoding="utf-8")


def services(name):
    return yaml.safe_load(text(f"deploy/compose/services/{name}.yaml"))["services"]


class Container(unittest.TestCase):
    CI = services("ci")["ci"]
    CONFIG = yaml.safe_load(text("deploy/compose/ci/config.yaml"))
    IMAGE = [line for line in text("deploy/ci/Dockerfile").splitlines() if not line.startswith("#")]

    def test_gitea_is_its_only_neighbour(self):
        networks = {}
        for file in (ROOT / "deploy/compose/services").glob("*.yaml"):
            for name, service in services(file.stem).items():
                for network in service.get("networks", ["default"]):
                    networks.setdefault(network, set()).add(name)
        self.assertEqual(networks["ci"], {"ci", "gitea"})
        self.assertEqual([name for name, members in networks.items() if "ci" in members], ["ci"])

    def test_every_job_gets_a_new_container(self):
        """One job per registration, and Docker starts the container again when the runner ends."""
        self.assertEqual(self.CI["environment"]["GITEA_RUNNER_EPHEMERAL"], "1")
        self.assertEqual(self.CONFIG["runner"]["capacity"], 1)
        self.assertNotIn("restart", self.CI)
        self.assertEqual(services("base")["runtime"]["restart"], "unless-stopped")

    def test_nobody_takes_the_moment_between_two_jobs_for_a_failure(self):
        """With a health check Docker calls a container that starts again unhealthy, and `up --wait` stops at that: an
        upgrade would fail whenever a check ends during it."""
        self.assertNotIn("healthcheck", self.CI)
        # Without one, a runner that Gitea refuses is only seen because it ends too.
        self.assertEqual(self.CI["environment"]["GITEA_MAX_REG_ATTEMPTS"], "1")

    def test_nothing_of_a_job_is_left(self):
        self.assertIs(self.CI["read_only"], True)
        for volume in self.CI["volumes"]:
            self.assertEqual((volume["type"], volume["read_only"]), ("bind", True))
        memory = dict(each.split(":") for each in self.CI["tmpfs"])
        self.assertEqual(set(memory), {"/data", "/tmp"})
        for options in memory.values():
            self.assertIn("exec", options.split(","), "or no package with compiled code can be loaded")
        self.assertIn("ENV HOME=/data", self.IMAGE)
        for path in (self.CONFIG["runner"]["file"], self.CONFIG["host"]["workdir_parent"]):
            self.assertTrue(path.startswith("/data/"), path)

    def test_a_job_cannot_read_the_registration_token(self):
        """Every process the container starts with has it in its environment, and a user can read that of their own
        processes. So the first ones and `docker exec` stay with root (class Start: what does not). The runner's own start
        script takes it out before it becomes the runner."""
        # tini: nobody else clears away ended processes, and the limit is 1024.
        self.assertEqual(self.IMAGE[-1], 'ENTRYPOINT ["tini", "-g", "--", "start.sh"]')
        self.assertEqual([line for line in self.IMAGE if line.startswith("USER")], [])
        for key in ("user", "entrypoint", "command"):
            self.assertNotIn(key, self.CI)

    def test_a_job_is_told_nothing_but_where_gitea_is(self):
        """uv keeps to the folders where start.sh puts its cache, and no other repository is named."""
        self.assertEqual(self.CONFIG["runner"]["envs"], {"NETOPS_GITEA": "http://gitea:3000"})

    def test_a_job_has_no_right_of_root(self):
        # All others are taken away in services/base.yaml, for every service (tests/test_platform.py).
        self.assertEqual(set(self.CI["cap_add"]), {"KILL", "SETUID", "SETGID"})

    def test_the_token_that_jobs_of_older_versions_could_read_is_worthless(self):
        """`foundation.sh up` adds what compose.env lacks. So a new name is a new value, and Gitea takes no other."""
        name = "CI_REGISTRATION_TOKEN"
        for given in (self.CI, services("gitea")["gitea"]):
            value = given["environment"]["GITEA_RUNNER_REGISTRATION_TOKEN"]
            self.assertEqual(value, f"${{{name}:?}}")
        self.assertIn(f"printf '{name}=%s\\n'", text("deploy/compose/generate-env.sh"))


@unittest.skipUnless(os.name == "posix", "runs the shell script")
class Start(unittest.TestCase):
    """deploy/ci/start.sh with stand-ins: setpriv notes what runs as `ci`, and the clock stands at 1000."""

    def start(self, runner):
        """Its exit code and what it did besides starting the runner, whose own start script does `runner`."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("bin", "cache", "home"):
                (root / name).mkdir()
            for name, body in {
                "setpriv": 'while [ "$1" != -- ]; do shift; done; shift; echo "ci: $*" >> calls; exec "$@"',
                "run.sh": runner,
                "date": "cat clock",
                "sleep": 'echo "sleep $1" >> calls',
            }.items():
                (root / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
                (root / "bin" / name).chmod(0o755)
            (root / "clock").write_text("1000")
            (root / "start.sh").write_text(
                text("deploy/ci/start.sh").replace("/opt/netops/cache", "cache")
            )
            env = {"PATH": f"{root / 'bin'}:{os.environ['PATH']}", "HOME": "home"}
            done = subprocess.run(["sh", "start.sh"], cwd=root, env=env, timeout=60)
            calls = (root / "calls").read_text().splitlines()
            self.assertTrue((root / "home/.cache/uv").is_dir())
        first = ["ci: mkdir -p home/.cache", "ci: cp -R cache home/.cache/uv", "ci: run.sh"]
        self.assertEqual(calls[:3], first)
        return done.returncode, calls[3:]

    def test_docker_does_not_wait_longer_after_every_short_job(self):
        """It does, up to a minute, when a container ran for less than ten seconds."""
        self.assertEqual(self.start("echo 1003 > clock"), (0, ["sleep 8"]))
        self.assertEqual(self.start("echo 1300 > clock"), (0, []))

    def test_a_runner_that_gitea_refuses_ends_at_once(self):
        """So Docker waits longer each time, and it shows as restarting."""
        self.assertEqual(self.start("exit 1"), (1, []))

    def test_who_stops_it_does_not_wait(self):
        self.assertEqual(self.start("kill -TERM $PPID"), (0, []))


class Checks(unittest.TestCase):
    def test_a_job_asks_gitea_for_nothing_but_reading(self):
        for file in (ROOT / ".gitea/workflows").glob("*.yml"):
            workflow = yaml.safe_load(file.read_text(encoding="utf-8"))
            self.assertEqual(workflow["permissions"], {"contents": "read"}, file.name)
            # YAML reads the key `on` as true. The other events run with the rights and secrets of main.
            self.assertLessEqual(set(workflow[True]), {"push", "pull_request"}, file.name)
            self.assertFalse([name for name in workflow["jobs"].values() if "permissions" in name])

    def test_the_image_is_built_from_every_list(self):
        """The ignore file lets through what the build reads: of the code only the lists."""
        everything, *kept = text("deploy/ci/Dockerfile.dockerignore").split()
        self.assertEqual((everything, {rule[0] for rule in kept}), ("*", {"!"}))
        members = tomllib.loads(text("pyproject.toml"))["tool"]["uv"]["workspace"]["members"]
        lists = {
            f"{folder.relative_to(ROOT).as_posix()}/pyproject.toml"
            for member in members
            for folder in ROOT.glob(member)
            if (folder / "pyproject.toml").exists()
        }
        self.assertGreater(len(lists), 2)
        for name in lists | {
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            "automation/collections.yml",
        }:
            self.assertTrue([rule for rule in kept if fnmatch(name, rule[1:])], name)

    def test_both_pythons_are_in_the_image(self):
        second = re.findall(r"packages --python (\S+)", text("automation/validate.sh"))
        self.assertEqual(len(second), 1)
        image = text("deploy/ci/Dockerfile")
        self.assertIn(f'uv python install "$(cat .python-version)" {second[0]} ', image)
        self.assertIn(f"uv sync --locked --all-packages --all-extras --python {second[0]} ", image)


@unittest.skipUnless(os.name == "posix", "runs the shell script")
class Script(unittest.TestCase):
    """automation/validate.sh with stand-ins for uv and Python."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "automation/write").mkdir(parents=True)
        script = text("automation/validate.sh").replace("/usr/share/ansible", f"{self.root}/image")
        (self.root / "automation/validate.sh").write_text(script)
        self.tool(
            "bin/uv",
            'echo "uv $*${UV_NO_CONFIG:+ any uv, $UV_PYTHON}" >> calls\n'
            'case "$*" in *--offline*) [ -e cached ] ;; esac',
        )
        self.tool(".venv/bin/python", 'shift 2; echo "python $*" >> calls')
        self.tool(".cache/python-3.14/bin/python", 'shift 2; echo "python3.14 $*" >> calls')
        (self.root / "tests").mkdir()
        for name, line in (
            ("test_one", "from connectors import envelope"),
            ("test_two", "from netops import sections"),
            ("test_other", "from netops import backup"),
        ):
            (self.root / f"tests/{name}.py").write_text(line + "\n")

    def tool(self, name, body):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.root / name).chmod(0o755)

    def sh(self, what="unit", **env):
        env["PATH"] = f"{self.root / 'bin'}:{os.environ['PATH']}"
        command = ["sh", "automation/validate.sh", what]
        return subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True)

    def calls(self, what="unit"):
        (self.root / "calls").unlink(missing_ok=True)
        done = self.sh(what)
        self.assertEqual(done.returncode, 0, done.stderr)
        return (self.root / "calls").read_text().splitlines()

    def test_what_netbox_runs_too_is_tested_with_its_python(self):
        (self.root / "cached").touch()
        ran = [line for line in self.calls() if line.startswith("python")]
        self.assertEqual(ran, ["python discover -s tests", "python3.14 test_one test_two"])

    def test_only_what_the_image_lacks_is_downloaded(self):
        (self.root / "cached").touch()
        self.assertTrue(all("--offline" in line for line in self.calls() if line.startswith("uv")))
        (self.root / "cached").unlink()
        asked = ["--offline" in line for line in self.calls() if line.startswith("uv")]
        self.assertEqual(asked, [True, False] * 2)

    def test_the_collections_of_the_image_do_as_long_as_the_same_are_listed(self):
        for name in ("ansible-lint", "ansible-playbook"):
            self.tool(f"bin/{name}", 'echo "$ANSIBLE_COLLECTIONS_PATH" >> calls')
        self.tool("automation/galaxy.sh", 'echo "galaxy $*" >> calls')
        for name in ("one", "write/two"):
            (self.root / f"automation/{name}.yml").write_text("- name: Play\n  hosts: all\n")
        image, own = self.root / "image/collections", self.root / ".cache/collections"
        image.mkdir(parents=True)
        listed = "collections:\n  - {name: a.b, version: 1.0.0}\n"
        (self.root / "automation/collections.yml").write_text(f"# another comment\n{listed}")
        (self.root / "cached").touch()
        (image / "collections.yml").write_text(listed)
        self.assertEqual(self.calls("ansible")[1:], [str(image)] * 3)
        (image / "collections.yml").write_text(listed.replace("1.0.0", "0.9.0"))
        self.assertEqual(self.calls("ansible")[1:], [f"galaxy install {own}"] + [str(own)] * 3)

    def test_only_the_runner_of_another_version_may_lack_a_tool_or_have_another_uv(self):
        """The runner of the installed version judges the upgrade. If it failed for that, nobody could upgrade."""
        (self.root / ".python-version").write_text("3.12.99\n")
        another = "any uv, 3.12\n"  # not the ones of pyproject.toml and .python-version
        for name in (".venv/bin/python", ".cache/python-3.14/bin/python"):
            self.tool(name, f'exec {sys.executable} "$@"')
        for file in (self.root / "tests").iterdir():
            file.unlink()
        (self.root / "tests/test_sections.py").write_text(
            "import unittest  # and sections\n\n@unittest.skip('no such tool')\n"
            "class One(unittest.TestCase):\n    def test_it(self):\n        pass\n"
        )
        self.assertNotEqual(self.sh().returncode, 0)
        self.assertNotIn(another, (self.root / "calls").read_text())
        done = self.sh(NETOPS_GITEA="http://gitea:3000")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr.count("NOT RUN: test_it"), 2)
        self.assertIn(another, (self.root / "calls").read_text())


def runner(number, name="netops-ci", status="online", ephemeral=True):
    return {"id": number, "name": name, "status": status, "ephemeral": ephemeral}


class Stage(unittest.TestCase):
    """The installer: `check_runner`."""

    def stage(self, there, later=(), profiles="git,ci"):
        """Runs it on a Gitea that has the runners `there` and lists the ones of `later` from the third second on."""
        commands, said, seconds = [], [], []

        class Gitea:
            def call(self, method, path, missing=False):
                if method == "GET":
                    return {"runners": [*there, *(later if len(seconds) > 2 else [])][:50]}
                there.remove(next(each for each in there if path.endswith(f"/{each['id']}")))

        with (
            patch.multiple(
                install,
                gitea=Gitea,
                run=lambda *command, check: commands.append(command),
                settings={"COMPOSE_PROJECT_NAME": "netops", "COMPOSE_PROFILES": profiles},
            ),
            patch("time.sleep", seconds.append),
            patch("builtins.print", lambda *words: said.append(" ".join(words))),
        ):
            install.check_runner()
        self.assertEqual(commands, [("docker", "volume", "rm", "--force", "netops_ci")])
        return said, sum(seconds)

    def test_only_a_runner_that_waits_for_its_one_job_stays(self):
        there = [
            runner(1, ephemeral=False),  # of an older version: any job could take its login
            runner(2),
            runner(3, name="somebody's", ephemeral=False),
            # Every start without a job leaves one, so a night of failed starts leaves many.
            *(runner(number, status="offline") for number in range(10, 200)),
        ]
        said, _ = self.stage(there)
        self.assertEqual([each["id"] for each in there], [2, 3])
        self.assertEqual(len(said), 1)
        self.assertIn("another check runner, somebody's.", said[0])

    def test_the_installation_goes_on_once_gitea_knows_the_runner(self):
        others = [runner(3, name="somebody's")]
        self.assertEqual(self.stage(others, later=[runner(4)])[1], 3)
        with self.assertRaisesRegex(install.Stopped, "foundation.sh logs ci"):
            self.stage(others)
        self.assertEqual(self.stage(others, profiles="git")[1], 0, "switched off in compose.env")

    def test_it_is_a_stage_after_the_git_server(self):
        stages = [stage for _, stage in install.STAGES]
        self.assertGreater(stages.index(install.check_runner), stages.index(install.git_server))


if __name__ == "__main__":
    unittest.main()
