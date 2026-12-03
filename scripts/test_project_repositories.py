"""共有リポジトリを GitHub を模した HTTP 応答で検証する。"""
import unittest
from unittest.mock import patch

import httpx

from app import project_repositories as projects


class SharedProjectsTest(unittest.TestCase):
    def run_with_github(self, *, fail=False, login="MasahikoShinya", selected=None):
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
                return httpx.Response(200, json=[{"full_name": n, "owner": {"login": n.split("/")[0]}} for n in names])
            if path.endswith("/collaborators/manatago"):
                return httpx.Response(403 if fail else 404 if "/org/private/" in path else 204)
            self.fail(path)

        with httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(github),
                          headers={"Authorization": "Bearer test"}) as client:
            result = projects.shared_repositories(client, selected)
        return result, calls

    def test_all_pages_both_owners_and_org(self):
        names, _ = self.run_with_github()
        self.assertEqual(len(names), 103)
        for name in ("manatago/same", "MasahikoShinya/same", "org/team"):
            self.assertIn(name, names)
        self.assertNotIn("org/private", names)

    def test_partial_response_not_exposed(self):
        with self.assertRaises(projects.RepositoryLookupError):
            self.run_with_github(fail=True)
        with self.assertRaises(projects.RepositoryLookupError):
            self.run_with_github(login="other")

    def test_revalidate_only_requested_repo(self):
        names, calls = self.run_with_github(selected="org/team")
        self.assertEqual(names, ["org/team"])
        self.assertEqual([p for p in calls if "collaborators" in p],
                         ["/repos/org/team/collaborators/manatago"])
        self.assertEqual(self.run_with_github(selected="org/private")[0], [])
        self.assertEqual(self.run_with_github(selected="unknown/repo")[0], [])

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

    def test_unconfigured_endpoint_exposes_no_candidates(self):
        with patch.dict("os.environ", {"PROJECT_GITHUB_TOKEN": ""}):
            response = self.client.get("/projects/repositories")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
