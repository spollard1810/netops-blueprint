"""Offline contract tests for gitops/ and the job catalog: NetBox objects, Semaphore templates and job secrets."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from netops import camera_sync, intent_netbox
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
        self.assertLessEqual(
            set(re.findall(r"\borion_[a-z]+\b", (ROOT / "automation/reconcile.py").read_text())), fields
        )
        compliance = {name for name in fields if name.startswith("ni_")}
        row = {"id": 1, "name": "sw1", "custom_fields": dict.fromkeys(compliance)}
        report = {
            "revision": "r", "device": "sw1", "status": "drift", "captured": "2026-01-01T00:00:00+00:00",
            "observed": "abc", "valid_until": "2026-02-01T00:00:00+00:00", "resources": {},
        }  # fmt: skip
        sent = {}

        def api(method, path, json=None):
            sent.update(json["custom_fields"])
            return {"custom_fields": dict(json["custom_fields"])}

        client = type("Api", (), {"api": staticmethod(api)})
        with patch.object(intent_netbox, "identity", return_value=row):
            self.assertEqual(intent_netbox.publish(client, {"revision": "r"}, report), 1)
        self.assertEqual(set(sent), compliance)

    def test_conditional_links_name_a_playbook_variable_and_jinja_stays_unsafe(self):
        play = read(ROOT / "automation/netbox-objects.yml")[0]["vars"]
        for link in NETBOX["custom_links"]:
            if "requires" in link:
                self.assertIn(link["requires"], play)
                continue
            for key in ("link_text", "link_url"):
                self.assertIsInstance(link["data"][key], Unsafe, f"{link['data']['name']}.{key}")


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


class JobSecrets(unittest.TestCase):
    """automation/secrets.yml: which OpenBao paths each job may read."""

    def test_every_job_has_a_credential_list(self):
        self.assertEqual(set(SECRETS["jobs"]), set(CATALOG))

    def test_read_jobs_never_get_write_paths_or_device_logins(self):
        for job, meta in CATALOG.items():
            paths = SECRETS["jobs"][job]
            if meta["access"] == "read":
                self.assertFalse([p for p in paths if p.endswith("/write")], job)
            if job not in WRITERS:
                self.assertFalse([p for p in paths if p.startswith("devices/")], job)

    def test_plans_swap_every_write_path_for_its_read_twin(self):
        for job in WRITERS:
            plan = credentials.job_paths(SECRETS, job, plan=True)
            self.assertFalse([p for p in plan if p.endswith("/write")], job)
            if "devices/write" in SECRETS["jobs"][job]:
                self.assertIn("devices/read", plan)

    def test_writer_playbooks_get_the_device_login_and_known_hosts(self):
        for job, meta in CATALOG.items():
            if meta.get("playbook", "").startswith("automation/write/"):
                self.assertIn("devices/write", SECRETS["jobs"][job], job)
        for path in ("devices/read", "devices/write"):
            self.assertEqual(SECRETS["paths"][path]["KNOWN_HOSTS"], "known_hosts@file")

    def test_read_policy_cannot_reach_write_paths(self):
        policy = credentials.policy(SECRETS, "read")
        self.assertNotIn("/write", policy)
        self.assertIn("devices/read", policy)
        self.assertIn("/write", credentials.policy(SECRETS, "write"))


class IndependentApproval(unittest.TestCase):
    """automation/access.yml + the OpenBao plan records: nobody applies a change they planned."""

    DOC = {
        "people": {
            "alice": {"operator": "alice", "approver": "alice-adm"},
            "bob": {"operator": "Bob@example.org", "approver": "bob-adm"},
            "carol": {"operator": "carol"},
        },
        "viewers": ["dave"],
    }

    def load(self, doc):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.yml"
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
            return access.load(path)

    def test_another_persons_approver_account_may_apply(self):
        self.assertEqual(access.approve(self.DOC, "bob-adm", ["alice"]), "bob")
        self.assertEqual(access.approve(self.DOC, "BOB-ADM", ["alice", "carol"]), "bob")

    def test_the_planners_own_privileged_account_is_refused(self):
        with self.assertRaisesRegex(ValueError, "alice planned"):
            access.approve(self.DOC, "alice-adm", ["alice"])
        with self.assertRaisesRegex(ValueError, "bob planned"):
            access.approve(self.DOC, "bob-adm", ["alice", "bob@EXAMPLE.org"])

    def test_only_listed_approver_accounts_with_a_recorded_plan_may_apply(self):
        for applier in ("alice", "carol", "dave", "admin"):
            with self.assertRaisesRegex(ValueError, "not an approver account"):
                access.approve(self.DOC, applier, ["bob"])
        with self.assertRaisesRegex(ValueError, "no recorded plan"):
            access.approve(self.DOC, "bob-adm", [])

    def test_an_account_belongs_to_one_person_and_one_role(self):
        self.assertEqual(self.load(self.DOC), self.DOC)
        shared = {"people": {"a": {"operator": "x"}, "b": {"operator": "X"}}, "viewers": []}
        same = {"people": {"a": {"operator": "a", "approver": "a"}}, "viewers": []}
        viewer = {"people": {"a": {"operator": "a"}}, "viewers": ["a"]}
        for doc in (shared, same, viewer):
            with self.assertRaisesRegex(ValueError, "listed for"):
                self.load(doc)
        with self.assertRaisesRegex(ValueError, "needs operator"):
            self.load({"people": {"a": {"approver": "a-adm"}}, "viewers": []})

    def test_members_put_approvers_only_in_the_write_project(self):
        self.assertEqual(
            access.members(self.DOC),
            {
                "NetOps": {
                    "alice": "task_runner",
                    "Bob@example.org": "task_runner",
                    "carol": "task_runner",
                    "dave": "guest",
                },
                "NetOps write": {"alice-adm": "task_runner", "bob-adm": "task_runner"},
            },
        )

    def test_plans_write_records_that_only_applies_can_read_and_people_cannot_touch(self):
        records = f"{SECRETS['mount']}/data/{SECRETS['approvals']}/*"
        read = credentials.policy(SECRETS, "read")
        write = credentials.policy(SECRETS, "write")
        editor = credentials.policy(SECRETS, "editor")
        self.assertIn(f'path "{records}" {{ capabilities = ["create", "update"] }}', read)
        self.assertNotIn(f'path "{records}" {{ capabilities = ["read"] }}', read)
        self.assertIn(f'path "{records}" {{ capabilities = ["read"] }}', write)
        self.assertNotRegex(
            write, rf'"{re.escape(records)}" {{ capabilities = \[[^]]*"(create|update)"'
        )
        self.assertIn(f'path "{records}" {{ capabilities = ["deny"] }}', editor)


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
                        "{{" in value or re.fullmatch(r"[a-z_]+(@file)?", value),
                        f"{path.name}: {where}",
                    )
        for word in ("password", "secret_id", "token"):
            self.assertNotRegex(TERRAFORM, rf'{word}\s*=\s*"(?!set-in-semaphore-ui)[^"]+"')
