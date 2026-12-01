"""隔離した状態ディレクトリと模擬 MCP 応答で復旧経路を検証する。"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_meeting_minutes as minutes


class MinutesTest(unittest.TestCase):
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
            doc = {"id": "legacy", "modified_time": "v1"}
            legacy = {"processed": [doc.copy()], "review": "legacy-only-review", "retry": []}
            (state / "review-20261201T000000Z.json").write_text(json.dumps(legacy))
            item = {"item_key": "prepare", "title": "準備", "description": "合意"}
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
                doc.update(modified_time="v2", items=[])
                result.update(has_changes=True, review="")
                with self.assertRaises(ValueError):
                    minutes.main()
                self.assertEqual(publish.call_count, 2)
                result["review"] = "既存項目の期限変更を確認"
                minutes.main()
                self.assertEqual(prompts[-1]["seen"], {"legacy": "v1"})
                self.assertIn(result["review"], (state / "inbox.md").read_text())
                self.assertEqual(publish.call_count, 3)

    def test_resume_and_updated_document(self):
        docs = set()
        candidates = set()
        failed = False
        items = [{"item_key": key, "title": key, "description": "会議で合意"}
                 for key in ("first", "second")]
        doc = {"id": "drive-file", "modified_time": "v1", "title": "会議", "items": items}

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
                doc["modified_time"] = "v2"
                items.append({"item_key": "third", "title": "追加", "description": "合意"})
                minutes.main()
                self.assertEqual(extraction.call_count, 2)
                self.assertIn("v1", extraction.call_args.kwargs["input"])
                self.assertEqual(docs, {("drive", "drive-file")})
                self.assertEqual(len(candidates), 3)
                self.assertFalse((state / "outbox.json").exists())
                self.assertEqual(len(list(state.glob("review-*.json"))), 2)


if __name__ == "__main__":
    unittest.main()
