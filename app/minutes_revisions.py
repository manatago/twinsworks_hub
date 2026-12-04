"""議事録の変更を人間が確認・反映する共有画面。"""

from datetime import datetime
from html import escape
from uuid import UUID

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from . import services
from .dashboard import CANDIDATE_STATES, JST, _readonly, _writeable

router = APIRouter()
STATES = {**CANDIDATE_STATES, "confirmed": "確定"}


def _value(field, value, names):
    if field == "owner_identity_id":
        value = names.get(value, value)
    if field == "due_at" and value:
        value = datetime.fromisoformat(value).astimezone(JST).strftime("%Y-%m-%d %H:%M")
    return escape(value or "未設定")


def _card(row, names):
    prefix = "task_" if row["task_id"] and row["created_target"] else ""
    fields = []
    for key, label in services.REVISION_FIELDS.items():
        if key in row["changes"]:
            current = _value(key, row[prefix + key], names)
            proposed = _value(key, row["changes"][key], names)
            fields.append(f"<tr><th>{label}</th><td>{current}</td><td>{proposed}</td></tr>")
    target = ""
    if row["task_id"]:
        mode = "変更した項目を更新" if row["created_target"] else "訂正内容を説明に追記"
        target = f'<p>正式タスク「{escape(row["task_title"])}」の{mode}。</p>'
    source = escape(row["document_title"])
    if row["locator"] and row["locator"].startswith(("https://", "http://")):
        source = f'<a href="{escape(row["locator"])}">{source}</a>'
    return f"""<article><h2>{escape(row['title'])}</h2>
        <p>{STATES[row['state']]} · {source}</p>{target}
        <table><thead><tr><th>項目</th><th>現在の内容</th><th>変更案</th></tr></thead>
        <tbody>{''.join(fields)}</tbody></table>
        <form method="post" action="/candidate-revisions/{row['id']}">
        <input type="hidden" name="revision" value="{row['revision']}">
        <input type="hidden" name="task_version" value="{escape(row['task_version'] or '')}">
        <button name="action" value="apply">変更を反映</button>
        <button name="action" value="dismiss">変更を見送る</button></form></article>"""


@router.get("/candidate-revisions", response_class=HTMLResponse)
def revisions():
    with _readonly():
        rows = services.candidate_revisions_list()
        names = {i["id"]: i["name"] for i in services.identities_list()} if rows else {}
    cards = "".join(_card(row, names) for row in rows) or "<p>確認待ちの変更案はありません。</p>"
    return f"""<!doctype html><html lang="ja"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>議事録の変更案</title><style>
        body{{font:1rem/1.6 system-ui,sans-serif;max-width:64rem;margin:2rem auto;padding:0 1rem}}
        article{{border-top:1px solid #bbb;padding-bottom:1rem}}table{{width:100%;table-layout:fixed}}
        th,td{{text-align:left;vertical-align:top;padding:.4rem;overflow-wrap:anywhere;white-space:pre-wrap}}
        th:first-child{{width:18%}}button{{font:inherit;padding:.35rem .7rem;margin:.7rem .4rem 0 0}}
        </style><main><nav><a href="/">タスク一覧へ</a> · <a href="/?new_task=1#new-task">新規登録</a></nav>
        <h1>議事録の変更案</h1>{cards}</main></html>"""


@router.post("/candidate-revisions/{candidate_id}")
def decide(candidate_id: UUID, revision: int = Form(...), action: str = Form(...),
           task_version: str = Form("")):
    try:
        with _writeable():
            services.candidate_revision_decide(str(candidate_id), revision, task_version, action)
    except ValueError as exc:
        return HTMLResponse(f'<p>{escape(str(exc))}</p><a href="/candidate-revisions">変更案一覧へ</a>',
                            status_code=409)
    return RedirectResponse("/candidate-revisions", status_code=303)
