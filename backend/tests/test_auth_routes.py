"""HTTP-level auth tests through TestClient."""


class TestLogin:
    def test_valid_login_returns_token(self, client, make_user):
        user, password = make_user()
        r = client.post("/token", data={"username": user.email, "password": password})
        assert r.status_code == 200
        body = r.json()
        assert body["token_type"] == "bearer"
        assert isinstance(body["access_token"], str) and len(body["access_token"]) > 20

    def test_wrong_password_rejected(self, client, make_user):
        user, _ = make_user()
        r = client.post("/token", data={"username": user.email, "password": "wrong-password!"})
        assert r.status_code == 401

    def test_unknown_user_rejected(self, client):
        r = client.post("/token", data={"username": "nope@example.com", "password": "whatever-123-long"})
        assert r.status_code == 401

    def test_admin123_no_longer_works(self, client, make_user):
        """Regression test: the LOCAL_DEV_MODE backdoor was removed."""
        # User exists with a real bcrypt hash; admin123 is not their password
        user, _ = make_user()
        r = client.post("/token", data={"username": user.email, "password": "admin123"})
        assert r.status_code == 401

    def test_inactive_user_rejected(self, client, make_user):
        user, password = make_user(active=False)
        r = client.post("/token", data={"username": user.email, "password": password})
        assert r.status_code == 401


class TestProtectedRoutes:
    def test_users_me_requires_token(self, client):
        r = client.get("/users/me")
        assert r.status_code == 401

    def test_users_me_with_token(self, client, make_user, auth_headers):
        pair = make_user()
        r = client.get("/users/me", headers=auth_headers(pair))
        assert r.status_code == 200
        assert r.json()["email"] == pair[0].email

    def test_users_list_admin_only(self, client, make_user, auth_headers):
        non_admin = make_user(role="auditor")
        r = client.get("/users", headers=auth_headers(non_admin))
        assert r.status_code == 403

        admin = make_user(role="admin")
        r = client.get("/users", headers=auth_headers(admin))
        assert r.status_code == 200
