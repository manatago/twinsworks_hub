"""隔離した状態ディレクトリと模擬 MCP 応答で復旧経路を検証する。"""
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_meeting_minutes as minutes


class MinutesTest(unittest.TestCase):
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
                result = {"listed": True, "processed": [doc], "review": "", "retry": [],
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
                output.write_text(json.dumps(dict(processed=[], review="", retry=[], has_changes=False, listed=True)))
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
            result = {"listed": True, "processed": [doc], "review": "準備", "retry": [],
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
            calls = self.run_once(state, {"listed": True, "processed": [good, bad], "review": "候補",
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
                output.write_text(json.dumps({"listed": True, "processed": [fixed], "review": "再抽出",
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
            calls = self.run_once(Path(tmp), {"listed": True, "processed": [doc], "review": "候補",
                                              "retry": [], "has_changes": False})
            self.assertEqual(calls, [])

    def test_all_documents_excluded_keeps_retry_pending_and_log(self):
        doc = {"id": "only", "title": "会議", "modified_time": "2026-12-05T00:00:00",
               "items": []}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            calls = self.run_once(state, {"listed": True, "processed": [doc], "review": "",
                                          "retry": [], "has_changes": False})
            self.assertEqual(calls, [])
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
                          {"listed": True, "processed": [good, bad], "review": "候補", "retry": [],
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
                      {"listed": True, "processed": [], "review": "", "retry": [], "has_changes": False}))),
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
            self.run_once(state, {"listed": True, "processed": [old], "review": "前回",
                                  "retry": [], "has_changes": False})
            calls = self.run_once(state, {"listed": True, "processed": [new], "review": "今回",
                                          "retry": [], "has_changes": True})
            proposed = [args for name, args in calls if name == "candidates.propose"]
            self.assertEqual([(a["document_id"], a["item_key"]) for a in proposed],
                             [("new-doc", "shared"), ("new-doc", "fresh")])
            saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
            self.assertEqual([i["kind"] for i in saved["processed"][0]["items"]], ["new", "new"])
            self.assertIs(saved["has_changes"], False)
            self.assertTrue(any("shared" in msg and "old-doc" in msg and "new-doc" in msg
                                for msg in saved["retry"]))
            for text in (saved["review"], next(m for m in saved["retry"] if "shared" in m)):
                for word in ("new-doc", "old-doc", "shared", "同じ作業の可能性"):
                    self.assertIn(word, text)

    def test_has_changes_is_recomputed_after_correction_and_exclusion(self):
        first = {"id": "a", "title": "会議A", "modified_time": "2026-12-01T00:00:00Z",
                 "items": [{"kind": "new", "item_key": "k1", "title": "作業1", "description": "合意"}]}
        def item(kind, key):
            return {"kind": kind, "item_key": key, "title": key, "description": "合意"}
        with self.subTest("legit change remains"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"listed": True, "processed": [first], "review": "r", "retry": [], "has_changes": False})
            updated = dict(first, modified_time="2026-12-02T00:00:00Z", items=[item("changed", "k1")])
            other = {"id": "b", "title": "会議B", "modified_time": "2026-12-02T00:00:00Z", "items": [item("changed", "k1")]}
            self.run_once(state, {"listed": True, "processed": [updated, other], "review": "r",
                                  "retry": [], "has_changes": True})
            saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
            self.assertIs(saved["has_changes"], True)
        with self.subTest("only change excluded"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            bad = {"id": "c", "title": "会議C", "modified_time": "2026-12-02T00:00:00Z", "items": [item("changed", "none")]}
            good = {"id": "d", "title": "会議D", "modified_time": "2026-12-02T00:00:00Z", "items": [item("new", "k2")]}
            calls = self.run_once(state, {"listed": True, "processed": [bad, good], "review": "r",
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
            self.run_once(state, {"listed": True, "processed": [clean], "review": "前回", "retry": [], "has_changes": False})
            self.run_once(state, {"listed": True, "processed": [good, bad], "review": "今回", "retry": [], "has_changes": False})
            prompts = []
            def extract(prompt, output):
                prompts.append(json.loads(prompt[len(minutes.PROMPT):]))
                output.write_text(json.dumps({"listed": True, "processed": [], "review": "", "retry": [], "has_changes": False}))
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
                self.run_once(state, {"listed": True, "processed": [prior], "review": "r", "retry": [], "has_changes": False})
                calls = self.run_once(state, {"listed": True, "processed": [good, doc], "review": "r",
                                              "retry": [], "has_changes": False})
                self.assertEqual([a.get("external_id") or a["item_key"] for _, a in calls], ["good", "g"])
                saved = json.loads(sorted(state.glob("review-*.json"))[-1].read_text())
                self.assertEqual(saved["excluded"], [doc["id"]])
        with self.subTest("other document key as new"), tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.run_once(state, {"listed": True, "processed": [prior], "review": "r", "retry": [], "has_changes": False})
            doc = dict(target, items=[item("new", "p")])
            calls = self.run_once(state, {"listed": True, "processed": [doc], "review": "r", "retry": [], "has_changes": False})
            self.assertEqual([(a.get("document_id"), a.get("item_key")) for n, a in calls if n == "candidates.propose"],
                             [("target", "p")])

    def test_whole_output_errors_still_stop_and_are_logged(self):
        doc = {"id": "d", "title": "会議", "modified_time": "2026-12-05T00:00:00Z",
               "items": [{"kind": "new", "item_key": "a", "title": "作業", "description": "合意"}]}
        base = {"listed": True, "processed": [doc], "review": "x", "retry": [], "has_changes": False}
        cases = [dict(base, listed=False), dict(base, processed=[doc, doc]), dict(base, has_changes=True),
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
                calls = self.run_once(state, {"listed": True, "processed": [good, bad], "review": "候補",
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
            output.write_text(json.dumps({"listed": True, "processed": processed,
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


if __name__ == "__main__":
    unittest.main()
