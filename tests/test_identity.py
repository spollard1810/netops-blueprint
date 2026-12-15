import os
import time
import unittest
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from netops_tracker.tracker import create_app

ISSUER = "https://sso.example.org/realms/netops"


class LiveAccess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public = jwt.algorithms.RSAAlgorithm.to_jwk(cls.private.public_key(), as_dict=True)
        cls.public.update(kid="lab", use="sig", alg="RS256")

    def token(self, **overrides):
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "sub": "test-user",
            "aud": "tracker",
            "azp": "tracker",
            "typ": "ID",
            "exp": now + 90,
            "iat": now,
            "groups": ["/network-readers"],
        }
        return "Bearer " + jwt.encode(
            claims | overrides, self.private, algorithm="RS256", headers={"kid": "lab"}
        )

    @patch.dict(os.environ, {"TRACKER_DATA": "examples", "TRACKER_ISSUER": ISSUER}, clear=True)
    def test_live_access_matrix(self):
        with (
            patch.object(jwt.PyJWKClient, "fetch_data", return_value={"keys": [self.public]}),
            TestClient(create_app()) as client,
        ):
            for path in (
                "/",
                "/view.js",
                "/view.css",
                "/api/setup",
                "/api/recorders",
                "/api/cameras",
                "/api/mac/020000000001",
            ):
                self.assertEqual(client.get(path).status_code, 401, path)
            for claims in (
                {"exp": 1},
                {"iss": "https://other.example.org"},
                {"aud": "other"},
                {"azp": "other"},
                {"typ": "Bearer"},
            ):
                self.assertEqual(
                    client.get(
                        "/api/setup", headers={"Authorization": self.token(**claims)}
                    ).status_code,
                    401,
                )
            for groups in ([], ["/unassigned"], "/network-readers"):
                self.assertEqual(
                    client.get(
                        "/api/setup", headers={"Authorization": self.token(groups=groups)}
                    ).status_code,
                    403,
                )
            allowed = client.get("/api/recorders", headers={"Authorization": self.token()})
            self.assertEqual(allowed.json()["results"][0]["name"], "nvr-01")
            self.assertEqual(allowed.json()["results"][0]["status"], "Unavailable")
            result = client.get("/api/setup", headers={"Authorization": self.token()})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["devices"], 13)
            self.assertEqual(result.headers["cache-control"], "no-store")

    @patch.dict(os.environ, {"TRACKER_DATA": "examples", "TRACKER_ISSUER": ISSUER}, clear=True)
    def test_operator_http_action(self):
        from datetime import UTC, datetime
        from threading import Event

        ready = Event()

        def published(devices, registry, stop, cache, checks, interval):
            cache["recorders"] = {
                "west": {
                    "status": "Available",
                    "checked": datetime.now(UTC).isoformat(),
                    "items": [{"external_id": "one", "address": "10.0.0.3"}],
                }
            }
            ready.set()

        headers = {"Authorization": self.token(), "X-NetOps-Action": "test-http"}
        path = "/api/cameras/http?recorder=west&external_id=one"
        with (
            patch.object(jwt.PyJWKClient, "fetch_data", return_value={"keys": [self.public]}),
            patch(
                "netops_tracker.tracker.cameras.bindings",
                return_value={("west", "one"): {"http_check_ip": "10.0.0.3"}},
            ),
            patch(
                "netops_tracker.tracker.cameras.read_recorders",
                return_value={
                    "west": {
                        "status": "Available",
                        "checked": datetime.now(UTC).isoformat(),
                        "items": [{"external_id": "one", "address": "10.0.0.3"}],
                    }
                },
            ),
            patch("netops_tracker.tracker.camera_store.refresh", side_effect=published),
            patch("netops_tracker.connectivity.check_http", return_value={"status": 401}) as check,
            TestClient(create_app()) as client,
        ):
            self.assertTrue(ready.wait(2))
            self.assertEqual(client.post(path).status_code, 401)
            self.assertEqual(
                client.post(path, headers={"Authorization": self.token()}).status_code, 403
            )
            self.assertEqual(client.post(path + "-missing", headers=headers).status_code, 409)
            self.assertEqual(client.post(path, headers=headers).json()["status"], 401)
            self.assertEqual(client.post(path, headers=headers).status_code, 429)
            check.assert_called_once_with("10.0.0.3")

    @patch.dict(os.environ, {"TRACKER_DEMO": "1", "TRACKER_DATA": "examples"}, clear=True)
    def test_demo_cannot_mix_with_live_inventory(self):
        with self.assertRaises(ValueError):
            create_app()
