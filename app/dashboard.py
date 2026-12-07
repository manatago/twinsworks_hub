"""人間用ダッシュボード。

表示・操作ともサービス層経由で行い、ダッシュボード内部では合成
エージェントとしてサービス層を呼ぶ。読み取りには読み取りスコープのみ、
書き込み（状態変更・編集・統合）のときだけ tasks:write を加えた
スコープで呼ぶ。公開は Tailscale Serve（テールネット内）のみで、
画面の操作はテールネット内の人間が行う前提。

デザインは試作モック（docs/shared-tasks.html）の見た目に合わせる。

一覧は「未完了」「完了」の2タブに分ける（2026-11-10 決定）。
各タスクはどちらか一方のタブにだけ出る（重複表示はしない）。
"""

import html
import json
import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from uuid import UUID

from psycopg.errors import ForeignKeyViolation
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import auth, minutes_match, project_repositories, services

JST = timezone(timedelta(hours=9))
READ_SCOPES = ["tasks:read", "identities:read", "documents:read"]
WRITE_SCOPES = READ_SCOPES + ["tasks:write"]

router = APIRouter()
router.include_router(project_repositories.router)

STATUS_LABELS = {
    "open": "未着手",
    "in_progress": "進行中",
    "done": "完了",
    "archived": "アーカイブ",
    "excluded": "除外",
}
ACTIVE_STATUSES = ("open", "in_progress")
DONE_STATUSES = ("done", "archived")
PRIORITY_LABELS = {"high": "高", "normal": "普通", "low": "低"}


@contextmanager
def _readonly():
    token = auth.set_current_agent({"name": "dashboard", "scopes": READ_SCOPES})
    try:
        yield
    finally:
        auth.reset_current_agent(token)


@contextmanager
def _writeable():
    token = auth.set_current_agent(
        {"name": "dashboard", "scopes": WRITE_SCOPES}
    )
    try:
        yield
    finally:
        auth.reset_current_agent(token)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _sort_key_active(task: dict, now: datetime):
    due = _parse_dt(task.get("due_at"))
    if due is not None and due < now:
        group = 0  # 期限切れ
    elif due is not None and due < now + timedelta(hours=48):
        group = 1  # 48時間以内に期限
    elif task["status"] == "in_progress":
        group = 2
    else:
        group = 3
    due_key = due.timestamp() if due is not None else float("inf")
    return (group, due_key, task.get("created_at") or "")


def _sort_key_done(task: dict):
    completed = _parse_dt(task.get("completed_at"))
    # 完了したものは新しい順。completed_at が無いものは後ろ。
    return (
        completed is None,
        -(completed.timestamp() if completed is not None else 0),
        task.get("created_at") or "",
    )


def _due_label(task: dict, today) -> str:
    due = _parse_dt(task.get("due_at"))
    if due is None:
        return "期限なし"
    due_date = due.astimezone(JST).date()
    text = due_date.isoformat()
    if task["status"] not in ACTIVE_STATUSES:
        return f"期限 {text}"
    diff = (due_date - today).days
    if diff < 0:
        return f'<span class="due-over">期限切れ {text}（{-diff}日前）</span>'
    if diff == 0:
        return f'<span class="due-over">期限：今日 {text}</span>'
    if diff == 1:
        return f'<span class="due-soon">期限：明日 {text}</span>'
    return f"期限 {text}"


async def _check_project_form(request: Request):
    if "project" in await request.form():
        raise HTTPException(409, "編集画面が更新されています。一覧を開き直してプロジェクトを選択してください。")


def _project_select(current: str | None) -> str:
    current_label = html.escape(current or "未設定")
    clear = '<option value="@clear">未設定にする</option>' if current else ""
    return (
        '<div data-repository-field><label>プロジェクト <select name="repository" data-repository>'
        f'<option value="">{current_label}</option>{clear}</select></label> '
        '<button type="button" data-repository-refresh>候補を更新</button> '
        '<small data-withdrawn role="alert" hidden>選んだリポジトリは候補から外れました。選び直してください。</small> '
        '<small role="status"></small></div>'
    )


_REPOSITORY_SCRIPT = """<script>
(() => {
  const endpoint = "/projects/repositories";
  let loading = null, timer;
  function fields() {
    return [...document.querySelectorAll("[data-repository-field]")].filter(field =>
      !field.closest("details:not([open])"));
  }
  function show(field, data) {
    const select = field.querySelector("select");
    const previous = select.value;
    select.querySelectorAll("[data-choice]").forEach(option => option.remove());
    for (const repo of data.repositories) {
      if (repo.name === select.options[0].text) continue;
      const option = new Option(repo.name, repo.name);
      option.dataset.choice = "";
      select.add(option);
    }
    select.value = previous;
    const warning = field.querySelector("[data-withdrawn]");
    warning.hidden = select.selectedIndex >= 0;
    if (!warning.hidden) {
      const missing = new Option(previous + "（候補外）", previous, false, true);
      missing.dataset.choice = "";
      missing.dataset.missing = "";
      select.add(missing);
    }
    select.setCustomValidity(warning.hidden ? "" : warning.textContent);
    let message = "";
    if (data.failed) message += "同期に失敗しました。PCで再試行します。";
    else if (!data.synced_at) message += "初回同期待ち。";
    if (data.requested > data.completed) {
      message += data.online ? "更新中…" : "PCの接続待ち。";
    } else if (!data.repositories.length) message += "共有リポジトリはありません。";
    if (data.synced_at) message += "最終同期 " + new Date(data.synced_at).toLocaleString("ja-JP");
    field.querySelector("[role=status]").textContent = message;
  }
  async function update() {
    clearTimeout(timer);
    if (!fields().length) return;
    try {
      if (!loading) loading = fetch(endpoint + "/status", {cache:"no-store"}).then(r => {
        if (!r.ok) throw new Error();
        return r.json();
      }).finally(() => {loading = null;});
      const data = await loading;
      fields().forEach(field => show(field, data));
      if (data.requested > data.completed) schedule(2000);
    } catch {
      fields().forEach(f => {f.querySelector("[role=status]").textContent = "同期状態を取得できません。";});
      schedule(5000);
    }
  }
  function schedule(delay) {
    clearTimeout(timer);
    if (fields().length) timer = setTimeout(update, delay);
  }
  document.addEventListener("toggle", event => {
    if (event.target instanceof HTMLDetailsElement && event.target.open &&
        event.target.querySelector("[data-repository-field]")) update();
  }, true);
  document.addEventListener("change", event => {
    const select = event.target;
    if (!select.matches("[data-repository]")) return;
    const missing = select.querySelector("[data-missing]");
    if (missing && !missing.selected) {
      missing.remove();
      select.setCustomValidity("");
      select.closest("[data-repository-field]").querySelector("[data-withdrawn]").hidden = true;
    }
  });
  document.addEventListener("click", async event => {
    const button = event.target.closest("[data-repository-refresh]");
    if (!button) return;
    button.disabled = true;
    try {
      const response = await fetch(endpoint + "/refresh", {
        method:"POST", headers:{"X-Requested-With":"fetch"}
      });
      if (!response.ok) throw new Error();
      // A status request started before the POST could return an older generation.
      if (loading) await loading.catch(() => {});
      await update();
    } catch {
      button.parentElement.querySelector("[role=status]").textContent = "更新を要求できません。もう一度お試しください。";
    } finally {
      button.disabled = false;
    }
  });
})();
</script>"""


def _completion_form(task: dict, tab: str, *, modal: bool) -> str:
    tab = "done" if tab == "done" else "active"
    cancel = ('<button type="button" data-cancel-completion>キャンセル</button>' if modal else
              f'<a href="/?tab={tab}">キャンセル</a>')
    return (
        f'<form class="edit" action="/tasks/{html.escape(task["id"])}/complete" method="post">'
        f'<strong>{html.escape(task["title"])}</strong>'
        f'<input type="hidden" name="tab" value="{tab}">'
        f'<input type="hidden" name="revision" value="{html.escape(task["updated_at"])}">'
        '<label>完了結果（任意）<textarea name="completion_result" rows="4" autofocus>\n'
        f'{html.escape(task.get("completion_result") or "")}</textarea></label>'
        f'<div><button type="submit">完了する</button> {cancel}</div></form>'
    )


def _ops_html(task: dict, identities: list, tab: str) -> str:
    """タスク詳細内の操作フォーム（状態変更・編集・統合）。"""
    tid = task["id"]
    status_opts = "".join(
        f'<option value="{s}"{" selected" if s == task["status"] else ""}>'
        f"{STATUS_LABELS[s]}</option>"
        for s in STATUS_LABELS
    )
    owner_opts = '<option value="">未定</option>' + "".join(
        f'<option value="{html.escape(i["id"], quote=True)}"'
        f'{" selected" if i["id"] == task.get("owner_identity_id") else ""}>'
        f"{html.escape(i['name'])}</option>"
        for i in identities
    )
    due = _parse_dt(task.get("due_at"))
    due_val = due.astimezone(JST).date().isoformat() if due else ""
    prio_opts = "".join(
        f'<option value="{p}"'
        f'{" selected" if p == (task.get("priority") or "normal") else ""}>'
        f"{PRIORITY_LABELS[p]}</option>"
        for p in PRIORITY_LABELS
    )
    merge_html = ""
    if task["status"] != "archived":
        merge_html = (
            '<p class="merge-instructions">統合　この行を、残したいタスクの行にドラッグ＆ドロップしてください。</p>'
            f'<form hidden data-merge method="post" action="/tasks/{tid}/merge">'
            f'<input type="hidden" name="tab" value="{tab}">'
            '<input type="hidden" name="target_id"></form>'
        )
    split_html = ""
    if task["status"] != "archived":
        split_html = (
            '<details><summary>分離</summary>'
            f'<form class="edit" method="post" action="/tasks/{tid}/split">'
            f'<input type="hidden" name="revision" value="{html.escape(task["updated_at"])}">'
            '<label>元のタスクに残す説明<textarea name="remaining" rows="4">'
            f'{html.escape(task.get("description") or "")}</textarea></label>'
            '<label>分離するタスクのタイトル<input name="title" required></label>'
            '<label>分離する作業の説明<textarea name="description"></textarea></label>'
            '<p>新しいタスクは未着手で作成し、担当・期限・案件・優先度・関連文書を引き継ぎます。</p>'
            '<button type="submit">分離して保存</button></form></details>'
        )
    result_html = ""
    if task["status"] == "done" or task.get("completion_result"):
        result_html = (
            f'<form class="edit" method="post" action="/tasks/{tid}/result">'
            f'<input type="hidden" name="revision" value="{html.escape(task["updated_at"])}">'
            f'<input type="hidden" name="tab" value="{tab}">'
            '<label>完了結果（任意）<textarea name="completion_result" rows="3">\n'
            f'{html.escape(task.get("completion_result") or "")}</textarea></label>'
            '<button type="submit">結果を保存</button></form>'
        )
    revision_input = f'<input type="hidden" name="revision" value="{html.escape(task["updated_at"])}">'
    complete_html = ""
    if task["status"] in ACTIVE_STATUSES:
        complete_html = (
            f'<form class="op" data-status-change method="post" action="/tasks/{tid}/status">{revision_input}'
            '<button name="status" value="done">完了にする</button></form>'
        )
    dialog = ""
    if task["status"] != "done":
        dialog = ('<dialog class="completion" aria-label="タスクの完了">'
                  + _completion_form(task, tab, modal=True) + '</dialog>')
    return (
        f'<div class="ops">{dialog}{complete_html}'
        f'<form class="op" data-status-change method="post" action="/tasks/{tid}/status">{revision_input}'
        f'<input type="hidden" name="tab" value="{tab}">'
        f'<label>状態 <select name="status" onchange="this.form.requestSubmit()">{status_opts}</select></label>'
        '<noscript><button type="submit">変更</button></noscript></form>'
        "<details><summary>編集</summary>"
        f'<form class="edit" method="post" action="/tasks/{tid}/edit">'
        f'<input type="hidden" name="tab" value="{tab}">'
        f'<label>タイトル <input type="text" name="title" required'
        f' value="{html.escape(task["title"], quote=True)}"></label>'
        f'<label>説明 <textarea name="description" rows="5">'
        f'{html.escape(task.get("description") or "")}</textarea></label>'
        f'<label>担当 <select name="owner_identity_id">{owner_opts}</select>'
        "</label>"
        f'<label>期限 <input type="date" name="due_at" value="{due_val}">'
        "</label>"
        f'{_project_select(task.get("project"))}'
        f'<label>優先度 <select name="priority">{prio_opts}</select></label>'
        '<button type="submit">保存</button></form></details>'
        f"{merge_html}{split_html}{result_html}</div>"
    )


def _owner_label(name: str) -> str:
    return "田子森" if name in ("manatago", "manatago（田子森）") else name


def _task_html(task: dict, number: int, owners: dict, today,
               identities: list, tab: str) -> str:
    status = task["status"]
    badge = (
        f'<span class="badge st-{status}">'
        f"{STATUS_LABELS.get(status, status)}</span>"
    )
    owner = html.escape(owners.get(task.get("owner_identity_id") or "", "未定"))
    source = html.escape(task.get("source") or "—")
    project = html.escape(task.get("project") or "—")
    priority = PRIORITY_LABELS.get(task.get("priority") or "normal", "普通")
    desc = task.get("description")
    desc_html = f'<p class="desc">{html.escape(desc)}</p>' if desc else ""
    done_cls = " done" if status == "done" else ""
    row_id = html.escape(task["id"], quote=True)
    label = html.escape(f'#{number} {task["title"]}', quote=True)
    target_attr = ' data-merge-target' if status not in ("archived", "excluded") else ""
    return (
        f'<details class="task{done_cls}"{target_attr} data-task-id="{row_id}" data-task-label="{label}">'
        f'<summary><span class="row-title"><span class="tnum">{number}</span>'
        f'{html.escape(task["title"])}</span><span class="row-owner" title="{owner}"><span class="sr-only">担当：</span>{owner}</span>{badge}</summary>'
        f'<div class="task-detail"><strong>{html.escape(task["title"])}</strong>'
        f'<div class="meta"><span>担当：{owner}</span>'
        f"<span>{_due_label(task, today)}</span>"
        f"<span>由来：{source}</span>"
        f"<span>プロジェクト：{project}</span>"
        f"<span>優先度：{priority}</span></div>"
        f"{desc_html}"
        f"{_ops_html(task, identities, tab)}"
        "</div></details>"
    )


RESEARCH_ITEMS = [
    # (マウント名, 入口ファイル, サイドバーの表示名, Pull 状態を見るリポジトリ名)
    ("ResearchJanken", "latest.html", "ResearchJanken（Ci-en）", "ResearchJanken"),
    ("ResearchJanken-dlsite", "latest.html", "ResearchJanken（DLsite）", "ResearchJanken"),
    ("ResearchLiveChat", "index.html", "ResearchLiveChat", "ResearchLiveChat"),
]


def _uriage_link() -> str:
    """売上ダッシュボード（/uriage、別コンテナの Streamlit）へのリンク。

    最終同期は Mac の同期スクリプトが書く sync_status.json から読む
    （URIAGE_DIR、既定 /uriage。読み取り専用マウント）。
    """
    base = os.environ.get("URIAGE_DIR", "/uriage")
    upd = ""
    try:
        with open(os.path.join(base, "sync_status.json"), encoding="utf-8") as f:
            synced = (json.load(f).get("synced_at") or "").strip()
        if synced:
            upd = f'<span class="upd">最終同期：{html.escape(synced)}</span>'
    except Exception:
        pass
    return f'<a href="/uriage/">売上ダッシュボード</a>{upd}'


def _research_sidebar() -> str:
    """左サイドバー。共有タスクへの導線と、Research サマリーへのリンク。

    最終更新は xvps 上の定期 Pull が書く pull_status.json から読む
    （RESEARCH_BASE_DIR、既定 /research。アプリへは読み取り専用マウント）。
    読めない場合は日時なしでリンクだけ出す。
    """
    base = os.environ.get("RESEARCH_BASE_DIR", "/research")
    status = {}
    try:
        with open(os.path.join(base, "pull_status.json"), encoding="utf-8") as f:
            status = json.load(f)
    except Exception:
        status = {}
    items = []
    for mount, entry, label, status_repo in RESEARCH_ITEMS:
        upd = ""
        head = ((status.get(status_repo) or {}).get("head") or "").strip()
        if head:
            parts = head.split()
            when = " ".join(parts[1:3]) if len(parts) >= 3 else head
            upd = f'<span class="upd">最終更新：{html.escape(when)}</span>'
        items.append(
            f'<a href="/research/view/{mount}/{entry}">{html.escape(label)}</a>{upd}'
        )
    return (
        '<div class="brand">twins works</div>'
        '<a href="/" class="active">共有タスク</a>'
        '<a href="/digest">朝の速報</a>'
        '<div class="sec">売上</div>'
        + _uriage_link()
        + '<div class="sec">Research サマリー</div>'
        + "".join(items)
        + '<p class="foot">サマリーは xvps 上の clone から配信しています（毎時自動 Pull）。</p>'
    )


_DRAG_MERGE_SCRIPT = """<script>
(() => {
  const rows = document.querySelectorAll("[data-task-id]");
  let dragging = null;
  let submitting = false;

  function merge(source, target) {
    if (submitting) return;
    if (!window.confirm(source.dataset.taskLabel + " を " + target.dataset.taskLabel + " に統合します。元のタスクをアーカイブしますか？")) return;
    submitting = true;
    const form = source.querySelector("[data-merge]");
    form.elements.target_id.value = target.dataset.taskId;
    form.requestSubmit();
  }
  window.addEventListener("pageshow", () => { submitting = false; });

  for (const row of rows) {
    if (row.querySelector("[data-merge]")) {
      const summary = row.firstElementChild;
      summary.draggable = true;
      summary.addEventListener("dragstart", event => {
        dragging = row;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("application/x-twinsworks-task", row.dataset.taskId);
      });
      summary.addEventListener("dragend", () => {
        dragging = null;
        document.querySelector(".merge-target")?.classList.remove("merge-target");
      });
    }
    if (!row.hasAttribute("data-merge-target")) continue;
    row.addEventListener("dragover", event => {
      if (!dragging || dragging === row || submitting) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      row.classList.add("merge-target");
    });
    row.addEventListener("dragleave", event => {
      if (!row.contains(event.relatedTarget)) row.classList.remove("merge-target");
    });
    row.addEventListener("drop", event => {
      row.classList.remove("merge-target");
      if (!dragging || dragging === row) return;
      event.preventDefault();
      merge(dragging, row);
      dragging = null;
    });
  }
})();
</script>"""


_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>twins works 共有タスク管理</title>
<style>
  :root {{ --bg:#f6f5f2; --card:#fff; --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb;
    --open:#2563eb; --prog:#b45309; --done:#15803d; --arch:#6b7280; --danger:#dc2626; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,"Hiragino Kaku Gothic ProN","Noto Sans JP",sans-serif;
    background:var(--bg); color:var(--ink); }}
  header {{ background:#111827; color:#fff; padding:18px 24px; }}
  header h1 {{ margin:0; font-size:20px; }}
  header p {{ margin:4px 0 0; font-size:12px; color:#d1d5db; }}
  main {{ max-width:960px; margin:0 auto; padding:20px 16px 60px; }}
  .layout {{ display:flex; align-items:stretch; min-height:100vh; }}
  .side {{ width:232px; flex:0 0 232px; background:#111827; color:#e5e7eb; padding:18px 14px; position:sticky; top:0; height:100vh; overflow-y:auto; }}
  .side .brand {{ font-size:13px; font-weight:700; letter-spacing:.04em; color:#fff; margin:2px 6px 14px; }}
  .side a {{ display:block; color:#e5e7eb; text-decoration:none; padding:8px 10px; border-radius:8px; font-size:13px; margin-bottom:2px; }}
  .side a:hover {{ background:#1f2937; }}
  .side a.active {{ background:#1f2937; color:#fff; font-weight:700; }}
  .side .sec {{ font-size:11px; color:#9ca3af; margin:16px 6px 6px; letter-spacing:.05em; }}
  .side .upd {{ display:block; font-size:11px; color:#9ca3af; padding:0 10px; margin:-2px 0 6px; }}
  .side .foot {{ font-size:11px; color:#9ca3af; margin:18px 6px 0; line-height:1.6; }}
  .content {{ flex:1; min-width:0; }}
  @media (max-width:760px) {{ .layout {{ flex-direction:column; }} .side {{ width:auto; flex:none; height:auto; position:static; }} }}
  .counts {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }}
  .count {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; min-width:110px; }}
  .count b {{ display:block; font-size:22px; }}
  .count span {{ font-size:12px; color:var(--muted); }}
  .count.overdue b {{ color:var(--danger); }}
  section.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; margin-bottom:16px; }}
  h2 {{ font-size:15px; margin:0 0 12px; }}
  .new-task {{ margin:0 0 14px; }}
  .new-task > summary {{ display:inline-block; cursor:pointer; padding:8px 14px; border-radius:8px; font-size:14px; }}
  .tabs {{ display:flex; gap:6px; margin-bottom:14px; }}
  .tab {{ padding:8px 18px; border:1px solid var(--line); border-radius:999px;
          background:#f3f4f6; color:var(--ink); text-decoration:none; font-size:14px; }}
  .tab.active {{ background:#111827; color:#fff; border-color:#111827; font-weight:700; }}
  select {{ padding:8px 10px; border:1px solid #d1d5db; border-radius:8px; font-size:14px; background:#fff; }}
  button {{ cursor:pointer; border:0; border-radius:8px; padding:9px 16px; font-size:14px; }}
  .btn-primary {{ background:#111827; color:#fff; }}
  .filters {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
  .filters select {{ width:auto; }}
  .task {{ border-bottom:1px solid var(--line); }}
  .task > summary {{ display:grid; grid-template-columns:16px minmax(0, 1fr) 3.5rem 4.75rem; gap:.35rem; align-items:center; min-height:44px; padding:6px 4px; cursor:pointer; list-style:none; }}
  .task > summary::-webkit-details-marker {{ display:none; }}
  .task > summary::before {{ content:""; width:7px; height:7px; flex:none; border:solid currentColor;
    border-width:0 1.5px 1.5px 0; transform:rotate(-45deg); margin:0 4px; }}
  .task[open] > summary::before {{ transform:rotate(45deg); }}
  .task.merge-target {{ outline:2px solid var(--open); outline-offset:-2px; background:#eef2ff; }}
  .task > summary:hover {{ background:#f3f4f6; }}
  .task > summary:focus-visible {{ outline:2px solid var(--open); outline-offset:-2px; }}
  .row-title {{ flex:1; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; font-weight:600; }}
  .sr-only {{ position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }}
  .task > summary > .badge {{ justify-self:end; }}
  .row-owner {{ text-align:left; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13px; color:var(--muted); }}
  .task.done .row-title {{ color:var(--muted); }}
  .task-detail {{ padding:8px 12px 16px; overflow-wrap:anywhere; }}
  .task-detail select, .task-detail input, .task-detail textarea {{ max-width:100%; }}
  .tnum {{ display:inline-block; min-width:26px; text-align:center; background:#eef2ff; color:#3730a3; border-radius:6px; padding:1px 6px; margin-right:8px; font-size:13px; font-weight:700; }}
  .task .meta {{ font-size:12px; color:var(--muted); margin-top:4px; display:flex; gap:12px; flex-wrap:wrap; }}
  .task .desc {{ font-size:13px; margin:8px 0 0; white-space:pre-wrap; }}
  .badge {{ display:inline-block; font-size:11px; font-weight:700; padding:2px 8px; border-radius:999px; color:#fff; white-space:nowrap; }}
  .st-open {{ background:var(--open); }} .st-in_progress {{ background:var(--prog); }}
  .st-done {{ background:var(--done); }} .st-archived, .st-excluded {{ background:var(--arch); }}
  .due-over {{ color:var(--danger); font-weight:700; }}
  .due-soon {{ color:var(--prog); font-weight:700; }}
  .note {{ font-size:12px; color:var(--muted); line-height:1.7; }}
  .empty {{ color:var(--muted); font-size:13px; padding:12px 0; }}
  .ops {{ margin-top:10px; border-top:1px dashed var(--line); padding-top:10px;
    display:flex; flex-direction:column; gap:8px; }}
  dialog.completion {{ width:min(28rem, 90vw); border:1px solid var(--line); border-radius:10px; padding:18px; }}
  dialog.completion::backdrop {{ background:rgb(0 0 0 / 35%); }}
  .ops .op {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; font-size:13px; }}
  .ops label {{ display:flex; gap:6px; align-items:center; }}
  .ops select, .ops input[type="text"], .ops input[type="date"] {{ padding:6px 8px;
    border:1px solid #d1d5db; border-radius:8px; font-size:13px; background:#fff; }}
  .ops button {{ padding:6px 12px; font-size:13px; background:#f3f4f6;
    border:1px solid var(--line); color:var(--ink); }}
  .ops details summary, .ops .merge-instructions {{ font-size:13px; color:var(--muted); }}
  .ops details summary {{ cursor:pointer; }}
  .ops .merge-instructions {{ margin:0; }}
  .ops form.edit {{ display:flex; flex-direction:column; gap:8px; margin-top:8px; }}
  .ops form.edit label {{ align-items:flex-start; flex-direction:column; gap:4px; font-size:13px; }}
  .ops form.edit input[type="text"], .ops form.edit textarea {{ width:100%; }}
  .ops textarea {{ padding:8px; border:1px solid #d1d5db; border-radius:8px;
    font-size:13px; font-family:inherit; }}
</style>
</head>
<body>
<div class="layout">
<aside class="side">{sidebar}</aside>
<div class="content">
<header>
  <h1>twins works 共有タスク管理 <span style="font-weight:400;font-size:13px;">— manatagoとの共同事業</span></h1>
  <p>共通基盤で管理する共有タスクだけを表示します。各タスクの状態変更・編集・統合はこの画面からも、エージェント（MCP）経由でも行えます。</p>
</header>
<main>
  <div class="counts">{counts}</div>
  <section class="card">
    <h2>タスク一覧</h2>
    <p id="merge-hint"><strong>タスクの統合方法</strong>　確定後のタスクは、まとめたい行を残したい行にドラッグ＆ドロップして統合します。</p>
    <details class="new-task" id="new-task"{new_task_open}><summary class="btn-primary">新規登録</summary>
      <div class="ops"><form class="edit" action="/tasks" method="post">
        <label>タイトル（必須）<input type="text" name="title" required></label>
        <label>説明<textarea name="description" rows="3"></textarea></label>
        <label>担当<select name="owner_identity_id"><option value="">未定</option>{new_owner_options}</select></label>
        <label>期限<input type="date" name="due_at"></label>
        {new_project_select}
        <div><button type="submit">登録する</button></div>
      </form></div>
    </details>
    <div class="tabs">{tabs}</div>
    <form class="filters" method="get" action="/">
      <input type="hidden" name="tab" value="{tab}">
      <select name="status">
        <option value="">状態：標準表示</option>{status_options}
      </select>
      <select name="owner">
        <option value="">担当：すべて</option>{owner_options}
      </select>
      <select name="project">
        <option value="">プロジェクト：すべて</option>{project_options}
      </select>
      <button class="btn-primary" type="submit" style="padding:7px 14px;font-size:13px;">絞り込む</button>
    </form>
    <div style="margin-top:14px;">{tasks_html}</div>
  </section>
  <p class="note">未完了タブの並び順：期限切れ → 48時間以内に期限 → 進行中 → その他（期限順）。完了タブは完了した順（新しい順）です。台帳番号は登録順で固定され、タブや絞り込みでは変わりません。</p>
</main>
</div>
</div>
{repository_script}
{drag_merge_script}
<script>
document.addEventListener("submit", event => {{
  const form = event.target;
  if (!form.matches("form[data-status-change]") || form.elements.status.value !== "done") return;
  const dialog = form.parentElement.querySelector("dialog.completion");
  if (!dialog) return;
  event.preventDefault();
  form.reset();
  dialog.querySelector("form").reset();
  dialog.showModal();
}});
document.addEventListener("click", event => {{
  if (event.target.closest("[data-cancel-completion]")) event.target.closest("dialog").close();
}});
</script>
</body>
</html>"""


def _options(values, current, labels=None):
    out = []
    for v in values:
        sel = " selected" if v == current else ""
        label = (labels or {}).get(v, v)
        out.append(
            f'<option value="{html.escape(v, quote=True)}"{sel}>'
            f"{html.escape(label)}</option>"
        )
    return "".join(out)


@router.get("/", response_class=HTMLResponse)
def dashboard(tab: str | None = None, status: str | None = None,
              owner: str | None = None, project: str | None = None, new_task: bool = False):
    tab = tab if tab in ("done", "candidates") else "active"
    now = datetime.now(timezone.utc)
    today = now.astimezone(JST).date()
    with _readonly():
        all_tasks = minutes_match.dashboard_tasks()
        identities = [
            {**identity, "name": _owner_label(identity["name"])}
            for identity in services.identities_list()
        ]
        candidates = services.candidates_list() if tab == "candidates" else []
    owner = _owner_label(owner) if owner else owner
    owners = {i["id"]: i["name"] for i in identities}
    # 台帳番号は登録順（created_at 順）で固定する。タブ・絞り込みでは変わらない。
    numbers = {t["id"]: n for n, t in enumerate(all_tasks, start=1)}

    def _is_overdue(t):
        due = _parse_dt(t.get("due_at"))
        return (
            t["status"] in ACTIVE_STATUSES
            and due is not None
            and due.astimezone(JST).date() < today
        )

    def _is_due_today(t):
        due = _parse_dt(t.get("due_at"))
        return (
            t["status"] in ACTIVE_STATUSES
            and due is not None
            and due.astimezone(JST).date() == today
        )

    counts_html = "".join(
        f'<div class="count{" overdue" if label == "期限切れ" else ""}">'
        f"<b>{value}</b><span>{label}</span></div>"
        for label, value in [
            ("未着手", sum(1 for t in all_tasks if t["status"] == "open")),
            ("進行中", sum(1 for t in all_tasks if t["status"] == "in_progress")),
            ("完了", sum(1 for t in all_tasks if t["status"] == "done")),
            ("期限切れ", sum(1 for t in all_tasks if _is_overdue(t))),
            ("今日が期限", sum(1 for t in all_tasks if _is_due_today(t))),
        ]
    )

    active_count = sum(1 for t in all_tasks if t["status"] in ACTIVE_STATUSES)
    done_count = sum(1 for t in all_tasks if t["status"] in DONE_STATUSES)
    tabs_html = (
        f'<a class="tab{" active" if tab == "candidates" else ""}" href="/?tab=candidates">確定前</a>'
        '<a class="tab" href="/candidate-revisions">変更案</a>'
        f'<a class="tab{" active" if tab == "active" else ""}" href="/?tab=active">未完了（{active_count}）</a>'
        f'<a class="tab{" active" if tab == "done" else ""}" href="/?tab=done">完了（{done_count}）</a>'
    )

    tab_statuses = ACTIVE_STATUSES if tab == "active" else DONE_STATUSES
    standard_statuses = tab_statuses
    if tab == "active":
        tab_statuses = (*ACTIVE_STATUSES, "excluded")
    visible_statuses = (status,) if status in tab_statuses else standard_statuses
    tasks = [t for t in all_tasks if t["status"] in visible_statuses]
    if owner:
        tasks = [t for t in tasks if owners.get(t.get("owner_identity_id") or "") == owner]
    if project:
        tasks = [t for t in tasks if t.get("project") == project]
    if tab == "active":
        tasks.sort(key=lambda t: _sort_key_active(t, now))
    else:
        tasks.sort(key=_sort_key_done)

    if tasks and tab != "candidates":
        tasks_html = "\n".join(
            _task_html(
                t, numbers[t["id"]], owners, today,
                identities, tab,
            )
            for t in tasks
        )
    else:
        tasks_html = '<p class="empty">条件に合うタスクがありません。</p>'

    labels = STATUS_LABELS
    project_rows = all_tasks
    if tab == "candidates":
        labels = CANDIDATE_STATES
        tab_statuses = tuple(labels)
        project_rows = candidates
        visible_states = {status} if status in labels else {"pending", "held"}
        matcher = minutes_match.TaskMatcher(all_tasks)
        eligible = {task["id"]: task for task in all_tasks if task["status"] not in ("archived", "excluded")}

        def suggestions(candidate):
            saved = candidate.get("suggested_task_ids")
            if saved is None:
                return matcher.suggestions(candidate)
            return [
                task_id for task_id in saved if task_id in eligible
                and (not candidate["project"] or not eligible[task_id]["project"]
                     or candidate["project"] == eligible[task_id]["project"])
            ]

        tasks_html = "".join(
            _candidate_html(c, identities, all_tasks, numbers, status if status in labels else "",
                            suggestions(c))
            for c in candidates if c["state"] in visible_states
            and (not owner or owners.get(c["owner_identity_id"]) == owner)
            and (not project or c["project"] == project)
        ) or '<p class="empty">条件に合う候補がありません。</p>'

    return _PAGE.format(
        drag_merge_script=_DRAG_MERGE_SCRIPT,
        sidebar=_research_sidebar(),
        counts=counts_html,
        tabs=tabs_html,
        new_task_open=" open" if new_task else "",
        new_owner_options=_options(owners, "", owners),
        new_project_select=_project_select(None),
        tab=tab,
        status_options=_options(list(tab_statuses), status or "", labels=labels),
        owner_options=_options(sorted(set(owners.values())), owner or ""),
        project_options=_options(
            sorted({t["project"] for t in project_rows if t.get("project")}),
            project or "",
        ),
        tasks_html=tasks_html,
        repository_script=_REPOSITORY_SCRIPT,
    )


# ------------------------------------------------------------- 朝の速報


def _digest_body_html(body: str) -> str:
    """速報本文（プレーンテキスト）を表示用 HTML にする。URL はリンク化。"""
    import re

    text = html.escape(body or "")
    text = re.sub(
        r"(https?://[^\s<]+)",
        r'<a href="\1" target="_blank" rel="noopener">\1</a>',
        text,
    )
    return text.replace("\n", "<br>\n")


_DIGEST_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>朝の速報 | twins works</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,"Hiragino Kaku Gothic ProN","Noto Sans JP",sans-serif;
    background:#f6f5f2; color:#1f2937; }}
  .layout {{ display:flex; align-items:stretch; min-height:100vh; }}
  .side {{ width:232px; flex:0 0 232px; background:#111827; color:#e5e7eb; padding:18px 14px; position:sticky; top:0; height:100vh; overflow-y:auto; }}
  .side .brand {{ font-size:13px; font-weight:700; letter-spacing:.04em; color:#fff; margin:2px 6px 14px; }}
  .side a {{ display:block; color:#e5e7eb; text-decoration:none; padding:8px 10px; border-radius:8px; font-size:13px; margin-bottom:2px; }}
  .side a:hover {{ background:#1f2937; }}
  .side a.active {{ background:#1f2937; color:#fff; font-weight:700; }}
  .side .sec {{ font-size:11px; color:#9ca3af; margin:16px 6px 6px; letter-spacing:.05em; }}
  .side .upd {{ display:block; font-size:11px; color:#9ca3af; padding:0 10px; margin:-2px 0 6px; }}
  .side .foot {{ font-size:11px; color:#9ca3af; margin:18px 6px 0; line-height:1.6; }}
  .content {{ flex:1; min-width:0; }}
  @media (max-width:760px) {{ .layout {{ flex-direction:column; }} .side {{ width:auto; flex:none; height:auto; position:static; }} }}
  header {{ background:#111827; color:#fff; padding:18px 24px; }}
  header h1 {{ margin:0; font-size:20px; }}
  main {{ max-width:860px; margin:0 auto; padding:20px 16px 60px; }}
  .card {{ background:#fff; border:1px solid #e5e7eb; border-radius:12px; padding:18px; }}
  .dates {{ display:flex; gap:6px; flex-wrap:wrap; margin-bottom:14px; }}
  .dates a {{ padding:6px 12px; border:1px solid #e5e7eb; border-radius:999px;
    background:#f3f4f6; color:#1f2937; text-decoration:none; font-size:13px; }}
  .dates a.active {{ background:#111827; color:#fff; border-color:#111827; font-weight:700; }}
  .digest-body {{ font-size:14px; line-height:1.8; }}
  .digest-body a {{ color:#2563eb; word-break:break-all; }}
  .empty {{ color:#6b7280; font-size:13px; }}
</style>
</head>
<body>
<div class="layout">
<aside class="side">{sidebar}</aside>
<div class="content">
<header><h1>朝の速報</h1></header>
<main>
  <div class="dates">{dates}</div>
  <section class="card">{body}</section>
</main>
</div>
</div>
</body>
</html>"""


@router.get("/digest", response_class=HTMLResponse)
def digest_page(date: str | None = None):
    with _readonly():
        digests = services.documents_list(
            source="morning_digest", kind="digest", limit=100, order="desc",
        )
        selected = None
        if digests:
            chosen = next(
                (d for d in digests if d.get("external_id") == date),
                digests[0],
            )
            selected = services.documents_get(chosen["id"])
    sidebar = _research_sidebar()
    sidebar = sidebar.replace('<a href="/" class="active">', '<a href="/">', 1)
    sidebar = sidebar.replace(
        '<a href="/digest">', '<a class="active" href="/digest">', 1,
    )
    if not digests:
        return _DIGEST_PAGE.format(
            sidebar=sidebar, dates="",
            body='<p class="empty">保存された速報がまだありません。</p>',
        )
    dates_html = "".join(
        f'<a href="/digest?date={html.escape(d.get("external_id") or "", quote=True)}"'
        f'{" class=\"active\"" if selected and d["id"] == selected["id"] else ""}>'
        f'{html.escape(d.get("external_id") or "")}</a>'
        for d in digests
    )
    body_html = (
        f'<div class="digest-body">'
        f'{_digest_body_html(selected.get("body") or "")}</div>'
        if selected and selected.get("body")
        else '<p class="empty">本文が保存されていません。</p>'
    )
    return _DIGEST_PAGE.format(
        sidebar=sidebar, dates=dates_html, body=body_html,
    )


# ------------------------------------------------------------- 書き込み操作


def _back(tab: str | None) -> RedirectResponse:
    target = "/?tab=done" if tab == "done" else "/?tab=active"
    return RedirectResponse(target, status_code=303)


def _error(message: str, status_code: int = 400) -> HTMLResponse:
    return HTMLResponse(
        "<!DOCTYPE html><html lang=\"ja\"><head><meta charset=\"utf-8\">"
        f"<title>エラー</title></head><body><p>{html.escape(message)}</p>"
        '<p><a href="/">タスク一覧へ戻る</a></p></body></html>',
        status_code=status_code,
    )


def _require_dashboard_origin(request: Request):
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        valid = site == "same-origin"
    else:
        origin = request.headers.get("origin")
        expected = os.environ.get("DASHBOARD_PUBLIC_ORIGIN") or f"{request.url.scheme}://{request.url.netloc}"
        valid = origin == expected
    if not valid:
        raise HTTPException(403, "タスク一覧から登録してください。")


@router.post("/tasks", dependencies=[Depends(_require_dashboard_origin), Depends(_check_project_form)])
def task_create(title: str = Form(...), description: str = Form(""),
                owner_identity_id: UUID | None = Form(None), due_at: date | None = Form(None),
                repository: str = Form("")):
    title = title.strip()
    if not title:
        return _error("タイトルを入力してください。")
    try:
        with _writeable():
            services.tasks_create(
                title, description=description.strip() or None,
                owner_identity_id=str(owner_identity_id) if owner_identity_id else None,
                due_at=f"{due_at.isoformat()}T00:00:00+09:00" if due_at else None,
                project=repository or None, source="手動登録", validate_repository=True,
            )
    except ForeignKeyViolation:
        return _error("選んだ担当者を確認してください。", 409)
    except ValueError as e:
        return _error(str(e))
    return _back("active")


@router.post("/tasks/{task_id}/status")
def task_status(task_id: str, status: str = Form(...),
                tab: str = Form("active"), revision: str = Form("")):
    try:
        if status == "done":
            # 確認画面にも一覧を開いた時点の版を引き継ぐ。
            with _readonly():
                task = services.tasks_get(task_id)
            if revision != task["updated_at"] or task["status"] == "done":
                return _error("タスクが更新されています。一覧を開き直して状態を確認してください。", 409)
            return HTMLResponse('<!doctype html><html lang="ja"><meta charset="utf-8">'
                                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                                '<title>タスクの完了</title><body>'
                                + _completion_form(task, tab, modal=False) + '</body></html>')
        with _writeable():
            services.tasks_update_status(task_id, status)
    except ValueError as e:
        return _error(str(e))
    return _back(tab)


@router.post("/tasks/{task_id}/edit", dependencies=[Depends(_check_project_form)])
def task_edit(task_id: str, title: str = Form(...),
              description: str = Form(""),
              owner_identity_id: str = Form(""),
              due_at: str = Form(""),
              repository: str = Form(""),
              priority: str = Form("normal"),
              tab: str = Form("active")):
    due = f"{due_at}T00:00:00+09:00" if due_at else ""
    try:
        with _writeable():
            services.tasks_update(
                task_id, title=title, description=description,
                owner_identity_id=owner_identity_id, due_at=due,
                project=project_repositories.project_change(repository), priority=priority,
                validate_repository=True,
            )
    except ValueError as e:
        return _error(str(e))
    return _back(tab)


@router.post("/tasks/{task_id}/complete")
def task_complete(task_id: str, revision: datetime = Form(...),
                  completion_result: str = Form(""), tab: str = Form("active")):
    try:
        with _writeable():
            services.tasks_complete(task_id, revision, completion_result)
    except services.TaskRevisionConflict as e:
        return _error(str(e), status_code=409)
    return _back(tab)


@router.post("/tasks/{task_id}/result")
def task_result(task_id: str, revision: datetime = Form(...),
                completion_result: str = Form(""), tab: str = Form("done")):
    try:
        with _writeable():
            services.tasks_update(task_id, completion_result=completion_result, revision=revision)
    except services.TaskRevisionConflict as e:
        return _error(str(e), status_code=409)
    except ValueError as e:
        return _error(str(e))
    return _back(tab)


@router.get("/tasks/{task_id}/merge", response_class=HTMLResponse)
def merge_preview(task_id: str, target_id: str | None = None, tab: str = "active"):
    """スクリプト無効時も、同じ統合処理へ進む前に宛先と方向を確認する。"""
    tab = "done" if tab == "done" else "active"
    with _readonly():
        tasks = minutes_match.dashboard_tasks()
    labels = {t["id"]: f'#{number} {html.escape(t["title"])}'
              for number, t in enumerate(tasks, start=1)}
    source = next((t for t in tasks if t["id"] == task_id), None)
    if not source or source["status"] == "archived":
        return _error("このタスクからは統合できません。")
    targets = {t["id"]: labels[t["id"]] for t in tasks
               if t["id"] != task_id and t["status"] not in ("archived", "excluded")}
    if target_id is None:
        title = "統合先を選ぶ"
        links = "".join(
            f'<li><a href="?tab={tab}&amp;target_id={html.escape(tid)}">{label}</a></li>'
            for tid, label in targets.items()
        )
        actions = f"<ul>{links}</ul>" if links else "<p>統合できる宛先がありません。</p>"
    elif target_id in targets:
        title = "統合の確認"
        actions = (
            f'<p>統合先：{targets[target_id]}</p><p>元のタスクはアーカイブされます。</p>'
            f'<form method="post" action="/tasks/{html.escape(task_id)}/merge">'
            f'<input type="hidden" name="target_id" value="{html.escape(target_id)}">'
            f'<input type="hidden" name="tab" value="{tab}">'
            '<button type="submit">統合する</button></form>'
        )
    else:
        return _error("このタスクを統合先に選択できません。")
    return (
        '<!doctype html><html lang="ja"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{title}</title><main><h1>{title}</h1><p>統合元：{labels[task_id]}</p>{actions}'
        f'<a href="/?tab={tab}">キャンセル</a></main></html>'
    )


@router.post("/tasks/{task_id}/merge")
def task_merge(task_id: str, target_id: str = Form(...),
               tab: str = Form("active")):
    try:
        with _writeable():
            services.tasks_merge(task_id, target_id)
    except ValueError as e:
        return _error(str(e))
    return _back(tab)


@router.post("/tasks/{task_id}/split")
def task_split(task_id: str, revision: str = Form(...), remaining: str = Form(""),
               title: str = Form(...), description: str = Form("")):
    try:
        with _writeable():
            services.tasks_split(task_id, revision, remaining, title, description)
    except ValueError as e:
        return _error(str(e))
    return _back("active")

CANDIDATE_STATES = {"pending": "確認待ち", "held": "保留", "dismissed": "見送り"}


def _candidate_html(c, identities, all_tasks, numbers, selected_status, suggestions):
    esc = html.escape
    labels = {t["id"]: f'#{numbers[t["id"]]} {t["title"]}'
              for t in all_tasks if t["status"] not in ("archived", "excluded")}
    target_options = _options(labels, "", labels)
    suggestion_html = ""
    if suggestions:
        suggested_labels = [labels[task_id] for task_id in suggestions]
        suggestion_html = f'<p>追記の提案：{esc("、".join(suggested_labels))}</p>'
        remaining_ids = [task_id for task_id in labels if task_id not in suggestions]
        target_options = (
            '<optgroup label="追記の提案">' + _options(suggestions, "", labels) + '</optgroup>'
            + ('<optgroup label="その他のタスク">' + _options(remaining_ids, "", labels)
               + '</optgroup>' if remaining_ids else '')
        )
    owner_names = {i["id"]: i["name"] for i in identities}
    owner_options = _options(owner_names, c["owner_identity_id"], owner_names)
    owner = esc(owner_names.get(c["owner_identity_id"], "未定"))
    due = _parse_dt(c["due_at"])
    date = due.astimezone(JST).date().isoformat() if due else ""
    link = c["locator"] or ""
    source = (f'<a href="{esc(link)}">元の議事録</a>' if link.startswith("https://")
              else esc(link))
    return (
        f'<details class="task"><summary><span class="row-title">{esc(c["title"])}</span>'
        f'<span class="row-owner" title="{owner}"><span class="sr-only">担当：</span>{owner}</span>'
        f'<span class="badge st-open">{CANDIDATE_STATES[c["state"]]}</span></summary><div class="task-detail">{source}'
        f'<div class="ops"><form class="edit" method="post" action="/candidates/{c["id"]}">'
        f'<input type="hidden" name="revision" value="{c["revision"]}">'
        f'<input type="hidden" name="filter_state" value="{esc(selected_status or "")}">'
        f'<label>タイトル<input type="text" name="title" required value="{esc(c["title"])}"></label>'
        f'<label>説明<textarea name="description">{esc(c["description"])}</textarea></label>'
        f'<label>担当<select name="owner"><option value="">未定</option>{owner_options}</select></label>'
        f'<label>期限<input type="date" name="due" value="{date}"></label>'
        f'{_project_select(c["project"])}'
        f'{suggestion_html}'
        f'<label>確定先<select name="target_id"><option value="">選択してください</option>'
        f'<option value="new">新規タスク</option>{target_options}</select></label>'
        '<div><button name="action" value="save">編集を保存</button> '
        '<button name="action" value="confirmed">確定</button> '
        '<button name="action" value="held">保留</button> '
        '<button name="action" value="pending">確認待ちに戻す</button> '
        '<button name="action" value="dismissed">見送り</button></div></form></div></div></details>'
    )


@router.post("/candidates/{candidate_id}", dependencies=[Depends(_check_project_form)])
def candidate_action(candidate_id: str, revision: int = Form(...), action: str = Form(...),
                     title: str = Form(...), description: str = Form(""), owner: str = Form(""),
                     repository: str = Form(""), due: str = Form(""), target_id: str = Form(""),
                     filter_state: str = Form("")):
    try:
        if action == "confirmed" and not target_id:
            raise ValueError("新規タスクまたは追記先を選択してください。")
        with _writeable():
            services.candidates_decide(candidate_id, revision, action, title, description, owner or None,
                                       project_repositories.project_change(repository), f"{due}T00:00:00+09:00" if due else None,
                                       None if target_id == "new" else target_id, validate_repository=True)
    except ValueError as exc:
        return _error(str(exc))
    suffix = "&status=" + filter_state if filter_state in CANDIDATE_STATES else ""
    return RedirectResponse("/?tab=candidates" + suffix, status_code=303)
