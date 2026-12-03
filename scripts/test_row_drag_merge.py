"""ローカルの Chromium で一覧のドラッグ統合を検証する。python -m scripts.test_row_drag_merge"""

from unittest.mock import patch
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.testclient import TestClient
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
    candidate = dict(id="proposal", title="確定前の作業", state="pending", revision=1,
                     description="", project="", locator=None, due_at=None,
                     owner_identity_id=None, suggested_task_ids=[])
    with patch.object(dashboard.minutes_match, "dashboard_tasks", return_value=tasks), \
         patch.object(dashboard.services, "identities_list", return_value=[]):
        app = FastAPI()
        app.include_router(dashboard.router)
        client = TestClient(app)
        assert client.get("/tasks/a/merge?target_id=skip").status_code == 400
        assert client.get("/tasks/old/merge").status_code == 400
        preview = client.get("/tasks/a/merge?target_id=b")
        assert preview.status_code == 200 and "#3 残す作業" in preview.text
        with patch.object(dashboard.services, "candidates_list", return_value=[candidate]):
            candidate_page = dashboard.dashboard(tab="candidates")
        pages = {tab: dashboard.dashboard(tab=tab) for tab in ("active", "done")}
        pages["empty"] = dashboard.dashboard(tab="active", project="該当なし")
        pages["excluded"] = dashboard.dashboard(tab="active", status="excluded")
        pages["candidates"] = candidate_page
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(has_touch=True)
        posts, prompts, pending = [], [], []
        consent = False

        def handle(route):
            request = route.request
            if request.method == "POST":
                posts.append((request.url, parse_qs(request.post_data)))
                pending.append(route)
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
        assert page.locator("h2 + #merge-hint").get_by_text("確定後のタスクは、まとめたい行を残したい行にドラッグ＆ドロップして統合します。", exact=False).is_visible()
        source.drag_to(target)
        assert len(prompts) == 1 and "#1 元の作業" in prompts[0] and "#3 残す作業" in prompts[0]
        assert not posts
        source.drag_to(source)
        assert len(prompts) == 1

        # 同じ行へのドラッグはクリック扱いで詳細を開くことがある。
        page.goto("http://dashboard.test/active")
        consent = True
        # POSTの応答待ちでも一覧に対して2回目のドラッグを実行する。
        page.evaluate("""() => {
            const frame = document.createElement("iframe");
            frame.name = "pending-merge";
            frame.hidden = true;
            document.body.append(frame);
            document.querySelector("[data-merge]").target = frame.name;
        }""")
        with page.expect_request(lambda request: request.method == "POST"):
            source.drag_to(target)
        source.drag_to(target)
        assert len(prompts) == 2
        assert posts == [("http://dashboard.test/tasks/a/merge", {"target_id": ["b"], "tab": ["active"]})]
        with page.expect_response(lambda response: response.request.method == "POST"):
            pending.pop().fulfill(status=204)
        page.goto("http://dashboard.test/active")
        source.click()
        assert source.locator("..").get_by_text("この行を、残したいタスクの行にドラッグ＆ドロップしてください。", exact=False).is_visible()
        assert not page.get_by_text("統合先を選ぶ", exact=True).count()
        assert not page.locator('a[href*="/merge"], [data-merge-choose], #merge-picker').count()

        page.goto("http://dashboard.test/done")
        assert page.locator("#merge-hint").is_visible()
        archived = page.locator(".task > summary").filter(has_text="過去の作業")
        done = page.locator(".task > summary").filter(has_text="済んだ作業")
        done.drag_to(archived)
        archived.drag_to(done)
        assert len(prompts) == 2 and len(posts) == 1
        page.goto("http://dashboard.test/excluded")
        assert page.locator("[data-task-id=skip]").count() == 1
        assert not page.locator("[data-merge-target]").count()
        page.goto("http://dashboard.test/candidates")
        assert page.get_by_text("確定前の作業", exact=True).is_visible()
        assert not page.locator("[data-merge-target], [draggable=true], [data-merge]").count()
        assert page.locator('select[name="target_id"] option[value=new]').count() == 1
        for tab in ("excluded", "candidates", "empty"):
            page.goto("http://dashboard.test/" + tab)
            assert page.locator("#merge-hint").is_visible()
        plain = browser.new_page(java_script_enabled=False)
        plain.set_content(pages["active"])
        assert plain.locator("#merge-hint").is_visible()
        browser.close()


if __name__ == "__main__":
    run()
