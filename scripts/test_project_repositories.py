"""共有リポジトリを GitHub を模した HTTP 応答で検証する。"""
import unittest
from unittest.mock import patch

import httpx

from app import project_repositories as projects
from scripts import sync_project_repositories as worker


class SharedProjectsTest(unittest.TestCase):
    def run_with_github(self, *, fail=False, login="MasahikoShinya"):
        calls = []
        def github(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test")
            path = request.url.path
            calls.append(path)
            if path == "/user":
                return httpx.Response(200, json={"login": login})
            if path == "/user/repos":
                self.assertEqual(request.url.params["visibility"], "all")
                page = int(request.url.params["page"])
                names = ["manatago/same", "MasahikoShinya/same", "org/team", "org/private"]
                if page == 1:
                    names = [f"manatago/test{i}" for i in range(100)]
                return httpx.Response(200, json=[{"id": page * 1000 + i, "full_name": n, "owner": {"login": n.split("/")[0]}} for i, n in enumerate(names)])
            if path.endswith("/collaborators/manatago"):
                return httpx.Response(403 if fail else 404 if "/org/private/" in path else 204)
            self.fail(path)

        with httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(github),
                          headers={"Authorization": "Bearer test"}) as client:
            result = worker.shared_repositories(client)
        return result, calls

    def test_all_pages_both_owners_and_org(self):
        rows, _ = self.run_with_github()
        names = [row["name"] for row in rows]
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        self.assertEqual(len(names), 103)
        for name in ("manatago/same", "MasahikoShinya/same", "org/team"):
            self.assertIn(name, names)
        self.assertNotIn("org/private", names)

    def test_partial_response_not_exposed(self):
        with self.assertRaises(httpx.HTTPStatusError):
            self.run_with_github(fail=True)
        with self.assertRaises(worker.RepositoryLookupError):
            self.run_with_github(login="other")

    def test_preserve_and_clear_without_github(self):
        with patch.object(projects, "load_repositories", side_effect=AssertionError):
            self.assertIsNone(projects.project_change(""))
            self.assertEqual(projects.project_change("@clear"), "")


class DashboardRepositoryTest(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import dashboard
        app = FastAPI()
        app.include_router(dashboard.router)
        self.client = TestClient(app)

    def test_edit_preserves_legacy_and_rejects_withdrawn_repo(self):
        with patch("app.dashboard.services.tasks_update") as update, patch.object(
            projects, "load_repositories", return_value=[]
        ) as lookup:
            self.client.post("/tasks/example/edit", data={"title": "Other edit"}, follow_redirects=False)
            self.assertIsNone(update.call_args.kwargs["project"])
            lookup.assert_not_called()
            response = self.client.post("/tasks/example/edit", data={
                "title": "Other edit", "repository": "org/gone",
            })
            self.assertEqual(response.status_code, 400)
            self.assertEqual(update.call_count, 1)

    def test_legacy_forms_require_reload_before_writing(self):
        with patch("app.dashboard.services.tasks_update") as update, patch(
            "app.dashboard.services.candidates_decide"
        ) as decide:
            for old_project in ("", "old name"):
                data = {"project": old_project, "title": "test", "action": "confirmed",
                        "target_id": "new", "revision": 1}
                for path in ("/tasks/example/edit", "/candidates/example"):
                    self.assertEqual(self.client.post(path, data=data).status_code, 409)
            update.assert_not_called()
            decide.assert_not_called()

    def test_confirm_new_task_passes_selected_name(self):
        with patch("app.dashboard.services.candidates_decide") as decide, patch.object(
            projects, "load_repositories", return_value=["manatago/same"]
        ):
            response = self.client.post("/candidates/example", data={
                "action": "confirmed", "revision": 3, "title": "New task", "target_id": "new",
                "repository": "manatago/same",
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(decide.call_args.args[6], "manatago/same")
        self.assertIsNone(decide.call_args.args[-1])

    def test_cached_options_without_any_github_token(self):
        with patch.object(projects, "load_repositories", return_value=["a/b"]):
            response = self.client.get("/projects/repositories")
        self.assertEqual(response.json(), ["a/b"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_worker_key_required_for_writes(self):
        with patch("app.auth.authenticate", return_value=None):
            self.assertEqual(self.client.post("/projects/repositories/sync/wait").status_code, 401)
        with patch("app.auth.authenticate", return_value={"scopes": ["tasks:write"]}):
            response = self.client.post("/projects/repositories/sync/result", json={
                "generation": 1, "repositories": [],
            })
            self.assertEqual(response.status_code, 403)
