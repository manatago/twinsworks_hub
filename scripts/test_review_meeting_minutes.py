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
                    if version is None:
                        with self.assertRaises(ValueError):
                            minutes.main()
                    else:
                        minutes.main()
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
                with self.assertRaises(ValueError):
                    minutes.main()
                self.assertEqual(publish.call_count, 2)
                doc["items"] = [changed]
                minutes.main()
                self.assertEqual(prompts[-1]["seen"], {"legacy": "2026-12-01T12:00:00Z"})
                self.assertIn(result["review"], (state / "inbox.md").read_text())
                self.assertEqual(publish.call_count, 4)
                self.assertEqual(publish.call_args.args[1]["source_revision"], "2026-12-02T12:00:00+09:00")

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
