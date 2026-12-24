import os
import unittest
from unittest.mock import patch

from connectors.solarwinds import connector
from lab.swis import simulator


class Login(unittest.TestCase):
    """Both kinds of login against a server that checks them, over HTTPS, and lists that must not be trusted."""

    def nodes(self, env, **login):
        env = {k: v for k, v in env.items() if k not in ("SWIS_USER", "SWIS_PASSWORD")} | login
        with patch.dict(os.environ, env, clear=False):
            for name in {"SWIS_KEY", "SWIS_USER", "SWIS_PASSWORD"} - login.keys():
                os.environ.pop(name, None)
            return len(connector.collect_nodes(connector.Client().query))

    def test_page_order_and_duplicate_holds(self):
        for ids in ([2, 1], [1, 1], [0, 2], [True, 2]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                connector.collect_nodes(
                    lambda sql, ids=ids, **kw: (
                        [{"Total": 2}] if "COUNT" in sql else [{"NodeID": i} for i in ids]
                    )
                )

    def test_key_or_password(self):
        with simulator() as (state, env):
            password = env["SWIS_PASSWORD"]
            total = len(state.nodes)
            self.assertEqual(self.nodes(env, SWIS_USER="lab", SWIS_PASSWORD=password), total)
            self.assertEqual(self.nodes(env, SWIS_KEY=state.key), total)
            # A key wins, so a password left over from before cannot hide that the key is wrong.
            with self.assertRaisesRegex(ValueError, "refused the API key"):
                self.nodes(env, SWIS_KEY="old", SWIS_USER="lab", SWIS_PASSWORD=password)
            with self.assertRaisesRegex(ValueError, "refused the username or password"):
                self.nodes(env, SWIS_USER="lab", SWIS_PASSWORD="wrong")
            with self.assertRaisesRegex(ValueError, "needs an API key, or a username"):
                self.nodes(env, SWIS_USER="lab")

    def test_a_refusal_never_repeats_the_login(self):
        with simulator() as (_, env), self.assertRaises(ValueError) as caught:
            self.nodes(env, SWIS_KEY="canary-value")
        self.assertNotIn("canary-value", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
