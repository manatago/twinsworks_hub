"""議事メモの知らせ（出来事・まとめ・一覧・試験）を隔離 PostgreSQL スキーマで検証する。

テスト項目の ID は docs/plans/minutes-notifications.md の「テストの計画」に対応する。
"""

import asyncio
import json
import os
import re
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.sql import Identifier, SQL

from app import auth, mcp_server, services

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("MINUTES_TEST_DATABASE_URL")
MIGRATIONS = sorted((ROOT / "db/migrations").glob("*.sql"))
MIGRATION_0011 = ROOT / "db/migrations/0011_notifications.sql"
JST = timezone(timedelta(hours=9))
BASE = datetime(2030, 1, 1, tzinfo=timezone.utc)
H = timedelta(hours=1)
S = timedelta(seconds=1)
CANDIDATES_URL = "https://xvps.tail90c25f.ts.net/?tab=candidates"
REVISIONS_URL = "https://xvps.tail90c25f.ts.net/candidate-revisions"


def jst(value):
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def structured(result):
    if isinstance(result, tuple):
        result = result[1]
    if isinstance(result, dict) and set(result) == {"result"}:
        result = result["result"]
    if isinstance(result, list) and result and hasattr(result[0], "text"):
        result = json.loads(result[0].text)
    return result


def call_tool(name, args):
    async def run():
        return await mcp_server.mcp.call_tool(name, args)
    return structured(asyncio.run(run()))


@unittest.skipUnless(URL, "MINUTES_TEST_DATABASE_URL で検証用 DB を指定")
class NotificationsTest(unittest.TestCase):
    def setUp(self):
        self.url = self.make_schema(MIGRATIONS)
        env = patch.dict(os.environ, DATABASE_URL=self.url)
        env.start()
        self.addCleanup(env.stop)
        self.sql("UPDATE notification_state SET monitor_started_at = %s", (BASE,))
        self.as_agent("tasks:write", "tasks:read", "ingestion:write")
        self.identity("新谷")
        self.identity("田中")

    # ---------------------------------------------------------------- 準備

    def make_schema(self, migrations):
        schema = "notify_test_" + uuid4().hex
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        self.addCleanup(self.drop_schema, schema)
        url = make_conninfo(URL, options="-csearch_path=" + schema)
        with psycopg.connect(url) as conn:
            for migration in migrations:
                conn.execute(migration.read_text())
        return url

    def drop_schema(self, schema):
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("DROP SCHEMA {} CASCADE").format(Identifier(schema)))

    def as_agent(self, *scopes, name="test"):
        token = auth.set_current_agent({"name": name, "scopes": list(scopes)})
        self.addCleanup(auth.reset_current_agent, token)

    def sql(self, query, params=None, url=None):
        with psycopg.connect(url or self.url) as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else None

    def identity(self, name):
        self.sql("INSERT INTO identities (kind, name) VALUES ('person', %s)", (name,))

    def doc(self, title):
        return services.documents_ingest(title, "https://docs.google.com/" + uuid4().hex)["id"]

    def propose(self, doc, key, title, owner=None, day=None, description="説明"):
        revision = f"2026-12-{day:02}T12:00:00Z" if day else None
        return services.candidates_propose(doc, key, title, description=description,
                                           owner_name=owner, source_revision=revision)["id"]

    def candidate(self, candidate_id):
        return next(row for row in services.candidates_list() if row["id"] == candidate_id)

    def decide(self, candidate_id, action):
        row = self.candidate(candidate_id)
        services.candidates_decide(row["id"], row["revision"], action, row["title"],
                                   row["description"], row["owner_identity_id"], row["project"],
                                   row["due_at"], None)

    def changes(self, candidate_id):
        return self.sql("SELECT proposed_changes FROM task_candidates WHERE id = %s", (candidate_id,))[0][0]

    def revision_decide(self, candidate_id, action):
        row = self.candidate(candidate_id)
        services.candidate_revision_decide(candidate_id, row["revision"], None, action)

    def collect(self, offset=timedelta(0), worker=False):
        return services.notifications_collect(now=BASE + offset, from_worker=worker)

    def notes(self, kind=None):
        rows = self.sql("SELECT seq, kind, message FROM notifications ORDER BY seq")
        return [r for r in rows if kind is None or r[1] == kind]

    def kinds(self):
        return [r[1] for r in self.notes()]

    def events(self, kind=None):
        rows = self.sql("SELECT id, kind, notification_seq FROM candidate_events ORDER BY id")
        return [r for r in rows if kind is None or r[1] == kind]

    def add_run(self, outcome="success", stage=None, reason=None, at=timedelta(0), run_id=None):
        """報告を DB に直接入れる（受けた時刻を基準時刻から決めるため）。"""
        self.sql("INSERT INTO ingestion_runs (run_id, source, outcome, stage, reason_code,"
                 " attempts, finished_at, received_at)"
                 " VALUES (%s, 'meeting-minutes', %s, %s, %s, 1, %s, %s)",
                 (run_id or str(uuid4()), outcome, stage, reason, BASE + at, BASE + at))

    def fail(self, at, stage=3, reason="codex_failed"):
        self.add_run("failure", stage, reason, at)

    def flags(self):
        """(問題が開いているか, 停止が開いているか)"""
        return tuple(self.sql("SELECT problem_open, stale_open FROM notification_state")[0])

    def state(self):
        return self.sql("SELECT * FROM notification_state")[0]

    def snapshot(self):
        return [self.sql(f"SELECT * FROM {table} ORDER BY 1") for table in
                ("notifications", "candidate_events", "notification_state", "notification_reads")]

    # ------------------------------------------------------- まとめ：タスク案

    # T1
    def test_added_grouped_by_document(self):
        self.assertEqual(self.collect(), [])
        self.assertEqual(self.notes(), [])
        a, b = self.doc("会議A"), self.doc("会議B")
        self.propose(a, "a1", "資料作成", owner="新谷")
        self.propose(a, "a2", "資料作成", owner="田中")
        self.propose(b, "b1", "見積")
        created = self.collect()
        notes = self.notes("candidates")
        self.assertEqual([n[0] for n in notes], created)
        self.assertEqual(len(notes), 2)
        first = next(n[2] for n in notes if "会議A" in n[2])
        second = next(n[2] for n in notes if "会議B" in n[2])
        self.assertEqual(first.count("・資料作成（担当：新谷）"), 1)
        self.assertEqual(first.count("・資料作成（担当：田中）"), 1)
        self.assertNotIn("見積", first)
        self.assertIn("・見積", second)
        self.assertNotIn("会議A", second)

    # T2
    def test_added_owner_and_url(self):
        doc = self.doc("定例")
        self.propose(doc, "k1", "請求書", owner="新谷")
        self.propose(doc, "k2", "発注", owner="誰も知らない人")
        self.collect()
        message = self.notes("candidates")[0][2]
        self.assertIn("・請求書（担当：新谷）", message)
        line = next(l for l in message.splitlines() if l.startswith("・発注"))
        self.assertEqual(line, "・発注")
        self.assertIn(CANDIDATES_URL, message)
        self.assertNotIn(REVISIONS_URL, message)

        other = self.doc("別の定例")
        cid = self.propose(other, "k", "見積", owner="新谷")
        row = self.candidate(cid)
        tanaka = self.sql("SELECT id FROM identities WHERE name = '田中'")[0][0]
        services.candidates_decide(cid, row["revision"], "save", "人が直した見積", row["description"],
                                   tanaka, row["project"], row["due_at"], None)
        self.collect()
        message = self.notes("candidates")[-1][2]
        self.assertIn("・見積（担当：新谷）", message)
        self.assertNotIn("人が直した", message)

    # T3
    def test_added_event_once(self):
        doc = self.doc("定例")
        cid = self.propose(doc, "k", "見積")
        self.assertEqual(len(self.events("added")), 1)
        self.propose(doc, "k", "見積")
        for action in ("save", "held", "pending", "confirmed"):
            self.decide(cid, action)
        self.assertEqual(len(self.events()), 1)

    # T4
    def test_change_event_transitions(self):
        doc = self.doc("定例")
        cid = self.propose(doc, "k", "見積", day=1)
        self.assertEqual(len(self.events("changed")), 0)
        self.propose(doc, "k", "再見積", day=2)                 # 空→X
        self.assertEqual(len(self.events("changed")), 1)
        self.propose(doc, "k", "再見積", day=3)                 # X→X
        self.assertEqual(len(self.events("changed")), 1)
        before = self.candidate(cid)["revision"]
        self.decide(cid, "save")                                # 人の保存で revision が上がる
        self.assertGreater(self.candidate(cid)["revision"], before)
        self.propose(doc, "k", "再見積", day=4)
        self.assertEqual(len(self.events("changed")), 1)
        self.propose(doc, "k", "再々見積", day=5)               # X→Y
        self.assertEqual(len(self.events("changed")), 2)
        self.revision_decide(cid, "dismiss")                    # 見送りで空になる
        self.assertEqual(self.changes(cid), {})
        self.assertEqual(len(self.events("changed")), 2)
        self.propose(doc, "k", "見積", day=6)                   # 原文が元に戻る：変更案なし
        self.assertEqual(self.changes(cid), {})
        self.propose(doc, "k", "再々見積", day=7)               # 空→X（見送った X と同じ値）
        self.assertEqual(self.changes(cid), {"title": "再々見積"})
        self.assertEqual(len(self.events("changed")), 3)
        self.revision_decide(cid, "apply")                      # 反映で空になる
        self.assertEqual(self.changes(cid), {})
        self.assertEqual(len(self.events("changed")), 3)
        self.propose(doc, "k", "最終見積", day=8)
        self.assertEqual(len(self.events("changed")), 4)
        self.assertEqual(len(self.events("added")), 1)

    # T5
    def test_change_survives_decision(self):
        for action in ("apply", "dismiss"):
            with self.subTest(action=action):
                self.sql("DELETE FROM notifications")
                doc = self.doc("会議" + action)
                cid = self.propose(doc, "k", "見積", day=1)
                self.collect()
                self.propose(doc, "k", "再見積", day=2)
                self.revision_decide(cid, action)
                created = self.collect()
                notes = self.notes("candidates")
                self.assertEqual(len(created), 1)
                message = next(n[2] for n in notes if n[0] == created[0])
                self.assertIn("・見積（変わる項目：タイトル）", message)
                self.assertIn(REVISIONS_URL, message)
                self.assertNotIn("■ 新しい案", message)

    # T6
    def test_added_and_changed(self):
        doc = self.doc("定例")
        self.propose(doc, "k1", "A案", day=1)
        self.collect()
        self.propose(doc, "k1", "A案改", day=2)
        self.propose(doc, "k2", "B案", day=2)
        created = self.collect()
        self.assertEqual(len(created), 1)
        message = self.notes()[-1][2]
        new_part, change_part = message.split("■ 変更案")
        self.assertIn("■ 新しい案", new_part)
        self.assertIn("・B案", new_part)
        self.assertIn("・A案（変わる項目：タイトル）", change_part)
        self.assertNotIn("B案", change_part)

        other = self.doc("別の会議")
        self.propose(other, "k", "C案", day=1)
        self.propose(other, "k", "C案改", day=2)
        created = self.collect()
        self.assertEqual(len(created), 1)
        message = self.notes()[-1][2]
        self.assertIn("■ 新しい案", message)
        self.assertNotIn("■ 変更案", message)
        self.assertEqual(len(re.findall(r"^・C案", message, re.M)), 1)
        lines = message.splitlines()
        index = lines.index("・C案")
        self.assertEqual(lines[index + 1].strip(), "変わる項目：タイトル")

        third = self.doc("三つ目の会議")
        cid = services.candidates_propose(third, "k", "D案", description="説明",
                                          source_revision="2026-12-01T12:00:00Z")["id"]
        self.collect()
        services.candidates_propose(third, "k", "D案", description="説明2",
                                    source_revision="2026-12-02T12:00:00Z")
        row = self.candidate(cid)
        services.candidates_decide(cid, row["revision"], "save", "D案改題", row["description"],
                                   row["owner_identity_id"], row["project"], row["due_at"], None)
        services.candidates_propose(third, "k", "D案新", description="説明2", owner_name="新谷",
                                    due_date="2026-12-31", project="P",
                                    source_revision="2026-12-03T12:00:00Z")
        self.assertEqual(len(self.events("changed")), 4)  # A案・C案・D案の2回
        created = self.collect()
        self.assertEqual(len(created), 1)
        message = self.notes()[-1][2]
        self.assertEqual(message.count("・"), 1)
        self.assertIn("・D案（変わる項目：タイトル、説明、担当者、期日、プロジェクト）", message)

    # T7
    def test_worker_grace(self):
        def event_at(doc, key, ago):
            self.propose(doc, key, key)
            self.sql("UPDATE candidate_events SET created_at = %s WHERE id = (SELECT max(id) FROM candidate_events)",
                     (BASE - ago,))

        first = self.doc("会議1")
        event_at(first, "a", timedelta(minutes=29, seconds=59))
        self.assertEqual(self.collect(worker=True), [])
        self.sql("UPDATE candidate_events SET created_at = %s", (BASE - timedelta(minutes=30),))
        self.assertEqual(len(self.collect(worker=True)), 1)
        second = self.doc("会議2")
        event_at(second, "b", timedelta(minutes=30, seconds=1))
        self.assertEqual(len(self.collect(worker=True)), 1)

        third = self.doc("会議3")
        event_at(third, "c1", timedelta(minutes=40))
        event_at(third, "c2", timedelta(minutes=10))
        self.assertEqual(self.collect(worker=True), [])
        created = self.collect(timedelta(minutes=20), worker=True)
        self.assertEqual(len(created), 1)
        message = self.notes()[-1][2]
        self.assertIn("・c1", message)
        self.assertIn("・c2", message)

        early, late = self.doc("会議5"), self.doc("会議6")
        event_at(early, "e", timedelta(minutes=40))
        event_at(late, "f", timedelta(minutes=10))
        self.assertEqual(len(self.collect(worker=True)), 1)
        self.assertIn("・e", self.notes()[-1][2])
        self.assertNotIn("・f", self.notes()[-1][2])
        self.assertEqual(len(self.collect(timedelta(minutes=20), worker=True)), 1)
        self.assertIn("・f", self.notes()[-1][2])
        self.assertNotIn("・e", self.notes()[-1][2])

        fourth = self.doc("会議4")
        event_at(fourth, "d", timedelta(0))
        self.assertEqual(len(self.collect()), 1)

    # ------------------------------------------------------- まとめ：処理の状態

    # T8
    def test_problem_transitions(self):
        steps = [("partial", 4, "unprocessed_documents"), ("partial", 4, "unprocessed_documents"),
                 ("failure", 4, "unprocessed_documents"), ("failure", 3, "unprocessed_documents"),
                 ("failure", 3, "codex_failed"), ("failure", 3, "codex_failed"),
                 ("failure", 4, "invalid_json")]
        for index, (outcome, stage, reason) in enumerate(steps):
            self.add_run(outcome, stage, reason, at=index * H)
            self.collect(index * H)
        problems = self.notes("run_problem")
        self.assertEqual(self.kinds(), ["run_problem"] * 4)
        counts = [re.search(r"続いた回数：(\d+)回", n[2]).group(1) for n in problems]
        self.assertEqual(counts, ["1", "4", "5", "7"])
        for note in problems:
            self.assertIn(f"最初の日時：{jst(BASE)}", note[2])
        self.assertIn("段：3 抽出の実行", problems[1][2])
        self.assertIn("理由：codex_failed", problems[2][2])
        self.assertIn("結果：partial", problems[0][2])
        self.assertIn("docs/meeting-minutes-runbook.md の「失敗したとき」", problems[0][2])

    # T9
    def test_resent_report_not_counted(self):
        run_id = str(uuid4())
        body = {"source": "meeting-minutes", "outcome": "failure", "stage": 3,
                "error_type": "CalledProcessError", "attempts": 3,
                "finished_at": "2029-12-31T09:00:00+09:00"}
        with patch.object(services, "notifications_collect"):
            services.ingestion_report_run(run_id=run_id, reason_code="codex_failed", **body)
            services.ingestion_report_run(run_id=run_id, reason_code="codex_failed", **body)
            services.ingestion_report_run(run_id=str(uuid4()), reason_code="codex_timeout", **body)
        self.sql("UPDATE ingestion_runs SET received_at = %s", (BASE,))
        self.collect()
        problems = self.notes("run_problem")
        self.assertEqual(len(problems), 2)
        self.assertIn("続いた回数：2回", problems[1][2])

    def reset(self):
        self.sql("DELETE FROM notifications")
        self.sql("DELETE FROM ingestion_runs")
        self.sql("UPDATE notification_state SET last_run_seq = 0, monitor_started_at = %s,"
                 " last_success_at = NULL, reports_since_success = 0, problem_open = false,"
                 " problem_since = NULL, problem_count = 0, problem_outcome = NULL,"
                 " problem_stage = NULL, problem_reason = NULL, stale_open = false,"
                 " stale_since = NULL, last_status_notice_at = NULL", (BASE,))

    # T10
    def test_stale(self):
        with self.subTest("成功なし"):
            self.reset()
            for offset in (47 * H + 59 * timedelta(minutes=1) + 59 * S, 48 * H):
                self.assertEqual(self.collect(offset), [])
            self.assertEqual(len(self.collect(48 * H + S)), 1)
            self.assertEqual(self.collect(49 * H), [])
            stale = self.notes("run_stale")
            self.assertEqual(len(stale), 1)
            self.assertIn(f"最後の成功：移行の後は無し（監視の開始：{jst(BASE)}）", stale[0][2])
            self.assertIn("その後に受けた報告：0回", stale[0][2])
        with self.subTest("監視の開始より前の成功"):
            self.reset()
            self.add_run(at=-H)
            self.assertEqual(self.collect(48 * H), [])
            self.assertEqual(self.kinds(), [])
            self.collect(48 * H + S)
            self.assertEqual(self.kinds(), ["run_stale"])
        with self.subTest("監視の開始より後の成功"):
            self.reset()
            self.add_run(at=2 * H)
            self.assertEqual(self.collect(50 * H), [])
            self.collect(50 * H + S)
            self.assertEqual(self.kinds(), ["run_stale"])
            self.assertIn(f"最後の成功：{jst(BASE + 2 * H)}", self.notes()[0][2])
        with self.subTest("失敗が続いていても"):
            self.reset()
            self.fail(H)
            self.collect(H)
            self.fail(47 * H)
            self.collect(48 * H + S)
            self.assertEqual(self.kinds(), ["run_problem", "run_stale"])
            self.assertIn("その後に受けた報告：2回", self.notes("run_stale")[0][2])
        with self.subTest("まとめの前に成功が届く"):
            self.reset()
            self.add_run(at=50 * H)
            self.assertEqual(self.collect(50 * H + S), [])
            self.assertEqual(self.kinds(), [])

    # T11
    def test_reminder(self):
        with self.subTest("間隔の境界"):
            self.reset()
            self.fail(timedelta(0))
            self.collect()
            for offset in (23 * H + 59 * timedelta(minutes=1) + 59 * S, 24 * H):
                self.assertEqual(self.collect(offset), [])
            self.collect(24 * H + S)
            self.assertEqual(self.kinds(), ["run_problem", "run_reminder"])
            self.assertIn(f"・問題：最初の日時 {jst(BASE)}、続いた回数 1回", self.notes()[-1][2])
        with self.subTest("まとめが止まった後"):
            self.reset()
            self.collect(48 * H + S)
            self.assertEqual(self.kinds(), ["run_stale"])
            self.assertEqual(len(self.collect(120 * H + S)), 1)
            self.assertEqual(self.kinds(), ["run_stale", "run_reminder"])
            self.assertIn(f"・停止：始まった日時 {jst(BASE + 48 * H + S)}、最後の成功 移行の後は無し、"
                          "その後に受けた報告 0回", self.notes()[-1][2])
        with self.subTest("同じまとめで問題を作った"):
            self.reset()
            self.fail(timedelta(0))
            self.collect()
            self.fail(25 * H, reason="codex_timeout")
            self.collect(25 * H)
            self.assertEqual(self.kinds(), ["run_problem", "run_problem"])

    # T12
    def test_recovery_table(self):
        # 直前の状態 → (作る準備, 期待する種類, 本文に問題の行, 本文に停止の行)
        table = {
            "正常": ([], [], False, False),
            "問題だけ": ([("fail", H)], ["run_problem", "run_recovered"], True, False),
            "停止だけ": ([("collect", 48 * H + S)], ["run_stale", "run_recovered"], False, True),
            "両方": ([("fail", H), ("collect", 48 * H + S)],
                     ["run_problem", "run_stale", "run_recovered"], True, True),
        }
        for name, (steps, kinds, problem, stale) in table.items():
            with self.subTest(name):
                self.reset()
                for step, offset in steps:
                    if step == "fail":
                        self.fail(offset)
                    self.collect(offset)
                self.add_run(at=49 * H)
                self.collect(49 * H)
                self.assertEqual(self.kinds(), kinds)
                if kinds:
                    message = self.notes()[-1][2]
                    self.assertEqual(f"・問題：最初の日時 {jst(BASE + H)}、続いた回数 1回" in message, problem)
                    self.assertEqual(f"・停止：始まった日時 {jst(BASE + 48 * H + S)}、最後の成功 移行の後は無し、"
                                     "その後に受けた報告 " in message, stale)
                state = self.sql("SELECT problem_open, stale_open, problem_count, reports_since_success,"
                                 " last_success_at, problem_since, stale_since FROM notification_state")[0]
                self.assertEqual(state, (False, False, 0, 0, BASE + 49 * H, None, None))
                self.add_run(at=50 * H)
                self.assertEqual(self.collect(50 * H), [])

        with self.subTest("復旧の後に新しい問題と2つ目の停止"):
            self.fail(51 * H)
            self.collect(51 * H)
            problem = self.notes()[-1][2]
            self.assertIn("続いた回数：1回", problem)
            self.assertIn(f"最初の日時：{jst(BASE + 51 * H)}", problem)
            self.add_run(at=52 * H)
            self.collect(52 * H)
            self.collect(52 * H + 48 * H + S)
            self.assertEqual(self.kinds()[-3:], ["run_problem", "run_recovered", "run_stale"])
            self.assertEqual(len(self.notes("run_stale")), 2)

    # ------------------------------------------------------------- 一覧

    def page_all(self, limit=None):
        seqs, after = [], 0
        while True:
            args = {"after_seq": after} if limit is None else {"after_seq": after, "limit": limit}
            page = services.notifications_list(**args)["notifications"]
            seqs += [row["seq"] for row in page]
            if len(page) < (limit or 50):
                return seqs, after if not page else page[-1]["seq"]
            after = page[-1]["seq"]

    # T13
    def test_list(self):
        empty = services.notifications_list()
        self.assertEqual(empty, {"notifications": [], "latest_seq": 0})
        seqs = [services.notifications_send_test()["seq"] for _ in range(2)]
        self.sql("SELECT nextval(pg_get_serial_sequence('notifications', 'seq'))")
        seqs += [services.notifications_send_test()["seq"] for _ in range(3)]
        gap = seqs[1] + 1
        self.assertNotIn(gap, seqs)
        cases = {0: seqs, seqs[1]: seqs[2:], gap: seqs[2:], seqs[-1]: [], seqs[-1] + 10: []}
        for after, expected in cases.items():
            with self.subTest(after_seq=after):
                result = services.notifications_list(after_seq=after)
                self.assertEqual([r["seq"] for r in result["notifications"]], expected)
                self.assertEqual(result["latest_seq"], seqs[-1])
        row = services.notifications_list()["notifications"][0]
        self.assertEqual(set(row), {"seq", "kind", "created_at", "message"})
        for limit in (1, 50, 200):
            self.assertEqual(len(services.notifications_list(limit=limit)["notifications"]),
                             min(limit, 5))
        self.assertEqual(services.notifications_list(after_seq=2 ** 63 - 1)["notifications"], [])
        bad = [{"limit": 0}, {"limit": 201}, {"after_seq": -1}, {"after_seq": 2 ** 63}]
        for value in (True, 1.0, "1"):
            bad += [{"limit": value}, {"after_seq": value}]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(ValueError):
                services.notifications_list(**args)

        self.sql("DELETE FROM notifications")
        made = []
        for total in (49, 50, 51, 101):
            while len(made) < total:
                made.append(services.notifications_send_test()["seq"])
            with self.subTest(total=total):
                read, last = self.page_all()
                self.assertEqual(read, made)
                self.assertEqual(services.notifications_list(after_seq=last)["notifications"], [])
        self.assertEqual(len(services.notifications_list(limit=200)["notifications"]), 101)
        page = services.notifications_list()
        self.assertEqual([r["seq"] for r in page["notifications"]], made[:50])
        self.assertEqual(page["latest_seq"], made[-1])

    # T14
    def test_read_log(self):
        self.as_agent("tasks:read", "ingestion:write", name="muse")
        seq = services.notifications_send_test()["seq"]
        services.notifications_list(after_seq=0)
        services.notifications_list(after_seq=seq)
        rows = self.sql("SELECT agent_name, after_seq, last_seq, read_at FROM notification_reads ORDER BY id")
        self.assertEqual([r[:3] for r in rows], [("muse", 0, seq), ("muse", seq, None)])
        self.assertIsNotNone(rows[0][3])
        more = [services.notifications_send_test()["seq"] for _ in range(60)]
        services.notifications_list(after_seq=0)
        self.assertEqual(self.sql("SELECT last_seq FROM notification_reads ORDER BY id DESC LIMIT 1")[0][0],
                         ([seq] + more)[49])
        count = self.sql("SELECT count(*) FROM notification_reads")[0][0]
        for args in ({"limit": 0}, {"after_seq": -1}, {"after_seq": "1"}):
            with self.assertRaises(ValueError):
                services.notifications_list(**args)
        self.assertEqual(self.sql("SELECT count(*) FROM notification_reads")[0][0], count)
        for index in range(201):
            services.notifications_list(after_seq=index)
        self.assertEqual(self.sql("SELECT count(*) FROM notification_reads")[0][0], 200)
        total = len(self.notes())
        reads = services.notifications_reads()["reads"]
        self.assertEqual(len(self.notes()), total)  # 記録を見るだけでは知らせを作らない
        self.assertEqual([r["after_seq"] for r in reads], list(range(200, 180, -1)))
        self.assertEqual(reads[0]["agent_name"], "muse")
        self.assertEqual(set(reads[0]), {"agent_name", "read_at", "after_seq", "last_seq"})
        self.assertEqual(services.notifications_send_test()["reads"], reads)

    # T15
    def test_scopes(self):
        self.propose(self.doc("定例"), "k", "見積")
        self.fail(timedelta(0))
        cases = [((), False, False), (("tasks:read",), True, False),
                 (("ingestion:write",), False, True), (("tasks:read", "ingestion:write"), True, True)]
        for scopes, can_list, can_test in cases:
            with self.subTest(scopes=scopes):
                self.as_agent(*scopes)
                before = self.snapshot()
                if can_list:
                    services.notifications_list()
                else:
                    with self.assertRaises(PermissionError):
                        services.notifications_list()
                    self.assertEqual(self.snapshot(), before)
                before = self.snapshot()
                if can_test:
                    services.notifications_reads()
                    self.assertEqual(self.snapshot(), before)
                    services.notifications_send_test()
                else:
                    for call in (services.notifications_reads, services.notifications_send_test):
                        with self.assertRaises(PermissionError):
                            call()
                    self.assertEqual(self.snapshot(), before)

    # T16
    def test_send_test(self):
        self.propose(self.doc("定例"), "k", "見積")
        self.fail(timedelta(0))
        self.collect(48 * H + S)
        self.assertEqual(self.flags(), (True, True))
        self.propose(self.doc("別の定例"), "k", "発注")
        self.fail(49 * H, reason="codex_timeout")
        self.sql("DELETE FROM notifications")
        state, events = self.state(), self.sql("SELECT * FROM candidate_events")
        result = services.notifications_send_test()
        notes = self.notes()
        self.assertEqual([(n[0], n[1]) for n in notes], [(result["seq"], "test")])
        self.assertEqual(notes[0][2].splitlines()[0], f"テスト通知 {result['seq']}")
        created_at = self.sql("SELECT created_at FROM notifications WHERE seq = %s", (result["seq"],))[0][0]
        self.assertEqual(notes[0][2].splitlines()[1], f"作成：{jst(created_at)}")
        self.assertEqual(self.state(), state)
        self.assertEqual(self.sql("SELECT * FROM candidate_events"), events)

    # ------------------------------------------------------- 途中の失敗・同時

    def prepare_pending(self):
        self.propose(self.doc("定例"), "k", "見積")
        self.fail(timedelta(0))

    # T17
    def test_collect_atomic(self):
        def after(name):
            original = getattr(services, name)

            def wrapper(*args, **kwargs):
                original(*args, **kwargs)
                raise RuntimeError("injected")
            return wrapper

        self.prepare_pending()
        before = self.snapshot()
        for name in ("_insert_notification", "_mark_events", "_save_notify_state"):
            with self.subTest(step=name):
                with patch.object(services, name, after(name)), self.assertRaises(RuntimeError):
                    self.collect()
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.notes(), [])
                self.assertTrue(all(e[2] is None for e in self.events()))
        self.collect()
        self.assertEqual(sorted(self.kinds()), ["candidates", "run_problem"])
        self.assertEqual(self.collect(), [])
        self.assertEqual(len(self.notes()), 2)

    # T18
    def test_propose_atomic(self):
        doc = self.doc("定例")
        with patch.object(services, "_record_candidate_event", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.propose(doc, "k", "見積")
        self.assertEqual(self.sql("SELECT count(*) FROM task_candidates")[0][0], 0)
        self.assertEqual(self.events(), [])
        self.propose(doc, "k", "見積")
        self.assertEqual(self.sql("SELECT count(*) FROM task_candidates")[0][0], 1)
        self.assertEqual(len(self.events()), 1)

        other = self.doc("別の定例")
        self.propose(other, "k", "見積", day=1)
        columns = "SELECT revision, source_revision, proposed_changes, latest_source FROM task_candidates"
        before = self.sql(columns + " WHERE document_id = %s", (other,))
        with patch.object(services, "_record_candidate_event", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.propose(other, "k", "再見積", day=2)
        self.assertEqual(self.sql(columns + " WHERE document_id = %s", (other,)), before)
        self.assertEqual(len(self.events("changed")), 0)
        self.propose(other, "k", "再見積", day=2)
        self.assertEqual(len(self.events("changed")), 1)

    def report_body(self, run_id):
        return {"run_id": run_id, "source": "meeting-minutes", "outcome": "failure", "stage": 5,
                "reason_code": "publish_failed", "error_type": "TimeoutError", "attempts": 0,
                "finished_at": "2029-12-31T09:00:00+09:00"}

    # T19
    def test_report_with_collect(self):
        run_id = str(uuid4())
        seen = {}

        def failing(**kwargs):
            seen["kwargs"] = kwargs
            seen["visible"] = self.sql("SELECT count(*) FROM ingestion_runs WHERE run_id = %s",
                                       (run_id,))[0][0]
            raise RuntimeError("injected")

        started = time.monotonic()
        with patch.object(services, "notifications_collect", failing):
            self.assertEqual(services.ingestion_report_run(**self.report_body(run_id)), {"id": run_id})
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(seen, {"kwargs": {"lock_wait_seconds": 5}, "visible": 1})
        self.assertEqual(self.notes(), [])
        self.collect()
        self.assertEqual(self.kinds(), ["run_problem"])
        self.reset()

        locker = psycopg.connect(self.url)
        self.addCleanup(locker.close)
        locker.execute("LOCK TABLE notifications IN ACCESS EXCLUSIVE MODE")
        run_id = str(uuid4())
        started = time.monotonic()
        self.assertEqual(services.ingestion_report_run(**self.report_body(run_id)), {"id": run_id})
        self.assertLess(time.monotonic() - started, 10)
        locker.rollback()
        self.assertEqual(self.sql("SELECT count(*) FROM ingestion_runs WHERE run_id = %s", (run_id,))[0][0], 1)
        self.assertEqual(self.notes(), [])
        self.sql("UPDATE ingestion_runs SET received_at = %s", (BASE,))
        self.collect()
        self.assertEqual(self.kinds(), ["run_problem"])
        self.assertIn("理由：publish_failed", self.notes()[0][2])

    # T20
    def test_flow(self):
        doc = self.doc("定例")
        self.propose(doc, "k1", "見積")
        services.ingestion_report_run(**dict(self.report_body(str(uuid4())), outcome="success",
                                             stage=None, reason_code=None, error_type=None))
        listed = services.notifications_list()["notifications"]
        self.assertEqual([r["kind"] for r in listed], ["candidates"])
        self.assertEqual(services.notifications_collect(from_worker=True), [])

        self.propose(doc, "k2", "発注")
        self.sql("UPDATE candidate_events SET created_at = %s WHERE notification_seq IS NULL",
                 (BASE - timedelta(minutes=10),))
        self.assertEqual(self.collect(timedelta(minutes=19, seconds=59), worker=True), [])
        self.assertEqual(len(self.collect(timedelta(minutes=20), worker=True)), 1)
        self.assertIn("・発注", self.notes()[-1][2])
        self.collect(48 * H + S, worker=True)
        self.assertEqual(self.kinds(), ["candidates", "candidates", "run_stale"])

    # K1
    def test_concurrent_collect(self):
        self.propose(self.doc("会議A"), "a", "案A")
        self.propose(self.doc("会議B"), "b", "案B")
        self.sql("UPDATE candidate_events SET created_at = %s", (BASE - H,))
        reached, release = threading.Event(), threading.Event()
        original = services._save_notify_state
        holder = {}

        def slow(*args, **kwargs):
            original(*args, **kwargs)
            if threading.current_thread().name == "A":
                reached.set()
                release.wait(20)

        def work(name):
            try:  # A は報告の後のまとめ、B はワーカーのまとめ
                self.collect(worker=name == "B")
            except Exception as exc:  # テストの結果として後で見る
                holder[name] = exc

        with patch.object(services, "_save_notify_state", slow):
            a = threading.Thread(target=work, args=("A",), name="A")
            a.start()
            self.assertTrue(reached.wait(20))
            b = threading.Thread(target=work, args=("B",), name="B")
            b.start()
            self.assertTrue(self.wait_for_lock_waiter())
            release.set()
            a.join(20)
            b.join(20)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(holder, {})
        text = "\n".join(n[2] for n in self.notes())
        self.assertEqual(text.count("・案A"), 1)
        self.assertEqual(text.count("・案B"), 1)

    def wait_for_lock_waiter(self):
        for _ in range(100):
            waiting = self.sql("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                               " WHERE NOT l.granted AND c.relname = 'notifications'"
                               " AND c.relnamespace = (SELECT oid FROM pg_namespace"
                               "  WHERE nspname = current_schema())")[0][0]
            if waiting:
                return True
            time.sleep(0.05)
        return False

    # K2
    def test_concurrent_read(self):
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                self.sql("DELETE FROM notifications")
                self.propose(self.doc("会議" + str(rollback)), "k", "案")
                first = services.notifications_send_test()["seq"]
                reached, release = threading.Event(), threading.Event()
                original = services._save_notify_state
                errors = {}

                def slow(*args, **kwargs):
                    original(*args, **kwargs)
                    if threading.current_thread().name == "A":
                        reached.set()
                        release.wait(20)
                        if rollback:
                            raise RuntimeError("rollback")

                def collect_a():
                    try:
                        self.collect()
                    except RuntimeError as exc:
                        errors["A"] = exc

                with patch.object(services, "_save_notify_state", slow):
                    a = threading.Thread(target=collect_a, name="A")
                    a.start()
                    self.assertTrue(reached.wait(20))
                    b = threading.Thread(target=self.send_test_as_agent, name="B")
                    b.start()
                    self.assertTrue(self.wait_for_lock_waiter())
                    early = services.notifications_list(after_seq=0)["notifications"]
                    release.set()
                    a.join(20)
                    b.join(20)
                seen = [r["seq"] for r in early]
                self.assertEqual(seen, [first])
                later = services.notifications_list(after_seq=seen[-1])["notifications"]
                seen += [r["seq"] for r in later]
                self.assertEqual(seen, [n[0] for n in self.notes()])
                self.assertEqual(len(seen), len(set(seen)))
                self.assertEqual(len(seen), 2 if rollback else 3)
                self.assertEqual(bool(errors), rollback)

    def send_test_as_agent(self):
        auth.set_current_agent({"name": "test", "scopes": ["ingestion:write"]})
        services.notifications_send_test()

    # K3
    def test_problem_then_success_in_one_collect(self):
        self.fail(timedelta(0))
        self.add_run(at=S)
        self.collect(S)
        self.assertEqual(self.kinds(), ["run_problem", "run_recovered"])

    # K4
    def test_long_failure_sequence(self):
        self.add_run(at=-S)
        expected = {0 * H: "run_problem", 24 * H + S: "run_reminder", 48 * H + S: "run_stale",
                    72 * H + S: None, 96 * H + 3 * S: "run_reminder"}
        for offset, kind in expected.items():
            with self.subTest(offset=offset):
                self.fail(offset)
                created = self.collect(offset)
                kinds = [n[1] for n in self.notes() if n[0] in created]
                self.assertEqual(kinds, [kind] if kind else [])
        both = [f"・問題：最初の日時 {jst(BASE)}、続いた回数 5回",
                f"・停止：始まった日時 {jst(BASE + 48 * H + S)}、最後の成功 {jst(BASE - S)}、"
                f"その後に受けた報告 5回"]
        reminder = self.notes("run_reminder")[-1][2]
        for line in both:
            self.assertIn(line, reminder)
        self.add_run(at=97 * H)
        created = self.collect(97 * H)
        self.assertEqual([n[1] for n in self.notes() if n[0] in created], ["run_recovered"])
        for line in both:
            self.assertIn(line, self.notes()[-1][2])
        self.assertEqual(self.flags(), (False, False))

    # K5
    def test_success_while_collect_failing(self):
        self.fail(timedelta(0))
        with patch.object(services, "_save_notify_state", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.collect()
        self.add_run(at=H)
        self.collect(H)
        self.assertEqual(self.kinds(), ["run_problem", "run_recovered"])
        self.assertEqual(self.collect(H), [])

    # ------------------------------------------------------------- 導入

    # T21
    def test_migration(self):
        before = [m for m in MIGRATIONS if m.name < "0011"]
        url = self.make_schema(before)
        with patch.dict(os.environ, DATABASE_URL=url):
            doc = services.documents_ingest("移行前の会議", "https://docs.google.com/old")["id"]
            self.sql("INSERT INTO task_candidates (document_id, item_key, title, proposed_changes)"
                     " VALUES (%s, 'old', '古い案', '{\"title\": \"古い案の変更\"}'::jsonb)",
                     (doc,), url=url)
            self.sql("INSERT INTO ingestion_runs (run_id, source, outcome, stage, reason_code,"
                     " attempts, finished_at, received_at) VALUES"
                     " (%s, 'meeting-minutes', 'success', NULL, NULL, 1, now(), now() - interval '10 days'),"
                     " (%s, 'meeting-minutes', 'failure', 3, 'codex_failed', 3, now(), now())",
                     (str(uuid4()), str(uuid4())), url=url)
            self.sql(MIGRATION_0011.read_text(), url=url)
            self.assertEqual(services.notifications_collect(), [])
            self.assertEqual(services.notifications_collect(from_worker=True), [])
            self.assertEqual(self.sql("SELECT count(*) FROM notifications", url=url)[0][0], 0)
            self.propose(doc, "new", "新しい案")
            self.sql("INSERT INTO ingestion_runs (run_id, source, outcome, stage, reason_code,"
                     " attempts, finished_at) VALUES (%s, 'meeting-minutes', 'failure', 3,"
                     " 'codex_timeout', 3, now())", (str(uuid4()),), url=url)
            services.notifications_collect()
            kinds = [r[0] for r in self.sql("SELECT kind FROM notifications ORDER BY seq", url=url)]
            self.assertEqual(sorted(kinds), ["candidates", "run_problem"])
            message = self.sql("SELECT message FROM notifications WHERE kind = 'candidates'", url=url)[0][0]
            self.assertIn("・新しい案", message)
            self.assertNotIn("古い案", message)

            self.sql("UPDATE notification_state SET last_run_seq = 999, problem_count = 42", url=url)
            row = self.sql("SELECT * FROM notification_state", url=url)
            self.sql(MIGRATION_0011.read_text(), url=url)
            self.assertEqual(self.sql("SELECT * FROM notification_state", url=url), row)

        broken = self.make_schema(before)
        text = MIGRATION_0011.read_text()
        self.assertIn("BEGIN;", text)
        cut = text.rindex("COMMIT;")
        with psycopg.connect(broken, autocommit=True) as conn, self.assertRaises(psycopg.Error):
            conn.execute(text[:cut] + "SELECT 1/0;\n" + text[cut:])
        for table in ("candidate_events", "notifications", "notification_state", "notification_reads"):
            self.assertIsNone(self.sql("SELECT to_regclass(%s)", (table,), url=broken)[0][0])

    # T23
    def test_mcp_tools(self):
        async def tools():
            return {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
        listed = asyncio.run(tools())
        props = listed["notifications.list"].inputSchema["properties"]
        self.assertEqual(set(props), {"after_seq", "limit"})
        self.assertEqual((props["after_seq"]["default"], props["limit"]["default"]), (0, 50))
        self.assertEqual(listed["notifications.send_test"].inputSchema.get("properties", {}), {})
        doc_text = (ROOT / "docs/mcp-tools.md").read_text()
        self.assertRegex(doc_text, r"\| notifications\.list \|[^\n]*after_seq[^\n]*50[^\n]*\| tasks:read \|")
        self.assertRegex(doc_text, r"\| notifications\.send_test \|[^\n]*\| ingestion:write \|")
        self.assertRegex(doc_text, r"\| notifications\.reads \|[^\n]*\| ingestion:write \|")
        self.assertEqual(listed["notifications.reads"].inputSchema.get("properties", {}), {})

        doc = self.doc("定例")
        call_tool("candidates.propose", {"document_id": doc, "item_key": "k", "title": "見積"})
        call_tool("ingestion.report_run", dict(self.report_body(str(uuid4())), outcome="success",
                                                stage=None, reason_code=None, error_type=None))
        first = call_tool("notifications.list", {"after_seq": 0})
        self.assertEqual([r["kind"] for r in first["notifications"]], ["candidates"])
        last = first["notifications"][-1]["seq"]
        self.assertEqual(call_tool("notifications.list", {"after_seq": last})["notifications"], [])
        self.assertEqual(call_tool("notifications.send_test", {})["seq"], last + 1)
        self.assertEqual(call_tool("notifications.reads", {})["reads"][0]["after_seq"], last)
        for args in ({"after_seq": True}, {"after_seq": 1.5}, {"after_seq": "1"},
                     {"limit": True}, {"limit": 2.0}, {"limit": "5"}, {"limit": 0}):
            with self.subTest(args=args), self.assertRaises(Exception):
                call_tool("notifications.list", args)
        self.as_agent("ingestion:write")
        with self.assertRaisesRegex(Exception, "missing scope: tasks:read"):
            call_tool("notifications.list", {"after_seq": 0})
        self.as_agent("tasks:read")
        with self.assertRaisesRegex(Exception, "missing scope: ingestion:write"):
            call_tool("notifications.send_test", {})
        self.assertEqual(len(self.notes()), 2)


class DeployOrderTest(unittest.TestCase):
    """配備は、アプリとワーカーを止めてから移行する（移行の後に古いアプリが案を受けると出来事が残らないため）。"""

    def test_app_and_worker_stop_before_migrations(self):
        lines = (ROOT / "scripts/deploy_main.sh").read_text().splitlines()
        build = lines.index("docker compose build app worker uriage")
        stop = lines.index("docker compose stop app worker")
        migrate = lines.index("bash scripts/apply_migrations.sh")
        start = lines.index("docker compose up -d --no-deps app worker uriage")
        self.assertLess(build, stop)  # 止まっている間にイメージを作らない
        self.assertEqual(migrate, stop + 1)
        self.assertLess(migrate, start)
        update = (ROOT / "docs/deploy.md").read_text().split("## 更新", 1)[1]
        self.assertLess(update.index("docker compose stop app worker"),
                        update.index("bash scripts/apply_migrations.sh"))
        # 手動の手順も、どこかで失敗したら先へ進まない（止まらないまま移行しない）
        block = update.split("```bash\n", 1)[1].split("```", 1)[0].strip().splitlines()
        self.assertTrue(all(line.endswith(" &&") for line in block[:-1]), block)
        self.assertNotIn("&&", block[-1])


class WorkerLoopTest(unittest.TestCase):
    """T22：ワーカーの各回でまとめる（DB を使わない）。"""

    def run_loop(self, fetch_error=None, collect_error=None):
        from workers import runner

        calls = []

        class Stop(Exception):
            pass

        def fetch(argv):
            calls.append("fetch")
            if fetch_error:
                raise fetch_error
            return 0

        def collect(**kwargs):
            calls.append(("collect", kwargs.get("from_worker"), auth._current_agent.get()))
            if collect_error:
                raise collect_error
            return []

        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise Stop()

        with patch.object(runner.feed_fetch, "main", fetch), \
                patch.object(runner.services, "notifications_collect", collect), \
                patch.object(runner.time, "sleep", sleep), self.assertRaises(Stop):
            runner.main()
        return calls

    def test_worker_loop_with_real_fetch(self):
        """本物の feed_fetch.main を通し、取得の間だけ権限があり、まとめの時には無いことを確かめる。"""
        from workers import feed_fetch, runner

        seen = []

        class Stop(Exception):
            pass

        def run_source(source, now):
            seen.append(("fetch", auth._current_agent.get()))
            if len(seen) == 1:
                raise RuntimeError("one source failed")
            return {"source": source["key"], "fetched": 0, "selected": 0, "created": 0, "duplicates": 0}

        def collect(**kwargs):
            seen.append(("collect", auth._current_agent.get()))
            return []

        def sleep(seconds):
            if sum(1 for item in seen if item[0] == "collect") == 2:
                raise Stop()

        with patch.object(feed_fetch, "run_source", run_source), \
                patch.object(runner.services, "notifications_collect", collect), \
                patch.object(runner.time, "sleep", sleep), self.assertRaises(Stop):
            runner.main()
        fetches = [agent for kind, agent in seen if kind == "fetch"]
        self.assertTrue(fetches)
        self.assertTrue(all(agent == feed_fetch.WORKER_AGENT for agent in fetches))
        self.assertEqual([agent for kind, agent in seen if kind == "collect"], [None, None])

    def test_worker_loop(self):
        expected = ["fetch", ("collect", True, None)] * 2
        self.assertEqual(self.run_loop(), expected)
        self.assertEqual(self.run_loop(fetch_error=RuntimeError("fetch")), expected)
        self.assertEqual(self.run_loop(collect_error=RuntimeError("collect")), expected)


if __name__ == "__main__":
    unittest.main()
