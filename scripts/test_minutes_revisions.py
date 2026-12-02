"""議事メモの更新を隔離 PostgreSQL スキーマと HTTP で検証する。"""

import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.sql import Identifier, SQL

from app import auth, dashboard, services
from app import minutes_revisions

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("MINUTES_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "MINUTES_TEST_DATABASE_URL で検証用 DB を指定")
class MinutesRevisionsTest(unittest.TestCase):
    def setUp(self):
        schema = "minutes_test_" + uuid4().hex
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        self.addCleanup(self.drop_schema, schema)
        url = make_conninfo(URL, options="-csearch_path=" + schema)
        env = patch.dict(os.environ, DATABASE_URL=url)
        env.start()
        self.addCleanup(env.stop)
        with psycopg.connect(url) as conn:
            for migration in sorted((ROOT / "db/migrations").glob("*.sql")):
                conn.execute(migration.read_text())
        token = auth.set_current_agent({"scopes": ["tasks:write", "tasks:read", "ingestion:write"]})
        self.addCleanup(auth.reset_current_agent, token)
        self.doc = services.documents_ingest("会議", "https://docs.google.com/test")["id"]
        app = FastAPI()
        app.include_router(dashboard.router)
        app.include_router(minutes_revisions.router)
        self.client = TestClient(app)

    def drop_schema(self, schema):
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("DROP SCHEMA {} CASCADE").format(Identifier(schema)))

    def send(self, title="初版", day=1, **kw):
        revision = f"2026-12-{day:02}T12:00:00Z" if day else None
        return services.candidates_propose(self.doc, "stable", title, description="説明",
                                           source_revision=revision, **kw)["id"]

    def row(self):
        return services.candidates_list()[0]

    def decide(self, row, action, target=None, title=None):
        services.candidates_decide(row["id"], row["revision"], action, title or row["title"],
                                   row["description"], row["owner_identity_id"], row["project"],
                                   row["due_at"], target)

    def revisions(self):
        return services.candidate_revisions_list()

    def post(self, change, action):
        return self.client.post("/candidate-revisions/" + change["id"], data={
            "revision": change["revision"], "task_version": change["task_version"] or "",
            "action": action}, follow_redirects=False)

    def test_replay_hold_manual_and_revert(self):
        self.send()
        self.decide(self.row(), "held", title="本人のタイトル")
        self.send(day=2)
        self.assertEqual(self.revisions(), [])
        self.send("新しい案", 3)
        self.send("古い案", 2)
        item, = self.revisions()
        self.assertEqual(self.row()["title"], "本人のタイトル")
        self.assertEqual(self.row()["state"], "held")
        self.assertEqual(item["changes"], {"title": "新しい案"})
        self.assertIn("新しい案", self.client.get("/candidate-revisions").text)
        self.assertEqual(self.post(item, "dismiss").status_code, 303)
        self.send("新しい案", 3)
        self.assertEqual(self.revisions(), [])
        self.send("訂正", 4)
        self.send("新しい案", 5)
        self.assertEqual(self.revisions(), [])

    def test_pending_due_does_not_repropose_a_settled_title(self):
        self.send()
        self.decide(self.row(), "save", title="合意した題名")
        self.send("合意した題名", 2, due_date="2026-12-14")
        first, = self.revisions()
        self.assertEqual(set(first["changes"]), {"due_at"})
        self.decide(self.row(), "save", title="手編集を保持")
        services.candidates_propose(self.doc, "stable", "合意した題名", description="新しい説明",
                                    source_revision="2026-12-03T12:00:00Z")
        change, = self.revisions()
        self.assertEqual(set(change["changes"]), {"due_at", "description"})
        self.assertEqual(self.post(change, "apply").status_code, 303)
        self.assertEqual(self.row()["title"], "手編集を保持")

    def test_legacy_dismissed_and_stale_decision(self):
        self.send(day=None)
        self.decide(self.row(), "dismissed")
        self.send("変更", 2)
        first, = self.revisions()
        self.decide(self.row(), "save", title="別の編集")
        self.assertEqual(self.post(first, "apply").status_code, 409)
        current, = self.revisions()
        self.assertEqual(self.post(current, "apply").status_code, 303)
        self.assertEqual((self.row()["state"], self.row()["title"]), ("dismissed", "変更"))
        self.assertEqual(self.post(current, "apply").status_code, 409)

    def test_confirmed_created_task_and_conflict(self):
        self.send()
        self.decide(self.row(), "confirmed")
        task, = services.tasks_list()
        self.send("翌日分", 2)
        first, = self.revisions()
        services.tasks_update_status(task["id"], "in_progress")
        self.assertEqual(self.post(first, "apply").status_code, 409)
        current, = self.revisions()
        self.assertEqual(self.post(current, "apply").status_code, 303)
        task, = services.tasks_list()
        self.assertEqual((task["title"], task["status"]), ("翌日分", "in_progress"))

    def test_source_changes_compare_against_created_task_current_value(self):
        self.send()
        self.decide(self.row(), "confirmed", title="確定時の題名")
        task, = services.tasks_list()
        services.tasks_update(task["id"], title="正式タスクで編集")
        self.send("確定時の題名", 2)
        change, = self.revisions()
        self.assertEqual(change["changes"], {"title": "確定時の題名"})
        self.assertEqual(self.post(change, "apply").status_code, 303)
        self.assertEqual(services.tasks_get(task["id"])["title"], "確定時の題名")

    def test_exclude_filter_and_restore_task(self):
        task = services.tasks_create("対象外の案件")
        path = "/tasks/" + task["id"] + "/status"
        self.assertEqual(self.client.post(path, data={"status": "excluded"}, follow_redirects=False).status_code, 303)
        self.assertEqual(services.tasks_get(task["id"])["status"], "excluded")
        for tab in ("active", "done"):
            self.assertNotIn("対象外の案件", self.client.get("/", params={"tab": tab}).text)
        self.assertIn("対象外の案件", self.client.get("/?tab=active&status=excluded").text)
        self.assertEqual(self.client.post(path, data={"status": "open"}, follow_redirects=False).status_code, 303)
        self.assertIn("対象外の案件", self.client.get("/?tab=active").text)

    def test_merge_into_excluded_task_preserves_source(self):
        source = services.tasks_create("元の作業")
        target = services.tasks_create("統合先", description="元の説明")
        services.tasks_update_status(target["id"], "excluded")
        with self.assertRaises(ValueError):
            services.tasks_merge(source["id"], target["id"])
        self.assertEqual(services.tasks_get(source["id"])["status"], "open")
        self.assertEqual(services.tasks_get(target["id"])["description"], "元の説明")

    def test_confirm_form_requires_explicit_destination(self):
        self.send()
        row = self.row()
        path = "/candidates/" + row["id"]
        form = dict(revision=row["revision"], action="confirmed", title=row["title"])
        self.assertEqual(self.client.post(path, data=form).status_code, 400)
        self.assertEqual(services.tasks_list(), [])
        response = self.client.post(path, data=dict(form, target_id="new"), follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(services.tasks_list()), 1)

    def test_stale_dismiss_preserves_proposal_until_refreshed(self):
        self.send()
        self.decide(self.row(), "confirmed")
        task, = services.tasks_list()
        self.send("変更案", 2)
        first, = self.revisions()
        services.tasks_update_status(task["id"], "in_progress")
        self.assertEqual(self.post(first, "dismiss").status_code, 409)
        current, = self.revisions()
        self.assertEqual(current["changes"], first["changes"])
        self.assertEqual(self.post(current, "dismiss").status_code, 303)
        self.assertEqual(self.revisions(), [])

    def test_omitted_description_is_preserved_and_explicit_empty_can_clear(self):
        from app.mcp_server import candidates_propose
        self.send()
        self.decide(self.row(), "confirmed")
        candidates_propose(self.doc, "stable", "訂正", source_revision="2026-12-02T12:00:00Z")
        change, = self.revisions()
        self.assertEqual(change["changes"], {"title": "訂正"})
        self.assertEqual(self.post(change, "apply").status_code, 303)
        task, = services.tasks_list()
        self.assertEqual(task["description"], "説明")
        candidates_propose(self.doc, "stable", "訂正", description="",
                           source_revision="2026-12-03T12:00:00Z")
        change, = self.revisions()
        self.assertEqual(change["changes"], {"description": ""})

    def test_appended_task_keeps_title_and_description(self):
        other = services.tasks_create("別会議の作業", description="元の説明")
        self.send()
        self.decide(self.row(), "confirmed", other["id"])
        self.send("追加作業の訂正", 2, due_date="2026-12-11")
        change, = self.revisions()
        self.assertEqual(self.post(change, "apply").status_code, 303)
        task, = services.tasks_list()
        self.assertEqual(task["title"], other["title"])
        self.assertIn("元の説明", task["description"])
        self.assertIn("期限：2026-12-11 00:00", task["description"])
        self.assertEqual(task["description"].count("追加作業の訂正"), 1)

    def test_legacy_due_at_with_named_timezone(self):
        self.send(day=None, due_at="2026-12-10 09:00 Asia/Tokyo")
        self.assertEqual(self.row()["due_at"], "2026-12-10T00:00:00+00:00")

    def test_old_schema_data_and_omitted_due_date(self):
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("""INSERT INTO task_candidates(document_id,item_key,title,description,due_at)
                         VALUES (%s,'stable','既存','説明','2026-12-10T00:00:00+09:00')""",
                         (self.doc,))
        self.send("更新", 2)
        first, = self.revisions()
        self.assertEqual(first["changes"], {"title": "更新"})
        self.assertEqual(self.post(first, "apply").status_code, 303)
        self.send("更新", 3, due_date="2026-12-11")
        dates, = self.revisions()
        self.assertEqual(set(dates["changes"]), {"due_at"})
        self.send("更新", 4, owner_name="未登録の担当")
        self.assertEqual(self.post(dates, "apply").status_code, 303)
        self.assertEqual(self.row()["due_at"], "2026-12-10T15:00:00+00:00")
