import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    CsrfClient,
    DbInfo,
    User,
    drop,
    login,
    make_app,
    seed_users,
)

CLOSED = "Accounts are created by an administrator"


class TestRegistration:
    def test_register_open_when_no_users(self):
        app = make_app()
        client = app.test_client()
        resp = client.get("/register")
        assert resp.status_code == 200
        assert "Create Administrator Account" in resp.get_data(as_text=True)
        assert "register" in client.get("/login").get_data(as_text=True).lower()
        drop(app)

    def test_first_user_becomes_admin(self):
        app = make_app()
        client = app.test_client()
        resp = client.post(
            "/register",
            data={
                "username": "first",
                "email": "first@example.com",
                "password": "long-enough-password",
            },
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login")
        user = DbInfo(app, {}).get_user("first")
        assert user is not None and user.role == "admin"
        drop(app)

    def test_register_blocked_after_first_user(self):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        resp = client.get("/register")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login")
        resp = client.post(
            "/register",
            data={
                "username": "intruder",
                "email": "intruder@example.com",
                "password": "long-enough-password",
            },
        )
        assert resp.status_code == 302
        assert DbInfo(app, {}).get_user("intruder") is None
        page = client.get("/login", follow_redirects=True).get_data(as_text=True)
        assert CLOSED in page
        drop(app)

    def test_register_link_hidden_after_first_user(self):
        app = make_app()
        seed_users(app)
        html = app.test_client().get("/login").get_data(as_text=True)
        assert 'href="/register"' not in html
        drop(app)

    @pytest.mark.parametrize("password", ["", "short", "1234567"])
    def test_register_password_policy(self, password):
        app = make_app()
        client = app.test_client()
        resp = client.post(
            "/register",
            data={"username": "first", "email": "first@example.com", "password": password},
        )
        assert resp.status_code == 400
        assert DbInfo(app, {}).get_user("first") is None
        drop(app)

    def test_register_invalid_email(self):
        app = make_app()
        resp = app.test_client().post(
            "/register",
            data={"username": "first", "email": "not-an-email", "password": "long-enough-password"},
        )
        assert resp.status_code == 400
        assert DbInfo(app, {}).get_user("first") is None
        drop(app)


class TestLogin:
    def test_login_success_and_failure(self):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        resp = login(client, "alice", "wrong-password")
        assert resp.status_code == 200
        assert "Invalid username or password" in resp.get_data(as_text=True)
        resp = login(client, "alice", USER_PASSWORD)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")
        assert client.get("/").status_code == 200
        drop(app)

    def test_login_missing_fields_does_not_crash(self):
        app = make_app()
        seed_users(app)
        resp = app.test_client().post("/login", data={})
        assert resp.status_code == 200
        drop(app)

    @pytest.mark.parametrize(
        "target",
        [
            "https://evil.example/",
            "http://evil.example/path",
            "//evil.example/",
            "//evil.example",
            "\\\\evil.example",
            "/\\\\evil.example",
            "/\\evil.example",
            "javascript:alert(1)",
            "evil.example",
            "/\t/evil.example",
            "https:evil.example",
        ],
    )
    def test_open_redirect_blocked(self, target):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        resp = client.post(
            "/login",
            query_string={"next": target},
            data={"username": "alice", "password": USER_PASSWORD},
        )
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert "evil.example" not in location
        assert location.endswith("/")
        drop(app)

    @pytest.mark.parametrize(
        "target", ["/requirements", "/projects", "/requirement/1?x=1", "/password"]
    )
    def test_relative_next_allowed(self, target):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        resp = client.post(
            "/login",
            query_string={"next": target},
            data={"username": "alice", "password": USER_PASSWORD},
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith(target)
        drop(app)

    def test_is_safe_next_unit(self):
        from app import is_safe_next

        assert is_safe_next("/requirements")
        assert not is_safe_next(None)
        assert not is_safe_next("")
        assert not is_safe_next("//evil.example")
        assert not is_safe_next("https://evil.example/")


class TestLogout:
    def test_logout_get_not_allowed(self):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        login(client, "alice", USER_PASSWORD)
        assert client.get("/logout").status_code == 405
        assert client.get("/").status_code == 200  # still logged in
        drop(app)

    def test_logout_post(self):
        app = make_app()
        seed_users(app)
        client = app.test_client()
        login(client, "alice", USER_PASSWORD)
        resp = client.post("/logout")
        assert resp.status_code == 302
        assert client.get("/").status_code == 302  # redirected to login
        drop(app)

    def test_navbar_logout_is_post_form_with_csrf(self):
        app = make_app(csrf=True)
        seed_users(app)
        client = CsrfClient(app.test_client())
        token = client.refresh_token()
        client.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        html = client.get("/").get_data(as_text=True)
        assert '<form method="POST" action="/logout">' in html
        assert f'name="csrf_token" value="{token}"' in html
        assert 'href="/logout"' not in html
        drop(app)


class TestRateLimit:
    def test_rate_limit_disabled_in_testing_by_default(self):
        app = make_app()
        assert app.config["RATELIMIT_ENABLED"] is False
        seed_users(app)
        client = app.test_client()
        for _ in range(15):
            assert login(client, "alice", "bad-password").status_code == 200
        drop(app)

    def test_rate_limit_triggers_429(self):
        app = make_app(RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT_ATTEMPTS=3)
        seed_users(app)
        client = app.test_client()
        for _ in range(3):
            assert login(client, "alice", "bad-password").status_code == 200
        resp = login(client, "alice", "bad-password")
        assert resp.status_code == 429
        assert "Retry-After" in resp.headers
        # Even the correct password is refused while limited.
        assert login(client, "alice", USER_PASSWORD).status_code == 429
        drop(app)

    def test_rate_limit_per_username_across_ips(self):
        app = make_app(RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT_ATTEMPTS=3)
        seed_users(app)
        client = app.test_client()
        for i in range(3):
            client.post(
                "/login",
                data={"username": "Alice", "password": "bad"},
                environ_base={"REMOTE_ADDR": f"10.0.0.{i + 1}"},
            )
        resp = client.post(
            "/login",
            data={"username": "alice", "password": USER_PASSWORD},
            environ_base={"REMOTE_ADDR": "10.0.0.99"},
        )
        assert resp.status_code == 429
        drop(app)

    def test_rate_limit_per_ip_across_usernames(self):
        app = make_app(RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT_ATTEMPTS=3)
        seed_users(app)
        client = app.test_client()
        for name in ("u1", "u2", "u3"):
            client.post(
                "/login",
                data={"username": name, "password": "bad"},
                environ_base={"REMOTE_ADDR": "10.1.1.1"},
            )
        resp = client.post(
            "/login",
            data={"username": "alice", "password": USER_PASSWORD},
            environ_base={"REMOTE_ADDR": "10.1.1.1"},
        )
        assert resp.status_code == 429
        # A different IP is unaffected.
        resp = client.post(
            "/login",
            data={"username": "alice", "password": USER_PASSWORD},
            environ_base={"REMOTE_ADDR": "10.1.1.2"},
        )
        assert resp.status_code == 302
        drop(app)

    def test_successful_login_clears_failures(self):
        app = make_app(RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT_ATTEMPTS=3)
        seed_users(app)
        client = app.test_client()
        for _ in range(2):
            login(client, "alice", "bad")
        assert login(client, "alice", USER_PASSWORD).status_code == 302
        client.post("/logout")
        for _ in range(2):
            assert login(client, "alice", "bad").status_code == 200
        drop(app)

    def test_rate_limit_uses_proxyfix_client_ip(self):
        from werkzeug.middleware.proxy_fix import ProxyFix

        app = make_app(RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT_ATTEMPTS=2)
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
        seed_users(app)
        client = app.test_client()
        for _ in range(2):
            client.post(
                "/login",
                data={"username": "x1", "password": "bad"},
                headers={"X-Forwarded-For": "203.0.113.5"},
            )
        # Same forwarded client is limited even with a different username.
        resp = client.post(
            "/login",
            data={"username": "x2", "password": "bad"},
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        assert resp.status_code == 429
        # Another forwarded client is not.
        resp = client.post(
            "/login",
            data={"username": "x3", "password": "bad"},
            headers={"X-Forwarded-For": "203.0.113.6"},
        )
        assert resp.status_code == 200
        drop(app)

    def test_sliding_window_expires(self):
        from app import SlidingWindowRateLimiter

        limiter = SlidingWindowRateLimiter()
        for t in (0, 1, 2):
            limiter.record(["k"], window=10, now=t)
        assert limiter.is_limited(["k"], 3, 10, now=3)
        assert not limiter.is_limited(["k"], 3, 10, now=12.5)
        limiter.reset()
        assert not limiter.is_limited(["k"], 3, 10, now=3)
