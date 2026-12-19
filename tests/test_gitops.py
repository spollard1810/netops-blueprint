"""Offline contract tests for gitops/netbox and gitops/awx, the data applied by automation/*-objects.yml."""

import re
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from netops import camera_sync, intent_netbox
from tools import poller

ROOT = Path(__file__).resolve().parents[1]

# Argument names accepted by the pinned collections (netbox.netbox 3.24.0, awx.awx 24.6.1). A misspelled or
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
ORG = {"organization"}
AWX_ARGS = {
    "teams": {"name", "description", "new_name"} | ORG,
    "inventories": {"name", "description", "variables", "kind", "host_filter", "instance_groups"} | ORG,
    "execution_environments": {"name", "image", "description", "credential", "pull"} | ORG,
    "projects": {
        "name", "description", "scm_type", "scm_url", "local_path", "scm_branch", "scm_refspec", "credential",
        "scm_clean", "scm_delete_on_update", "scm_track_submodules", "scm_update_on_launch",
        "scm_update_cache_timeout", "allow_override", "timeout", "default_environment", "wait",
        "update_project",
    } | ORG,
    "credential_types": {"name", "description", "kind", "inputs", "injectors"},
    "credentials": {"name", "description", "credential_type"} | ORG,
    "credential_input_sources": {
        "description", "input_field_name", "target_credential", "source_credential", "metadata",
    },
    "schedules": {"name", "description", "rrule", "unified_job_template", "enabled", "extra_data"},
    "workflow_job_templates": {
        "name", "description", "extra_vars", "survey_spec", "survey_enabled", "allow_simultaneous",
        "ask_variables_on_launch", "ask_labels_on_launch", "ask_tags_on_launch", "ask_skip_tags_on_launch",
        "inventory", "limit", "scm_branch", "ask_inventory_on_launch", "ask_scm_branch_on_launch",
        "ask_limit_on_launch", "workflow_nodes",
    } | ORG,
    "job_templates": {
        "name", "description", "job_type", "inventory", "project", "playbook", "credentials",
        "execution_environment", "forks", "limit", "verbosity", "extra_vars", "timeout", "survey_enabled",
        "survey_spec", "allow_simultaneous", "diff_mode", "become_enabled",
    } | {f"ask_{name}_on_launch" for name in (
        "variables", "limit", "tags", "skip_tags", "job_type", "verbosity", "inventory", "credential",
        "execution_environment", "forks", "instance_groups", "job_slice_count", "labels", "timeout",
        "diff_mode", "scm_branch",
    )} | ORG,
}  # fmt: skip
BUILTIN_CREDENTIAL_TYPES = {"Machine", "Source Control", "HashiCorp Vault Secret Lookup"}
SECRET_KEYS = re.compile(r"password|passwd|token|secret|private|key_data|dsn|api_key", re.I)
SECRET_ALLOWED = {"secret_backend", "secret_path", "secret_key", "secret"}  # Vault references and flags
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
AWX = merged("awx")
CATALOG = read(ROOT / "automation/catalog.yml")["jobs"]
WRITERS = {job for job, meta in CATALOG.items() if "playbook" in meta}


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


class AwxData(unittest.TestCase):
    def test_every_definition_is_a_valid_unique_module_argument(self):
        for key, allowed in AWX_ARGS.items():
            if key == "credential_input_sources":
                pairs = [(r["target_credential"], r["input_field_name"]) for r in AWX[key]]
                self.assertEqual(len(pairs), len(set(pairs)))
            else:
                names(AWX[key])
            for row in AWX[key]:
                self.assertFalse(
                    set(row) - allowed, f"{key}/{row.get('name')}: unsupported {set(row) - allowed}"
                )

    def test_references_resolve(self):
        credentials = names(AWX["credentials"])
        referenced = names(AWX["referenced_credentials"])
        types = names(AWX["credential_types"]) | BUILTIN_CREDENTIAL_TYPES
        templates = names(AWX["job_templates"]) | names(AWX["workflow_job_templates"])
        projects = names(AWX["projects"])
        for row in AWX["credentials"]:
            self.assertIn(row["credential_type"], types)
        for row in AWX["referenced_credentials"]:
            self.assertIn(row["credential_type"], types)
        self.assertEqual(AWX["awx_organization"], "Default")
        for row in AWX["job_templates"]:
            self.assertIn(row["project"], projects)
            self.assertIn(row["inventory"], names(AWX["inventories"]))
            self.assertIn(row["execution_environment"], names(AWX["execution_environments"]))
            self.assertTrue(set(row.get("credentials", [])) <= credentials, row["name"])
            self.assertTrue((ROOT / row["playbook"]).is_file(), f"{row['name']}: {row['playbook']}")
        for row in AWX["projects"]:
            self.assertIn(row["credential"], referenced)
            self.assertIn(row["default_environment"], names(AWX["execution_environments"]))
        for row in AWX["schedules"]:
            self.assertIn(row["unified_job_template"], templates | projects)
            self.assertIs(row["enabled"], False, f"{row['name']} must ship disabled")
            self.assertRegex(row["rrule"], r"^DTSTART:\d{8}T\d{6}Z RRULE:FREQ=")

    def test_every_catalog_job_has_a_template_and_run_yml_knows_its_operation(self):
        templates = {row["name"]: row for row in AWX["job_templates"]}
        run = read(ROOT / "automation/run.yml")[0]["vars"]["jobs"]
        for job in CATALOG:
            self.assertIn(f"NetOps | {job}", templates)
        for name, row in templates.items():
            operation = row.get("extra_vars", {}).get("operation")
            if row["playbook"] == "automation/run.yml":
                self.assertIn(operation, run, name)
        self.assertEqual(
            {name for name in templates if name.startswith("NetOps | ")}
            - {f"NetOps | {job}" for job in CATALOG},
            {f"NetOps | {job} plan" for job in WRITERS} | {poller.NAME},
        )

    def test_no_prompts_no_concurrency_and_surveys_limited_to_known_variables(self):
        allowed = {
            "asset",
            "ticket",
            "approval",
            "site_id",
            "after_rev",
            "before_rev",
            "recorder",
            "annotation",
            "mac_address",
        }
        for row in AWX["job_templates"] + AWX["workflow_job_templates"]:
            asks = {key: value for key, value in row.items() if key.startswith("ask_")}
            self.assertTrue(asks and not any(asks.values()), row["name"])
            self.assertIs(row["allow_simultaneous"], False, row["name"])
            variables = {q["variable"] for q in row.get("survey_spec", {}).get("spec", [])}
            self.assertEqual(bool(variables), row["survey_enabled"], row["name"])
            self.assertLessEqual(variables, allowed, row["name"])

    def test_single_privilege_class_per_credential(self):
        facts = {"facts", "sync", "diode"}
        plans = {f"{job} plan" for job in WRITERS}
        allowed = {
            "netops-solarwinds-read": {"solarwinds", "intake"},
            "netops-netdisco-read": facts,
            "netops-panos-read": facts | {"backup"},
            "netops-ion-read": facts | {"backup"},
            "netops-netbox-write": {"sync", "diode"},
            "netops-diode-write": {"diode"},
            "netops-archive": {"backup"},
            "netops-machine-read": plans,
            "netops-machine-write": WRITERS,
            "netops-known-hosts": plans | WRITERS,
        }
        used = {}
        for row in AWX["job_templates"]:
            job = row["name"].removeprefix("NetOps | ")
            for credential in row.get("credentials", []):
                used.setdefault(credential, set()).add(job)
        self.assertEqual(used.keys(), allowed.keys())
        for credential, jobs in used.items():
            self.assertLessEqual(jobs, allowed[credential], credential)

    def test_no_template_injects_a_device_login_except_the_writers_machine_credential(self):
        # netops opens no device session and intent_jobs.run refuses these variables in its environment;
        # AWX injects credential env into the whole job, so one such credential would break intent_change.
        forbidden = {"DEVICE_USER", "DEVICE_PASSWORD", "PANOS_API_KEY", "ION_TOKEN"}
        injected = {
            kind["name"]: set(kind["injectors"].get("env", {})) for kind in AWX["credential_types"]
        }
        self.assertFalse(
            [name for name, env in injected.items() if env & {"DEVICE_USER", "DEVICE_PASSWORD"}]
        )
        kinds = {c["name"]: c["credential_type"] for c in AWX["credentials"]}
        for row in AWX["job_templates"]:
            attached = [kinds[c] for c in row.get("credentials", [])]
            for kind in attached:
                self.assertFalse(
                    injected.get(kind, set()) & {"DEVICE_USER", "DEVICE_PASSWORD"}, row["name"]
                )
            if row["name"].removeprefix("NetOps | ").startswith("intent_"):
                # audit/publish/report jobs must not see vendor or device secrets (writers excepted: Machine only)
                for kind in attached:
                    self.assertFalse(injected.get(kind, set()) & forbidden, row["name"])

    def test_every_writer_template_has_a_machine_login_and_the_known_hosts_file(self):
        kinds = {c["name"]: c["credential_type"] for c in AWX["credentials"]}
        templates = {row["name"]: row for row in AWX["job_templates"]}
        self.assertTrue(WRITERS)
        for job in WRITERS:
            for name, machine in (
                (f"NetOps | {job} plan", "netops-machine-read"),
                (f"NetOps | {job}", "netops-machine-write"),
            ):
                credentials = templates[name]["credentials"]
                self.assertEqual(sorted(credentials), sorted([machine, "netops-known-hosts"]), name)
                self.assertEqual([kinds[c] for c in credentials].count("Machine"), 1, name)
                self.assertIn("NetOps | SSH known hosts", [kinds[c] for c in credentials], name)

    def test_known_hosts_credential_is_the_only_file_with_host_keys_and_holds_no_secret(self):
        (kind,) = [k for k in AWX["credential_types"] if k["name"] == "NetOps | SSH known hosts"]
        self.assertEqual([f["id"] for f in kind["inputs"]["fields"]], ["known_hosts"])
        self.assertFalse(kind["inputs"]["fields"][0].get("secret"))
        self.assertEqual(set(kind["injectors"]["env"]), {"KNOWN_HOSTS"})
        self.assertFalse(
            [
                link
                for link in AWX["credential_input_sources"]
                if link["target_credential"] == "netops-known-hosts"
            ]
        )

    def test_write_templates_plan_without_approval_and_workflows_gate_apply(self):
        templates = {row["name"]: row for row in AWX["job_templates"]}
        workflows = {row["name"]: row for row in AWX["workflow_job_templates"]}
        self.assertEqual(set(workflows), {f"NetOps | {job} workflow" for job in WRITERS})
        for job in WRITERS:
            plan, apply = templates[f"NetOps | {job} plan"], templates[f"NetOps | {job}"]
            self.assertEqual(plan["playbook"], apply["playbook"])
            self.assertNotIn("approval", {q["variable"] for q in plan["survey_spec"]["spec"]})
            self.assertIn("approval", {q["variable"] for q in apply["survey_spec"]["spec"]})
            nodes = {
                n["identifier"]: n for n in workflows[f"NetOps | {job} workflow"]["workflow_nodes"]
            }
            self.assertEqual(list(nodes), ["plan", "approve", "apply"])
            self.assertEqual(nodes["plan"]["unified_job_template"]["name"], plan["name"])
            self.assertEqual(nodes["apply"]["unified_job_template"]["name"], apply["name"])
            self.assertEqual(nodes["approve"]["unified_job_template"]["type"], "workflow_approval")
            self.assertEqual(nodes["plan"]["related"]["success_nodes"], [{"identifier": "approve"}])
            self.assertEqual(nodes["approve"]["related"]["success_nodes"], [{"identifier": "apply"}])
            self.assertNotIn("related", nodes["apply"])

    def test_reconciliation_template_is_the_single_policy_bound_template(self):
        (row,) = [r for r in AWX["job_templates"] if r["name"] == poller.NAME]
        self.assertNotIn("credentials", row)  # `netops poller bind` owns the one attachment
        self.assertFalse(row["survey_enabled"])
        self.assertNotIn("extra_vars", row)
        self.assertIn(poller.KIND, names(AWX["credential_types"]))
        self.assertFalse([s for s in AWX["schedules"] if s["unified_job_template"] == poller.NAME])

    def test_project_and_image_are_pinned_and_never_update_on_launch(self):
        (project,) = AWX["projects"]
        self.assertEqual((project["scm_type"], project["scm_branch"]), ("git", "main"))
        self.assertIs(project["scm_update_on_launch"], False)
        (image,) = AWX["execution_environments"]
        self.assertRegex(
            image["image"], r"^\{\{ ee_image \}\}$"
        )  # playbook refuses anything but repo@sha256:

    def test_vault_links_never_share_a_source_between_roles_and_name_real_secret_fields(self):
        types = {t["name"]: t for t in AWX["credential_types"]}
        targets = {c["name"]: c["credential_type"] for c in AWX["credentials"]}
        roles = {}
        for link in AWX["credential_input_sources"]:
            kind = targets[link["target_credential"]]
            if kind in types:
                secret = {f["id"] for f in types[kind]["inputs"]["fields"] if f.get("secret")}
                self.assertIn(link["input_field_name"], secret)
            else:
                self.assertEqual((kind, link["input_field_name"]), ("Machine", "password"))
            role = link["metadata"]["secret_path"].rsplit("/", 1)[-1]
            roles.setdefault(link["source_credential"], set()).add(role)
            if kind in types:
                self.assertEqual(link["target_credential"], "netops-" + role)
        self.assertTrue(all(len(v) == 1 for v in roles.values()), roles)
        self.assertEqual(len(roles), len({next(iter(v)) for v in roles.values()}))

    def test_credential_types_hold_no_values_and_keep_injector_jinja_unsafe(self):
        for kind in AWX["credential_types"]:
            for field in kind["inputs"]["fields"]:
                if re.search(r"password|secret|token|dsn|api_key", field["id"]):
                    self.assertTrue(field.get("secret"), f"{kind['name']}.{field['id']}")
            for _, value in walk(kind["injectors"]):
                if isinstance(value, str):
                    self.assertIsInstance(value, Unsafe, kind["name"])


class NoSecrets(unittest.TestCase):
    def test_no_credential_material_in_any_definition(self):
        for path in (ROOT / "gitops").glob("*/*.yml"):
            for where, value in walk(read(path)):
                if not isinstance(value, str):
                    continue
                self.assertIsNone(SECRET_VALUE.search(value), f"{path.name}: {where}")
                key = where[-1] if where and isinstance(where[-1], str) else ""
                if SECRET_KEYS.search(key) and key not in SECRET_ALLOWED:
                    # Injector env names such as SWIS_PASSWORD may only carry a Jinja reference, never a value.
                    self.assertIn("{{", value, f"{path.name}: {where}")
