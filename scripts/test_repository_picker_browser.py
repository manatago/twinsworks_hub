"""候補から消えた選択による意図しないタスク更新・確定をブラウザーで検証する。"""
from urllib.parse import parse_qs

from playwright.sync_api import sync_playwright

from app import dashboard


def run():
    task = dict(id="1", title="作業", project="旧案件", status="open", updated_at="2026-12-03")
    candidate = dict(task, id="2", project="", description="", owner_identity_id=None,
                     state="pending", revision=1, due_at=None, locator=None)
    cases = [
        (dashboard._ops_html(task, [], "active"), "/tasks/1/edit", "保存", "@clear"),
        (dashboard._candidate_html(candidate, [], [], {}, "", []), "/candidates/2", "確定", ""),
    ]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for html, action, submit, replacement in cases:
            page = browser.new_page()
            posts = []
            rows = [{"id": 1, "name": "org/gone"}]

            def handle(route):
                path = route.request.url.split(".test", 1)[1]
                if path.endswith("/status"):
                    route.fulfill(json={"repositories": rows, "synced_at": None,
                                        "requested": 1, "completed": 1})
                elif path.endswith("/refresh"):
                    route.fulfill(json={"requested": 1})
                elif path == action:
                    posts.append(parse_qs(route.request.post_data, keep_blank_values=True))
                    route.fulfill(status=204)
                else:
                    route.fulfill(content_type="text/html; charset=utf-8", body=html + dashboard._REPOSITORY_SCRIPT)

            page.route("http://picker.test/**", handle)
            page.goto("http://picker.test/")
            form = page.locator(f'form[action="{action}"]')
            form.evaluate('f => f.closest("details").open = true')
            select = form.locator("select[data-repository]")
            select.select_option("org/gone")
            form.locator('input[name="title"]').fill("編集中")
            if action.startswith("/candidates/"):
                form.locator('select[name="target_id"]').select_option("new")
            rows.clear()
            form.get_by_role("button", name="候補を更新").click()
            page.wait_for_function("""() => document.querySelector('select[data-repository]')
                .validity.customError""", timeout=4000)
            assert select.input_value() == "org/gone"
            form.get_by_role("button", name=submit, exact=True).click()
            assert not posts
            assert form.locator('input[name="title"]').input_value() == "編集中"
            select.select_option(replacement)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(action)):
                form.get_by_role("button", name=submit, exact=True).click()
            assert posts[0]["repository"] == [replacement]
            assert posts[0]["title"] == ["編集中"]
            page.close()
        browser.close()


if __name__ == "__main__":
    run()
