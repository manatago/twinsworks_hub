"""完了タブでの結果編集と既存タスク表示の回帰テスト。"""
from datetime import datetime
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import dashboard, services


class CompletionResultTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(dashboard.router)
        self.client = TestClient(app, follow_redirects=False)
        self.task = dict(id="123", title="連絡する", status="done", updated_at="2026-12-03T00:00:00+00:00")

    def render(self):
        return dashboard._ops_html(self.task, [], "done")

    def test_legacy_done_task_has_optional_result_editor(self):
        self.assertIn('name="completion_result"', self.render())
        self.assertIn('name="revision" value="2026-12-03T00:00:00+00:00"', self.render().split('/result"')[1])
        self.assertNotIn('name="completion_result" required', self.render())

    def test_multiline_result_is_escaped(self):
        self.task["completion_result"] = "報告済み\n</textarea>"
        self.assertIn("報告済み\n&lt;/textarea&gt;", self.render())

    def test_result_form_writes_only_the_result(self):
        with patch.object(services, "tasks_update") as update:
            for value in ("本文\n追記", ""):
                response = self.client.post("/tasks/123/result", data={
                    "completion_result": value, "tab": "done", "revision": self.task["updated_at"]})
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/?tab=done")
                update.assert_called_with("123", completion_result=value,
                                          revision=datetime.fromisoformat(self.task["updated_at"]))

    def test_choosing_done_only_opens_result_form(self):
        self.task.update(status="in_progress", completion_result="初回の結果")
        with patch.object(services, "tasks_get", return_value=self.task), patch.object(
            services, "tasks_update_status"
        ) as update:
            response = self.client.post("/tasks/123/status", data={"status": "done", "revision": self.task["updated_at"]})
        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/tasks/123/complete"', response.text)
        self.assertIn("初回の結果", response.text)
        self.assertIn("キャンセル", response.text)
        update.assert_not_called()

    def test_archived_since_list_render_cannot_open_completion_form(self):
        self.task["status"] = "open"
        old_revision = self.task["updated_at"]
        html = self.render()
        for status_form in html.split('data-status-change')[1:]:
            self.assertIn(f'name="revision" value="{old_revision}"', status_form.split('</form>')[0])
        self.task.update(status="archived", updated_at="2026-12-03T00:01:00+00:00")
        with patch.object(services, "tasks_get", return_value=self.task):
            for stale in (old_revision, ""):
                response = self.client.post("/tasks/123/status", data={"status": "done", "revision": stale})
                self.assertEqual(response.status_code, 409)
                self.assertNotIn('/complete"', response.text)

    def test_confirmation_saves_optional_result_with_revision(self):
        with patch.object(services, "tasks_complete") as complete:
            for result in ("", "1行目\n2行目"):
                response = self.client.post("/tasks/123/complete", data={
                    "revision": self.task["updated_at"], "completion_result": result,
                })
                self.assertEqual(response.status_code, 303)
                complete.assert_called_with("123", datetime.fromisoformat(self.task["updated_at"]), result)
            complete.side_effect = services.TaskRevisionConflict("更新済み")
            response = self.client.post("/tasks/123/complete", data={"revision": self.task["updated_at"]})
            self.assertEqual(response.status_code, 409)

    def test_missing_revision_rejected(self):
        with patch.object(services, "tasks_update") as update:
            response = self.client.post("/tasks/123/result", data={"completion_result": "古い結果"})
            self.assertEqual(response.status_code, 422)
            update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
