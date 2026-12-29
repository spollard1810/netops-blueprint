"""The services of the platform and their versions: deploy/compose, renovate.json, the checks and the setup around them."""

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network
from pathlib import Path
from unittest.mock import patch

import yaml

from tools.setup import install, services, steps, upkeep, yours

ROOT = Path(__file__).resolve().parents[1]
IMAGE = re.compile(r"([\w./-]+):([\w.-]+)@sha256:[a-f0-9]{64}")


def text(name):
    return (ROOT / name).read_text(encoding="utf-8")


def service(name, file=None):
    folder = ROOT / "deploy/compose/services"
    return yaml.safe_load((folder / f"{file or name}.yaml").read_text(encoding="utf-8"))["services"][
        name
    ]


def whole():
    """{service: all it has}, with what it takes from services/base.yaml, as Compose puts it together."""
    folder = ROOT / "deploy/compose/services"
    base = yaml.safe_load((folder / "base.yaml").read_text(encoding="utf-8"))["services"]

    def put(each):
        if "extends" not in each:
            return each
        under = put(base[each["extends"]["service"]])
        lists = {
            key: [*under.get(key, []), *each.get(key, [])]
            for key in ("cap_add", "cap_drop", "security_opt", "volumes")
        }
        return (
            under
            | each
            | lists
            | {"environment": under.get("environment", {}) | each.get("environment", {})}
        )

    return {
        name: put(each)
        for file in sorted(folder.glob("*.yaml"))
        if file.name != "base.yaml"
        for name, each in yaml.safe_load(file.read_text(encoding="utf-8"))["services"].items()
    }


class Pins(unittest.TestCase):
    """`pins` of automation/validate.sh, on a copy where somebody changed a version."""

    CODE = re.search(
        r"^check_pins\(\) \{.*?<<'PY'\n(.*?)^PY$", text("automation/validate.sh"), re.S | re.M
    )[1]
    PUSH, NETBOX = "apps/automation/pyproject.toml", "deploy/compose/netbox/plugin-requirements.txt"
    GITEA, RUNNER = "deploy/compose/services/gitea.yaml", "deploy/ci/Dockerfile"

    def check(self, *changes):
        with tempfile.TemporaryDirectory() as folder:
            shutil.copytree(ROOT / "deploy", Path(folder, "deploy"))
            Path(folder, self.PUSH).parent.mkdir(parents=True)
            shutil.copyfile(ROOT / self.PUSH, Path(folder, self.PUSH))
            for name, old, new in changes:
                file = Path(folder, name)
                changed, count = re.subn(old, new, file.read_text(encoding="utf-8"))
                self.assertTrue(count, f"{old} is not in {name}")
                file.write_text(changed, encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-c", self.CODE], cwd=folder, capture_output=True, text=True
            )
            self.assertEqual(bool(done.returncode), bool(done.stderr), done.stderr)
            return done.stderr.strip()

    def test_the_versions_of_this_release_fit(self):
        self.assertEqual(self.check(), "")

    def test_a_runner_never_comes_before_the_gitea_it_needs(self):
        def gitea(version):
            return self.GITEA, r"/gitea:[\d.]+@", f"/gitea:{version}@"

        def runner(version):
            return self.RUNNER, r"/runner:[\d.]+@", f"/runner:{version}@"

        said = self.check(gitea("1.26.1"), runner("6.2.1"))
        self.assertEqual(
            said, "Gitea 1.26.1 is too old for its runner 6.2.1, which needs 1.26.2 or newer"
        )
        self.assertEqual(self.check(gitea("1.26.2"), runner("6.2.1")), "")
        # What the next one needs is not known before somebody has read it.
        self.assertIn("runner 7.0.0: enter in", self.check(runner("7.0.0")))

    def test_the_push_job_and_netbox_share_hier_config(self):
        newer = r"hier-config==[\d.]+", "hier-config==9.0.0"
        for file in (self.PUSH, self.NETBOX):
            said = self.check((file, *newer))
            self.assertIn("hier-config needs the same version", said)
            self.assertIn("'9.0.0'", said)
        self.assertEqual(self.check((self.PUSH, *newer), (self.NETBOX, *newer)), "")

    def test_an_image_without_a_digest(self):
        """FROM may also name a stage above it, and only that."""
        self.assertRegex(text(self.RUNNER), r"(?m)^FROM \S+ AS uv$")
        self.assertEqual(self.check((self.RUNNER, r"\Z", "FROM uv\n")), "")
        for image in ("uvx", "debian:trixie-slim"):
            said = self.check((self.RUNNER, r"\Z", f"FROM {image}\n"))
            self.assertIn("base image needs a digest", said)


class Skipped(unittest.TestCase):
    """`unit` of automation/validate.sh."""

    CODE = re.search(r"strict='(.*?)'", text("automation/validate.sh"), re.S)[1]

    def run_tests(self, folder, *what):
        # The check of an upgrade runs with this set (tests/test_ci.py).
        env = {key: value for key, value in os.environ.items() if key != "RUNNER_MAY_LACK"}
        command = [sys.executable, "-c", self.CODE, *what]
        return subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True)

    def test_a_test_that_did_not_run_is_no_pass(self):
        for body, passed in (
            ("pass", True),
            ("self.skipTest('no docker')", False),
            ("self.fail()", False),
        ):
            with self.subTest(body), tempfile.TemporaryDirectory() as folder:
                Path(folder, "test_one.py").write_text(
                    f"import unittest\n\nclass One(unittest.TestCase):\n    def test_it(self):\n        {body}\n"
                )
                for what in (["discover", "-s", folder], ["test_one"]):
                    done = self.run_tests(folder, *what)
                    self.assertEqual(done.returncode == 0, passed, done.stderr)
                    self.assertEqual("NOT RUN" in done.stderr, "skipTest" in body)

    def test_no_test_at_all_is_no_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            done = self.run_tests(folder, "discover", "-s", folder)
        self.assertNotEqual(done.returncode, 0)


class Renovate(unittest.TestCase):
    """renovate.json. What it does not find is never proposed, and nobody notices."""

    RULES = json.loads(text("renovate.json"))

    def found(self, name):
        """What our own patterns read in a file."""
        for manager in self.RULES["customManagers"]:
            if any(re.search(each[1:-1], name) for each in manager["managerFilePatterns"]):
                for pattern in manager["matchStrings"]:
                    for match in re.finditer(re.sub(r"\(\?<(?=\w)", "(?P<", pattern), text(name)):
                        yield {"depName": manager.get("depNameTemplate")} | match.groupdict()

    def rules(self, package):
        """The settings for a package, a later rule over an earlier one."""
        merged = {}
        for rule in self.RULES["packageRules"]:
            names = rule.get("matchPackageNames", [])
            if any(
                package == each or each.endswith("/**") and package.startswith(each[:-2])
                for each in names
            ):
                merged |= rule
        return merged

    def test_the_presets_exist(self):
        """Renovate refuses the whole file for one name it does not know, and then proposes nothing."""
        self.assertLessEqual(set(self.RULES["extends"]), {"config:recommended", "docker:pinDigests"})

    def test_every_image_is_found(self):
        """Renovate itself reads `image:` and `FROM`; everything else needs a pattern of ours."""
        seen = 0
        for folder in ("deploy", "automation", "tools"):
            for file in sorted((ROOT / folder).rglob("*")):
                if not file.is_file() or file.suffix not in ("", ".yaml", ".yml", ".sh", ".py"):
                    continue
                name = file.relative_to(ROOT).as_posix()
                ours = {(row["depName"], row["currentValue"]) for row in self.found(name)}
                for line in file.read_text(encoding="utf-8").splitlines():
                    for image in IMAGE.finditer(line):
                        seen += 1
                        read = re.match(r"\s*image: [\w.]|FROM ", line) or image.groups() in ours
                        self.assertTrue(read, f"{name}: {line.strip()}")
        self.assertGreater(seen, 15)

    def test_every_pattern_finds_something(self):
        listed = yaml.safe_load(text("automation/collections.yml"))["collections"]
        self.assertEqual(
            [(row["depName"], row["currentValue"]) for row in self.found("automation/collections.yml")],
            [(each["name"], each["version"]) for each in listed],
        )
        uv = re.search(r'required-version = "==(.+)"', text("pyproject.toml"))[1]
        self.assertEqual([row["currentValue"] for row in self.found("pyproject.toml")], [uv])
        for name in ("automation/semaphore-objects.sh", "tools/setup/upkeep.py"):
            self.assertEqual(len(list(self.found(name))), 1, name)
        for repository in yaml.safe_load(text(".pre-commit-config.yaml"))["repos"]:
            if repository["repo"] != "local":
                # A commit alone says nothing about its version; Renovate reads it here.
                self.assertRegex(
                    text(".pre-commit-config.yaml"),
                    rf"(?m)^ +rev: {repository['rev']} +# frozen: v[\d.]+$",
                )

    def test_what_belongs_together_comes_together(self):
        for one, other in (
            ("docker.gitea.com/gitea", "docker.gitea.com/runner"),
            ("semaphoreui/semaphore-community", "semaphoreui/runner-community"),
            ("astral-sh/uv", "ghcr.io/astral-sh/uv"),
        ):
            self.assertTrue(self.rules(one)["groupName"])
            self.assertEqual(self.rules(one)["groupName"], self.rules(other)["groupName"])
        # NetBox's plugin decides about this one, and Pins above wants it the same in both places.
        self.assertIs(self.rules("hier-config")["enabled"], False)

    def test_an_image_of_unknown_age_is_not_held_back_for_ever(self):
        """Docker Hub says how old an image is. For another registry a rule must say that it does not."""
        others = {
            image[1]
            for file in (ROOT / "deploy").rglob("*")
            if file.name == "Dockerfile" or file.suffix == ".yaml"
            for image in IMAGE.finditer(file.read_text(encoding="utf-8"))
            if "." in image[1].split("/")[0]
        }
        self.assertIn("docker.gitea.com/gitea", others)
        for name in others:
            self.assertEqual(
                self.rules(name).get("minimumReleaseAgeBehaviour"), "timestamp-optional", name
            )

    def test_a_newer_build_of_the_netbox_image_is_newer(self):
        """v4.7-5.1.2 is NetBox 4.7 in image 5.1.2: the last three numbers count as well."""
        pattern = self.rules("netboxcommunity/netbox")["versioning"].removeprefix("regex:")
        tag = re.search(
            r"FROM netboxcommunity/netbox:(\S+)@", text("deploy/compose/netbox/Dockerfile")
        )[1]
        numbers = re.fullmatch(re.sub(r"\(\?<(?=\w)", "(?P<", pattern), tag)
        self.assertEqual(len(numbers.groups()), 5)


class Gitea(unittest.TestCase):
    """What services/gitea.yaml allows, and what the setup adds to it."""

    SET = service("gitea")["environment"]

    def test_only_an_administrator_makes_repositories(self):
        for key, value in (
            ("repository__MAX_CREATION_LIMIT", "0"),
            ("repository__ALLOW_FORK_WITHOUT_MAXIMUM_LIMIT", "false"),
            ("repository__ENABLE_PUSH_CREATE_USER", "false"),
            ("repository__ENABLE_PUSH_CREATE_ORG", "false"),
            ("admin__DISABLE_REGULAR_ORG_CREATION", "true"),
            ("service__DISABLE_REGISTRATION", "true"),
        ):
            self.assertEqual(self.SET[f"GITEA__{key}"], value, key)

    def test_webhooks_reach_netbox_and_no_other_port(self):
        netbox = re.search(r"NETBOX_INTERNAL=http://netbox:(\d+)", text("automation/review-setup.sh"))[
            1
        ]
        self.assertEqual(self.SET["GITEA__security__EGRESS_MODE"], "strict")
        self.assertEqual(self.SET["GITEA__security__ALLOWED_HOST_LIST"], f"private:{netbox}")
        # An older rule in app.ini would win. The empty value takes it out.
        self.assertEqual(self.SET["GITEA__webhook__ALLOWED_HOST_LIST"], "")

    def test_an_installed_server_keeps_its_key(self):
        """GITEA__security__SECRET_KEY would be written over the key in app.ini, and what that one encrypted be lost. The
        image reads SECRET_KEY only when it makes a new app.ini."""
        self.assertEqual(self.SET["SECRET_KEY"], "${GITEA_SECRET_KEY:-}")
        self.assertNotIn("GITEA__security__SECRET_KEY", self.SET)

    @unittest.skipUnless(sys.platform == "linux", "runs the shell script")
    def test_a_new_server_gets_a_key_of_its_own(self):
        keys = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as folder:
                shutil.copyfile(
                    ROOT / "deploy/compose/generate-env.sh", Path(folder, "generate-env.sh")
                )
                subprocess.run(["sh", "generate-env.sh"], cwd=folder, check=True, capture_output=True)
                keys += re.findall(
                    r"^GITEA_SECRET_KEY=([a-f0-9]{64})$", Path(folder, ".env").read_text(), re.M
                )
        self.assertEqual(len(set(keys)), 2)

    def test_only_the_code_has_actions(self):
        units = self.SET["GITEA__repository__DEFAULT_REPO_UNITS"].split(",")
        self.assertNotIn("repo.actions", units)
        self.assertLessEqual({"repo.code", "repo.pulls"}, set(units))
        calls, asked, root = [], [], ROOT

        class Api:
            """A Gitea that has nothing yet."""

            def call(self, method, path, body=None, missing=False):
                calls.append((method, path, body))
                return None if method == "GET" else {}

        with tempfile.TemporaryDirectory() as folder:
            admin = Path(folder)
            with (
                patch.multiple(services, ADMIN=admin),
                patch.multiple(
                    install,
                    ADMIN=admin,
                    ROOT=root,
                    gitea=Api,
                    in_use=lambda: False,
                    git=lambda *args, **kwargs: calls.append(args) or "",
                    sql=lambda *args: asked.append(args),
                    _gitea_user=lambda *args: "",
                    _gitea_token=lambda *args: "token\n",
                    _only_token=lambda *args: None,
                    _listed=lambda repository: None,
                ),
                patch.multiple(yours, start=lambda files: None, released=lambda commit: None),
            ):
                install.git_server()
        self.assertEqual(asked, [("gitea", install.JOB_TOKEN)])
        turned_on = ("PATCH", "/repos/network/blueprint", {"has_actions": True})
        self.assertEqual([call for call in calls if "has_actions" in str(call)], [turned_on])
        push = next(place for place, call in enumerate(calls) if call[0] == "push")
        self.assertLess(calls.index(turned_on), push, "a push before that starts no check")

    def test_a_job_only_reads_and_a_saved_choice_stays(self):
        """The statement itself, on tables with the same columns."""
        with sqlite3.connect(":memory:") as base:
            base.execute('CREATE TABLE "user" (id INTEGER, lower_name TEXT)')
            base.execute(
                "CREATE TABLE user_setting (user_id INTEGER, setting_key TEXT, setting_value TEXT)"
            )
            base.executemany('INSERT INTO "user" VALUES (?, ?)', [(1, "bootstrap"), (2, "network")])
            for _ in range(2):
                base.execute(install.JOB_TOKEN)
            ((owner, value),) = base.execute(
                "SELECT user_id, setting_value FROM user_setting"
            ).fetchall()
            self.assertEqual(owner, 2)
            rights = json.loads(value)
            self.assertEqual(rights["token_permission_mode"], "restricted")
            self.assertEqual(set(rights["max_token_permissions"]["unit_access_modes"].values()), {1})
            base.execute("UPDATE user_setting SET setting_value = 'theirs'")
            base.execute(install.JOB_TOKEN)
            self.assertEqual(
                base.execute("SELECT setting_value FROM user_setting").fetchall(), [("theirs",)]
            )


class Isolation(unittest.TestCase):
    """What one service can do to the others and to this server."""

    ALL = whole()

    def networks(self):
        """{network: the services on it}; a service that names none is on `default`."""
        found = {}
        for name, each in self.ALL.items():
            if "network_mode" not in each:
                for network in each.get("networks", ["default"]):
                    found.setdefault(network, set()).add(name)
        return found

    def test_the_page_says_who_is_on_which_network(self):
        section = text("docs/platform.md").split("## Which service reaches which")[1].split("\n## ")[0]
        said, inside = {}, set()
        for first, who, _ in re.findall(r"^\| (`.*?) \| (.*?) \| (.*?) \|$", section, re.M):
            network = re.match(r"`(\w+)`", first)[1]
            said[network] = set(re.findall(r"`([\w-]+)`", who))
            if "no way out" in first:
                inside.add(network)
        self.assertEqual(said, self.networks())
        self.assertEqual(inside, {"data", "secrets"})

    def test_networks_without_a_way_out_have_none_in_any_file(self):
        """Compose takes a network from every file that names it, and the first file would decide."""
        for file in sorted((ROOT / "deploy/compose/services").glob("*.yaml")):
            for name, network in (
                yaml.safe_load(file.read_text("utf-8")).get("networks") or {}
            ).items():
                self.assertEqual(
                    bool(network.get("internal")), name in ("data", "secrets"), f"{file.name}: {name}"
                )

    def test_who_shares_a_network_with_what_needs_protection(self):
        found = self.networks()
        runners = {name for name in self.ALL if name.startswith("runner")}
        self.assertEqual(len(runners), 4)
        self.assertEqual(found["mgmt"], runners | {"oxidized", "nd-backend"})
        self.assertEqual(found["secrets"], {"openbao", "caddy"})
        self.assertEqual(found["ci"], {"ci", "gitea"}, "it runs code nobody has reviewed")
        self.assertNotIn("node-red", found["data"] | found["default"] | found["mgmt"])
        for only in ("postgres", "cache"):
            self.assertEqual(self.ALL[only]["networks"], ["data"])
        self.assertEqual(self.ALL["openbao"]["networks"], ["secrets"])
        beside = [name for name, each in self.ALL.items() if "network_mode" in each]
        self.assertEqual(beside, ["oxidized-trigger"])
        self.assertEqual(self.ALL["oxidized-trigger"]["network_mode"], "service:oxidized")

    def test_nothing_listens_on_every_address(self):
        """Docker opens a port in front of the server's firewall."""
        open_to_others = set()
        for name, each in self.ALL.items():
            for port in each.get("ports", []):
                address = re.match(
                    r"127\.0\.0\.1:|\$\{EDGE_(?:LAN|TAILNET)_ADDRESS:-127\.0\.0\.1\}:", port
                )
                self.assertTrue(address, f"{name}: {port}")
                if "EDGE" in address[0]:
                    open_to_others.add(name)
        self.assertEqual(open_to_others, {"caddy", "syslog"})

    def test_nothing_is_said_twice(self):
        """Compose puts the lists of services/base.yaml and of the service together. Ubuntu's own (2.40) then refuses the
        whole installation: "security_opt items at 0 and 1 are equal"."""
        for name, each in self.ALL.items():
            for key in ("cap_add", "cap_drop", "security_opt"):
                with self.subTest(name, key=key):
                    self.assertEqual(len(each[key]), len(set(each[key])))

    def test_every_container_has_only_the_rights_it_needs(self):
        """What an image needs of root's rights was tried one by one. Another one here needs a reason in its file."""
        user = {"SETGID", "SETUID"}
        needed = {
            "cache": user | {"CHOWN", "DAC_OVERRIDE", "KILL"},
            "ci": user | {"KILL"},
            "gitea": user | {"CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SYS_CHROOT"},
            "oxidized": user | {"CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL"},
        } | {name: user | {"CHOWN", "KILL"} for name in self.ALL if name.startswith("runner")}
        for name, each in self.ALL.items():
            with self.subTest(name):
                self.assertEqual(set(each["cap_drop"]), {"ALL"})
                self.assertEqual(set(each["cap_add"]), needed.get(name, set()))
                self.assertEqual(set(each["security_opt"]), {"no-new-privileges:true"})
                self.assertFalse(
                    {"privileged", "pid", "ipc", "userns_mode", "devices", "device_cgroup_rules"}
                    & each.keys()
                )
                for limit in ("mem_limit", "cpus", "pids_limit"):
                    self.assertTrue(each.get(limit), limit)

    def test_nobody_gets_docker(self):
        for name, each in self.ALL.items():
            self.assertNotIn("docker.sock", str(each), name)

    def test_only_the_form_that_starts_a_push_has_the_login_for_it(self):
        """NetBox's web page is what people reach, so it must not hold what starts a push without asking who presses."""
        holders = [
            n for n, each in self.ALL.items() if "netbox_semaphore_token" in each.get("secrets", [])
        ]
        self.assertEqual(holders, ["scripts"])
        asks = "semaphore.run("
        folder = ROOT / "deploy/compose/netbox"
        users = [file.name for file in folder.rglob("*.py") if asks in file.read_text(encoding="utf-8")]
        self.assertEqual(users, ["netops.py"], "scripts run in the container `scripts`")
        self.assertIn('"script": "scripts"', text("deploy/compose/netbox/plugins.py"))

    @unittest.skipUnless(sys.platform == "linux", "runs a part of the shell script")
    def test_opentofu_reaches_the_databases_and_its_registry(self):
        function = re.search(
            r"^tofu\(\) \{.*?^\}$", text("automation/semaphore-objects.sh"), re.S | re.M
        )[0]
        stand_in = """
            project=p secrets=/dev/null work=w TOFU_IMAGE=image
            value() { :; }
            docker() {
              echo "$1 $2 $3 $4" >&2
              case $1 in create) echo one ;; network) return "$CONNECT" ;; start) return 7 ;; esac
            }
        """
        for connect, last, code in ((0, "start -a one", 7), (1, "rm one", 1)):
            done = subprocess.run(
                ["sh", "-c", f"{stand_in}\n{function}\ntofu plan"],
                env=os.environ | {"CONNECT": str(connect)},
                capture_output=True,
                text=True,
            )
            first, second, third = (line.strip() for line in done.stderr.splitlines())
            self.assertEqual(first, "create --rm --network p_data")
            self.assertEqual(second, "network connect p_default one")
            self.assertEqual((third, done.returncode), (last, code))


class Syslog(unittest.TestCase):
    """Whom the receiver on port 514 listens to, and what a flood can do. What it does with real messages: lab/syslog_check.sh."""

    CONF = text("deploy/compose/syslog/syslog-ng.conf")
    NOBODY = 'netmask("0.0.0.0/32")'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "compose.env"
        self.started = []
        for target, value in {
            (services, "FOUNDATION"): Path(folder.name),
            (services, "compose"): self.compose,
            (services.Settings, "path"): self.file,
        }.items():
            patcher = patch.object(*target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file.write_text("COMPOSE_PROFILES=git,syslog\n", encoding="utf-8")
        self.fails = False

    def compose(self, *args, env=None, **kwargs):
        if self.fails:
            raise services.Stopped("no")
        self.started.append((args[-1], (env or {}).get("SYSLOG_SWITCHES")))

    def test_it_listens_to_the_networks_of_the_switches_only(self):
        services.polling_scope(["192.0.2.0/24", "2001:db8::/64", "198.51.100.0/25"])
        wanted = 'netmask("192.0.2.0/24") or netmask("198.51.100.0/25")'
        self.assertEqual(self.started, [("syslog", wanted)])
        # Compose takes what is in single quotes as it stands.
        self.assertIn(f"SYSLOG_SWITCHES='{wanted}'\n", self.file.read_text(encoding="utf-8"))
        services.polling_scope(["192.0.2.0/24", "2001:db8::/64", "198.51.100.0/25"])
        self.assertEqual(len(self.started), 1, "nothing changed, so nothing restarts")
        services.polling_scope([])
        self.assertEqual(self.started[1:], [("syslog", self.NOBODY)], "no network is not every network")

    def test_a_receiver_that_did_not_start_is_tried_again(self):
        self.fails = True
        with self.assertRaises(services.Stopped):
            services.polling_scope(["192.0.2.0/24"])
        self.fails = False
        services.polling_scope(["192.0.2.0/24"])
        self.assertEqual(self.started, [("syslog", 'netmask("192.0.2.0/24")')])

    def test_a_server_without_it_only_notes_the_networks(self):
        self.file.write_text("COMPOSE_PROFILES=git\n", encoding="utf-8")
        services.polling_scope(["192.0.2.0/24"])
        self.assertEqual(self.started, [])
        self.assertIn("192.0.2.0/24", self.file.read_text(encoding="utf-8"))

    def test_until_the_setup_has_written_them_it_listens_to_nobody(self):
        given = service("syslog")["environment"]
        self.assertEqual(given["SYSLOG_SWITCHES"], "${SYSLOG_SWITCHES:-" + self.NOBODY + "}")

    def test_every_rule_sees_only_what_a_switch_sent(self):
        """The filter is in the source, so a rule in inventory/syslog cannot leave it out."""
        source = self.CONF.split("source switches {")[1].split("\n};")[0]
        self.assertIn("filter { `SYSLOG_SWITCHES`; };", source)
        self.assertEqual(self.CONF.count("port(5141)"), 1)

    def test_what_a_flood_starts_and_writes_has_a_limit(self):
        for name in ("backup", "changed_by", "flows"):
            body = self.CONF.split(f"destination {name} {{")[1].split("\n};")[0]
            self.assertRegex(body, r"throttle\(\d+\)", name)
        path = self.CONF.split("source(switches); filter(changed);")[1].split("\n};")[0]
        self.assertLess(
            path.index('rate-limit(key("$SOURCEIP")'), path.index("destination(changed_by)")
        )
        self.assertLess(path.index("parser(once_per_switch)"), path.index("destination(backup)"))


class Health(unittest.TestCase):
    """The health page: anybody who reaches this server can open it."""

    NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)

    def said(self, router, archived=(), refused=""):
        """(what the page gets, what stays in this server's journal)"""
        saved = "\n".join(json.dumps([name, when.isoformat()]) for name, when in archived)
        answers = iter((refused, f"{router}\n\n{saved}"))
        journal = io.StringIO()
        with (
            patch.object(upkeep, "inside", lambda *args, **kwargs: next(answers)),
            patch.object(upkeep.settings, "get", lambda name: "oxidized"),
            redirect_stdout(journal),
        ):
            return upkeep.configurations({}, self.NOW), journal.getvalue()

    def test_it_says_how_many_switches_and_the_journal_says_which(self):
        old = self.NOW - timedelta(days=3)
        names = [f"access-{number:02}" for number in range(12)]
        page, journal = self.said(
            "\n".join(names), [(name, old) for name in names[:11]] + [(names[11], self.NOW)]
        )
        self.assertIn("11 of 12 switches", page)
        self.assertNotIn("access-", page)
        self.assertIn("journalctl -u netops-upkeep", page)
        self.assertEqual(re.findall(r"access-\d+", journal), names[:11])
        page, journal = self.said("access-01", refused="access-01, access-02")
        self.assertIn("backups have stopped", page)
        self.assertNotIn("access-", page)
        self.assertIn("access-01, access-02", journal)

    def test_a_switch_that_waits_for_its_lines_is_no_fault(self):
        old = self.NOW - timedelta(days=3)
        with (
            patch.object(
                upkeep,
                "inside",
                side_effect=["", "new-01\nold-01\n\n" + json.dumps(["old-01", old.isoformat()])],
            ),
            patch.object(upkeep.settings, "get", lambda name: "oxidized,netbox"),
            patch.object(upkeep, "sql", return_value=[["new-01"]]),
            redirect_stdout(io.StringIO()) as journal,
        ):
            notes = {"unsaved": {"new-01": old.isoformat()}}
            self.assertIn("1 of 1 switches", upkeep.configurations(notes, self.NOW))
        self.assertNotIn("new-01", journal.getvalue())

    def test_one_that_was_backed_up_before_is_missed_whatever_its_state(self):
        old = (self.NOW - timedelta(days=3)).isoformat()
        with (
            patch.object(upkeep, "inside", side_effect=["", "sw-01\n\n" + json.dumps(["sw-01", old])]),
            patch.object(upkeep.settings, "get", lambda name: "oxidized,netbox"),
            patch.object(upkeep, "sql", return_value=[["sw-01"]]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIn("1 of 1 switches", upkeep.configurations({}, self.NOW))

    def test_no_check_takes_any_certificate(self):
        checks = yaml.safe_load(text("deploy/compose/gatus.yaml"))["endpoints"]
        self.assertEqual([each["name"] for each in checks if "client" in each], [])
        (store,) = (each for each in checks if each["name"].startswith("OpenBao"))
        name = re.match(r"https://([\w.]+)/", store["url"])[1]
        self.assertIn(name, service("caddy")["networks"]["default"]["aliases"])
        # The authority of that certificate is in the bundle that `outbound` mounts.
        self.assertEqual(service("health")["extends"]["service"], "outbound")

    def test_every_report_of_upkeep_has_a_row_and_only_the_local_backup_no_alert(self):
        rows = yaml.safe_load(text("deploy/compose/gatus.yaml"))["external-endpoints"]
        self.assertEqual([row["name"] for row in rows if not row["alerts"]], ["Offsite"])
        told = []
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(upkeep, "NOTES", Path(folder, "notes.json")),
            patch.object(upkeep.settings, "path", Path(folder, "compose.env")),
            patch.object(upkeep, "attempt", lambda task: task() if task.__defaults__ else ""),
            patch.object(upkeep, "due", return_value=False),
            patch.object(upkeep, "report", lambda name, problem: told.append(name)),
        ):
            upkeep.settings.path.write_text("COMPOSE_PROFILES=health\n")
            upkeep.upkeep()
        self.assertEqual({*told, "test"}, {row["name"].lower() for row in rows})

    def test_the_check_job_gives_its_token_to_no_command_line(self):
        """Every process on that runner can read the arguments of another one."""
        steps = yaml.safe_load(text(".gitea/workflows/validate.yml"))["jobs"]["acceptance"]["steps"]
        fetch = next(step["run"] for step in steps if "TOKEN" in step.get("env", {}))
        before, _, after = fetch.partition("$TOKEN")
        self.assertRegex(before, 'GIT_CONFIG_VALUE_0="Authorization: token $')
        self.assertIn("git fetch ", after)
        self.assertNotIn("$TOKEN", after)

    def test_only_a_runner_reaches_what_semaphore_keeps_for_runners(self):
        """They ask Semaphore itself (SEMAPHORE_WEB_ROOT), not Caddy."""
        sites = re.findall(r"^\S.*? \{\n(.*?)^\}", text("deploy/compose/caddy/Caddyfile"), re.S | re.M)
        doors = [site for site in sites if "reverse_proxy semaphore:3000" in site]
        self.assertEqual(len(doors), 2)
        for site in doors:
            self.assertIn("\trespond /api/internal/* 404\n", site)
        runners = yaml.safe_load(text("deploy/compose/services/runner.yaml"))["services"]
        for name, one in runners.items():
            root = one.get("environment", {}).get("SEMAPHORE_WEB_ROOT", "http://semaphore:3000")
            self.assertEqual(root, "http://semaphore:3000", name)

    def test_the_check_of_caddy_asks_caddy(self):
        check = service("caddy")["healthcheck"]["test"][1]
        address = re.search(r"wget -q -O /dev/null (http://127\.0\.0\.1:\d+)/", check)[1]
        site = text("deploy/compose/caddy/Caddyfile").split(f"\n{address} {{\n")[1].split("\n}")[0]
        self.assertEqual(site.split(), ["bind", "127.0.0.1", "respond", "200"])
        self.assertNotIn(address.rsplit(":")[-1], str(service("caddy")["ports"]))
        # foundation.sh copies this file next.
        self.assertIn("test -s /data/caddy/pki/authorities/local/root.crt", check)


class Services(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "runs a part of the shell script")
    def test_a_changed_settings_file_reaches_the_service_that_reads_it(self):
        """Compose starts nothing anew for it: `apply` would say that all is well, and the old settings go on."""
        step = re.search(r"^    stale=.*?^    fi$", text("automation/foundation.sh"), re.S | re.M)[0]
        head = """
            dc() { [ "$1" = ps ] && echo one two || echo "dc $*" >> calls; }
            docker() {
              if [ "$1" = restart ]; then echo "$*" >> calls; return; fi
              case $4 in one) started=$one ;; *) started=$two ;; esac
              echo "$started $PWD/deploy/compose/caddy"
              echo "2000-01-01T00:00:00Z $PWD/state/ca-bundle.crt"
            }
        """
        with tempfile.TemporaryDirectory() as folder:
            for name in ("deploy/compose/caddy/Caddyfile", "state/ca-bundle.crt"):
                Path(folder, name).parent.mkdir(parents=True)
                Path(folder, name).write_text("new")
                os.utime(Path(folder, name), (0, 0))  # as an unpacked version brings it
            before, after = "2020-01-01T00:00:00.5Z", "2199-01-01T00:00:00Z"
            for one, calls in (
                (after, []),
                (before, ["restart one", "dc up -d --wait --wait-timeout 900"]),
            ):
                Path(folder, "calls").write_text("")
                subprocess.run(
                    ["sh", "-euc", head + step],
                    cwd=folder,
                    env=os.environ | {"one": one, "two": after},
                    check=True,
                )
                self.assertEqual(Path(folder, "calls").read_text().splitlines(), calls)

    def test_every_file_is_part_of_the_platform(self):
        files = {file.name for file in (ROOT / "deploy/compose/services").glob("*.yaml")}
        listed = yaml.safe_load(text("deploy/compose/compose.yaml"))["include"]
        self.assertEqual({Path(each["path"]).name for each in listed}, files - {"base.yaml"})

    def test_an_upgrade_whose_new_network_hides_the_switches_says_so(self):
        """Docker chooses the addresses of a network, and a newer version can bring one."""
        asked, scope = [], []

        def networks(wanted, *which):
            asked.append(which)
            return clash

        for clash in (None, (ip_network("172.20.4.0/24"), "p_flows", ip_network("172.20.0.0/16"))):
            with (
                patch.object(steps, "contacted", lambda: ["172.20.4.0/24"]),
                patch.object(steps, "_docker_networks", networks),
                patch.object(install, "polling_scope", scope.append),
                patch.object(install.settings, "get", lambda name: "p"),
            ):
                if clash is None:
                    install._switches()
                else:
                    with self.assertRaisesRegex(
                        services.Stopped, "172.20.0.0/16.*p_flows.*docs/server.md"
                    ):
                        install._switches()
        self.assertEqual(scope, [["172.20.4.0/24"]] * 2)
        # Not the network for lab switches: that one is meant to have their addresses.
        self.assertEqual(asked, [("--filter", "label=com.docker.compose.project=p")] * 2)

    def test_our_own_images_carry_one_version(self):
        """An image with a tag of its own keeps the old one under the name of the new one, and rollback finds neither."""
        for file in sorted((ROOT / "deploy/compose/services").glob("*.yaml")):
            for name, each in yaml.safe_load(file.read_text(encoding="utf-8"))["services"].items():
                if each.get("image", "").startswith("netops/"):
                    self.assertRegex(each["image"], r"^netops/[\w-]+:\$\{NETOPS_VERSION:-dev\}$", name)

    def test_semaphore_runs_no_job_itself(self):
        """Its container holds the login of the database and has none of what the runner image pins."""
        environment = service("semaphore")["environment"]
        self.assertEqual(environment["SEMAPHORE_DEFAULT_GLOBAL_RUNNERS_MODE"], "require")

    def test_no_image_build_looks_into_the_backups(self):
        """With a pattern behind the "!", Docker walks through every folder to see what fits. It stops at state/backups, which
        only root may read: then no server with a backup can be upgraded."""
        files = sorted((ROOT / "deploy").rglob("*.dockerignore"))
        self.assertGreater(len(files), 3)
        for file in files:
            everything, *rules = file.read_text(encoding="utf-8").split()
            self.assertEqual(everything, "*", file)
            self.assertEqual([rule for rule in rules if re.match(r"!.*[*?\[]", rule)], [], file)

    def test_netdisco_believes_the_address_caddy_passes_on(self):
        """Otherwise every wrong password counts against Caddy, and one person locks out everybody."""
        trusted = yaml.safe_load(text("deploy/compose/netdisco/deployment.yml"))["trusted_proxies"]
        self.assertEqual([each for each in trusted if each not in ("127.0.0.1", "::1")], ["caddy"])
        self.assertTrue(service("caddy"), "the name Netdisco looks up")

    def test_netbox_keeps_no_pool_of_database_connections(self):
        """A pool holds connections for every branch that was ever opened, and jobs run in copies of the worker with its pool."""
        found = {
            name: each["environment"].get("DB_POOL")
            for name, each in whole().items()
            if name == "netbox" or "rqworker" in str(each.get("command"))
        }
        self.assertEqual(found, {"netbox": "False", "worker": "False", "scripts": "False"})

    def test_both_workers_of_netbox_put_right_what_was_cut_off(self):
        for name in ("worker", "scripts"):
            said = str(whole()[name]["command"])
            self.assertRegex(said, r"--worker-class'?,? '?netops_netbox\.worker\.Worker", name)

    def test_the_database_outlives_what_uses_it(self):
        """The backup locks every table of every branch at once, and a form keeps its transaction for as long as it may run."""
        said = dict(re.findall(r"(\w+)=(\w+)", " ".join(service("postgres")["command"])))
        tables, locks = 158, int(said["max_locks_per_transaction"]) * int(said["max_connections"])
        self.assertGreater(locks // tables, 300, "branches")
        longest = int(re.search(r"LONGEST = (\d+)", text("deploy/compose/netbox/scripts/netops.py"))[1])
        idle = int(said["idle_in_transaction_session_timeout"].removesuffix("min")) * 60
        self.assertGreater(idle, longest)

    def test_netbox_may_take_its_time_to_make_the_database(self):
        """Called unhealthy too early, it stops an installation or an upgrade that only needs a few more minutes."""
        check = service("netbox")["healthcheck"]
        start, interval = (int(check[each].removesuffix("s")) for each in ("start_period", "interval"))
        self.assertGreaterEqual(start, 600)
        # Compose must not give up before the health check does: then nobody would say which service it was.
        waits = re.search(
            r"up -d --build --wait --wait-timeout (\d+)", text("automation/foundation.sh")
        )
        self.assertLess(start + interval * (check["retries"] + 1), int(waits[1]))


if __name__ == "__main__":
    unittest.main()
