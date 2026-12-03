"""隔離したPostgreSQLで世代管理・待ち受け・候補保持を検証する。"""
import os
import time
from threading import Event
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.sql import Identifier, SQL

from app import project_repositories as projects
from scripts import sync_project_repositories as worker

URL = os.environ.get("MINUTES_TEST_DATABASE_URL")
MIGRATION = Path(__file__).resolve().parents[1] / "db/migrations/0009_repository_sync.sql"


@unittest.skipUnless(URL, "MINUTES_TEST_DATABASE_URL で検証用DBを指定")
class SyncTest(unittest.TestCase):
    def setUp(self):
        schema = "sync_test_" + uuid4().hex
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        self.addCleanup(self.drop, schema)
        url = make_conninfo(URL, options="-csearch_path=" + schema)
        self.enterContext(patch.dict(os.environ, DATABASE_URL=url))
        with psycopg.connect(url) as conn:
            conn.execute(MIGRATION.read_text())
        app = FastAPI()
        app.include_router(projects.router)
        app.dependency_overrides[projects.require_sync_key] = lambda: None
        self.client = self.enterContext(TestClient(app))
        self.base = "/projects/repositories"

    def drop(self, schema):
        with psycopg.connect(URL) as conn:
            conn.execute(SQL("DROP SCHEMA {} CASCADE").format(Identifier(schema)))

    def wait(self):
        return self.client.post(self.base + "/sync/wait").raise_for_status().json()["generation"]

    def submit(self, generation, repositories):
        return self.client.post(self.base + "/sync/result", json={
            "generation": generation, "repositories": repositories,
        }).raise_for_status().json()["applied"]

    def request(self):
        return self.client.post(self.base + "/refresh", headers={
            "X-Requested-With": "fetch",
        }).raise_for_status().json()["requested"]

    def test_generation_and_snapshot_recovery(self):
        old = [{"id": 1, "name": "owner/old"}]
        self.assertEqual(self.request(), self.request())
        first = self.wait()
        self.assertEqual(self.request(), first + 1)
        self.assertTrue(self.submit(first, old))
        next_gen = self.wait()
        self.assertFalse(self.submit(first, []))
        self.assertTrue(self.submit(next_gen, None))
        self.assertTrue(projects.snapshot()["failed"])
        self.assertEqual(projects.load_repositories(), ["owner/old"])
        self.assertEqual(self.wait(), next_gen)
        self.assertTrue(self.submit(next_gen, [{"id": 1, "name": "owner/renamed"}]))
        with self.assertRaises(ValueError):
            projects.project_change("owner/old")
        self.request()
        last = self.wait()
        self.assertTrue(self.submit(last, []))
        self.assertFalse(self.submit(next_gen, old))
        state = projects.snapshot()
        self.assertEqual(state["repositories"], [])
        self.assertIsNotNone(state["synced_at"])
        self.assertEqual(state["completed"], state["requested"])

    def test_heartbeat_keeps_only_the_current_collection_online(self):
        generation = self.wait()
        with projects.db.connect() as conn:
            conn.execute("UPDATE project_repository_sync SET last_seen = now() - interval '2 minutes'")
        for current, online in ((generation - 1, False), (generation, True)):
            response = self.client.post(self.base + "/sync/heartbeat", params={"generation": current})
            self.assertEqual(response.status_code, 200)
            state = projects.snapshot()
            self.assertEqual(state["online"], online)
            self.assertLess(state["completed"], generation)

    def test_worker_reports_progress_before_publishing_slow_collection(self):
        heartbeat_received = Event()
        rows = [{"id": 1, "name": "owner/repo"}]

        def collect():
            if not heartbeat_received.wait(timeout=3):
                self.fail("worker did not send a heartbeat")
            return rows

        class Hub:
            def post(inner, path, **kwargs):
                reply = self.client.post(self.base + "/" + path, **kwargs)
                if path == "sync/heartbeat" and reply.is_success:
                    heartbeat_received.set()
                return reply

        with patch.object(worker, "HEARTBEAT_SECONDS", .02), patch.object(worker, "collect", collect):
            self.assertTrue(worker.synchronize(Hub(), force=True))
        self.assertEqual(projects.snapshot()["repositories"], rows)

    def test_idle_poll_wakes_for_button(self):
        self.assertTrue(self.submit(self.wait(), []))
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(self.wait)
            time.sleep(.25)
            self.assertFalse(waiting.done())
            generation = self.request()
            self.assertEqual(waiting.result(timeout=5), generation)
