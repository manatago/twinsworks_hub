"""隔離した状態ディレクトリと模擬 MCP 応答で復旧経路を検証する。"""
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import review_meeting_minutes as minutes


class ReportedTest(unittest.TestCase):
    """実行結果の報告と抽出前の確認を差し替え、報告の内容を self.report で確かめる。"""

    def setUp(self):
        self.report_patcher = patch.object(minutes, "report_run", create=True)
        self.report = self.report_patcher.start()
        self.addCleanup(self.report_patcher.stop)
        self.preflight_patcher = patch.object(minutes, "preflight", create=True)
        self.preflight = self.preflight_patcher.start()
        self.addCleanup(self.preflight_patcher.stop)

    def reported(self):
        self.assertEqual(self.report.call_count, 1)
        return self.report.call_args.args[0]


class MinutesTest(ReportedTest):
    def test_explicit_fields_and_drive_revision_are_published(self):
        item = {"item_key": "prepare", "title": "準備", "description": "担当と期限の根拠",
                "owner_name": "新谷昌彦", "due_date": "2026-12-04"}
        doc = {"id": "drive-id", "title": "議事録", "modified_time": "2026-12-02T00:00:00Z",
               "items": [item]}
        with patch.object(minutes, "call_tool", return_value="id") as mcp:
            minutes.validate_documents([doc])
            minutes.publish([doc], version=2)
            self.assertEqual(mcp.call_args.args, ("candidates.propose", dict(item, document_id="id",
                                  source_revision=doc["modified_time"])))
            doc["items"] = [{"item_key": "old", "title": "旧形式", "description": "旧記録"}]
            minutes.publish([doc], version=1)
            self.assertEqual(mcp.call_args.args[1], dict(doc["items"][0], document_id="id"))

    def test_reject_unstructured_or_impossible_fields(self):
        for field, bad in [("due_date", "2026-02-31"), ("due_date", "20261201"),
                           ("due_date", "火曜日"), ("owner_name", ["新谷", "田子森"])]:
            item = {"item_key": "k", "title": "t", "description": "d", field: bad}
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                minutes.validate_documents([{"id": "drive", "title": "meeting", "items": [item]}])

    def test_resolve_meeting_fields_without_guessing_owner(self):
        with patch.object(sys, "path", [str(minutes.ROOT), *sys.path]):
            from app.minutes_fields import resolve_fields
        with sqlite3.connect(":memory:") as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                CREATE TABLE identities(id TEXT, name TEXT, status TEXT);
                CREATE TABLE identity_handles(identity_id TEXT, handle TEXT);
                INSERT INTO identities VALUES ('one','新谷','active'),
                    ('two','manatago（田子森）','active'),('old','廃止','inactive');
                INSERT INTO identity_handles VALUES ('two','湯山弘'),('two','共通名'),
                    ('one','共通名'),('old','無効');
            """)
            class Query:
                def execute(self, sql, args):
                    return conn.execute(sql.replace("%s", "?"), args)
            query = Query()
            fields = resolve_fields(query, "湯山弘", "2028-02-29")
            self.assertEqual(fields["owner_identity_id"], "two")
            self.assertEqual(fields["due_at"].isoformat(), "2028-02-29T00:00:00+09:00")
            for owner in ("manatago", "manatago（田子森）"):
                self.assertEqual(resolve_fields(query, owner), {"owner_identity_id": "two"})
            for owner in ("共通名", "無効", "未知", "新谷・湯山", None):
                self.assertEqual(resolve_fields(query, owner), {})
            with self.assertRaises(ValueError):
                resolve_fields(query, due_date="2027-02-29")

    def test_invalid_revision_does_not_poison_outbox_or_history(self):
        for version in (None, 1, 2):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                doc = {"id": "bad-revision", "modified_time": "2026-12-01T12:00:00",
                       "title": "会議", "items": []}
                result = {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "", "retry": [],
                          "has_changes": False}
                if version:
                    original = json.dumps(dict(result, sync_version=version))
                    (state / "outbox.json").write_text(original)
                def extract(prompt, output):
                    seen = json.loads(prompt[len(minutes.PROMPT):])["seen"]
                    self.assertEqual(doc["id"] in seen, version == 1)
                    output.write_text(json.dumps(result if version is None else dict(result, processed=[])))
                with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract),
                      patch.object(minutes, "call_tool", return_value="id") as mcp):
                    with self.assertRaises(RuntimeError) if version is None else nullcontext():
                        minutes.main()
                    if version is None:
                        retry = json.loads(next(state.glob("review-*.json")).read_text())["retry"]
                        self.assertTrue(any(doc["id"] in msg for msg in retry))
                    self.assertEqual(mcp.call_count, int(version == 1))
                    self.assertFalse((state / "outbox.json").exists())
                    if version == 2:
                        self.assertEqual(next(state.glob("invalid-outbox-*.json")).read_text(), original)
                        self.assertFalse(list(state.glob("review-*.json")))

    def test_legacy_outbox_replays_before_new_scan_with_unused_extra_fields(self):
        item = {"item_key": "old", "title": "準備", "description": "合意",
                "due_date": "未定", "owner_name": ["複数人"]}
        doc = {"id": "old", "title": "会議", "modified_time": "2026-12-01T12:00:00Z", "items": [item]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            saved = {"sync_version": 1, "processed": [doc], "review": "旧形式", "retry": []}
            (state / "outbox.json").write_text(json.dumps(saved))
            def extract(prompt, output):
                self.assertEqual(json.loads(prompt[len(minutes.PROMPT):])["seen"], {"old": doc["modified_time"]})
                output.write_text(json.dumps(dict(processed=[], review="", retry=[], has_changes=False, list_succeeded=True, listed_count=1)))
            with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", side_effect=extract) as scan,
                  patch.object(minutes, "call_tool", return_value="id") as mcp):
                minutes.main()
                scan.assert_called_once()
                self.assertEqual(mcp.call_args.args[1], dict(document_id="id", item_key="old", title="準備", description="合意"))
                self.assertFalse((state / "outbox.json").exists())

    def test_external_endpoint_rejected_before_key_read(self):
        with patch.dict(minutes.os.environ, MINUTES_MCP_URL="https://example.org/mcp",
                        MINUTES_MCP_KEY_FILE="/missing"):
            with self.assertRaises(ValueError):
                minutes.call_tool("documents.ingest", {})

    def test_redirect_rejected(self):
        with self.assertRaises(RuntimeError):
            minutes.RejectRedirect().redirect_request(None, None, 302, "", {}, "https://example.org")

    def test_bad_configuration_stops_before_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty"
            empty.write_text("  ")
            for key in (None, "", str(empty), str(empty.parent), str(empty.parent / "missing")):
                env = {"MINUTES_MCP_URL": "http://127.0.0.1/mcp"}
                if key is not None:
                    env["MINUTES_MCP_KEY_FILE"] = key
                with (self.subTest(key=key), patch.dict(minutes.os.environ, env, clear=True),
                      patch.object(minutes.subprocess, "run") as launch):
                    with self.assertRaises((ValueError, OSError)):
                        minutes.extract("test", Path(tmp) / "output")
                    launch.assert_not_called()

    def test_legacy_review_does_not_suppress_sync_and_change_only_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            doc = {"id": "legacy", "modified_time": "2026-12-01T12:00:00Z"}
            legacy = {"processed": [doc.copy()], "review": "legacy-only-review", "retry": []}
            (state / "review-20261201T000000Z.json").write_text(json.dumps(legacy))
            item = {"item_key": "prepare", "title": "準備", "description": "合意", "kind": "new"}
            doc.update(title="議事録", items=[item])
            result = {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "準備", "retry": [],
                      "has_changes": False}
            prompts = []

            def extract(prompt, output):
                prompts.append(json.loads(prompt[len(minutes.PROMPT):]))
                output.write_text(json.dumps(result))

            with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract),
                  patch.object(minutes, "call_tool", return_value="doc") as publish):
                minutes.main()
                self.assertEqual(prompts[0]["seen"], {})
                self.assertNotIn("legacy-only-review", prompts[0]["previous"])
                self.assertEqual(publish.call_count, 2)
                doc.update(modified_time="2026-12-02T12:00:00+09:00", items=[])
                result.update(has_changes=True, review="")
                with self.assertRaises(ValueError):
                    minutes.main()
                self.assertEqual(publish.call_count, 2)
                result["review"] = "既存項目の期限変更を確認"
                # A notification alone must not suppress the server-side proposal.
                with self.assertRaises(ValueError):
                    minutes.main()
                changed = dict(item, kind="changed", due_date="2026-12-04")
                doc["items"] = [changed, dict(changed, item_key="unexpected-key")]
                with self.assertRaises(RuntimeError):
                    minutes.main()
                self.assertEqual(publish.call_count, 2)
                self.assertIn("legacy", (state / "error.log").read_text())
                doc["items"] = [changed]
                minutes.main()
                self.assertEqual(prompts[-1]["seen"], {"legacy": "2026-12-01T12:00:00Z"})
                self.assertIn(result["review"], (state / "inbox.md").read_text())
                self.assertEqual(publish.call_count, 4)
                self.assertEqual(publish.call_args.args[1]["source_revision"], "2026-12-02T12:00:00+09:00")

    def run_once(self, state, result, published=None):
        def extract(prompt, output):
            output.write_text(json.dumps(result))
        calls = [] if published is None else published
        def tool(name, arguments):
            calls.append((name, arguments))
            return arguments.get("external_id", "doc")
        with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract),
              patch.object(minutes, "call_tool", side_effect=tool)):
            minutes.main()
        return calls

    def test_invalid_document_is_isolated_and_retried(self):
        good = {"id": "good", "title": "会議A", "modified_time": "2026-12-05T00:00:00Z",
                "items": [{"kind": "new", "item_key": "a", "title": "作業A", "description": "合意"}]}
        bad = {"id": "bad", "title": "会議B", "modified_time": "2026-12-08T00:00:00Z",
               "items": [{"kind": "new", "item_key": "b", "title": "作業B", "description": "合意",
                          "due_date": "火曜日"}]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [good, bad], "review": "候補",
                                          "retry": [], "has_changes": False})
            self.assertEqual([args.get("external_id") or args["item_key"] for _, args in calls], ["good", "a"])
            saved = json.loads(next(state.glob("review-*.json")).read_text())
            self.assertEqual([doc["id"] for doc in saved["processed"]], ["good"])
            self.assertTrue(any("bad" in msg for msg in saved["retry"]))
            self.assertIn("bad", saved["review"])
            self.assertIn("bad", (state / "error.log").read_text())
            self.assertTrue((state / "pending").exists())
            self.assertEqual(saved["excluded"], ["bad"])
            prompts = []
            fixed = dict(bad, items=[dict(bad["items"][0], due_date="2026-12-15")])
            def extract(prompt, output):
                prompts.append(json.loads(prompt[len(minutes.PROMPT):]))
                output.write_text(json.dumps({"list_succeeded": True, "listed_count": 1, "processed": [fixed], "review": "再抽出",
                                              "retry": [], "has_changes": False}))
            sent = []
            with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract),
                  patch.object(minutes, "call_tool", side_effect=lambda n, a: sent.append(a) or "doc")):
                minutes.main()
            self.assertEqual(prompts[0]["seen"], {"good": good["modified_time"]})
            self.assertEqual(prompts[0]["previous"], [])
            self.assertEqual([a.get("item_key") for a in sent], [None, "b"])
            self.assertFalse((state / "pending").exists())

    def test_document_with_mixed_items_is_held_entirely(self):
        doc = {"id": "mixed", "title": "会議", "modified_time": "2026-12-05T00:00:00Z",
               "items": [{"kind": "new", "item_key": "ok", "title": "正常", "description": "合意"},
                         {"kind": "new", "item_key": "ng", "title": "不備", "description": "合意",
                          "owner_name": ["二人"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                self.run_once(Path(tmp), {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "候補",
                                          "retry": [], "has_changes": False})
            self.assertEqual(self.reported()["reason_code"], "all_unprocessed")

    def test_all_documents_excluded_keeps_retry_pending_and_log(self):
        doc = {"id": "only", "title": "会議", "modified_time": "2026-12-05T00:00:00",
               "items": []}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            calls = []
            with self.assertRaises(RuntimeError):
                self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "",
                                      "retry": [], "has_changes": False}, calls)
            self.assertEqual(calls, [])
            self.assertEqual(self.reported()["outcome"], "failure")
            saved = json.loads(next(state.glob("review-*.json")).read_text())
            self.assertEqual(saved["processed"], [])
            self.assertTrue(any("only" in msg for msg in saved["retry"]))
            self.assertTrue((state / "pending").exists())
            self.assertIn("only", (state / "error.log").read_text())

    def test_exclusion_and_send_failure_resend_only_accepted(self):
        good = {"id": "good", "title": "会議A", "modified_time": "2026-12-05T00:00:00Z",
                "items": [{"kind": "new", "item_key": "a", "title": "作業A", "description": "合意"}]}
        bad = {"id": "bad", "title": "会議B", "modified_time": "2026-12-08T00:00:00Z",
               "items": [{"kind": "unknown", "item_key": "b", "title": "作業B", "description": "合意"}]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            good["items"].append({"kind": "new", "item_key": "a2", "title": "作業A2", "description": "合意"})
            first = []
            def flaky(name, args):
                first.append(args)
                if args.get("item_key") == "a2":
                    raise TimeoutError("途絶")
                return "doc"
            with self.assertRaises(TimeoutError):
                with (patch.object(minutes, "STATE", state),
                      patch.object(minutes, "extract", lambda prompt, output: output.write_text(json.dumps(
                          {"list_succeeded": True, "listed_count": 1, "processed": [good, bad], "review": "候補", "retry": [],
                           "has_changes": False}))),
                      patch.object(minutes, "call_tool", side_effect=flaky)):
                    minutes.main()
            self.assertEqual([a.get("external_id") or a["item_key"] for a in first], ["good", "a", "a2"])
            outbox = json.loads((state / "outbox.json").read_text())
            self.assertEqual([d["id"] for d in outbox["processed"]], ["good"])
            self.assertEqual(outbox["excluded"], ["bad"])
            self.assertFalse(list(state.glob("review-*.json")))
            sent = []
            with (patch.object(minutes, "STATE", state),
                  patch.object(minutes, "extract", lambda prompt, output: output.write_text(json.dumps(
                      {"list_succeeded": True, "listed_count": 1, "processed": [], "review": "", "retry": [], "has_changes": False}))),
                  patch.object(minutes, "call_tool", side_effect=lambda n, a: sent.append(a) or "doc")):
                minutes.main()
            self.assertEqual([a.get("external_id") or a["item_key"] for a in sent], ["good", "a", "a2"])
            self.assertFalse((state / "outbox.json").exists())

    def test_changed_item_from_other_document_is_published_as_new(self):
        old = {"id": "old-doc", "title": "前回", "modified_time": "2026-12-01T00:00:00Z",
               "items": [{"kind": "new", "item_key": "shared", "title": "検証", "description": "合意"}]}
        new = {"id": "new-doc", "title": "今回", "modified_time": "2026-12-12T00:00:00Z",
               "items": [{"kind": "changed", "item_key": "shared", "title": "検証を具体化", "description": "合意"},
                         {"kind": "new", "item_key": "fresh", "title": "新作業", "description": "合意"}]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [old], "review": "前回",
                                  "retry": [], "has_changes": False})
            calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [new], "review": "今回",
                                          "retry": [], "has_changes": True})
            proposed = [args for name, args in calls if name == "candidates.propose"]
            self.assertEqual([(a["document_id"], a["item_key"]) for a in proposed],
                             [("new-doc", "shared"), ("new-doc", "fresh")])
            saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
            self.assertEqual([i["kind"] for i in saved["processed"][0]["items"]], ["new", "new"])
            self.assertIs(saved["has_changes"], False)
            self.assertTrue(any("shared" in msg and "old-doc" in msg and "new-doc" in msg
                                for msg in saved["notes"]))
            self.assertFalse(any("shared" in msg for msg in saved["retry"]))
            self.assertFalse((state / "pending").exists())
            self.assertEqual(self.report.call_args.args[0]["outcome"], "success")
            for text in (saved["review"], next(m for m in saved["notes"] if "shared" in m)):
                for word in ("new-doc", "old-doc", "shared", "同じ作業の可能性"):
                    self.assertIn(word, text)

    def test_has_changes_is_recomputed_after_correction_and_exclusion(self):
        first = {"id": "a", "title": "会議A", "modified_time": "2026-12-01T00:00:00Z",
                 "items": [{"kind": "new", "item_key": "k1", "title": "作業1", "description": "合意"}]}
        def item(kind, key):
            return {"kind": kind, "item_key": key, "title": key, "description": "合意"}
        with self.subTest("legit change remains"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [first], "review": "r", "retry": [], "has_changes": False})
            updated = dict(first, modified_time="2026-12-02T00:00:00Z", items=[item("changed", "k1")])
            other = {"id": "b", "title": "会議B", "modified_time": "2026-12-02T00:00:00Z", "items": [item("changed", "k1")]}
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [updated, other], "review": "r",
                                  "retry": [], "has_changes": True})
            saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
            self.assertIs(saved["has_changes"], True)
        with self.subTest("only change excluded"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            bad = {"id": "c", "title": "会議C", "modified_time": "2026-12-02T00:00:00Z", "items": [item("changed", "none")]}
            good = {"id": "d", "title": "会議D", "modified_time": "2026-12-02T00:00:00Z", "items": [item("new", "k2")]}
            calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [bad, good], "review": "r",
                                          "retry": [], "has_changes": True})
            self.assertEqual([a.get("external_id") or a["item_key"] for _, a in calls], ["d", "k2"])
            saved = json.loads(next(state.glob("review-*.json")).read_text())
            self.assertIs(saved["has_changes"], False)

    def test_excluded_run_keeps_accepted_items_in_history(self):
        def item(key):
            return {"kind": "new", "item_key": key, "title": key, "description": "合意"}
        clean = {"id": "clean", "title": "会議0", "modified_time": "2026-12-01T00:00:00Z", "items": [item("c")]}
        good = {"id": "good", "title": "会議A", "modified_time": "2026-12-05T00:00:00Z", "items": [item("a")]}
        bad = {"id": "bad", "title": "会議B", "modified_time": "2026-12-08T00:00:00Z",
               "items": [dict(item("b"), kind=None)]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [clean], "review": "前回", "retry": [], "has_changes": False})
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [good, bad], "review": "今回", "retry": [], "has_changes": False})
            prompts = []
            def extract(prompt, output):
                prompts.append(json.loads(prompt[len(minutes.PROMPT):]))
                output.write_text(json.dumps({"list_succeeded": True, "listed_count": 1, "processed": [], "review": "", "retry": [], "has_changes": False}))
            with patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract):
                minutes.main()
            self.assertEqual(prompts[0]["previous"], ["前回"])
            self.assertEqual(prompts[0]["previous_items"], [{"id": "clean", "items": clean["items"]},
                                                            {"id": "good", "items": good["items"]}])

    def test_document_level_branches(self):
        def item(kind, key):
            return {"kind": kind, "item_key": key, "title": key, "description": "合意"}
        prior = {"id": "prior", "title": "前回", "modified_time": "2026-12-01T00:00:00Z", "items": [item("new", "p")]}
        good = {"id": "good", "title": "会議", "modified_time": "2026-12-05T00:00:00Z", "items": [item("new", "g")]}
        target = {"id": "target", "title": "対象", "modified_time": "2026-12-05T00:00:00Z"}
        excluded_cases = {
            "same document key as new": dict(prior, modified_time="2026-12-02T00:00:00Z", items=[item("new", "p")]),
            "kind missing": dict(target, items=[{k: v for k, v in item("new", "x").items() if k != "kind"}]),
            "modified_time missing": {k: v for k, v in dict(target, items=[item("new", "x")]).items() if k != "modified_time"},
            "modified_time number": dict(target, modified_time=1, items=[item("new", "x")]),
            "title empty": dict(target, title=" ", items=[item("new", "x")]),
            "items not list": dict(target, items={"x": 1}),
            "duplicate key": dict(target, items=[item("new", "x"), item("new", "x")]),
        }
        for name, doc in excluded_cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [prior], "review": "r", "retry": [], "has_changes": False})
                calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [good, doc], "review": "r",
                                              "retry": [], "has_changes": False})
                self.assertEqual([a.get("external_id") or a["item_key"] for _, a in calls], ["good", "g"])
                saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
                self.assertEqual(saved["excluded"], [doc["id"]])
        with self.subTest("other document key as new"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [prior], "review": "r", "retry": [], "has_changes": False})
            doc = dict(target, items=[item("new", "p")])
            calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "r", "retry": [], "has_changes": False})
            self.assertEqual([(a.get("document_id"), a.get("item_key")) for n, a in calls if n == "candidates.propose"],
                             [("target", "p")])

    def test_whole_output_errors_still_stop_and_are_logged(self):
        doc = {"id": "d", "title": "会議", "modified_time": "2026-12-05T00:00:00Z",
               "items": [{"kind": "new", "item_key": "a", "title": "作業", "description": "合意"}]}
        base = {"list_succeeded": True, "listed_count": 1, "processed": [doc], "review": "x", "retry": [], "has_changes": False}
        cases = [dict(base, list_succeeded=False), dict(base, processed=[doc, doc]), dict(base, has_changes=True),
                 dict(base, has_changes="no"), dict(base, review=""), dict(base, review=None),
                 dict(base, retry="text"), dict(base, retry=[1]), dict(base, processed={"id": "d"}),
                 dict(base, processed=["d"]), dict(base, processed=[dict(doc, id="")]),
                 dict(base, processed=[{k: v for k, v in doc.items() if k != "id"}]),
                 dict(base, processed=[dict(doc, items=[dict(doc["items"][0], kind="changed")])]), "not json"]
        for result in cases:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                published = []
                def extract(prompt, output):
                    output.write_text(result if isinstance(result, str) else json.dumps(result))
                with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", extract),
                      patch.object(minutes, "call_tool", side_effect=lambda n, a: published.append(a) or "id")):
                    with self.assertRaises((RuntimeError, ValueError)):
                        minutes.main()
                self.assertEqual(published, [])
                self.assertFalse((state / "outbox.json").exists())
                self.assertFalse(list(state.glob("review-*.json")))
                self.assertRegex((state / "error.log").read_text(), r"(RuntimeError|ValueError|JSONDecodeError)")

    def test_unwritable_error_log_does_not_block_valid_documents(self):
        good = {"id": "good", "title": "会議A", "modified_time": "2026-12-05T00:00:00Z",
                "items": [{"kind": "new", "item_key": "a", "title": "作業A", "description": "合意"}]}
        bad = {"id": "bad", "title": "会議B", "modified_time": "2026-12-08T00:00:00Z",
               "items": [{"kind": "new", "item_key": "b", "title": "作業B", "description": "合意",
                          "due_date": "火曜日"}]}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with (patch("sys.stderr", new_callable=io.StringIO) as err,
                  patch.object(minutes, "log_error", side_effect=PermissionError("書けない"))):
                calls = self.run_once(state, {"list_succeeded": True, "listed_count": 1, "processed": [good, bad], "review": "候補",
                                              "retry": [], "has_changes": False})
            self.assertEqual([a.get("external_id") or a["item_key"] for _, a in calls], ["good", "a"])
            saved = json.loads(next(state.glob("review-*.json")).read_text())
            self.assertTrue(any("bad" in msg for msg in saved["retry"]))
            self.assertIn("bad", err.getvalue())

    def test_extract_keeps_codex_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            key = state / "test.key"
            key.write_text("fake")
            with (patch.object(minutes, "STATE", state),
                  patch.dict(minutes.os.environ, MINUTES_MCP_URL="http://127.0.0.1/mcp",
                             MINUTES_MCP_KEY_FILE=str(key)),
                  patch.object(minutes.subprocess, "run") as launch):
                minutes.extract("test", state / "output")
            self.assertEqual(Path(launch.call_args.kwargs["stderr"].name), state / "extract-stderr.log")

    def test_prompt_limits_changed_to_same_document(self):
        self.assertIn("同じ Drive 文書", minutes.PROMPT)

    def test_resume_and_updated_document(self):
        docs = set()
        candidates = set()
        failed = False
        items = [{"item_key": key, "title": key, "description": "会議で合意", "kind": "new"}
                 for key in ("first", "second")]
        doc = {"id": "drive-file", "modified_time": "2026-12-01T12:00:00Z", "title": "会議", "items": items}

        def extract(command, **kwargs):
            self.assertNotIn("MINUTES_MCP_KEY_FILE", kwargs["env"])
            self.assertNotIn("MINUTES_MCP_URL", kwargs["env"])
            self.assertEqual(command[0], "bwrap")
            self.assertIn(str(key), command[:command.index("--")])
            processed = [] if doc["modified_time"] in kwargs["input"] else [doc]
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text(json.dumps({"list_succeeded": True, "listed_count": 1, "processed": processed,
                                          "has_changes": False, "review": "確認待ち" if processed else "", "retry": []}))

        def endpoint(request, timeout):
            nonlocal failed
            params = json.loads(request.data)["params"]
            args = params["arguments"]
            if params["name"] == "documents.ingest":
                docs.add((args["source"], args["external_id"]))
                result_id = "registered-document"
            else:
                self.assertEqual(params["name"], "candidates.propose")
                self.assertEqual(args["document_id"], "registered-document")
                candidates.add((args["document_id"], args["item_key"]))
                if args["item_key"] == "second" and not failed:
                    failed = True
                    raise TimeoutError("登録直後に応答が途絶")
                result_id = args["item_key"]
            return io.BytesIO(json.dumps({"result": {"structuredContent": {
                "id": result_id}}}).encode())

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            key = state / "test.key"
            key.write_text("fake")
            with (patch.object(minutes, "STATE", state),
                  patch.dict(minutes.os.environ, MINUTES_MCP_URL="http://127.0.0.1/mcp",
                             MINUTES_MCP_KEY_FILE=str(key)),
                  patch.object(minutes.subprocess, "run", side_effect=extract) as extraction,
                  patch("urllib.request.OpenerDirector.open", side_effect=endpoint)):
                with self.assertRaises(TimeoutError):
                    minutes.main()
                self.assertFalse(list(state.glob("review-*.json")))
                self.assertEqual(extraction.call_count, 1)
                self.assertEqual(len(candidates), 2)
                doc["modified_time"] = "2026-12-02T12:00:00+09:00"
                doc["items"] = [{"item_key": "third", "title": "追加", "description": "合意", "kind": "new"}]
                minutes.main()
                self.assertEqual(extraction.call_count, 2)
                self.assertIn("2026-12-01T12:00:00Z", extraction.call_args.kwargs["input"])
                self.assertEqual(docs, {("drive", "drive-file")})
                self.assertEqual(len(candidates), 3)
                self.assertFalse((state / "outbox.json").exists())
                self.assertEqual(len(list(state.glob("review-*.json"))), 2)


GOOD = {"id": "good", "title": "会議A", "modified_time": "2026-12-05T00:00:00Z",
        "items": [{"kind": "new", "item_key": "a", "title": "作業A", "description": "合意"}]}


def clean(**kw):
    result = {"list_succeeded": True, "listed_count": 3, "processed": [GOOD], "review": "候補",
              "retry": [], "has_changes": False, "unread": []}
    result.update(kw)
    return result


class ErrorHandlingTest(ReportedTest):
    """エラー処理（docs/specs/minutes-error-handling）の段・やり直し・報告。"""

    def run_attempts(self, state, attempts, tool=None):
        """attempts の各要素を1回の抽出の結果にする（dict は JSON、str はそのまま、例外は送出、None は出力なし）。"""
        log = {"outputs": [], "prompts": [], "calls": [], "error": None}
        queue = list(attempts)

        def extract(prompt, output):
            log["prompts"].append(prompt)
            log["outputs"].append(output)
            step = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(step, BaseException):
                raise step
            if step is None:
                return
            output.write_text(step if isinstance(step, str) else json.dumps(step))

        def default_tool(name, arguments):
            log["calls"].append((name, arguments))
            return arguments.get("external_id", "doc")

        with (patch.object(minutes, "STATE", state), patch.object(minutes, "extract", side_effect=extract),
              patch.object(minutes, "call_tool", side_effect=tool or default_tool)):
            try:
                minutes.main()
            except Exception as exc:  # noqa: BLE001 - 結果として確かめる
                log["error"] = exc
        log["extracts"] = len(log["outputs"])
        return log

    def sent(self, log):
        return [a.get("external_id") or a["item_key"] for _, a in log["calls"]]

    # T1
    def test_listing_check_uses_count(self):
        ok = [dict(listed_count=0), dict(listed_count=999)]
        bad = [dict(listed_count=1000), dict(listed_count=1001), dict(listed_count=-1),
               dict(listed_count=True), dict(listed_count=1.0), dict(listed_count="3"),
               dict(listed_count=None), dict(list_succeeded=False), dict(list_succeeded="true"),
               dict(list_succeeded=None), dict(list_succeeded=False, listed_count=0)]
        for kw in ok:
            with self.subTest(kw=kw), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                log = self.run_attempts(Path(tmp), [clean(**kw)])
                self.assertIsNone(log["error"])
                self.assertEqual(self.reported()["outcome"], "success")
        for kw in bad + ["missing-count", "missing-flag"]:
            with self.subTest(kw=kw), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                if kw == "missing-count":
                    result = {k: v for k, v in clean().items() if k != "listed_count"}
                elif kw == "missing-flag":
                    result = {k: v for k, v in clean().items() if k != "list_succeeded"}
                else:
                    result = clean(**kw)
                log = self.run_attempts(Path(tmp), [result])
                self.assertIsInstance(log["error"], RuntimeError)
                self.assertEqual(log["extracts"], 3)
                self.assertEqual(log["calls"], [])
                payload = self.reported()
                self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"]),
                                 ("failure", 4, "listing_incomplete"))

    # T2
    def test_prompt_uses_list_folder_count_only(self):
        for phrase in ("list_folder", "top_k=1000", "list_succeeded", "listed_count", "unread",
                       "search は使わない"):
            self.assertIn(phrase, minutes.PROMPT)
        self.assertNotIn("listed は", minutes.PROMPT)
        self.assertNotIn("retry に理由を書く", minutes.PROMPT)

    # T3
    def test_success_on_any_attempt_sends_once(self):
        for failures in range(3):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                state = Path(tmp)
                log = self.run_attempts(state, ["not json"] * failures + [clean()])
                self.assertIsNone(log["error"])
                self.assertEqual(log["extracts"], failures + 1)
                self.assertEqual(self.sent(log), ["good", "a"])
                payload = self.reported()
                self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"],
                                  payload["error_type"], payload["attempts"]),
                                 ("success", None, None, None, failures + 1))
                self.assertEqual(payload["source"], "meeting-minutes")
                self.assertFalse((state / "pending").exists())

    # T4
    def test_codex_failures_are_retried(self):
        crash = subprocess.CalledProcessError(1, ["codex"])
        slow = subprocess.TimeoutExpired(["codex"], 900)
        for first, reason in ((crash, "codex_failed"), (slow, "codex_timeout"), (None, "codex_no_output"),
                              ("", "codex_no_output")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                log = self.run_attempts(Path(tmp), [first, clean()])
                self.assertIsNone(log["error"])
                self.assertEqual(log["extracts"], 2)
                self.assertEqual(self.reported()["outcome"], "success")
            with self.subTest(reason=reason, all_fail=True), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                log = self.run_attempts(Path(tmp), [first])
                self.assertIsNotNone(log["error"])
                self.assertEqual(log["extracts"], 3)
                payload = self.reported()
                self.assertEqual((payload["stage"], payload["reason_code"], payload["attempts"]), (3, reason, 3))
        with tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [crash, "not json", slow])
            self.assertIsInstance(log["error"], subprocess.TimeoutExpired)
            payload = self.reported()
            self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"], payload["error_type"]),
                             ("failure", 3, "codex_timeout", "TimeoutExpired"))
        with tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [crash, slow, "not json"])
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (4, "invalid_json"))

    # T5
    def test_exhausted_retries_keep_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            log = self.run_attempts(state, [clean(has_changes=True)])
            self.assertIsInstance(log["error"], ValueError)
            self.assertEqual(log["extracts"], 3)
            self.assertEqual(log["calls"], [])
            self.assertFalse((state / "outbox.json").exists())
            self.assertFalse(list(state.glob("review-*.json")))
            self.assertTrue((state / "pending").exists())
            payload = self.reported()
            self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"], payload["attempts"]),
                             ("failure", 4, "invalid_result", 3))
            self.assertRegex((state / "error.log").read_text(), "ValueError")

    # T6
    def test_environment_failures_are_not_retried(self):
        self.preflight_patcher.stop()
        self.addCleanup(self.preflight_patcher.start)
        cases = [
            ("config", dict(connection=ValueError("MINUTES_MCP_KEY_FILE が必要です")), "config_invalid", ValueError),
            ("missing key", dict(connection=FileNotFoundError("key")), "config_invalid", FileNotFoundError),
            ("no codex", dict(which=lambda name: None if name == "codex" else "/usr/bin/" + name),
             "tool_unavailable", FileNotFoundError),
        ]
        for name, faults, reason, error in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                settings = patch.object(minutes, "connection_settings",
                                        side_effect=faults.get("connection"),
                                        return_value=("http://127.0.0.1/mcp", Path(tmp) / "k", "k"))
                which = patch.object(minutes.shutil, "which",
                                     side_effect=faults.get("which", lambda n: "/usr/bin/" + n))
                self.report.side_effect = faults.get("connection")
                with settings, which:
                    log = self.run_attempts(Path(tmp), [clean()])
                self.report.side_effect = None
                self.assertIsInstance(log["error"], error)
                if "connection" in faults:
                    self.assertIn("報告に失敗: " + type(faults["connection"]).__name__,
                                  (Path(tmp) / "error.log").read_text())
                self.assertEqual(log["extracts"], 0)
                payload = self.reported()
                self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"], payload["attempts"]),
                                 ("failure", 1, reason, 0))
        with tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            with (patch.object(minutes, "connection_settings", return_value=("u", Path(tmp) / "k", "k")),
                  patch.object(minutes.shutil, "which", side_effect=lambda n: "/usr/bin/" + n)):
                log = self.run_attempts(Path(tmp), [FileNotFoundError("bwrap")])
            self.assertEqual(log["extracts"], 1)
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (1, "tool_unavailable"))

    # T6・T18
    def test_broken_local_state_is_stage_two(self):
        for name, setup, reason in (
            ("history", lambda s: (s / "review-20261201T000000Z.json").write_text("{"), "history_invalid"),
            ("outbox", lambda s: (s / "outbox.json").write_text("{"), "outbox_invalid"),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                state = Path(tmp)
                setup(state)
                log = self.run_attempts(state, [clean()])
                self.assertIsNotNone(log["error"])
                self.assertEqual(log["extracts"], 0)
                self.assertEqual(log["calls"], [])
                payload = self.reported()
                self.assertEqual((payload["stage"], payload["reason_code"], payload["attempts"]), (2, reason, 0))

    # T18
    def test_state_write_failures(self):
        with self.subTest("inbox"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            original = Path.write_text
            def write_text(path, *args, **kwargs):
                if path.name == "inbox.md":
                    raise PermissionError("inbox")
                return original(path, *args, **kwargs)
            with patch.object(Path, "write_text", write_text):
                log = self.run_attempts(state, [clean()])
            self.assertIsInstance(log["error"], PermissionError)
            self.assertEqual(log["extracts"], 1)
            self.assertEqual(self.sent(log), ["good", "a"])
            self.assertFalse((state / "outbox.json").exists())
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (2, "state_io"))
            self.report.reset_mock()
            again = self.run_attempts(state, [clean(processed=[], review="")])
            self.assertEqual(again["calls"], [])
        with self.subTest("state dir"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            log = self.run_attempts(blocker / "state", [clean()])
            self.assertIsInstance(log["error"], OSError)
            self.assertEqual(log["extracts"], 0)
            payload = self.reported()
            self.assertEqual((payload["stage"], payload["reason_code"], payload["attempts"]), (2, "state_io", 0))

    # F3（PR レビュー）
    def test_unprintable_summary_keeps_success(self):
        for error in (BrokenPipeError("stdout"), UnicodeEncodeError("ascii", "処理", 0, 1, "strict"),
                      ValueError("I/O operation on closed file")):
            class Broken(io.StringIO):
                def write(self, text, error=error):
                    raise error
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                state = Path(tmp)
                with patch("sys.stdout", Broken()):
                    log = self.run_attempts(state, [clean()])
                self.assertIsNone(log["error"])
                self.assertEqual(self.reported()["outcome"], "success")
                self.assertFalse((state / "pending").exists())

    # T7
    def test_unprocessed_documents(self):
        unread = [{"id": "u", "title": "会議U", "reason": "本文が空"}]
        with self.subTest("partial after three"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            log = self.run_attempts(state, [clean(unread=unread)])
            self.assertIsNone(log["error"])
            self.assertEqual(log["extracts"], 3)
            self.assertEqual(self.sent(log), ["good", "a"])
            payload = self.reported()
            self.assertEqual((payload["outcome"], payload["stage"], payload["reason_code"], payload["attempts"]),
                             ("partial", 4, "unprocessed_documents", 3))
            self.assertTrue((state / "pending").exists())
            saved = json.loads(next(state.glob("review-*.json")).read_text())
            self.assertTrue(any("u" in msg for msg in saved["retry"]))
            self.assertNotIn("u", json.loads(self.run_attempts(state, [clean(processed=[])])["prompts"][0]
                                             [len(minutes.PROMPT):])["seen"])
        with self.subTest("second attempt clean"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            log = self.run_attempts(state, [clean(unread=unread), clean()])
            self.assertEqual(log["extracts"], 2)
            self.assertEqual((self.reported()["outcome"], self.reported()["attempts"]), ("success", 2))
            self.assertFalse((state / "pending").exists())
        with self.subTest("all unread"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [clean(processed=[], review="", unread=unread)])
            self.assertIsInstance(log["error"], RuntimeError)
            self.assertEqual(log["calls"], [])
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (4, "all_unprocessed"))
        with self.subTest("third attempt broken"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            log = self.run_attempts(state, [clean(unread=unread), clean(unread=unread), "not json"])
            self.assertIsNotNone(log["error"])
            self.assertEqual(log["calls"], [])
            self.assertFalse(list(state.glob("review-*.json")))
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (4, "invalid_json"))

    def test_unread_shape_is_checked(self):
        bad = [{"id": "u"}, [{"id": "", "reason": "x"}], [{"id": "u", "reason": ""}], "u",
               [{"id": "u", "reason": "x"}, {"id": "u", "reason": "y"}], [{"id": "good", "reason": "x"}], ["u"]]
        for unread in bad:
            with self.subTest(unread=unread), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                log = self.run_attempts(Path(tmp), [clean(unread=unread)])
                self.assertEqual(log["calls"], [])
                self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (4, "invalid_result"))
        with tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [{k: v for k, v in clean().items() if k != "unread"}])
            self.assertIsNone(log["error"])
            self.assertEqual(self.reported()["outcome"], "success")

    # T8・K1
    def test_report_failure_does_not_change_result(self):
        with self.subTest("success"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.report.reset_mock(side_effect=True)
            self.report.side_effect = RuntimeError("ingestion.report_run に失敗")
            log = self.run_attempts(state, ["not json", clean()])
            self.assertIsNone(log["error"])
            self.assertEqual(log["extracts"], 2)
            self.assertEqual(self.sent(log), ["good", "a"])
            self.assertEqual(self.report.call_count, 1)
            self.assertIn("報告に失敗: RuntimeError", (state / "error.log").read_text())
            self.assertFalse((state / "pending").exists())
        with self.subTest("failure keeps original error"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [clean(has_changes=True)])
            self.assertIsInstance(log["error"], ValueError)
        with self.subTest("log also fails"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            with (patch("sys.stderr", new_callable=io.StringIO) as err,
                  patch.object(minutes, "log_error", side_effect=PermissionError("書けない"))):
                log = self.run_attempts(Path(tmp), [clean()])
            self.assertIsNone(log["error"])
            self.assertIn("報告に失敗", err.getvalue())

    def test_report_run_requires_matching_id(self):
        self.report_patcher.stop()
        self.addCleanup(self.report_patcher.start)
        real = minutes.report_run
        body = {"run_id": "r1", "source": "meeting-minutes"}
        with patch.object(minutes, "call_tool", return_value="r1") as mcp:
            real(body)
            self.assertEqual(mcp.call_args.args, ("ingestion.report_run", body))
        with patch.object(minutes, "call_tool", return_value="other"), self.assertRaises(RuntimeError):
            real(body)

    # T9・K3
    def test_send_failures(self):
        def flaky(name, arguments):
            if arguments.get("item_key") == "a2":
                raise TimeoutError("途絶")
            return arguments.get("external_id", "doc")
        two = dict(GOOD, items=GOOD["items"] + [{"kind": "new", "item_key": "a2", "title": "作業", "description": "合意"}])
        with self.subTest("mid send"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            log = self.run_attempts(state, [clean(processed=[two])], tool=flaky)
            self.assertIsInstance(log["error"], TimeoutError)
            self.assertEqual(log["extracts"], 1)
            outbox = json.loads((state / "outbox.json").read_text())
            self.assertEqual([i["item_key"] for i in outbox["processed"][0]["items"]], ["a", "a2"])
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"], self.reported()["attempts"]),
                             (5, "publish_failed", 1))
        with self.subTest("partial then send fails"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            log = self.run_attempts(Path(tmp), [clean(processed=[two], unread=[{"id": "u", "reason": "空"}])],
                                    tool=flaky)
            self.assertEqual((self.reported()["outcome"], self.reported()["stage"]), ("failure", 5))
        with self.subTest("after send"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            with patch.object(minutes, "archive_outbox", side_effect=OSError("disk")):
                log = self.run_attempts(state, [clean()])
            self.assertIsInstance(log["error"], OSError)
            self.assertEqual(log["extracts"], 1)
            self.assertEqual(self.sent(log), ["good", "a"])
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (2, "state_io"))

    # K2a・K2b
    def test_outbox_replay(self):
        saved = clean(sync_version=2)
        with self.subTest("replay fails"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            (state / "outbox.json").write_text(json.dumps(saved))
            (state / "pending").touch()
            def down(name, arguments):
                raise TimeoutError("VPS 停止")
            log = self.run_attempts(state, [clean()], tool=down)
            self.assertEqual(log["extracts"], 0)
            self.assertTrue((state / "outbox.json").exists())
            self.assertTrue((state / "pending").exists())
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"], self.reported()["attempts"]),
                             (5, "publish_failed", 0))
        with self.subTest("replay ok, extraction fails"), tempfile.TemporaryDirectory() as tmp:
            self.report.reset_mock()
            state = Path(tmp)
            (state / "outbox.json").write_text(json.dumps(saved))
            log = self.run_attempts(state, ["not json"])
            self.assertEqual(self.sent(log), ["good", "a"])
            self.assertEqual(len(list(state.glob("review-*.json"))), 1)
            self.assertFalse((state / "outbox.json").exists())
            self.assertEqual(log["extracts"], 3)
            self.assertEqual((self.reported()["stage"], self.reported()["reason_code"]), (4, "invalid_json"))

    # T10
    def test_report_carries_no_content(self):
        class Leaky(Exception):
            pass
        secret = "会議の秘密 sk-key-123 会議A"
        for error, expected in ((ValueError(secret), "ValueError"), (Leaky(secret), "Exception")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                self.report.reset_mock()
                log = self.run_attempts(Path(tmp), [error])
                self.assertIsNotNone(log["error"])
                payload = self.reported()
                self.assertEqual(payload["error_type"], expected)
                self.assertNotIn("秘密", json.dumps(payload, ensure_ascii=False))
                self.assertEqual(set(payload), {"run_id", "source", "outcome", "stage", "reason_code",
                                                "error_type", "attempts", "finished_at"})
                self.assertIsNotNone(datetime.fromisoformat(payload["finished_at"]).utcoffset())

    # T16
    def test_attempts_are_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "review-20261201T000000Z.json").write_text(json.dumps(
                {"sync_version": 2, "processed": [dict(GOOD, id="old")], "review": "前回", "retry": []}))
            log = self.run_attempts(state, ["not json", clean(has_changes=True), clean()])
            self.assertEqual(log["extracts"], 3)
            self.assertEqual(len(set(map(str, log["outputs"]))), 3)
            self.assertEqual(len(set(log["prompts"])), 1)
            self.assertEqual(len(list(state.glob("review-*.json"))), 2)

    # T17
    def test_startup_retry_skips_without_report(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch.object(minutes, "STATE", state), patch.object(minutes, "extract") as scan:
                minutes.main(True)
                (state / "pending").touch()
                minutes.main(True)
            scan.assert_not_called()
            self.report.assert_not_called()
            old = (datetime.now() - timedelta(days=1)).timestamp()
            os.utime(state / "pending", (old, old))
            with (patch.object(minutes, "STATE", state),
                  patch.object(minutes, "extract", side_effect=lambda p, o: o.write_text("not json")),
                  patch.object(minutes, "call_tool", return_value="doc")):
                with self.assertRaises(ValueError):
                    minutes.main(True)
            self.assertEqual(self.reported()["attempts"], 3)
            self.assertAlmostEqual((state / "pending").stat().st_mtime, old, delta=1)


if __name__ == "__main__":
    unittest.main()
