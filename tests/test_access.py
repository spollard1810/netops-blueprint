"""One list of people for Semaphore, NetBox and Gitea (tools/access.py, tools/netbox_access.py, tools/gitea.py)."""

import contextlib
import io
import json
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import yaml

from tools import access, gitea, netbox_access
from tools.setup import install
from tools.setup.services import Stopped

ROOT = Path(__file__).resolve().parents[1]

DOC = {"people": {"alice": {"operator": "alice"}}, "viewers": [], "services": {}}
LEAVER = {  # carol is listed and has no account yet; bob is not listed any more
    "people": {
        "alice": {"operator": "Alice"},
        "carol": {"operator": "Carol", "privileged": "carol-adm"},
    },
    "viewers": [],
    "services": {},
}


def current(*managed, users, everybody=()):
    """What semaphore-objects.sh passes on. `managed`: (project, id) of memberships, or with the kind in front, or with
    the key in front."""
    made = {"mode": "managed", "type": "semaphoreui_project", "index": "read", "values": {"id": 1}}
    resources = [made | {"address": 'semaphoreui_project.this["read"]'}]
    for *more, project, number in managed:
        key = more[0] if more and "/" in more[0] else f"{project}/{number}"
        kind = "semaphoreui_project_" + (more[0] if more and "/" not in more[0] else "user")
        values = {"project_id": project, access.LISTS[kind][1]: number}
        row = {"mode": "managed", "type": kind, "index": key, "address": f'{kind}.this["{key}"]'}
        resources.append(row | {"values": values})
    state = {"format_version": "1.0", "values": {"root_module": {"resources": resources}}}
    rows = [{"id": uid, "username": name, "role": "task_runner"} for uid, name in users]
    project = {"id": 1, "name": access.READ, "users": rows, "templates": [{"id": 5}], "schedules": []}
    accounts = [{"id": uid, "username": name} for uid, name in [(1, "admin"), *users, *everybody]]
    return {"state": state, "me": "admin", "users": accounts, "projects": [project]}


class Unlisted(unittest.TestCase):
    def test_a_removed_grant_the_platform_made_does_not_stop_its_own_removal(self):
        seen = current((1, 7), users=[(1, "Admin"), (2, "Alice"), (7, "bob")])
        self.assertEqual(access.unlisted(DOC, seen), [])

    def test_only_the_very_membership_in_the_state_passes(self):
        # Same account managed in another project, and another account in this one.
        seen = current((2, 7), (1, 8), users=[(7, "bob")])
        self.assertEqual(access.unlisted(DOC, seen), ["NetOps: bob (task_runner)"])

    def test_an_empty_state_vouches_for_nobody_and_a_missing_one_refuses(self):
        seen = current(users=[(7, "bob")])
        seen["state"] = {"format_version": "1.0"}
        self.assertEqual(access.unlisted(DOC, seen), ["NetOps: bob (task_runner)"])
        seen["state"] = {}
        with self.assertRaises(ValueError):
            access.unlisted(DOC, seen)


class Accounts(unittest.TestCase):
    def resolve(self, doc, seen):
        with tempfile.TemporaryDirectory() as folder:
            try:
                said = access.resolve(doc, seen, Path(folder))
            finally:
                self.written = {file.name: file.read_text() for file in Path(folder).iterdir()}
        return said

    def variables(self):
        return json.loads(self.written["accounts.tfvars.json"])

    def test_somebody_without_an_account_holds_up_nobody(self):
        said = self.resolve(LEAVER, current((1, 7), users=[(7, "bob")], everybody=[(2, "alice")]))
        # OpenTofu gets alice, whatever the capitals, and no longer finds bob: that takes his membership away.
        self.assertEqual(self.variables(), {"accounts": {"alice": 2}, "present": {}, "people": []})
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], "^missing: Semaphore has no account Carol, carol-adm[.]")

    def test_capitals_decide_only_between_accounts_that_differ_in_nothing_else(self):
        users = [{"id": 2, "username": "ALICE"}, {"id": 3, "username": "alice"}]
        self.assertEqual(access.accounts(DOC, users), ({"alice": 3}, []))
        users[1]["username"] = "Alice"
        found, missing = access.accounts(DOC, users)
        self.assertEqual((found, len(missing)), ({}, 1))
        self.assertIn("several", missing[0])

    def test_only_an_account_spelled_as_listed_is_a_person_for_port_actions(self):
        doc = DOC | {"people": {"al": {"operator": "alice", "privileged": "alice-adm"}}}
        for there, people in (("alice-adm", ["alice-adm"]), ("Alice-adm", []), ("somebody", [])):
            with self.subTest(there):
                self.resolve(doc, current(users=[(2, "alice"), (3, there)]))
                self.assertEqual(self.variables()["people"], people)

    def test_half_an_answer_never_takes_access_away(self):
        seen = current((1, 2), users=[(2, "alice")])
        seen["users"] = []
        with self.assertRaisesRegex(ValueError, "did not list its accounts"):
            self.resolve(DOC, seen)
        self.assertEqual(self.written, {})

    def test_what_somebody_deleted_in_semaphore_is_planned_again(self):
        """The provider fails on each of these, and with it every later plan."""
        seen = current(
            *((1, 2), (1, 9), ("template", 1, 5), ("template", 1, 6), ("schedule", 1, 4)),
            users=[(2, "alice")],
        )
        said = self.resolve(DOC, seen)
        self.assertEqual(
            self.written["gone"].splitlines(),
            [
                'semaphoreui_project_user.this["1/9"]',
                'semaphoreui_project_template.this["1/6"]',
                'semaphoreui_project_schedule.this["1/4"]',
            ],
        )
        self.assertEqual(len(said), 3)

    def test_a_member_added_by_hand_is_named_and_stays(self):
        said = self.resolve(DOC, current(users=[(2, "alice"), (7, "bob")]))
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], "^note: NetOps: bob .*It stays")
        self.assertEqual(self.written["gone"], "")

    def test_who_was_added_by_hand_and_is_listed_since_is_taken_over(self):
        """Semaphore adds nobody twice: it would answer 409 to every apply."""
        self.assertEqual(self.resolve(DOC, current(users=[(2, "Alice")])), [])
        self.assertEqual(
            self.variables(),
            {"accounts": {"alice": 2}, "present": {"read/alice": "project/1/user/2"}, "people": []},
        )
        self.resolve(DOC, current(("read/alice", 1, 2), users=[(2, "alice")]))
        self.assertEqual(self.variables()["present"], {}, "the platform's own already")

    def test_a_renamed_account_leaves_and_the_new_one_of_that_name_comes(self):
        """The provider would hand the old membership to the new account, which Semaphore refuses."""
        before = ("read/alice", 1, 2)
        old, new = (2, "alice-before"), (9, "alice")
        for here, elsewhere, present in (
            ([old], [new], {}),
            ([old, new], [], {"read/alice": "project/1/user/9"}),
        ):
            said = self.resolve(DOC, current(before, users=here, everybody=elsewhere))
            self.assertEqual(said, [])
            self.assertEqual(
                self.variables(), {"accounts": {"alice": 9}, "present": present, "people": []}
            )
            name = 'semaphoreui_project_user.this["read/alice'
            self.assertEqual(self.written["moved"], f'{name}"] {name}#2"]\n')

    def test_an_account_does_not_get_more_by_taking_a_free_name(self):
        """In Semaphore every local account may change its own name, also to that of somebody who has not signed in yet."""
        for users in ([(2, "carol-adm")], [(2, "Carol-ADM"), (3, "carol")]):
            with self.subTest(users):
                said = self.resolve(LEAVER, current(("read/alice", 1, 2), users=users))
                self.assertNotIn("carol-adm", self.variables()["accounts"])
                self.assertIn("was alice before", " ".join(said))
        files = {
            **DOC,
            "people": {"alice": {"operator": "alice-new"}},
        }  # somebody renamed it, and merged that
        self.resolve(files, current(("read/alice", 1, 2), users=[(2, "alice-new")]))
        self.assertEqual(self.variables()["accounts"], {"alice-new": 2})

    def test_the_administrator_loses_nothing_by_being_listed(self):
        self.resolve({**DOC, "people": {"admin": {"operator": "Admin"}}}, current(users=[]))
        self.assertEqual(self.variables(), {"accounts": {}, "present": {}, "people": []})


class NetBox(unittest.TestCase):
    def test_no_description_is_longer_than_netbox_takes(self):
        for group in netbox_access.load()["groups"].values():
            for row in (group, *group["permissions"]):
                self.assertLessEqual(len(row.get("description", "")), 200, row.get("name"))

    def test_the_change_log_shows_no_secret_and_no_right(self):
        for spec in netbox_access.load()["groups"].values():
            shown = [r for r in spec["permissions"] if "core.objectchange" in r["object_types"]]
            self.assertEqual(len(shown), 1)
            apps = set()
            for rule in shown[0]["constraints"]:
                app = rule.get("changed_object_type__app_label")
                apps |= {app} if app else set(rule["changed_object_type__app_label__in"])
                self.assertNotIn("fhrpgroup", rule.get("changed_object_type__model__in", []))
                self.assertTrue(app != "ipam" or rule["changed_object_type__model__in"])
            self.assertEqual(apps, {"dcim", "ipam", "netops_netbox"})

    def test_nobody_deletes_a_merged_branch_or_a_port_the_guard_does_not_watch(self):
        groups = netbox_access.load()["groups"]
        found = {
            (group, kind): right["constraints"]
            for group, spec in groups.items()
            for right in spec["permissions"]
            if "delete" in right["actions"]
            for kind in right["object_types"]
            if kind in ("netbox_branching.branch", "dcim.interface")
        }
        self.assertEqual(len(found), 3)
        ours = found["netops-operators", "netbox_branching.branch"]
        self.assertEqual(ours["owner"], "$user")
        for group in groups:
            states = found[group, "netbox_branching.branch"]["status__in"]
            self.assertFalse({"merged", "archived", "merging", "reverting"} & set(states), group)
        port = found["netops-operators", "dcim.interface"]
        self.assertEqual((port["device__tags__slug"], port["mgmt_only"]), ("netbox-managed", False))
        for platform in ("ios", "eos"):
            rules = yaml.safe_load(
                (ROOT / f"standards/platforms/{platform}.yml").read_text(encoding="utf-8")
            )
            owns = rules["standard"]["blocks"]["interfaces"]["owns"]
            for name in (
                "Ethernet1",
                "GigabitEthernet1/0/1",
                "TwentyFiveGigE1/1/1",
                "GigabitEthernet0/0",
                "Vlan1",
            ):
                if platform == "ios" or name in ("Ethernet1", "Vlan1"):
                    self.assertEqual(
                        bool(re.search(port["name__regex"], name)),
                        bool(re.match(owns, f"interface {name}")),
                        name,
                    )

    def plan(self, users, superusers=("admin",), permissions=()):
        """`users`: {name: ids of its groups}. netops-operators is 1, netops-privileged 2, somebody else's group 3.
        `permissions`: [(name, ids of its groups)] NetBox has beside those of the file."""
        groups = {"netops-operators": 1, "netops-privileged": 2}

        def get(method, path):
            what, _, query = path.partition("/?")
            asked = dict(urllib.parse.parse_qsl(query))
            if what == "users/groups":
                rows = [{"id": groups[asked["name"]], "name": asked["name"]}]
            elif what == "users/permissions":
                rows = [
                    {"id": number, "name": name, "groups": [{"id": gid} for gid in gids]}
                    for number, (name, gids) in enumerate(permissions, 1)
                    if int(asked.get("group_id", 0)) in gids
                ]
            else:
                names = superusers if "is_superuser" in asked else users
                if "group_id" in asked:
                    names = [name for name in users if int(asked["group_id"]) in users[name]]
                if "username__ie" in asked:
                    names = [name for name in users if name.lower() == asked["username__ie"].lower()]
                rows = [
                    {"id": name, "username": name, "groups": [{"id": at} for at in users.get(name, [])]}
                    for name in names
                ]
            return {"results": rows, "next": None}

        calls, notes, missing = netbox_access.plan(netbox_access.load(), LEAVER, get=get)
        self.taken = {
            path: body
            for verb, path, body in calls
            if path.startswith("users/permissions/") and verb != "POST"
        }
        members = {path.split("/")[2]: body["groups"] for _, path, body in calls if "/users/" in path}
        return members, notes, missing

    def test_somebody_without_an_account_holds_up_nobody(self):
        members, notes, missing = self.plan({"ALICE": [3], "bob": [1, 3], "bob-adm": [2]})
        self.assertEqual(members, {"ALICE": [1, 3], "bob": [3], "bob-adm": []})
        self.assertEqual((notes, missing), ([], ["carol", "carol-adm"]))

    def test_who_needs_no_group_is_named(self):
        _, notes, _ = self.plan({"alice": [1]}, superusers=("admin", "mallory"))
        self.assertEqual(len(notes), 1)
        self.assertIn("mallory is a superuser", notes[0])

    def test_a_right_that_left_the_file_is_taken_away_and_one_given_in_netbox_is_named(self):
        permissions = [
            ("NetOps - merge alone", [1, 2, 3]),
            ("Racks", [2]),
            ("NetOps - for others", [3]),
        ]
        _, notes, _ = self.plan({"alice": [1]}, permissions=permissions)
        self.assertEqual(self.taken, {"users/permissions/1/": {"groups": [3]}})
        self.assertEqual(len(notes), 1)
        self.assertRegex(notes[0], "'Racks' of netops-privileged .* It stays")


class Gitea(unittest.TestCase):
    """Who approves a pull request."""

    PEOPLE = LEAVER["people"] | {"dave": {"operator": "dave", "privileged": "dave-adm"}}

    def server(self, rights, teams=()):
        """`rights`: {account: what it may do in every repository}. Only network/flows is not there. `teams`: rights of a
        team and its members, two on a page."""

        def get(method, path):
            account = path.split("/")[-2]
            login = next((name for name in rights if name.lower() == account.lower()), None)
            if path.startswith("/repos/network/flows") or path.endswith("/permission") and not login:
                raise urllib.error.HTTPError(path, 404, "not found", {}, None)
            if path.endswith("/permission"):
                return {"permission": rights[login], "user": {"login": login}}
            if path.endswith("/teams"):
                return [{"id": number, **team} for number, (team, _) in enumerate(teams)]
            if path.startswith("/teams/"):
                start = 2 * int(path.split("page=")[1]) - 2
                members = teams[int(path.split("/")[2])][1]
                return [{"login": name} for name in members[start : start + 2]]
            return []

        return get

    def approvers(self, rights, people=PEOPLE, teams=()):
        doc = {"network/settings": {"main": {"enable_approvals_whitelist": True}}}
        notes = gitea.approvers(doc, people, get=self.server(rights, teams))
        return doc["network/settings"]["main"], notes

    def test_people_who_may_write_and_no_service_account(self):
        rule, notes = self.approvers(
            {"ALICE": "write", "Dave": "admin", "dave-adm": "read", "netops-proposer": "write"}
        )
        self.assertEqual(rule["approvals_whitelist_username"], ["ALICE", "Dave"])
        self.assertEqual(len(notes), 1)
        self.assertRegex(notes[0], "cannot approve.*: carol$")

    def test_somebody_who_joined_a_team_later_may_write_as_well(self):
        """Gitea 28.5 goes on saying "none" for them."""
        rights = dict.fromkeys(("x", "y", "Alice", "dave", "carol"), "none")
        for team in (
            {"permission": "write", "units_map": None},
            {"permission": "none", "units_map": {"repo.code": "write"}},
        ):
            looks = ({"permission": "none", "units_map": {"repo.code": "read"}}, ["carol"])
            rule, _ = self.approvers(rights, teams=[(team, ["x", "y", "Alice", "dave"]), looks])
            self.assertEqual(rule["approvals_whitelist_username"], ["Alice", "dave"])

    def test_a_name_from_okta_is_the_account_gitea_made_of_it(self):
        people = {
            "alice": {"operator": "alice@example.com", "privileged": "alice-adm@example.com"},
            "bob": {"operator": "bob@example.com"},
        }
        rule, notes = self.approvers({"alice-adm": "write", "bob": "write"}, people)
        self.assertEqual(rule["approvals_whitelist_username"], ["alice-adm", "bob"])
        self.assertEqual(notes, [])
        # Two people whose names differ only after the @ have one account there, and nobody approves alone.
        same = {"alice": {"operator": "a@example.com"}, "ann": {"operator": "a@example.org"}}
        rule, notes = self.approvers({"a": "write"}, same)
        self.assertEqual(rule, {})

    def test_every_account_of_a_person_is_that_person(self):
        people = {
            "alice": {"operator": "a@example.com", "privileged": "Alice-ADM@example.com"},
            "ann": {"operator": "a@example.org"},
        }
        for login, expected in (
            ("alice-adm", {"alice"}),
            ("ALICE-adm@example.com", {"alice"}),
            ("a", {"alice", "ann"}),  # one account in Gitea: neither approves the other's
            ("Colleague", {"colleague"}),
        ):
            with self.subTest(login):
                self.assertEqual(access.whose(people, login), expected)

    def test_with_nobody_else_to_ask_who_approves_stays_as_gitea_has_it(self):
        rule, notes = self.approvers({"alice": "write", "netops-proposer": "write", "dave": "read"})
        self.assertIn("fewer than two people", notes[0])
        chosen = {"enable_approvals_whitelist": True, "approvals_whitelist_teams": ["seniors"]}
        for live in ({}, chosen):  # a new rule is off, which is everybody who may write
            answer = [{"rule_name": "main", **live}]
            calls, _ = gitea.plan({"network/settings": {"main": rule}}, get=lambda *_, a=answer: a)
            self.assertEqual(calls, [])

    def test_the_same_names_in_another_order_are_no_change(self):
        wanted = {"merge_whitelist_usernames": ["a", "b"], "enable_bypass_allowlist": False}
        live = {"rule_name": "main", "merge_whitelist_usernames": ["b", "a"]}  # before Gitea 1.26
        self.assertEqual(gitea.plan({"a/b": {"main": wanted}}, get=lambda *_: [live]), ([], []))

    def test_the_teams_are_made_once_and_never_changed(self):
        """Without them the first approval waits for somebody who found the right boxes in Gitea."""
        sent = []

        def send(method, path, body=None):
            sent.append((method, path, body))
            return {"id": 7}

        for there, made in (([], ["reviewers", "readers"]), (["Reviewers", "own"], ["readers"])):
            sent.clear()
            asked = [{"name": name, "permission": "none"} for name in there]
            for call in gitea.teams(lambda *_, a=asked: a):
                gitea.carry_out(*call, send)
            posts = [body for method, _, body in sent if method == "POST"]
            self.assertEqual([body["name"] for body in posts], made)
            self.assertFalse([body for body in posts if "repositories" in body])
        self.assertEqual(
            [path for method, path, _ in sent if method == "PUT"],
            [f"/teams/7/repos/network/{name}" for name in gitea.TEAMS["readers"]["repositories"]],
        )
        # Programs write to these: a person who may, could put something there that nobody looked at.
        self.assertEqual(gitea.TEAMS["reviewers"]["repositories"], ["blueprint", "settings"])
        self.assertEqual(set(gitea.TEAMS["readers"]["units_map"].values()), {"read"})

    def test_a_team_that_did_not_get_all_its_repositories_goes_again(self):
        sent = []

        def send(method, path, body=None):
            sent.append((method, path))
            if path.endswith("/settings"):
                raise urllib.error.URLError("Gitea is gone")
            return {"id": 7}

        with self.assertRaises(urllib.error.URLError):
            gitea.carry_out(*gitea.teams(lambda *_: [])[0], send)
        self.assertEqual(sent[-1], ("DELETE", "/teams/7"))

    def test_the_plan_names_the_missing_teams(self):
        said = io.StringIO()
        with (
            patch.object(gitea, "api", lambda *_: []),
            patch.object(gitea, "_found", lambda *_: None),
            patch.object(gitea, "load", dict),
            patch.object(gitea.access, "load", lambda: DOC),
            patch.dict("os.environ", NETOPS_GITEA="http://gitea:3000"),
            contextlib.redirect_stdout(said),
        ):
            gitea.main(["plan"])
        for name in gitea.TEAMS:
            self.assertIn(
                f'POST /orgs/network/teams {{"description": "{gitea.TEAMS[name]["description"]}"',
                said.getvalue(),
            )
        self.assertIn("Plan sha256: ", said.getvalue())

    def test_an_own_file_from_before_is_told_what_it_lacks(self):
        own = {
            "network/blueprint": {"main": {"required_approvals": 1}},
            "network/settings": {"main": {}},
        }
        own["network/settings"]["main"]["merge_whitelist_usernames"] = ["bootstrap"]
        with (
            patch.object(gitea, "load", return_value=own | {gitea.FLOWS: {"main": {}}}),
            patch.object(gitea, "api", self.server({})),
            patch.object(access, "load", return_value=LEAVER),
            patch.dict("os.environ", NETOPS_GITEA="http://gitea:3000"),
            contextlib.redirect_stdout(io.StringIO()) as shown,
        ):
            gitea.main(["plan"])
        notes = [line for line in shown.getvalue().splitlines() if line.startswith("note: ")]
        self.assertEqual(len(notes), 1)
        self.assertRegex(
            notes[0], "network/blueprint main: your branches.yml does not say merge_whitelist"
        )
        self.assertNotIn("network/flows", shown.getvalue(), "no flows on this server")


class Everywhere(unittest.TestCase):
    """`sh setup.sh access`"""

    def access(self, **said):
        applied = []

        def reviewed(script):
            applied.append(script)
            text = said.get(script.split("-")[0], "Nothing to do")
            if isinstance(text, Exception):
                raise text
            return text

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # a release has no such list
        (root / "automation").mkdir()
        (root / "automation/access.yml").write_text("people: {bob: {operator: bob}}", encoding="utf-8")
        with (
            patch.object(install, "ROOT", root),
            patch.object(install, "merged", return_value=False),
            patch.object(install, "reviewed", reviewed),
            contextlib.redirect_stdout(io.StringIO()) as shown,
        ):
            try:
                install.access()
                problem = ""
            except Stopped as error:
                problem = str(error)
        self.assertEqual(
            applied, ["semaphore-objects.sh", "netbox-access.sh", "gitea-objects.sh"], "all are tried"
        )
        return shown.getvalue(), problem

    def test_a_missing_account_is_an_error_after_everything_was_done(self):
        shown, problem = self.access(
            semaphore="missing: Semaphore has no account Carol. One appears\nnote: NetOps: bob was added",
            netbox=Stopped("NetBox does not answer"),
        )
        self.assertIn("NetOps: bob was added", shown)
        self.assertIn("Semaphore has no account Carol", problem)
        self.assertIn("NetBox access was NOT brought up to date", problem)

    def test_what_a_person_should_know_is_no_error(self):
        shown, problem = self.access(gitea="note: network/settings main: cannot approve: Bob")
        self.assertEqual(problem, "")
        self.assertIn("cannot approve: Bob", shown)
        self.assertIn("have access by this list", shown)


if __name__ == "__main__":
    unittest.main()
