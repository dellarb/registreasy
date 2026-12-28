"""Unit tests for browser sessions, sign-in throttling and CSRF checks.

Run: python3 -m unittest discover -s tests   (no container needed)
"""
import http.client
import io
import json
import os
import pathlib
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import inventory  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class SessionStoreTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher = mock.patch.object(inventory, "now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_and_get(self):
        store = inventory.SessionStore(idle=60, maximum=600, limit=10)
        token = store.create("push", "push")
        self.assertEqual(store.get(token)["role"], "push")
        self.assertIsNone(store.get("x" * 43))
        self.assertIsNone(store.get("not a token"))

    def test_only_token_hash_is_stored(self):
        store = inventory.SessionStore()
        token = store.create("pull", "pull")
        self.assertNotIn(token, store.items)
        self.assertNotIn(token, json.dumps(list(store.items)))

    def test_idle_timeout_and_sliding_refresh(self):
        store = inventory.SessionStore(idle=60, maximum=600, limit=10)
        token = store.create("pull", "pull")
        self.clock.t += 50
        self.assertIsNotNone(store.get(token))  # refreshes idle timer
        self.clock.t += 50
        self.assertIsNotNone(store.get(token))
        self.clock.t += 61
        self.assertIsNone(store.get(token))
        self.assertEqual(store.items, {})

    def test_absolute_lifetime(self):
        store = inventory.SessionStore(idle=60, maximum=100, limit=10)
        token = store.create("pull", "pull")
        for _ in range(3):
            self.clock.t += 30
            self.assertIsNotNone(store.get(token))
        self.clock.t += 30  # 120s old, though never idle
        self.assertIsNone(store.get(token))

    def test_delete(self):
        store = inventory.SessionStore()
        token = store.create("pull", "pull")
        store.delete(token)
        self.assertIsNone(store.get(token))

    def test_limit_evicts_least_recently_used(self):
        store = inventory.SessionStore(idle=1000, maximum=1000, limit=2)
        first = store.create("a", "pull")
        self.clock.t += 1
        second = store.create("b", "pull")
        self.clock.t += 1
        store.get(first)  # first is now more recent than second
        third = store.create("c", "pull")
        self.assertIsNotNone(store.get(first))
        self.assertIsNone(store.get(second))
        self.assertIsNotNone(store.get(third))


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher = mock.patch.object(inventory, "now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_client_lockout_then_recovery(self):
        throttle = inventory.Throttle(window=100, per_client=3, per_user=50)
        for _ in range(3):
            self.assertEqual(throttle.retry_after("1.2.3.4", "push", False), 0)
            throttle.fail("1.2.3.4", "push", False)
        self.assertGreater(throttle.retry_after("1.2.3.4", "push", False), 0)
        self.assertEqual(throttle.retry_after("5.6.7.8", "pull", False), 0)
        self.clock.t += 101
        self.assertEqual(throttle.retry_after("1.2.3.4", "push", False), 0)

    def test_username_lock_applies_to_public_clients_only(self):
        throttle = inventory.Throttle(window=100, per_client=100, per_user=3)
        for n in range(3):
            throttle.fail(f"8.8.8.{n}", "push", False)
        self.assertGreater(throttle.retry_after("9.9.9.9", "push", False), 0)
        self.assertEqual(throttle.retry_after("192.168.1.5", "push", True), 0)

    def test_private_failures_do_not_lock_username(self):
        throttle = inventory.Throttle(window=100, per_client=100, per_user=3)
        for n in range(5):
            throttle.fail(f"10.0.0.{n}", "push", True)
        self.assertEqual(throttle.retry_after("8.8.8.8", "push", False), 0)


class HelpersTest(unittest.TestCase):
    def test_same_host(self):
        self.assertTrue(inventory.same_host("https://reg.example.com", "reg.example.com"))
        self.assertTrue(inventory.same_host("https://reg.example.com:443", "reg.example.com"))
        self.assertTrue(inventory.same_host("http://10.0.0.5:5000", "10.0.0.5:5000"))
        self.assertTrue(inventory.same_host("https://REG.example.com", "reg.example.com"))
        self.assertFalse(inventory.same_host("https://evil.example", "reg.example.com"))
        self.assertFalse(inventory.same_host("http://10.0.0.5:5001", "10.0.0.5:5000"))
        self.assertFalse(inventory.same_host("null", "reg.example.com"))
        self.assertFalse(inventory.same_host(None, "reg.example.com"))
        self.assertFalse(inventory.same_host("https://reg.example.com.evil.example", "reg.example.com"))
        self.assertFalse(inventory.same_host("http://reg.example.com:bad", "reg.example.com"))
        self.assertFalse(inventory.same_host("http://[", "reg.example.com"))

    def test_parse_basic(self):
        self.assertEqual(inventory.parse_basic("Basic cHVzaDpzZWNyZXQ6eA=="), ("push", "secret:x"))
        self.assertIsNone(inventory.parse_basic("Bearer abc"))
        self.assertIsNone(inventory.parse_basic(None))

    def test_verify_password_rejects_bad_input_without_running_htpasswd(self):
        with mock.patch("subprocess.run") as run:
            self.assertFalse(inventory.verify_password("bad user", "pw", "/x"))
            self.assertFalse(inventory.verify_password("push", "", "/x"))
            self.assertFalse(inventory.verify_password("push", "a\nb", "/x"))
            self.assertFalse(inventory.verify_password(None, "pw", "/x"))
            run.assert_not_called()


    def test_verify_password_rejects_unencodable_text(self):
        real = subprocess.run
        with mock.patch("subprocess.run", side_effect=lambda _, **kw: real(["cat"], **kw)):
            self.assertFalse(inventory.verify_password("push", "\ud800", "/x"))


class RegistryWriteTokenTest(unittest.TestCase):
    """The /registry/token write token: `expiry.signature`, HMAC over the expiry.

    Validating it is what stands between a pull-only client and write access,
    so expiry, tampering and malformed headers are pinned here.
    """

    FUTURE = "9999999999"
    PAST = "1000000000"

    def header(self, expiry):
        return f"Bearer {expiry}.{inventory.sign_registry_expiry(expiry)}"

    def test_sign_is_deterministic_hex(self):
        sig = inventory.sign_registry_expiry(self.FUTURE)
        self.assertEqual(sig, inventory.sign_registry_expiry(self.FUTURE))
        self.assertEqual(len(sig), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in sig))
        self.assertNotEqual(sig, inventory.sign_registry_expiry(self.PAST))

    def test_valid_future_token_passes(self):
        self.assertTrue(inventory.valid_registry_write_token(self.header(self.FUTURE)))

    def test_expired_token_fails_even_with_valid_signature(self):
        self.assertFalse(inventory.valid_registry_write_token(self.header(self.PAST)))

    def test_tampered_signature_fails(self):
        sig = inventory.sign_registry_expiry(self.FUTURE)
        flipped = sig[:-1] + ("0" if sig[-1] != "0" else "1")
        self.assertFalse(inventory.valid_registry_write_token(f"Bearer {self.FUTURE}.{flipped}"))

    def test_signature_for_another_expiry_fails(self):
        other = inventory.sign_registry_expiry(self.PAST)
        self.assertFalse(inventory.valid_registry_write_token(f"Bearer {self.FUTURE}.{other}"))

    def test_malformed_headers_fail(self):
        sig = inventory.sign_registry_expiry(self.FUTURE)
        for header in (
            None,
            "",
            "Bearer garbage",
            f"{self.FUTURE}.{sig}",
            f"Bearer {self.FUTURE}",
            f"Bearer {self.FUTURE}.short",
            f"Bearer {self.FUTURE}.{'z' * 64}",
            f"Bearer notanumber.{sig}",
            f"Bearer {self.FUTURE}.{sig}extra",
            f"Basic {self.FUTURE}.{sig}",
        ):
            self.assertFalse(inventory.valid_registry_write_token(header), repr(header))


class HandlerTest(unittest.TestCase):
    """Runs the real handler in-process with a fake password check."""

    HOST = "reg.example.com"

    @classmethod
    def setUpClass(cls):
        # Share the server within the class. shutdown() waits for serve_forever’s
        # next poll, so use a short interval on this test-only server.
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), inventory.Handler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever,
                                             kwargs={"poll_interval": 0.01}, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()   # returns as soon as the loop has stopped
        cls.server_thread.join(timeout=5)
        assert not cls.server_thread.is_alive(), "handler server thread did not stop"
        cls.server.server_close()

    def setUp(self):
        # Every test starts from an empty session store, a fresh throttle and a
        # fresh clock: no request data carries over from the test before it.
        self.clock = Clock()
        patches = [
            mock.patch.object(inventory, "now", self.clock),
            mock.patch.object(inventory, "SESSIONS", inventory.SessionStore(idle=60, maximum=600, limit=100)),
            mock.patch.object(inventory, "THROTTLE", inventory.Throttle(window=900, per_client=4, per_user=100)),
            mock.patch.object(inventory, "role_for", lambda u, p: {("push", "pw-push"): "push", ("pull", "pw-pull"): "pull"}.get((u, p))),
            mock.patch.object(inventory, "cached_inventory", lambda: {"repositories": []}),
            mock.patch.object(inventory, "delete_images", lambda body: {"deleted": False, "preview": True}),
            mock.patch("sys.stderr", new=io.StringIO()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self, method, path, body=None, headers=None, scheme="https", client="203.0.113.9", private=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        h = {"Host": self.HOST, "X-Registreasy-Scheme": scheme, "X-Registreasy-Client": client,
             "X-Registreasy-Private": "1" if private else "0"}
        if body is not None:
            h["Content-Type"] = "application/json"
            body = json.dumps(body)
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, dict(r.getheaders()), (json.loads(data) if data and r.getheader("Content-Type", "").startswith("application/json") else data)

    def signin(self, user="push", password="pw-push", **kw):
        headers = {"Origin": f"https://{self.HOST}", "X-Registreasy-Action": "signin"}
        headers.update(kw.pop("headers", {}))
        return self.call("POST", "/api/session", {"username": user, "password": password}, headers=headers, **kw)

    def cookie(self, set_cookie):
        return set_cookie.split(";", 1)[0]

    def test_signin_sets_hardened_cookie_over_https(self):
        status, headers, body = self.signin()
        self.assertEqual(status, 200)
        self.assertEqual(body["role"], "push")
        attrs = [a.strip() for a in headers["Set-Cookie"].split(";")]
        self.assertTrue(attrs[0].startswith("__Host-registreasy_session="))
        for attr in ("Path=/", "HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(attr, attrs)
        self.assertIn(f"Max-Age={600}", attrs)  # the HandlerTest store's absolute lifetime
        self.assertFalse(any(a.lower().startswith(("expires", "domain")) for a in attrs))
        self.assertIn("max-age=", headers.get("Strict-Transport-Security", ""))

    def test_session_defaults_are_seven_and_thirty_days(self):
        self.assertEqual((inventory.SESSION_IDLE_SECONDS, inventory.SESSION_MAX_SECONDS), (7 * 86400, 30 * 86400))
        code = ("import inventory; store = inventory.SessionStore(); "
                "print(inventory.SESSION_IDLE_SECONDS, inventory.SESSION_MAX_SECONDS, store.idle, store.maximum)")
        env = {k: v for k, v in os.environ.items() if k not in ("SESSION_IDLE_SECONDS", "SESSION_MAX_SECONDS")}
        run = lambda extra: subprocess.run([sys.executable, "-c", code], cwd=pathlib.Path(inventory.__file__).parent,
                                           env={**env, **extra}, capture_output=True, text=True, check=True).stdout.split()
        week, month = str(7 * 86400), str(30 * 86400)
        self.assertEqual(run({}), [week, month, week, month])  # defaults reach the store
        self.assertEqual(run({"SESSION_IDLE_SECONDS": "120", "SESSION_MAX_SECONDS": "3600"}), ["120", "3600", "120", "3600"])
        self.assertEqual(run({"SESSION_IDLE_SECONDS": str(60 * 86400), "SESSION_MAX_SECONDS": str(60 * 86400)}), [week, month, week, month])  # capped

    def test_cookie_lifetime_follows_configured_maximum_capped_by_limit(self):
        for maximum, expected in ((90, 90), (inventory.SESSION_MAX_SECONDS, 30 * 86400)):
            with self.subTest(maximum=maximum), \
                    mock.patch.object(inventory, "SESSIONS", inventory.SessionStore(idle=60, maximum=maximum, limit=100)):
                status, headers, _ = self.signin()
                self.assertEqual(status, 200)
                self.assertIn(f"Max-Age={expected}", [a.strip() for a in headers["Set-Cookie"].split(";")])

    def test_restart_invalidates_sessions(self):
        _, headers, _ = self.signin()
        cookie = {"Cookie": self.cookie(headers["Set-Cookie"])}
        # Recreating the store is what a restart does: the old cookie no longer resolves.
        with mock.patch.object(inventory, "SESSIONS", inventory.SessionStore(idle=60, maximum=600, limit=100)):
            self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 401)

    def test_absolute_session_lifetime_expires_even_when_active(self):
        with mock.patch.object(inventory, "SESSIONS", inventory.SessionStore(idle=1000, maximum=100, limit=100)):
            _, headers, _ = self.signin()
            cookie = {"Cookie": self.cookie(headers["Set-Cookie"])}
            for _ in range(2):
                self.clock.t += 40
                self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 200)
            self.clock.t += 30
            self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 401)

    def test_signin_over_lan_http_cookie_is_not_secure(self):
        status, headers, _ = self.signin(scheme="http", client="192.168.1.20", private=True,
                                         headers={"Origin": f"http://{self.HOST}"})
        self.assertEqual(status, 200)
        self.assertTrue(headers["Set-Cookie"].startswith("registreasy_session="))
        self.assertNotIn("Secure", headers["Set-Cookie"])
        self.assertNotIn("Strict-Transport-Security", headers)
        attrs = [a.strip() for a in headers["Set-Cookie"].split(";")]
        self.assertIn("Max-Age=600", attrs)
        self.assertFalse(any(a.lower().startswith("domain") for a in attrs))

    def test_session_survives_reload_and_signout_revokes_it(self):
        _, headers, _ = self.signin()
        cookie = {"Cookie": self.cookie(headers["Set-Cookie"])}
        status, _, body = self.call("GET", "/api/session", headers=cookie)
        self.assertEqual((status, body["username"], body["can_delete"]), (200, "push", True))
        self.assertEqual(self.call("GET", "/api/inventory", headers=cookie)[0], 200)
        out = self.call("DELETE", "/api/session", headers={**cookie, "Origin": f"https://{self.HOST}", "X-Registreasy-Action": "signout"})
        self.assertEqual(out[0], 200)
        attrs = [a.strip() for a in out[1]["Set-Cookie"].split(";")]
        self.assertIn("Max-Age=0", attrs)  # cleared, not persistent
        self.assertIn("Secure", attrs)
        self.assertTrue(out[1]["Set-Cookie"].startswith("__Host-registreasy_session=;"))
        self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 401)
        self.assertEqual(self.call("GET", "/api/inventory", headers=cookie)[0], 401)

    def test_idle_session_expires(self):
        _, headers, _ = self.signin()
        cookie = {"Cookie": self.cookie(headers["Set-Cookie"])}
        self.clock.t += 61
        self.assertEqual(self.call("GET", "/api/inventory", headers=cookie)[0], 401)

    def test_idle_timeout_default_is_seven_days(self):
        with mock.patch.object(inventory, "SESSIONS", inventory.SessionStore(idle=7 * 86400, maximum=30 * 86400)):
            _, headers, _ = self.signin()
            cookie = {"Cookie": self.cookie(headers["Set-Cookie"])}
            self.clock.t += 6 * 86400
            self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 200)  # refreshes idle timer
            self.clock.t += 6 * 86400
            self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 200)
            self.clock.t += 7 * 86400 + 1
            self.assertEqual(self.call("GET", "/api/session", headers=cookie)[0], 401)

    def test_session_survives_other_apps_cookies(self):
        _, headers, _ = self.signin()
        cookie = self.cookie(headers["Set-Cookie"])
        for other in ('prefs={"a":1}', "flag", "x=a b"):
            with self.subTest(other=other):
                status = self.call("GET", "/api/session", headers={"Cookie": f"{other}; {cookie}; {other}"})[0]
                self.assertEqual(status, 200)

    def test_https_cookie_ignored_on_plain_http(self):
        _, headers, _ = self.signin()
        token = self.cookie(headers["Set-Cookie"]).split("=", 1)[1]
        status = self.call("GET", "/api/session", headers={"Cookie": f"__Host-registreasy_session={token}"}, scheme="http")[0]
        self.assertEqual(status, 401)

    def test_new_token_on_every_signin(self):
        _, first, _ = self.signin()
        _, second, _ = self.signin(headers={"Cookie": self.cookie(first["Set-Cookie"])})
        self.assertNotEqual(self.cookie(first["Set-Cookie"]), self.cookie(second["Set-Cookie"]))
        self.assertEqual(self.call("GET", "/api/session", headers={"Cookie": self.cookie(first["Set-Cookie"])})[0], 401)

    def test_signin_requires_action_header_and_origin(self):
        self.assertEqual(self.signin(headers={"X-Registreasy-Action": ""})[0], 403)
        self.assertEqual(self.signin(headers={"Origin": "https://evil.example"})[0], 403)
        status = self.call("POST", "/api/session", {"username": "push", "password": "pw-push"},
                           headers={"X-Registreasy-Action": "signin"})[0]
        self.assertEqual(status, 403)  # no Origin at all

    def test_signin_requires_json(self):
        status = self.call("POST", "/api/session", headers={"Origin": f"https://{self.HOST}", "X-Registreasy-Action": "signin",
                                                            "Content-Type": "application/x-www-form-urlencoded"})[0]
        self.assertEqual(status, 400)

    def test_wrong_password_is_generic_and_throttled(self):
        for _ in range(4):
            status, _, body = self.signin(password="wrong")
            self.assertEqual(status, 401)
            self.assertNotIn("push", json.dumps(body))
        status, headers, _ = self.signin()  # even the right password waits
        self.assertEqual(status, 429)
        self.assertGreater(int(headers["Retry-After"]), 0)

    def test_basic_auth_still_works_for_scripts(self):
        status = self.call("GET", "/api/inventory", headers={"Authorization": "Basic cHVsbDpwdy1wdWxs"})[0]
        self.assertEqual(status, 200)
        status = self.call("POST", "/api/delete", {"repo": "x", "preview": True},
                           headers={"Authorization": "Basic cHVzaDpwdy1wdXNo", "X-Registreasy-Action": "delete"})[0]
        self.assertEqual(status, 200)

    def test_telemetry_view_and_feedback_open_to_either_account_consent_push_only(self):
        import tempfile, telemetry
        pull = {"Authorization": "Basic cHVsbDpwdy1wdWxs"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(telemetry, "DATA", pathlib.Path(tmp)), \
                mock.patch.dict(os.environ, {"DO_NOT_TRACK": ""}):
            self.assertEqual(self.call("GET", "/api/telemetry")[0], 401)
            status, _, state = self.call("GET", "/api/telemetry", headers=pull)
            self.assertEqual((status, state["level"], state["reporting"]), (200, None, False))
            self.assertEqual(self.call("POST", "/api/telemetry", {"level": 2})[0], 401)
            push = {"Authorization": "Basic cHVzaDpwdy1wdXNo"}
            status, _, refused = self.call("POST", "/api/telemetry", {"level": 1},
                                          headers={**pull, "X-Registreasy-Action": "telemetry-consent"})
            self.assertEqual(status, 403)  # push only
            # The UI shows this message, so a refusal must not read like a save failure.
            self.assertIn("publisher", refused["message"])
            self.assertFalse(refused.get("message", "").startswith("Could not save"))
            self.assertIsNone(self.call("GET", "/api/telemetry", headers=pull)[2]["level"])  # nothing changed
            self.assertEqual(self.call("POST", "/api/telemetry", {"level": 2}, headers=push)[0], 403)  # needs action header
            for bad in (3, "2", True, None):
                self.assertEqual(self.call("POST", "/api/telemetry", {"level": bad},
                                           headers={**push, "X-Registreasy-Action": "telemetry-consent"})[0], 400)
            status, _, state = self.call("POST", "/api/telemetry", {"level": 1},
                                         headers={**push, "X-Registreasy-Action": "telemetry-consent"})
            self.assertEqual((status, state["level"]), (200, 1))
            self.assertEqual(self.call("GET", "/api/telemetry", headers=pull)[2]["level"], 1)
            (pathlib.Path(tmp) / telemetry.STATE).write_text('{"level": 9, "policy_version": 1}')
            self.assertIsNone(self.call("GET", "/api/telemetry", headers=pull)[2]["level"])  # fails closed
            fb = {**pull, "X-Registreasy-Action": "feedback"}
            self.assertEqual(self.call("POST", "/api/feedback", {"type": "bug", "message": ""}, headers=fb)[0], 400)
            self.assertEqual(self.call("POST", "/api/feedback", {"type": "bug", "message": "hi"}, headers=fb)[0], 503)

    def test_registry_size_is_measured_only_on_authenticated_request(self):
        headers = {"Authorization": "Basic cHVsbDpwdy1wdWxs"}
        with mock.patch.object(inventory, "MEASURED_SIZE", None), \
                mock.patch.object(inventory, "registry_size", return_value=123) as measure:
            self.assertEqual(self.call("GET", "/api/registry-size")[0], 401)
            self.assertIsNone(self.call("GET", "/api/inventory", headers=headers)[2]["size_bytes"])
            measure.assert_not_called()
            with inventory.SIZE_LOCK:
                self.assertEqual(self.call("GET", "/api/registry-size", headers=headers)[0], 409)
            self.assertEqual(self.call("GET", "/api/registry-size", headers=headers)[2]["size_bytes"], 123)
            self.assertEqual(self.call("GET", "/api/inventory", headers=headers)[2]["size_bytes"], 123)
            measure.assert_called_once_with()

    def test_cookie_delete_needs_origin(self):
        _, headers, _ = self.signin()
        cookie = self.cookie(headers["Set-Cookie"])
        base = {"Cookie": cookie, "X-Registreasy-Action": "delete"}
        self.assertEqual(self.call("POST", "/api/delete", {"repo": "x"}, headers=base)[0], 403)
        self.assertEqual(self.call("POST", "/api/delete", {"repo": "x"}, headers={**base, "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("POST", "/api/delete", {"repo": "x"}, headers={**base, "Origin": f"https://{self.HOST}"})[0], 200)

    def test_pull_session_cannot_delete(self):
        _, headers, _ = self.signin("pull", "pw-pull")
        status = self.call("POST", "/api/delete", {"repo": "x"}, headers={
            "Cookie": self.cookie(headers["Set-Cookie"]), "X-Registreasy-Action": "delete", "Origin": f"https://{self.HOST}"})[0]
        self.assertEqual(status, 403)

    def test_secrets_in_query_string_refused(self):
        self.assertEqual(self.call("GET", "/api/inventory?password=pw-pull")[0], 400)
        self.assertEqual(self.call("GET", "/api/session?token=abc")[0], 400)
        self.assertEqual(self.call("POST", "/api/session?user=push&pass=x", {})[0], 400)

    def test_security_headers(self):
        _, headers, _ = self.call("GET", "/api/session")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)


if __name__ == "__main__":
    unittest.main()
