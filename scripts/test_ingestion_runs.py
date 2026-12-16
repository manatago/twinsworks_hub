"""議事メモの実行結果の報告（ingestion_runs）を隔離 PostgreSQL スキーマで検証する。"""

import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.sql import Identifier, SQL

from app import auth, mcp_server, services

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("MINUTES_TEST_DATABASE_URL")
MIGRATION = ROOT / "db/migrations/0010_ingestion_runs.sql"


def payload(outcome="success", stage=None, reason=None, error=None, attempts=1, run_id=None):
    return {"run_id": run_id or str(uuid4()), "source": "meeting-minutes", "outcome": outcome,
            "stage": stage, "reason_code": reason, "error_type": error, "attempts": attempts,
            "finished_at": "2026-12-16T09:00:00+09:00"}


@unittest.skipUnless(URL, "MINUTES_TEST_DATABASE_URL で検証用 DB を指定")
class IngestionRunsTest(unittest.TestCase):
    def setUp(self):
        schema = "runs_test_" + uuid4().hex
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        self.addCleanup(self.drop_schema, schema)
        self.url = make_conninfo(URL, options="-csearch_path=" + schema)
        env = patch.dict(os.environ, DATABASE_URL=self.url)
        env.start()
        self.addCleanup(env.stop)
        with psycopg.connect(self.url) as conn:
            for migration in sorted((ROOT / "db/migrations").glob("*.sql")):
                conn.execute(migration.read_text())
        self.as_agent("ingestion:write", "tasks:read")

    def as_agent(self, *scopes):
        token = auth.set_current_agent({"name": "test", "scopes": list(scopes)})
        self.addCleanup(auth.reset_current_agent, token)

    def drop_schema(self, schema):
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("DROP SCHEMA {} CASCADE").format(Identifier(schema)))

    def count(self):
        with psycopg.connect(self.url) as conn:
            return conn.execute("SELECT count(*) FROM ingestion_runs").fetchone()[0]

    def report(self, **kw):
        return services.ingestion_report_run(**payload(**kw))

    # T11
    def test_status_tracks_failures_until_success(self):
        status = services.ingestion_run_status("meeting-minutes")
        self.assertIsNone(status["last_report"])
        self.assertIsNone(status["last_success_at"])
        self.assertIsNone(status["failing_since"])
        self.assertEqual(status["consecutive_failures"], 0)

        self.report()
        first = services.ingestion_run_status("meeting-minutes")
        self.assertEqual(first["consecutive_failures"], 0)
        self.assertIsNotNone(first["last_success_at"])
        self.assertIsNone(first["failing_since"])

        self.report(outcome="failure", stage=4, reason="listing_incomplete", error="RuntimeError", attempts=3)
        failed = services.ingestion_run_status("meeting-minutes")
        self.assertEqual(failed["consecutive_failures"], 1)
        self.assertEqual(failed["last_success_at"], first["last_success_at"])
        self.assertEqual(failed["last_report"]["reason_code"], "listing_incomplete")
        self.assertEqual(failed["failing_since"], failed["last_report"]["received_at"])

        self.report(outcome="partial", stage=4, reason="unprocessed_documents", attempts=3)
        partial = services.ingestion_run_status("meeting-minutes")
        self.assertEqual(partial["consecutive_failures"], 2)
        self.assertEqual(partial["failing_since"], failed["failing_since"])
        self.assertEqual(partial["last_report"]["outcome"], "partial")

        self.report(attempts=2)
        healed = services.ingestion_run_status("meeting-minutes")
        self.assertEqual(healed["consecutive_failures"], 0)
        self.assertIsNone(healed["failing_since"])
        self.assertEqual(healed["last_success_at"], healed["last_report"]["received_at"])
        for key in ("run_id", "outcome", "stage", "reason_code", "error_type", "attempts",
                    "finished_at", "received_at"):
            self.assertIn(key, healed["last_report"])

    # T11
    def test_runs_list_pages_by_seq_without_gaps(self):
        ids = [self.report(outcome="failure", stage=3, reason="codex_failed",
                           error="CalledProcessError", attempts=3)["id"] for _ in range(5)]
        seen, after = [], 0
        while True:
            page = services.ingestion_runs_list("meeting-minutes", after_seq=after, limit=2)
            seen += [row["run_id"] for row in page]
            if len(page) < 2:
                break
            self.assertLess(page[0]["seq"], page[1]["seq"])
            after = page[-1]["seq"]
        self.assertEqual(seen, ids)
        last = services.ingestion_runs_list("meeting-minutes", limit=500)[-1]["seq"]
        self.assertEqual(services.ingestion_runs_list("meeting-minutes", after_seq=last), [])
        for bad in (0, 501):
            with self.assertRaises(ValueError):
                services.ingestion_runs_list("meeting-minutes", limit=bad)

    # T12
    def test_invalid_reports_are_rejected(self):
        bad = [
            payload(run_id="not-a-uuid"),
            dict(payload(), source="other"),
            dict(payload(), outcome="done"),
            payload(stage=4, reason="listing_incomplete"),
            payload(reason="listing_incomplete"),
            payload(outcome="failure", reason="codex_failed"),
            payload(outcome="failure", stage=3),
            payload(outcome="partial", reason="unprocessed_documents"),
            payload(outcome="failure", stage=6, reason="codex_failed"),
            payload(outcome="failure", stage=0, reason="codex_failed"),
            payload(attempts=4),
            payload(attempts=-1),
            payload(outcome="partial", stage=4, reason="unprocessed_documents", error="ValueError"),
            payload(outcome="failure", stage=3, reason="listing_incomplete"),
            payload(outcome="failure", stage=4, reason="会議の内容"),
            payload(outcome="partial", stage=3, reason="unprocessed_documents"),
            payload(outcome="partial", stage=4, reason="invalid_json"),
            payload(outcome="failure", stage=4, reason="invalid_json", error="会議の内容を含む例外"),
            dict(payload(), finished_at="2026-12-16T09:00:00"),
            dict(payload(), finished_at="yesterday"),
            dict(payload(), finished_at="0001-01-01T00:00:00+09:00"),
            dict(payload(), finished_at="2000-01-01T08:59:59+09:00"),
        ]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(ValueError):
                services.ingestion_report_run(**args)
        self.assertEqual(self.count(), 0)
        services.ingestion_report_run(**dict(payload(), finished_at="2000-01-01T09:00:00+09:00"))
        self.assertEqual(self.count(), 1)

    # T13
    def test_scopes_are_enforced_separately(self):
        self.as_agent("tasks:read")
        with self.assertRaises(PermissionError):
            self.report()
        self.assertEqual(self.count(), 0)
        services.ingestion_run_status("meeting-minutes")
        services.ingestion_runs_list("meeting-minutes")
        self.as_agent("ingestion:write")
        self.report()
        self.assertEqual(self.count(), 1)
        with self.assertRaises(PermissionError):
            services.ingestion_run_status("meeting-minutes")
        with self.assertRaises(PermissionError):
            services.ingestion_runs_list("meeting-minutes")

    # T14
    def test_migration_can_be_applied_again(self):
        self.report()
        with psycopg.connect(self.url) as conn:
            conn.execute(MIGRATION.read_text())
        self.assertEqual(self.count(), 1)
        with self.assertRaises(ValueError):
            services.ingestion_report_run(**dict(payload(), outcome="done"))
        with psycopg.connect(self.url) as conn, self.assertRaises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO ingestion_runs (run_id, source, outcome, attempts, finished_at)"
                         " VALUES (%s, 'meeting-minutes', 'failure', 1, now())", (str(uuid4()),))

    # T19
    def test_mcp_round_trip_and_idempotent_report(self):
        body = payload(outcome="failure", stage=5, reason="publish_failed", error="TimeoutError", attempts=1)

        async def call(name, args):
            return await mcp_server.mcp.call_tool(name, args)

        def structured(result):
            if isinstance(result, tuple):
                result = result[1]
            if isinstance(result, dict) and set(result) == {"result"}:
                result = result["result"]
            if isinstance(result, list) and result and hasattr(result[0], "text"):
                result = json.loads(result[0].text)
            return result

        first = structured(asyncio.run(call("ingestion.report_run", body)))
        second = structured(asyncio.run(call("ingestion.report_run", body)))
        self.assertEqual(first, {"id": body["run_id"]})
        self.assertEqual(second, first)
        self.assertEqual(self.count(), 1)
        status = structured(asyncio.run(call("ingestion.run_status", {"source": "meeting-minutes"})))
        self.assertEqual(status["last_report"]["run_id"], body["run_id"])
        listed = structured(asyncio.run(call("ingestion.runs_list", {"source": "meeting-minutes"})))
        self.assertEqual([row["run_id"] for row in listed], [body["run_id"]])
        json.dumps(status)

    # T20
    def test_status_dates_for_staleness_check(self):
        self.report(outcome="failure", stage=1, reason="config_invalid", error="ValueError", attempts=0)
        status = services.ingestion_run_status("meeting-minutes")
        self.assertIsNone(status["last_success_at"])
        self.assertEqual(status["consecutive_failures"], 1)
        with psycopg.connect(self.url) as conn:
            conn.execute("UPDATE ingestion_runs SET received_at = now() - interval '48 hours'")
        self.report()
        status = services.ingestion_run_status("meeting-minutes")
        self.assertEqual(status["consecutive_failures"], 0)
        for offset in ("47 hours 59 minutes 59 seconds", "48 hours", "48 hours 1 second"):
            with self.subTest(offset=offset), psycopg.connect(self.url) as conn:
                expected = conn.execute(
                    "UPDATE ingestion_runs SET received_at = now() - %s::interval"
                    " WHERE outcome = 'success' RETURNING received_at", (offset,)).fetchone()[0]
                conn.commit()
                status = services.ingestion_run_status("meeting-minutes")
                self.assertEqual(datetime.fromisoformat(status["last_success_at"]), expected)


if __name__ == "__main__":
    unittest.main()
