"""Offline contract tests for gitops/ and the job catalog: NetBox objects, Semaphore templates and job secrets."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from netops import camera_sync
from tools import access, credentials

ROOT = Path(__file__).resolve().parents[1]

# Argument names accepted by the pinned collection (netbox.netbox 3.24.0). A misspelled or
# unsupported key makes the module fail at apply time, so catch it here.
NETBOX_ARGS = {
    "custom_fields": {
        "content_types", "object_types", "type", "object_type", "related_object_type", "name", "label",
        "description", "required", "filter_logic", "default", "weight", "search_weight", "group_name",
        "ui_visibility", "validation_minimum", "validation_maximum", "validation_regex", "choice_set",
        "related_object_filter",
    },
    "custom_field_choice_sets": {"name", "description", "extra_choices", "base_choices", "order_alphabetically"},
    "custom_links": {
        "content_type", "content_types", "object_types", "name", "link_text", "link_url", "weight",
        "group_name", "button_class", "new_window", "enabled",
    },
    "netbox_tags": {"name", "slug", "color", "description", "object_types"},
    "config_templates": {"name", "description", "tags", "environment_params", "template_code"},
    "export_templates": {
        "content_type", "content_types", "object_types", "name", "description", "template_code",
        "mime_type", "file_extension", "as_attachment",
    },
}  # fmt: skip
SECRET_KEYS = re.compile(r"password|passwd|token|secret|private|key_data|dsn|api_key", re.I)
SECRET_ALLOWED = {"secret"}  # flags
SECRET_VALUE = re.compile(
    r"-----BEGIN|\bnbt_[A-Za-z0-9]|Bearer\s|://[^/\s:@]+:[^/\s@]+@|\bAKIA[0-9A-Z]{12}"
)


class Unsafe(str):
    """`!unsafe` scalar: text that the playbook must not template."""


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor("!unsafe", lambda loader, node: Unsafe(loader.construct_scalar(node)))


def read(path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=Loader)


def merged(directory):
    documents = {}
    for path in sorted((ROOT / "gitops" / directory).glob("*.yml")):
        for key, value in read(path).items():
            if key in documents:
                raise AssertionError(f"{key} defined twice (second in {path.name})")
            documents[key] = value
    return documents


def walk(value, path=()):
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            yield from walk(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from walk(item, (*path, index))


def names(items, key="name"):
    found = [item[key] for item in items]
    assert len(found) == len(set(found)), f"duplicate {key}: {sorted(found)}"
    return set(found)


NETBOX = merged("netbox")
CATALOG_DOC = read(ROOT / "automation/catalog.yml")
CATALOG = CATALOG_DOC["jobs"]
SURVEYS = CATALOG_DOC["surveys"]
SECRETS = credentials.load()
WRITERS = {job for job, meta in CATALOG.items() if meta.get("approval") == "plan-sha256"}
ACTIONS = {job for job, meta in CATALOG.items() if meta.get("approval") == "port-rules"}
TERRAFORM = "\n".join(
    p.read_text(encoding="utf-8") for p in sorted((ROOT / "gitops/semaphore").glob("*.tf"))
)


class NetBoxData(unittest.TestCase):
    def test_every_definition_is_a_valid_unique_module_argument(self):
        for key, allowed in NETBOX_ARGS.items():
            rows = [row.get("data", row) for row in NETBOX[key]]
            names(rows)
            for row in rows:
                self.assertFalse(
                    set(row) - allowed, f"{key}/{row['name']}: unsupported {set(row) - allowed}"
                )
        self.assertTrue(all(f["object_types"] for f in NETBOX["custom_fields"]))

    def test_select_fields_reference_a_defined_choice_set(self):
        sets = names(NETBOX["custom_field_choice_sets"])
        for field in NETBOX["custom_fields"]:
            self.assertEqual(field["type"] == "select", "choice_set" in field, field["name"])
            if "choice_set" in field:
                self.assertIn(field["choice_set"], sets)

    def test_fields_match_the_names_netops_code_reads_and_writes(self):
        fields = names(NETBOX["custom_fields"])
        self.assertLessEqual(set(camera_sync.FIELDS), fields)
        code = (ROOT / "apps/automation/netops/onboarding.py").read_text(encoding="utf-8")
        self.assertLessEqual(set(re.findall(r"\borion_[a-z]+\b", code)), fields)

    def test_conditional_links_name_a_playbook_variable_and_jinja_stays_unsafe(self):
        play = read(ROOT / "automation/netbox-objects.yml")[0]["vars"]
        for link in NETBOX["custom_links"]:
            if "requires" in link:
                self.assertIn(link["requires"], play)
                continue
            for key in ("link_text", "link_url"):
                self.assertIsInstance(link["data"][key], Unsafe, f"{link['data']['name']}.{key}")


class PortTemplates(unittest.TestCase):
    def test_every_choice_has_its_lines_on_every_platform_and_they_belong_to_port_templates(self):
        choices = next(
            c["extra_choices"]
            for c in NETBOX["custom_field_choice_sets"]
            if c["name"] == "NetOps - port template"
        )
        wanted = {name for name, _ in choices}
        for folder in (ROOT / "standards/ports").iterdir():
            files = {path.stem for path in folder.glob("*.j2")}
            self.assertEqual(files, wanted, f"{folder.name}: files and choices in custom-fields.yml")
            standard = read(ROOT / f"standards/platforms/{folder.name}.yml")["standard"]
            owned = re.compile(standard["blocks"]["interfaces"]["template"])
            for path in folder.glob("*.j2"):
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(
                    text, r"-[#%]\}", f"{path.name}: it would swallow the next line's indent"
                )
                text = re.sub(r"\{#.*?#\}|\{%.*?%\}", "", text, flags=re.S)
                for line in filter(str.strip, text.splitlines()):
                    with self.subTest(file=path.name, line=line):
                        self.assertRegex(line, owned, "a push would add this line but never remove it")


class JobCatalog(unittest.TestCase):
    """automation/catalog.yml drives Semaphore templates (gitops/semaphore) and every playbook."""

    def test_every_job_runs_something_and_asks_only_known_questions(self):
        playbooks = {path.relative_to(ROOT).as_posix() for path in (ROOT / "automation").rglob("*.yml")}
        for job, meta in CATALOG.items():
            playbook = meta.get("playbook", "automation/run.yml")
            self.assertIn(playbook, playbooks, job)
            self.assertTrue("argv" in meta or playbook != "automation/run.yml", f"{job}: no argv")
            self.assertLessEqual(set(meta["survey"]), set(SURVEYS), job)
            self.assertEqual(len(meta["survey"]), len(set(meta["survey"])), job)

    def test_every_job_that_writes_is_in_the_write_project(self):
        # gitops/semaphore/main.tf puts a job with any other `approval` where every operator may start it.
        # A login ending in /write can only be read there.
        for job, meta in CATALOG.items():
            if meta["access"] == "write" or any(p.endswith("/write") for p in SECRETS["jobs"][job]):
                self.assertIn(
                    meta.get("approval"), ("plan-sha256", "reviewed-policy-file", "port-rules"), job
                )

    def test_writers_take_an_approval_and_nothing_else_does(self):
        for job, meta in CATALOG.items():
            self.assertEqual("approval" in meta["survey"], job in WRITERS, job)
        self.assertFalse(SURVEYS["approval"]["required"])
        for name, survey in SURVEYS.items():
            re.compile(survey["pattern"])
            self.assertTrue(survey["pattern"].startswith("^") and survey["pattern"].endswith("$"), name)

    def test_schedules_only_for_jobs_without_required_answers(self):
        for job, meta in CATALOG.items():
            if "schedule" in meta:
                self.assertFalse([s for s in meta["survey"] if SURVEYS[s]["required"]], job)
                self.assertEqual(len(meta["schedule"].split()), 5, job)

    def test_jobs_come_only_from_main_of_the_own_gitea(self):
        source = re.search(r'can\(regex\("(.+?)", var\.repository_url', TERRAFORM)[1]
        for url in (
            "http://gitea:3000/network/blueprint.git",
            "https://gitea.netops.internal:8443/network/blueprint.git",
        ):
            self.assertRegex(url, source)
        for url in (
            "https://github.com/network/blueprint.git",
            "http://gitea:3000/network/flows.git",
            "http://gitea:3000/network/blueprint.git/other",
            "https://gitea.netops.internal.example.org/network/blueprint.git",
        ):
            self.assertNotRegex(url, source)
        self.assertRegex(TERRAFORM, r'condition\s*= var\.repository_branch == "main"')

    def test_without_the_list_of_accounts_no_plan_takes_everybody_out(self):
        accounts = re.search(r'variable "accounts" \{.*?\n\}', TERRAFORM, re.S)[0]
        self.assertNotRegex(accounts, r"(?m)^\s*default\s*=")

    def test_semaphore_reads_the_catalog_instead_of_listing_jobs(self):
        self.assertIn('yamldecode(file("${path.module}/../../automation/catalog.yml"))', TERRAFORM)
        for job in CATALOG:
            self.assertNotIn(
                f'"{job}"',
                TERRAFORM,
                f"{job} is listed in gitops/semaphore; derive it from the catalog",
            )
        self.assertIn("allow_override_args_in_task = false", TERRAFORM)
        self.assertIn("ignore_changes = [secrets]", TERRAFORM)


class Answers(unittest.TestCase):
    """An answer in a launch form is data. Ansible would run an expression in it, on the runner, before any check of ours."""

    def test_no_question_takes_an_expression(self):
        for name, survey in SURVEYS.items():
            for answer in ("{{ 1 }}", "{% if 1 %}", "{# 1 #}"):
                self.assertNotRegex(answer, survey["pattern"], name)

    @unittest.skipUnless(shutil.which("ansible-playbook"), "needs the locked ansible-core")
    def test_an_expression_is_refused_and_never_run(self):
        """Semaphore writes the answers to a file and marks text like this as `!unsafe` (services/tasks/extra_vars_file.go).
        A controller that does not do that cannot run these jobs: the second case shows what would happen."""
        for mark, runs in (("!unsafe ", False), ("", True)):
            with self.subTest(marked=not runs), tempfile.TemporaryDirectory() as folder:
                ran = Path(folder, "ran")
                answer = "{{ lookup('ansible.builtin.pipe', 'touch " + str(ran) + "') }}"
                Path(folder, "answers.yml").write_text(f"asset: {mark}{json.dumps(answer)}\n")
                done = subprocess.run(
                    [
                        "ansible-playbook",
                        "automation/job.yml",
                        "-i",
                        "localhost ansible_connection=local,",
                    ]
                    + ["-e", f"@{folder}/answers.yml", "-e", '{"operation": "refresh"}'],
                    cwd=ROOT,
                    env=os.environ | {"ANSIBLE_HOME": folder, "ANSIBLE_NOCOLOR": "1"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(ran.exists(), runs)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("refused: Device:", done.stdout)
                self.assertNotIn("OpenBao", done.stdout, "nothing comes before the check")


class JobSecrets(unittest.TestCase):
    """automation/secrets.yml: which OpenBao paths each job may read."""

    def test_every_job_has_a_credential_list(self):
        self.assertEqual(set(SECRETS["jobs"]), set(CATALOG))

    def test_read_jobs_never_get_write_paths_or_device_logins(self):
        for job, meta in CATALOG.items():
            paths = SECRETS["jobs"][job]
            if meta["access"] == "read":
                self.assertFalse([p for p in paths if p.endswith("/write")], job)
            if job not in WRITERS | ACTIONS:
                self.assertFalse([p for p in paths if p.startswith("devices/")], job)

    def test_plans_swap_every_write_path_for_its_read_twin(self):
        for job in WRITERS:
            plan = credentials.job_paths(SECRETS, job, plan=True)
            self.assertFalse([p for p in plan if p.endswith("/write")], job)
            if "devices/write" in SECRETS["jobs"][job]:
                self.assertIn("devices/read", plan)

    def test_writer_playbooks_get_the_device_login_and_known_hosts(self):
        for job, meta in CATALOG.items():
            if meta.get("playbook", "").startswith("automation/write/") and meta["access"] == "write":
                self.assertIn("devices/write", SECRETS["jobs"][job], job)
        for path in ("devices/read", "devices/write"):
            self.assertEqual(SECRETS["paths"][path]["KNOWN_HOSTS"], "known_hosts@file")

    def test_read_policy_cannot_reach_write_paths(self):
        policy = credentials.policy(SECRETS, "read")
        self.assertNotIn("/write", policy)
        self.assertIn("devices/read", policy)
        self.assertIn("/write", credentials.policy(SECRETS, "write"))

    def test_the_login_a_flow_can_use_reaches_one_port_action_and_no_more(self):
        """Node-RED may start these jobs without a person. Any other job started with this login fails for lack of its own."""
        self.assertEqual(
            set(re.findall(r'data/([^"]+)"', credentials.policy(SECRETS, "act"))),
            {"devices/read", "devices/write", "netbox/journal", "netdisco/read"},
        )
        for several in ("Gi1/0/1-5", "Gi1/0/1,Gi1/0/2", "range Gi1/0/1", "Gi1/0/1 - 2"):
            self.assertNotRegex(several, SURVEYS["interface"]["pattern"])
        self.assertEqual({CATALOG[job]["playbook"] for job in ACTIONS}, {"automation/write/port.yml"})
        self.assertFalse([job for job in ACTIONS if "schedule" in CATALOG[job]])

    def test_jobs_that_run_by_themselves_never_reach_a_switch_login(self):
        """Whoever may merge decides what they do, and nobody has to start them."""
        policy = credentials.policy(SECRETS, "auto")
        self.assertNotIn("devices/", policy)
        for path in ("solarwinds/read", "netbox/write", "archive/write"):
            self.assertIn(f'/{path}"', policy)
        self.assertNotIn("archive/read", policy, "it decrypts every configuration")
        self.assertFalse([job for job in WRITERS if "schedule" in CATALOG[job]])
        wrong = {**SECRETS, "jobs": {**SECRETS["jobs"], "onboard": ["devices/write"]}}
        with self.assertRaisesRegex(ValueError, "may not log in to switches"):
            credentials.policy(wrong, "auto")

    @unittest.skipUnless(shutil.which("ansible-playbook"), "needs the locked ansible-core")
    def test_a_switch_that_repeats_a_refused_password_does_not_bring_it_into_the_log(self):
        """Semaphore keeps what a job prints, and everybody in the project reads it."""
        send = read(ROOT / "automation" / "write" / "_send.yml")
        block = next(task["block"] for task in send if task.get("name") == "Send on EOS")
        check = next(
            t for t in block if t.get("name", "").startswith("Require that the switch took every")
        )
        login = {"job_env": {"TEMPLATE_SECRETS": json.dumps({"tacacs": "made up"})}}
        answers = ["the configuration", "", "% Bad key: made up", "the configuration"]
        play = {
            "hosts": "localhost",
            "gather_facts": False,
            "vars": {"write": {"secrets": ["tacacs"]}, "push_sent": {"stdout": answers}},
            "tasks": [{"ansible.builtin.set_fact": login, "no_log": True}, check],
        }
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "play.yml").write_text(json.dumps([play]))
            done = subprocess.run(
                ["ansible-playbook", "-vv", "-i", "localhost ansible_connection=local,", "play.yml"],
                cwd=folder,
                env=os.environ | {"ANSIBLE_HOME": folder, "ANSIBLE_NOCOLOR": "1"},
                capture_output=True,
                text=True,
            )
        self.assertIn("did not take the change: % Bad key: <secret tacacs>", done.stdout)
        self.assertNotIn("made up", done.stdout + done.stderr)


class AccessAsCode(unittest.TestCase):
    """automation/access.yml: one role per account; privileged accounts are the only members of NetOps write."""

    DOC = {
        "people": {
            "alice": {"operator": "alice", "privileged": "alice-adm"},
            "bob": {"operator": "Bob@example.org", "privileged": "bob-adm"},
            "carol": {"operator": "carol"},
        },
        "viewers": ["dave"],
        "services": {"netbox": ["read", "write"]},
    }

    def load(self, doc):
        doc = {"services": {}, **doc}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.yml"
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
            return access.load(path)

    def test_an_account_belongs_to_one_person_and_one_role(self):
        self.assertEqual(self.load(self.DOC), self.DOC)
        service = {
            "people": {"a": {"operator": "netbox"}},
            "viewers": [],
            "services": {"netbox": ["read"]},
        }
        with self.assertRaisesRegex(ValueError, "listed for"):
            self.load(service)
        with self.assertRaisesRegex(ValueError, "read, write"):
            self.load({"people": {}, "viewers": [], "services": {"netbox": ["admin"]}})
        shared = {"people": {"a": {"operator": "x"}, "b": {"operator": "X"}}, "viewers": []}
        same = {"people": {"a": {"operator": "a", "privileged": "a"}}, "viewers": []}
        viewer = {"people": {"a": {"operator": "a"}}, "viewers": ["a"]}
        for doc in (shared, same, viewer):
            with self.assertRaisesRegex(ValueError, "listed for"):
                self.load(doc)
        with self.assertRaisesRegex(ValueError, "needs operator"):
            self.load({"people": {"a": {"privileged": "a-adm"}}, "viewers": []})
        with self.assertRaisesRegex(ValueError, "needs operator"):
            self.load({"people": {"a": {"operator": "a", "approver": "a-adm"}}, "viewers": []})

    def test_members_put_privileged_accounts_only_in_the_write_project(self):
        self.assertEqual(
            access.members(self.DOC),
            {
                "NetOps": {
                    "alice": "task_runner",
                    "Bob@example.org": "task_runner",
                    "carol": "task_runner",
                    "dave": "guest",
                    "netbox": "task_runner",
                },
                "NetOps automatic": {"alice-adm": "task_runner", "bob-adm": "task_runner"},
                "NetOps actions": {
                    "alice-adm": "task_runner",
                    "bob-adm": "task_runner",
                    "netbox": "task_runner",
                },
                "NetOps write": {
                    "alice-adm": "task_runner",
                    "bob-adm": "task_runner",
                    "netbox": "task_runner",
                },
            },
        )


class NoSecrets(unittest.TestCase):
    def test_no_credential_material_in_any_definition(self):
        for path in [*(ROOT / "gitops").glob("*/*.yml"), ROOT / "automation/secrets.yml"]:
            for where, value in walk(read(path)):
                if not isinstance(value, str):
                    continue
                self.assertIsNone(SECRET_VALUE.search(value), f"{path.name}: {where}")
                key = where[-1] if where and isinstance(where[-1], str) else ""
                if SECRET_KEYS.search(key) and key not in SECRET_ALLOWED:
                    # Only field names (secrets.yml) or Jinja references, never a value.
                    self.assertTrue(
                        "{{" in value or re.fullmatch(r"[a-z_]+(@file|@optional)?|\*", value),
                        f"{path.name}: {where}",
                    )
        for word in ("password", "secret_id", "token"):
            self.assertNotRegex(TERRAFORM, rf'{word}\s*=\s*"(?!set-in-semaphore-ui)[^"]+"')
