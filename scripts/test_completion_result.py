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
        return dashboard._ops_html(self.task, 1, [], [], {}, "done")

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

    def test_missing_revision_rejected(self):
        with patch.object(services, "tasks_update") as update:
            response = self.client.post("/tasks/123/result", data={"completion_result": "古い結果"})
            self.assertEqual(response.status_code, 422)
            update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
