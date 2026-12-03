"""手動登録の送信元検証と保存内容の回帰テスト。"""
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import dashboard


class ManualTaskEntryTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DASHBOARD_PUBLIC_ORIGIN", None)
        app = FastAPI()
        app.include_router(dashboard.router)
        self.client = TestClient(app, base_url="https://dashboard.test")

    @patch.object(dashboard.services, "tasks_create")
    def test_requires_same_origin(self, create):
        for headers in ({}, {"Origin": "null"}, {"Origin": "https://other.test"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                response = self.client.post("/tasks", data={"title": "作業"}, headers=headers)
                self.assertEqual(response.status_code, 403)
        create.assert_not_called()

    @patch.dict(os.environ, DASHBOARD_PUBLIC_ORIGIN="https://dashboard.test")
    @patch.object(dashboard.services, "tasks_create")
    def test_public_origin_behind_https_proxy(self, create):
        backend_url = "http://backend.test/tasks"
        for origin in ("http://backend.test", "http://dashboard.test", "https://other.test"):
            with self.subTest(origin=origin):
                response = self.client.post(backend_url, data={"title": "作業"},
                                            headers={"Origin": origin}, follow_redirects=False)
                self.assertEqual(response.status_code, 403)
        create.assert_not_called()
        response = self.client.post(backend_url, data={"title": "作業"},
                                    headers={"Origin": "https://dashboard.test"},
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        create.assert_called_once()

    @patch.object(dashboard.services, "tasks_create")
    def test_accepts_dashboard_form(self, create):
        for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Origin": "https://dashboard.test"}):
            with self.subTest(headers=headers):
                response = self.client.post("/tasks", data={"title": " 作業 "}, headers=headers,
                                            follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/?tab=active")
                create.assert_called_once_with("作業", description=None, owner_identity_id=None,
                                               due_at=None, project=None, source="手動登録",
                                               validate_repository=True)
                create.reset_mock()


if __name__ == "__main__":
    unittest.main()
