from tests.support import WhatsAppTest
from app.models import User
from app.services.security import issue_session, create_access_token


class SessionIsolation(WhatsAppTest):
    def setUp(self):
        super().setUp()
        self.user = self.db.query(User).filter_by(business_id=self.business_id).one()
        self.identity = dict(user_id=str(self.user.id), business_id=str(self.business_id))

    def headers(self, token):
        return {"Authorization": "Bearer " + token}

    def test_logout_revokes_previous_and_refreshed_tokens_only_for_this_login(self):
        first, refresh = issue_session(self.identity)
        other, _ = issue_session(self.identity)
        cookie = {"Cookie": "refresh_token=" + refresh}
        result = self.client.post("/api/auth/refresh", headers=cookie)
        self.assertEqual(result.status_code, 200)
        latest = result.json()["access_token"]
        for token in (first, latest):
            self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(token)).status_code, 200)
        for _ in range(2):
            self.assertEqual(self.client.post("/api/auth/logout", headers=self.headers(latest)).status_code, 200)
        for token in (first, latest, refresh):
            self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(token)).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/refresh", headers=cookie).status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(other)).status_code, 200)

    def test_cookie_logout_ends_access(self):
        access, refresh = issue_session(self.identity)
        self.client.post("/api/auth/logout", headers={"Cookie":"refresh_token="+refresh})
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(access)).status_code, 401)

    def test_switched_account_cookie_is_preserved(self):
        old, _ = issue_session(self.identity)
        other, _ = self.make_business()
        user = self.db.query(User).filter_by(business_id=other).one()
        _, new_cookie = issue_session(dict(user_id=str(user.id), business_id=str(other)))
        cookie = {"Cookie": "refresh_token=" + new_cookie}
        result = self.client.post("/api/auth/logout", headers={**cookie, **self.headers(old)})
        self.assertNotIn("set-cookie", result.headers)
        self.assertEqual(self.client.post("/api/auth/refresh", headers=cookie).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(old)).status_code, 401)

    def test_workspace_membership_is_required(self):
        other, _ = self.make_business()
        wrong = create_access_token(dict(self.identity, business_id=str(other)))
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(wrong)).status_code, 401)
        for path in ("", "/chats", "/orders", "/catalog"):
            self.assertEqual(self.api("GET", f"/api/businesses/{other}{path}").status_code, 403)

    def test_no_ownerless_registration(self):
        response = self.client.post("/api/businesses", json={"name":"Ownerless"})
        self.assertIn(response.status_code, (404, 405))

    def test_registration_signin_and_logout(self):
        from uuid import uuid4
        credentials = dict(email=f"{uuid4()}@example.com", password="Test-only-123!")
        signup = self.client.post("/api/auth/register", json=dict(credentials, business_name="Example"))
        self.assertEqual(signup.status_code, 201)
        self.addCleanup(self.client.cookies.clear)
        login = self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()["business_id"], signup.json()["business_id"])
        token = login.json()["access_token"]
        refresh = login.cookies["refresh_token"]
        result = self.client.post("/api/auth/refresh", headers={"Cookie":"refresh_token="+refresh})
        self.assertEqual(result.status_code, 200)
        self.client.post("/api/auth/logout", headers=self.headers(result.json()["access_token"]))
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(token)).status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(signup.json()["access_token"])).status_code, 200)
