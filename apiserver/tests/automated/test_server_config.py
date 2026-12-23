"""
server.config never returns the secure section, also not when asked for by its path,
redacts the other secrets in the config by name, and answers a path to a single value
as {"value": ...} and an unknown path with a validation error.

server.config is internal and open to root and system callers only. The tests call it
with apiclient.system_user / system_user_secret when configured, otherwise with the
apiserver's own system credentials (secure.credentials.apiserver), which the server
seeds on startup, and are skipped when the server does not accept them.

Run: pytest apiserver/tests/automated/test_server_config.py
"""

from apiserver.apierrors import errors
from apiserver.config_repo import config
from apiserver.tests.api_client import APIClient
from apiserver.tests.automated import TestService

_REDACTED = "<redacted>"


class TestServerConfig(TestService):
    def _system_user_api(self) -> APIClient:
        source = "apiclient.system_user"
        key = config.get("apiclient.system_user", None)
        secret = config.get("apiclient.system_user_secret", None)
        if not key or not secret:
            source = "secure.credentials.apiserver"
            key = config.get("secure.credentials.apiserver.user_key", None)
            secret = config.get("secure.credentials.apiserver.user_secret", None)
        if not key or not secret:
            self.skipTest("No system credentials are configured")
        try:
            return APIClient(api_key=key, secret_key=secret, base_url=self.api.base_url)
        except Exception as ex:
            self.skipTest(
                f"Cannot log in with {source} (does the server run with other system "
                f"credentials?): {ex}"
            )

    def test_restricted_to_root_and_system(self):
        # the test user has the "user" role
        with self.api.raises(errors.forbidden.RoleNotAllowed):
            self.api.server.config()

    def test_the_secure_section_is_never_returned(self):
        api = self._system_user_api()
        self.assertNotIn("secure", api.server.config())
        for path in (
            "secure",
            "secure.auth",
            "secure.auth.token_secret",
            '"secure".auth',
            "secure.",
            ".secure",
        ):
            with self.subTest(path=path), self.api.raises(
                errors.bad_request.ValidationError
            ):
                api.server.config(path=path)

    def test_secrets_outside_the_secure_section_are_redacted(self):
        api = self._system_user_api()

        def secrets(node, path=""):
            # every non empty string under a password / secret named key
            for key, value in node.items():
                key_path = f"{path}.{key}" if path else key
                if isinstance(value, dict):
                    yield from secrets(value, key_path)
                elif (
                    isinstance(value, str)
                    and value
                    and ("password" in key.lower() or key.lower().endswith("secret"))
                ):
                    yield key_path, value

        found = dict(secrets(api.server.config()))
        # the passwords of the fixed users are in the default configuration
        self.assertIn("services.auth.fixed_users.guest.password", found)
        self.assertEqual(set(found.values()), {_REDACTED}, found)

        # a section, and a single value asked for by its path
        guest = api.server.config(path="services.auth.fixed_users.guest")
        self.assertEqual(guest.password, _REDACTED)
        self.assertEqual(
            api.server.config(path="services.auth.fixed_users.guest.password").value,
            _REDACTED,
        )
        self.assertEqual(
            api.server.config(path="services.events.events_retrieval.scroll_id_key"),
            {"value": _REDACTED},
        )

        # settings whose names do not name a secret are returned as they are
        auth = api.server.config(path="apiserver.auth")
        self.assertEqual(auth.session_auth_cookie_name, "clearml_token_basic")
        self.assertIsInstance(auth.verify_user_tokens, bool)
        # a "secure" key nested in a section is not the secure section
        self.assertIsInstance(auth.cookies.secure, bool)

    def test_a_section_and_a_single_value(self):
        api = self._system_user_api()
        listen = api.server.config(path="apiserver.listen")
        self.assertIsInstance(listen.port, int)
        self.assertEqual(
            api.server.config(path="apiserver.listen.port"), {"value": listen.port}
        )

    def test_an_unknown_path(self):
        api = self._system_user_api()
        for path in ("no.such.path", "apiserver.listen.port.x", "."):
            with self.subTest(path=path), self.api.raises(
                errors.bad_request.ValidationError
            ):
                api.server.config(path=path)
