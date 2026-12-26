"""Offline tests: python3 -m unittest discover -s tests -v"""
import base64
import contextlib
import hashlib
import http.client
import importlib.machinery
import importlib.util
import json
import os
import pwd
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin")
sys.dont_write_bytecode = True


def load(name):
    path = os.path.join(BIN, name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


helper_mod, bearer, pam_check = load("helper"), load("bearer"), load("pam-check")
ME = pwd.getpwuid(os.getuid()).pw_name
ISSUER, ORIGIN = "https://auth.test", "https://cockpit.test"


class FakeProvider:
    """Replaces Provider.fetch and enforces what a real provider would."""

    def __init__(self):
        self.codes, self.claims, self.sub, self.name = {}, {}, "sub-1", "Alice"
        self.issuer, self.info, self.token_calls, self.info_calls = ISSUER, {}, [], 0
        self.userinfo = {"userinfo_endpoint": ISSUER + "/userinfo"}

    def approve(self, location):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
        code = f"code-{len(self.codes)}"
        self.codes[code] = query
        return code, query["state"]

    def fetch(self, url, data=None, headers=None):
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": self.issuer, "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token", **self.userinfo}
        if url.endswith("/token"):
            form = dict(urllib.parse.parse_qsl(data.decode()))
            self.token_calls.append((form, headers))
            query = self.codes.pop(form["code"], None)
            if query is None:
                raise helper_mod.LoginError("invalid_grant")
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            assert query["code_challenge"] == helper_mod.b64(digest)
            assert query["redirect_uri"] == form["redirect_uri"]
            claims = {"iss": self.issuer, "aud": ["cockpit"], "exp": time.time() + 60,
                      "nonce": query["nonce"], "sub": "sub-1", **self.claims}
            return {"access_token": "at",
                    "id_token": f"e30.{helper_mod.b64(json.dumps(claims).encode())}.sig"}
        assert headers["Authorization"] == "Bearer at"
        self.info_calls += 1
        return {"sub": self.sub, "preferred_username": self.name, **self.info}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")  # Unix socket paths must be short
        self.addCleanup(temp.cleanup)
        self.dir = temp.name
        self.config_path = os.path.join(self.dir, "config.ini")
        self.blocked = os.path.join(self.dir, "disallowed-users")
        patcher = mock.patch.object(pam_check, "DISALLOWED", self.blocked)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_config(f"Alice = {ME}")
        self.helper = helper_mod.Helper(helper_mod.Config(self.config_path))
        self.idp = FakeProvider()
        self.helper.provider.fetch = self.idp.fetch
        listener = socket.create_server(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        self.serve(helper_mod.make_http_server(self.helper, listener))
        self.serve(helper_mod.make_redeem_server(self.helper))
        self.base = f"http://127.0.0.1:{self.port}/authelia-sso"
        helper_mod.log.disabled = True

    def use(self, users=None, section="provider", **options):
        """Restart the login logic with other provider settings."""
        self.write_config(users or f"Alice = {ME}", section=section, **options)
        config = helper_mod.Config(self.config_path)
        self.helper.config = config
        self.helper.provider = helper_mod.Provider(config)
        self.helper.provider.fetch = self.idp.fetch

    def write_config(self, users, issuer=ISSUER, section="authelia", **options):
        extra = "".join(f"{key}={value}\n" for key, value in options.items())
        with open(self.config_path, "w") as out:
            out.write(f"[{section}]\nissuer={issuer}\nclient_id=cockpit\nclient_secret=50%s\n{extra}"
                      f"[cockpit]\norigin={ORIGIN}\n[helper]\n"
                      f"socket={self.dir}/redeem.sock\n[users]\n{users}\n")

    def serve(self, server):
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def get(self, path, cookie=""):
        opener = urllib.request.build_opener(NoRedirect)
        request = urllib.request.Request(self.base + path, headers={"Cookie": cookie})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            opener.open(request)
        caught.exception.close()
        return caught.exception.headers

    def begin(self):
        headers = self.get("/start?redirect_uri=https://evil.test/")
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.code, self.state = self.idp.approve(headers["Location"])
        return headers

    def callback(self, cookie=None, **query):
        query = {"code": self.code, "state": self.state, **query}
        cookie = self.cookie if cookie is None else cookie
        return self.get("/callback?" + urllib.parse.urlencode(query), cookie)["Location"]

    def ticket(self):
        self.begin()
        location = self.callback()
        self.assertTrue(location.startswith(ORIGIN + "/#access_token=cas1."), location)
        return location.split("=", 1)[1]

    def pam(self, ticket, user=ME, **extra):
        env = {"PAM_TYPE": "auth", "PAM_SERVICE": "cockpit", "PAM_USER": user, **extra}
        return pam_check.check(env, ticket.encode() + b"\0", self.config_path)


class LoginTests(Base):
    def assert_refused(self, location):
        self.assertTrue(location.startswith(ORIGIN + "/#error_description="), location)

    def test_ticket_works_exactly_once(self):
        ticket = self.ticket()
        self.assertTrue(self.pam(ticket))
        self.assertFalse(self.pam(ticket))

    def test_cookie_is_protected(self):
        cookie = self.begin()["Set-Cookie"]
        for part in ("__Host-", "Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(part, cookie)

    def test_other_browser_is_refused(self):
        self.begin()
        self.assert_refused(self.callback(cookie=""))

    def test_tampered_cookie_is_refused(self):
        self.begin()
        self.assert_refused(self.callback(cookie=self.cookie[:-4] + "AAAA"))

    def test_wrong_state_is_refused(self):
        self.begin()
        self.assert_refused(self.callback(state="x" * 43))

    def test_two_tabs(self):
        self.begin()
        first = self.cookie, self.code, self.state
        self.begin()
        both = f"{first[0]}; {self.cookie}"
        self.assertIn("access_token", self.callback(cookie=both))
        self.assertIn("access_token", self.callback(cookie=both, code=first[1], state=first[2]))

    def test_odd_cookies_from_other_sites(self):
        self.begin()
        for odd in ('prefs={"a":1,"b":"c d"}', "flag", "na me=1", "=", ""):
            with self.subTest(odd):
                self.code, self.state = self.idp.approve(self.get_start())
                self.assertIn("access_token", self.callback(cookie=f"{odd}; {self.cookie}; {odd}"))

    def get_start(self):
        headers = self.get("/start")
        self.cookie = headers["Set-Cookie"].split(";")[0]
        return headers["Location"]

    def test_broken_http_reply_is_a_login_error(self):
        authelia = helper_mod.Provider(self.helper.config)
        for error in (http.client.IncompleteRead(b""), http.client.BadStatusLine("x"),
                      ConnectionResetError()):
            with self.subTest(error), mock.patch.object(authelia.opener, "open", side_effect=error):
                with self.assertRaises(helper_mod.LoginError):
                    authelia.fetch(ISSUER)

    def test_removed_user_is_refused_without_restart(self):
        self.ticket()
        self.write_config(f"Bob = {ME}")
        self.begin()
        self.assert_refused(self.callback())
        self.write_config("broken")
        self.begin()
        self.assert_refused(self.callback())

    def test_needs_systemd_socket(self):
        with mock.patch.dict(os.environ, {"LISTEN_PID": "1", "LISTEN_FDS": "1"}):
            with self.assertRaises(SystemExit):
                helper_mod.systemd_socket()

    def test_program_serves_systemd_socket(self):
        # Like systemd: pass a Unix socket as fd 3, with LISTEN_PID set after fork.
        path = os.path.join(self.dir, "web.sock")
        self.write_config(f"Alice = {ME}")
        os.rename(self.config_path, self.config_path + "2")
        with open(self.config_path + "2") as source:
            text = source.read().replace("redeem.sock", "redeem2.sock")
        with open(self.config_path + "2", "w") as out:
            out.write(text)
        with contextlib.closing(socket.socket(socket.AF_UNIX)) as listener:
            listener.bind(path)
            listener.listen(5)
            launch = ("import os,sys; fd=int(sys.argv[1]); os.dup2(fd, 3); os.set_inheritable(3, True); "
                      "os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS='1'); "
                      "os.execv(sys.executable, [sys.executable, '-I', *sys.argv[2:]])")
            child = subprocess.Popen(
                [sys.executable, "-c", launch, str(listener.fileno()),
                 os.path.join(BIN, "helper"), self.config_path + "2"],
                pass_fds=[listener.fileno()], stderr=subprocess.DEVNULL)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            with contextlib.closing(socket.socket(socket.AF_UNIX)) as client:
                client.settimeout(10)
                client.connect(path)
                client.sendall(b"GET /nothing HTTP/1.0\r\n\r\n")
                self.assertIn(b" 404 ", client.recv(100))

    def test_bad_id_tokens_are_refused(self):
        for claims in ({"nonce": "other"}, {"aud": ["other"]}, {"aud": ["cockpit", "other"]},
                       {"iss": "https://evil.test"}, {"exp": 1}, {"sub": ""}, {"sub": "sub-2"}):
            with self.subTest(claims):
                self.idp.claims = claims
                self.begin()
                self.assert_refused(self.callback())

    def test_unlisted_user_is_refused(self):
        for name in ("mallory", "alice", None, ["Alice"]):  # names are case-sensitive
            with self.subTest(name):
                self.idp.name = name
                self.begin()
                self.assert_refused(self.callback())

    def test_authelia_error_and_wrong_issuer(self):
        self.begin()
        self.assert_refused(self.callback(error="access_denied"))
        self.begin()
        self.assert_refused(self.callback(iss="https://evil.test"))

    def test_expired_ticket(self):
        ticket = self.ticket()
        with mock.patch.object(helper_mod.time, "monotonic", return_value=time.monotonic() + 31):
            self.assertFalse(self.helper.tickets.redeem(ME, ticket))

    def test_concurrent_redeem_succeeds_once(self):
        ticket, results = self.ticket(), []
        threads = [threading.Thread(target=lambda: results.append(self.pam(ticket)))
                   for _ in range(20)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results.count(True), 1)

    def test_unsafe_config_is_refused(self):
        for users, issuer in (("a = root", ISSUER), ("", ISSUER), ("a = b", "http://auth.test")):
            self.write_config(users, issuer)
            with self.assertRaises(ValueError):
                helper_mod.Config(self.config_path)


class ProviderTests(Base):
    """Differences between OpenID Connect providers."""

    def login(self):
        self.begin()
        return "access_token" in self.callback()

    def test_issuer_with_trailing_slash(self):  # Authentik, Auth0
        self.idp.issuer = ISSUER + "/"
        for configured in (ISSUER, ISSUER + "/"):
            with self.subTest(configured):
                self.use(issuer=configured)
                self.assertTrue(self.login())
        self.idp.claims = {"iss": ISSUER}  # the token must use the provider's own form
        self.assertFalse(self.login())

    def test_other_issuer_is_refused(self):
        self.idp.issuer = ISSUER + ".evil"
        self.use()
        self.assertIn("error_description", self.get("/start")["Location"])

    def test_match_users_by_sub(self):  # Google, Entra
        self.use(users=f"sub-1 = {ME}", username_claim="sub")
        self.assertTrue(self.login())
        self.assertEqual(self.idp.info_calls, 0)
        self.use(users=f"google|a:b = {ME}", username_claim="sub")
        self.assertFalse(self.login())
        self.idp.claims = {"sub": "google|a:b"}
        self.assertTrue(self.login())

    def test_email_must_be_verified(self):
        self.use(users=f"a@example.test = {ME}", username_claim="email")
        self.assertIn("scope=openid+profile+email", self.begin()["Location"])
        for verified, expected in ((True, True), (False, False), ("true", False), (None, False)):
            with self.subTest(verified):
                self.idp.info = {"email": "a@example.test", "email_verified": verified}
                self.assertEqual(self.login(), expected)

    def test_email_flag_only_in_userinfo(self):
        self.use(users=f"a@example.test = {ME}", username_claim="email")
        self.idp.claims = {"email": "a@example.test"}
        for info, expected in (({"email": "a@example.test", "email_verified": True}, True),
                               ({"email": "b@example.test", "email_verified": True}, False),
                               ({"email": "a@example.test"}, False)):
            with self.subTest(info):
                self.idp.info = info
                self.assertEqual(self.login(), expected)
        self.idp.info = {"email": "a@example.test", "email_verified": True}
        self.idp.claims["email_verified"] = False  # a clear "no" is not looked up again
        self.assertFalse(self.login())

    def test_userinfo_endpoint_is_optional(self):
        for userinfo in ({}, {"userinfo_endpoint": "http://auth.test/userinfo"}):
            with self.subTest(userinfo):
                self.idp.userinfo = userinfo
                self.use(users=f"sub-1 = {ME}", username_claim="sub")
                self.assertTrue(self.login())
                self.use()  # needs userinfo for the username
                self.assertFalse(self.login())
                self.assertEqual(self.idp.info_calls, 0)

    def test_older_colon_style_config(self):
        with open(self.config_path, "w") as out:
            out.write(f"[authelia]\nissuer: {ISSUER}\nclient_id : cockpit\nclient_secret: a=b:c\n"
                      f"# note: x\n[cockpit]\norigin = {ORIGIN}\n[helper]\n"
                      f"socket: {self.dir}/redeem.sock\n[users]\nAlice: {ME}\nx|a:b = {ME}\n")
        config = helper_mod.Config(self.config_path)
        self.assertEqual((config.issuer, config.client_id, config.client_secret),
                         (ISSUER, "cockpit", "a=b:c"))
        for module in (helper_mod, pam_check):
            self.assertEqual(dict(module.read_ini(self.config_path)["users"]), {"Alice": ME, "x|a:b": ME})
        self.assertTrue(self.pam(self.ticket()))

    def test_client_secret_post(self):
        self.use(client_auth="client_secret_post")
        self.assertTrue(self.login())
        form, headers = self.idp.token_calls[-1]
        self.assertEqual((form["client_id"], form["client_secret"]), ("cockpit", "50%s"))
        self.assertNotIn("Authorization", headers)

    def test_several_audiences_need_azp(self):  # Zitadel
        for claims, expected in (({"azp": "cockpit"}, True), ({"azp": "other"}, False), ({}, False)):
            with self.subTest(claims):
                self.idp.claims = {"aud": ["project", "cockpit"], **claims}
                self.assertEqual(self.login(), expected)

    def test_bad_settings_are_refused(self):
        for options in ({"client_auth": "none"}, {"scopes": "profile"}):
            with self.subTest(options), self.assertRaises(ValueError):
                self.use(**options)


class PamTests(Base):
    def test_password_never_reaches_the_helper(self):
        with mock.patch.object(pam_check, "redeem") as redeem:
            self.assertFalse(self.pam("hunter2"))
            redeem.assert_not_called()

    def test_wrong_context_is_refused(self):
        ticket = self.ticket()
        self.assertFalse(self.pam(ticket, user="root"))
        self.assertFalse(self.pam(ticket, PAM_SERVICE="sshd"))
        self.assertFalse(self.pam(ticket, PAM_TYPE="account"))
        self.assertTrue(self.pam(ticket))

    def test_disallowed_users_file(self):
        ticket = self.ticket()
        with open(self.blocked, "w") as out:
            out.write(f"root\n{ME}x\n")
        self.assertTrue(self.pam(ticket))
        ticket = self.ticket()
        with open(self.blocked, "a") as out:
            out.write(f"{ME}\n")
        self.assertFalse(self.pam(ticket))

    def test_is_ticket_only_looks_at_the_format(self):
        for secret, code in ((b"cas1.YQ." + b"A" * 43 + b"\0", 0), (b"hunter2\0", 1), (b"", 1)):
            result = subprocess.run([sys.executable, "-I", os.path.join(BIN, "pam-check"),
                                     "--is-ticket"], input=secret)
            self.assertEqual(result.returncode, code)

    def test_program_fails_closed(self):
        result = subprocess.run([sys.executable, "-I", os.path.join(BIN, "pam-check")],
                                input=b"cas1.YQ." + b"A" * 43, stderr=subprocess.DEVNULL,
                                env={"PAM_TYPE": "auth", "PAM_SERVICE": "cockpit", "PAM_USER": "a"})
        self.assertEqual(result.returncode, 1)


class BearerTests(Base):
    """Runs the real program between a fake cockpit-ws and a fake session."""

    CHALLENGE = b'\n{"command":"authorize","cookie":"c1","challenge":"*"}'

    def run_bearer(self, authorization):
        path = os.path.join(self.dir, "session")
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)
        with open(os.path.join(BIN, "bearer")) as source:
            code = source.read().replace("/run/cockpit/session", path)
        program = os.path.join(self.dir, "bearer")
        with open(program, "w") as out:
            out.write(code)
        ours, theirs = socket.socketpair()
        self.child = subprocess.Popen([sys.executable, "-I", program, "localhost"],
                                      stdin=theirs, stdout=theirs, stderr=subprocess.DEVNULL)
        theirs.close()
        session, _ = listener.accept()
        session.settimeout(None)  # raw os.read needs blocking sockets
        for sock in (ours, session):
            self.addCleanup(sock.close)
        watchdog = threading.Timer(10, self.child.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        bearer.write_frame(session.fileno(), self.CHALLENGE)
        self.assertEqual(bearer.read_frame(ours.fileno()), self.CHALLENGE)
        bearer.write_frame(ours.fileno(), b"\n" + json.dumps({
            "command": "authorize", "cookie": "c1", "response": authorization,
            "remote-peer": "192.0.2.1"}).encode())
        return ours, session

    def test_whole_chain(self):
        ticket = self.ticket()
        ours, session = self.run_bearer("Bearer " + ticket)
        frame = bearer.read_frame(session.fileno())
        # The same strict format as get_authorize_key() in Cockpit's session-utils.c.
        self.assertTrue(frame.startswith(b"\n{"))
        self.assertIn(b'"response":"Basic ', frame)
        self.assertIn(b'"remote-peer":"192.0.2.1"', frame)
        reply = json.loads(frame)
        self.assertEqual((reply["cookie"], reply["remote-peer"]), ("c1", "192.0.2.1"))
        user, _, secret = base64.b64decode(reply["response"].split()[1]).decode().partition(":")
        self.assertEqual(user, ME)
        self.assertTrue(self.pam(secret, user=user))

        blob = os.urandom(1_000_000)  # afterwards it must be a transparent pipe
        for source, target in ((ours, session), (session, ours)):
            threading.Thread(target=source.sendall, args=(blob,), daemon=True).start()
            self.assertEqual(bearer.read_exact(target.fileno(), len(blob)), blob)
        session.close()
        self.assertEqual(self.child.wait(5), 0)

    def test_foreign_tokens_never_reach_the_session(self):
        ours, session = self.run_bearer("Bearer some.jwt.token")
        reply = json.loads(bearer.read_frame(ours.fileno()))
        self.assertEqual(reply["problem"], "authentication-failed")
        self.assertEqual(session.recv(1), b"")
        self.child.wait(5)

    def test_root_ticket_is_refused(self):
        with self.assertRaises(ValueError):
            bearer.to_basic("Bearer cas1.cm9vdA." + "A" * 43)


if __name__ == "__main__":
    unittest.main()
