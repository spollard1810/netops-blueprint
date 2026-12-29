"""Who may use the template editor: the account, the policy file and the session a launch grants."""

import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from test_api_editor import (
    DEFINITION,
    GRANT,
    ME,
    PROFILE,
    ROOT,
    SAMPLE,
    get_config,
    grant,
    policy,
    post,
    request,
    serving,
)

from netops import api_access, api_editor, api_fetch

REAL_LOGIN = api_access._login
NOTHING_GRANTED = policy({})
OFFLINE_ONLY = policy({ME: {"profiles": []}})


def setUpModule():
    unittest.enterModuleContext(contextlib.chdir(ROOT))


def get_status(port, headers):
    """GET /api/config with these header pairs, repeated names included."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.putrequest("GET", "/api/config")
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders()
        return connection.getresponse().status
    finally:
        connection.close()


class AccessCase(unittest.TestCase):
    def setUp(self):
        self.policy = grant(self)
        profiles = {"inventory_read": PROFILE, "other_read": {**PROFILE, "id": "other_read"}}
        self.profiles = self.enterContext(
            mock.patch.object(api_fetch, "profiles", return_value=profiles)
        )
        self.fetch = self.enterContext(
            mock.patch.object(api_fetch, "fetch", return_value=[json.loads(SAMPLE)])
        )


class PolicyTest(AccessCase):
    def test_only_a_listed_account_of_a_wholly_valid_policy_is_granted(self):
        mine = {"profiles": ["inventory_read"]}
        entry = json.dumps(ME) + ': {"profiles": []}'
        repeated = '{"people": {' + entry + ", " + entry + "}}"
        for document in (
            NOTHING_GRANTED,
            policy({"someone_else": mine}),
            b"",
            b"\xff",
            b"[]",
            b'{"people": []}',
            json.dumps({"people": {ME: mine}, "default": "allow"}).encode(),
            policy({ME: {}}),
            policy({ME: {"profiles": "inventory_read"}}),
            policy({ME: {"profiles": [1]}}),
            policy({ME: {"profiles": ["inventory_read", "inventory_read"]}}),
            policy({ME: {**mine, "admin": True}}),
            policy({ME: mine, "someone_else": []}),
            repeated.encode(),
        ):
            with self.subTest(document=document):
                self.policy.return_value = document
                with self.assertRaises(api_access.Denied):
                    api_access.allowed_profiles()
        self.policy.side_effect = FileNotFoundError
        with self.assertRaises(api_access.Denied):
            api_access.allowed_profiles()

    def test_the_account_is_the_real_uid_whatever_the_environment_says(self):
        accounts = types.SimpleNamespace(
            getpwuid=lambda uid: types.SimpleNamespace(pw_name={1000: ME, 1001: "intruder"}[uid])
        )
        spoofed = {"USER": ME, "LOGNAME": ME, "USERNAME": ME}
        with (
            mock.patch.object(api_access, "_login", REAL_LOGIN),
            mock.patch.dict(sys.modules, {"pwd": accounts}),
            mock.patch.dict(os.environ, spoofed),
            mock.patch.object(os, "getuid", create=True, return_value=1001) as uid,
        ):
            with self.assertRaises(api_access.Denied):
                api_access.allowed_profiles()
            uid.return_value = 1000
            self.assertEqual(api_access.allowed_profiles(), {"inventory_read"})

    def test_the_command_refuses_before_it_reads_profiles_or_opens_a_port(self):
        for document, arguments in (
            (NOTHING_GRANTED, []),
            (NOTHING_GRANTED, ["--test-profile", "inventory_read"]),
            (OFFLINE_ONLY, ["--test-profile", "inventory_read"]),
        ):
            with (
                self.subTest(document=document, arguments=arguments),
                mock.patch.object(sys, "argv", ["api_editor", *arguments]),
                mock.patch.object(api_editor.EditorServer, "server_bind") as bind,
                contextlib.redirect_stderr(io.StringIO()),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.policy.return_value = document
                with self.assertRaises(SystemExit):
                    api_editor.main()
                bind.assert_not_called()
                self.assertEqual(output.getvalue(), "")
        self.profiles.assert_not_called()


class SessionTest(AccessCase):
    def assert_over(self, server):
        """The session is refused for reading, exporting and testing alike."""
        port, token = server.server_port, server.session.token
        self.assertEqual(get_config(port, token)[0], 403)
        for path in ("/api/export", "/api/test"):
            self.assertEqual(post(port, token, path, {"definition": DEFINITION})[0], 403)

    def test_a_local_caller_without_the_token_gets_nothing(self):
        with serving("inventory_read") as server:
            port = server.server_port
            for token in (None, "", "x" * 43, "\xe9"):
                headers = {} if token is None else {"X-Editor-Session": token}
                for path in ("/api/config", "/api/unknown"):
                    with self.subTest(token=token, path=path):
                        status, _, body = request(port, "GET", path, headers=headers)
                        self.assertEqual(status, 403)
                        self.assertNotIn(b"inventory_read", body)
                for path in api_editor.ACTIONS:
                    with self.subTest(token=token, path=path):
                        payload = {"definition": DEFINITION}
                        self.assertEqual(post(port, token, path, payload)[0], 403)
            self.fetch.assert_not_called()
            # The public page needs no token, and a wrong guess does not end the owner's session.
            self.assertEqual(request(port, "GET", "/")[0], 200)
            self.assertEqual(get_config(port, server.session.token)[0], 200)

    def test_a_token_does_not_outlive_its_launch(self):
        with serving() as first:
            old = first.session.token
        with serving() as second:
            self.assertEqual(get_config(second.server_port, old)[0], 403)

    def test_a_header_given_twice_is_refused(self):
        with serving() as server:
            token = ("X-Editor-Session", server.session.token)
            for headers in (
                [token, token],
                [token, ("x-editor-session", "other")],
                [token, ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")],
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(get_status(server.server_port, headers), 403)

    def test_the_session_ends_thirty_minutes_after_launch(self):
        with mock.patch.object(api_access, "_clock", return_value=1000.0) as clock:
            with serving() as server:
                port, token = server.server_port, server.session.token
                clock.return_value = 1000.0 + 30 * 60 - 1
                status, _, body = get_config(port, token)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["expires_in"], 1)
                clock.return_value = 1000.0 + 30 * 60
                self.assert_over(server)

    def test_a_grant_seen_lost_stays_lost(self):
        for document, test_profile in (
            (NOTHING_GRANTED, None),
            (b"{", None),
            (OFFLINE_ONLY, "inventory_read"),
        ):
            with self.subTest(document=document):
                self.policy.return_value = GRANT
                with serving(test_profile) as server:
                    self.policy.return_value = document
                    payload = {"definition": DEFINITION}
                    token = server.session.token
                    self.assertEqual(post(server.server_port, token, "/api/test", payload)[0], 403)
                    self.policy.return_value = GRANT
                    self.assert_over(server)
        self.fetch.assert_not_called()

    def test_only_granted_profiles_are_listed_and_none_still_allows_offline_editing(self):
        with serving() as server:
            port, token = server.server_port, server.session.token
            listed = json.loads(get_config(port, token)[2])["profiles"]
            self.assertEqual([profile["id"] for profile in listed], ["inventory_read"])
            self.policy.return_value = OFFLINE_ONLY
            self.assertEqual(json.loads(get_config(port, token)[2])["profiles"], [])
            payload = {"definition": DEFINITION, "sample": SAMPLE}
            status, answer = post(port, token, "/api/preview", payload)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(answer)["records"]), 2)

    def test_lock_ends_the_session(self):
        with serving("inventory_read") as server:
            port, token = server.server_port, server.session.token
            self.assertEqual(post(port, token, "/api/lock", {"now": True})[0], 400)
            self.assertEqual(get_config(port, token)[0], 200)
            status, answer = post(port, token, "/api/lock", {})
            self.assertEqual((status, json.loads(answer)), (200, {"locked": True}))
            self.assert_over(server)
            self.assertEqual(post(port, token, "/api/lock", {})[0], 403)
        self.fetch.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "needs Linux ownership, modes and links")
class PolicyFileTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.parent = self.root / "netops"
        self.parent.mkdir()
        self.parent.chmod(0o755)
        self.file = self.parent / "api-editors.json"
        self.file.write_bytes(GRANT)
        self.file.chmod(0o644)
        self.enterContext(mock.patch.object(api_access, "_login", return_value=ME))
        self.enterContext(mock.patch.object(api_access, "POLICY", self.file))
        # A test cannot make a root-owned file: its own uid stands for root.
        self.enterContext(mock.patch.object(api_access, "POLICY_OWNER", os.getuid()))

    def assert_denied(self):
        with self.assertRaises(api_access.Denied):
            api_access.allowed_profiles()

    def test_a_file_only_its_owner_can_change_is_read(self):
        self.assertEqual(api_access.allowed_profiles(), {"inventory_read"})

    def test_a_file_or_directory_that_others_can_write_is_refused(self):
        for path, mode, restored in (
            (self.file, 0o664, 0o644),
            (self.file, 0o646, 0o644),
            (self.parent, 0o775, 0o755),
            (self.parent, 0o757, 0o755),
        ):
            with self.subTest(path=path.name, mode=oct(mode)):
                path.chmod(mode)
                self.assert_denied()
                path.chmod(restored)

    def test_another_owner_is_refused(self):
        with mock.patch.object(api_access, "POLICY_OWNER", os.getuid() + 1):
            self.assert_denied()

    def test_a_linked_file_is_refused(self):
        real = self.file.rename(self.parent / "real.json")
        self.file.symlink_to(real)
        self.assert_denied()

    def test_a_linked_directory_is_refused(self):
        link = self.root / "link"
        link.symlink_to(self.parent)
        with mock.patch.object(api_access, "POLICY", link / self.file.name):
            self.assert_denied()

    def test_anything_but_a_regular_file_is_refused(self):
        for make in (Path.mkdir, os.mkfifo):
            with self.subTest(make=make.__name__):
                if self.file.is_dir():
                    self.file.rmdir()
                else:
                    self.file.unlink()
                make(self.file)
                self.assert_denied()


if __name__ == "__main__":
    unittest.main()
