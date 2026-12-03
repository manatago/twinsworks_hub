"""ローカルの Chromium で一覧のドラッグ統合を検証する。python -m scripts.test_row_drag_merge"""

from unittest.mock import patch
from urllib.parse import parse_qs

from playwright.sync_api import sync_playwright

from app import dashboard


def run():
    tasks = [
        {"id": key, "title": title, "status": status, "updated_at": "2026-12-01"}
        for key, title, status in [
            ("a", "元の作業", "open"), ("c", "別の作業", "open"),
            ("b", "残す作業", "open"),
            ("old", "過去の作業", "archived"), ("skip", "対象外", "excluded"),
            ("d", "済んだ作業", "done"),
        ]
    ]
    with patch.object(dashboard.minutes_match, "dashboard_tasks", return_value=tasks), \
         patch.object(dashboard.services, "identities_list", return_value=[]):
        pages = {tab: dashboard.dashboard(tab=tab) for tab in ("active", "done")}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(has_touch=True)
        posts, prompts = [], []
        consent = False

        def handle(route):
            request = route.request
            if request.method == "POST":
                posts.append((request.url, parse_qs(request.post_data)))
                route.fulfill(status=204)
            else:
                tab = request.url.rsplit("/", 1)[-1]
                route.fulfill(content_type="text/html", body=pages[tab])

        def confirm(dialog):
            prompts.append(dialog.message)
            dialog.accept() if consent else dialog.dismiss()

        page.route("http://dashboard.test/**", handle)
        page.on("dialog", confirm)
        page.goto("http://dashboard.test/active")
        source, _, target = page.locator(".task > summary").all()
        assert page.locator('select[name="target_id"]').count() == 0
        assert page.get_by_text("まとめたいタスクの行を、残したいタスクの行にドラッグすると統合できます。").count() == 1
        source.drag_to(target)
        assert len(prompts) == 1 and "#1 元の作業" in prompts[0] and "#3 残す作業" in prompts[0]
        assert not posts
        source.drag_to(source)
        assert len(prompts) == 1

        # 同じ行へのドラッグはクリック扱いで詳細を開くことがある。
        page.goto("http://dashboard.test/active")
        consent = True
        def check_post(operation):
            with page.expect_response(lambda r: r.request.method == "POST"):
                operation()
            assert posts[-1] == ("http://dashboard.test/tasks/a/merge", {"target_id": ["b"], "tab": ["active"]})

        check_post(lambda: source.drag_to(target))
        page.goto("http://dashboard.test/active")
        source.focus()
        source.press("Enter")
        choose = page.get_by_role("button", name="統合先を選ぶ")
        choose.press("Enter")
        picker = page.get_by_role("dialog", name="統合先を選ぶ")
        assert picker.is_visible()
        assert picker.get_by_role("button", name="#1 元の作業").count() == 0
        assert picker.get_by_role("button", name="#6 済んだ作業").is_visible()
        assert picker.get_by_text("過去の作業", exact=False).count() == 0
        assert picker.get_by_text("対象外", exact=False).count() == 0
        page.keyboard.press("Escape")
        assert not picker.is_visible() and choose.evaluate("(el) => el === document.activeElement")
        choose.press("Enter")
        check_post(lambda: picker.get_by_role("button", name="#3 残す作業").press("Enter"))

        page.goto("http://dashboard.test/active")
        source.tap()
        choose.tap()
        check_post(lambda: picker.get_by_role("button", name="#3 残す作業").tap())

        page.goto("http://dashboard.test/done")
        archived = page.locator(".task > summary").filter(has_text="過去の作業")
        done = page.locator(".task > summary").filter(has_text="済んだ作業")
        done.drag_to(archived)
        archived.drag_to(done)
        assert len(prompts) == 4 and len(posts) == 3
        browser.close()


if __name__ == "__main__":
    run()
