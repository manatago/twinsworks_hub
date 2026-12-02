"""確定前画面の正式タスク照合と追記先の選択を確認する。"""
from html.parser import HTMLParser
import unittest
from unittest.mock import patch

from app import dashboard
from app.minutes_match import TaskMatcher, suggested_task_ids


def task(task_id, title, description="", project="", status="open"):
    return dict(id=task_id, title=title, description=description, project=project, status=status)


class TargetSelect(HTMLParser):
    def __init__(self):
        super().__init__()
        self.options = []
        self.in_select = False
        self.group = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "select":
            self.in_select = attrs.get("name") == "target_id"
        elif self.in_select and tag == "optgroup":
            self.group = attrs["label"]
        elif self.in_select and tag == "option":
            self.options.append((attrs["value"], self.group, "selected" in attrs))

    def handle_endtag(self, tag):
        if tag == "select":
            self.in_select = False
        elif tag == "optgroup":
            self.group = None


class MinutesMatchTest(unittest.TestCase):
    def test_similar_titles_projects_and_archived(self):
        c = task("c", "ＤＬｓｉｔｅ の売上分配：源泉徴収を確認", project="共通")
        tasks = [
            task("t1", "DLsite の売上分配と源泉徴収の扱いを確認する", project="共通"),
            task("t2", c["title"], project="別案件"),
            task("t3", c["title"], status="archived"),
            task("t4", "会議メモ共有を確認する", project="共通"),
        ]
        self.assertEqual(TaskMatcher(tasks).suggestions(c), ["t1"])

    def test_description_evidence_and_weak_overlap(self):
        c = task("c", "追加調査", "DLsite 売上分配の源泉徴収についてMuseに確認する https://example.com/abc")
        tasks = [
            task("t1", "DLsite 売上分配の源泉徴収について確認"),
            task("t2", "確認する", "担当を確認する https://example.com/abc"),
        ]
        self.assertEqual(TaskMatcher(tasks).suggestions(c), ["t1"])
        self.assertEqual(TaskMatcher([task("t2", "期限を確認する")]).suggestions(task("c", "進捗を確認する")), [])

    def test_detailed_matching_descriptions_with_different_titles(self):
        detail = "東西工場の保守契約更新について四月分の見積書を取引先へ送る"
        matcher = TaskMatcher([task("t", "先方への返答", detail)])
        self.assertEqual(matcher.suggestions(task("c", "見積確認", detail)), ["t"])
        vague = TaskMatcher([task("t", "先方への返答", "確認する")])
        self.assertEqual(vague.suggestions(task("c", "見積確認", "確認する")), [])

    def test_short_specific_titles_match_exactly(self):
        for title in ("請求書", "ＡＰＩ", "鍵", "鍵の確認・更新"):
            with self.subTest(title=title):
                self.assertEqual(TaskMatcher([task("t", title)]).suggestions(task("c", title)), ["t"])
        for title in ("確認", "確認。", "レビューする", "調査する", "検討", "対応します",
                      "確認・更新", "確認／更新", "確認と更新", "確認して更新する", "確認をする", "調査をします", "－"):
            with self.subTest(title=title):
                self.assertEqual(TaskMatcher([task("t", title)]).suggestions(task("c", title)), [])

    def test_short_titles_with_different_separators(self):
        for typed, stored in [("API 確認", "ＡＰＩ確認"), ("見積・確認", "見積確認"), ("ＡＰＩ：確認", "API確認")]:
            with self.subTest(typed=typed):
                self.assertEqual(TaskMatcher([task("t", stored)]).suggestions(task("c", typed)), ["t"])

    def test_generic_target_title_is_not_partial_evidence(self):
        self.assertEqual(TaskMatcher([task("t", "図面レビュー")]).suggestions(task("c", "契約レビュー")), [])
        matcher = TaskMatcher([task("t", "レビュー。")])
        for candidate in (task("c", "請求書レビュー"), task("c", "請求先を決定", "レビューする")):
            self.assertEqual(matcher.suggestions(candidate), [])

    def test_ambiguous_order_is_stable(self):
        c = task("c", "請求書の宛先を確認する")
        candidates = [task(i, c["title"]) for i in "dcba"]
        self.assertEqual(TaskMatcher(candidates).suggestions(c), ["a", "b", "c"])
        self.assertEqual(TaskMatcher(candidates[::-1]).suggestions(c), ["a", "b", "c"])

    def test_suggested_id_can_be_chosen_and_other_ids_remain(self):
        c = dict(task("c", "契約条件の源泉徴収を確認"), state="pending", owner_identity_id=None,
                 due_at=None, locator=None, revision=1)
        tasks = [task("t1", c["title"]), task("t2", "Web画面の修正"), task("t3", "廃止", status="archived")]
        markup = dashboard._candidate_html(c, [], tasks, {"t1": 23, "t2": 31, "t3": 33}, "", TaskMatcher(tasks).suggestions(c))
        select = TargetSelect()
        select.feed(markup)
        self.assertEqual(select.options, [("", None, False), ("new", None, False), ("t1", "追記の提案", False),
                                          ("t2", "その他のタスク", False)])
        self.assertIn("#23", markup)
        self.assertIn("追記の提案", markup)

    def test_dashboard_uses_valid_saved_ids_and_suggests_for_legacy_rows(self):
        c = dict(task("c", "契約条件の源泉徴収を確認"), state="pending", owner_identity_id=None,
                 due_at=None, locator=None, revision=1, project="共通")
        tasks = [task("t1", "対象の正式タスク", project="共通"),
                 task("t2", c["title"], project="別案件"),
                 task("t3", c["title"], status="archived"),
                 task("t4", c["title"], project="共通")]
        c["suggested_task_ids"] = ["missing", "t1", "t2", "t3"]
        with (patch.object(dashboard.minutes_match, "dashboard_tasks", return_value=tasks),
              patch.object(dashboard.services, "identities_list", return_value=[]),
              patch.object(dashboard.services, "candidates_list", return_value=[c]),
              patch.object(dashboard.services, "candidates_decide") as write):
            page = dashboard.dashboard(tab="candidates")
            self.assertIn("追記の提案：#1 対象の正式タスク", page)
            c["suggested_task_ids"] = None
            self.assertIn("追記の提案：#4 契約条件", dashboard.dashboard(tab="candidates"))
            write.assert_not_called()

    def test_ingestion_matches_even_after_the_first_500_rows(self):
        from unittest.mock import Mock
        c = task("c", "ソフトウェア契約の更新条件を調べる")
        tasks = [task(str(i), "別件") for i in range(500)] + [task("last", c["title"])]
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = tasks
        self.assertEqual(suggested_task_ids(conn, c["title"], "", ""), ["last"])
        sql, = conn.execute.call_args.args
        self.assertNotIn("LIMIT", sql.upper())
