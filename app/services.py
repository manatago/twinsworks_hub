"""サービス層。MCP ツール（将来はダッシュボードも）はここを呼ぶ。

権限チェック（require_scope）は各関数の入口で行い、API 側で強制する。
設計: docs/mcp-tools.md
"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import UUID

from psycopg.types.json import Jsonb

from . import auth, db
from .minutes_fields import JST, resolve_fields
from .minutes_match import suggested_task_ids

TASK_STATUSES = ("open", "in_progress", "done", "archived", "excluded")
TASK_PRIORITIES = ("low", "normal", "high")

_TASK_COLUMNS = (
    "id, title, description, status, owner_identity_id, due_at, source,"
    " project, priority, promoted_from, promoted_at, completed_at, completion_result,"
    " created_at, updated_at"
)
_DOCUMENT_COLUMNS = (
    "id, title, kind, locator, source, external_id, ingested_at, created_at"
)
_IDENTITY_COLUMNS = "id, kind, name, email, notes, status, created_at, updated_at"


def _row(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def _rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


# ---------------------------------------------------------------- tasks


def tasks_list(status: str | None = None, project: str | None = None,
               limit: int = 100) -> list[dict]:
    auth.require_scope("tasks:read")
    clauses, params = [], []
    if status:
        if status not in TASK_STATUSES:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    if project:
        clauses.append("project = %s")
        params.append(project)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = max(1, min(int(limit), 500))
    with db.connect() as conn:
        rows = _rows(
            conn,
            f"SELECT {_TASK_COLUMNS} FROM tasks{where}"
            " ORDER BY created_at ASC LIMIT %s",
            (*params, limit),
        )
    return db.to_jsonable(rows)


def tasks_get(task_id: str) -> dict:
    auth.require_scope("tasks:read")
    with db.connect() as conn:
        task = _row(conn, f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s",
                    (task_id,))
        if task is None:
            raise ValueError(f"task not found: {task_id}")
        docs = _rows(
            conn,
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents d"
            " JOIN task_documents td ON td.document_id = d.id"
            " WHERE td.task_id = %s ORDER BY d.created_at ASC",
            (task_id,),
        )
    task = db.to_jsonable(task)
    task["documents"] = db.to_jsonable(docs)
    return task


def _validate_task_fields(priority: str | None) -> None:
    if priority is not None and priority not in TASK_PRIORITIES:
        raise ValueError(f"invalid priority: {priority}")


def _insert_task(conn, *, title, description, owner_identity_id, due_at,
                 source, project, priority, promoted_from=None,
                 mark_promoted=False):
    return _row(
        conn,
        f"INSERT INTO tasks (title, description, owner_identity_id, due_at,"
        f" source, project, priority, promoted_from, promoted_at)"
        f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s,"
        f" CASE WHEN %s THEN now() ELSE NULL END)"
        f" RETURNING {_TASK_COLUMNS}",
        (title, description, owner_identity_id, due_at, source, project,
         priority, promoted_from, mark_promoted),
    )


def tasks_create(title: str, description: str | None = None,
                 owner_identity_id: str | None = None,
                 due_at: str | None = None, source: str | None = None,
                 project: str | None = None,
                 priority: str = "normal", *, validate_repository: bool = False) -> dict:
    auth.require_scope("tasks:write")
    _validate_task_fields(priority)
    with db.connect() as conn:
        if validate_repository:
            _lock_selected_project(conn, project)
        task = _insert_task(
            conn, title=title, description=description,
            owner_identity_id=owner_identity_id, due_at=due_at,
            source=source, project=project, priority=priority,
        )
    return db.to_jsonable(task)


def tasks_promote(promoted_from: str, title: str,
                  description: str | None = None,
                  owner_identity_id: str | None = None,
                  due_at: str | None = None, source: str | None = None,
                  project: str | None = None,
                  priority: str = "normal") -> dict:
    """個人側タスクの共有化（昇格）。共有側に正本を作る。

    個人側にリンクだけ残す処理は呼び出し側（個人側エージェント）が行う。
    """
    auth.require_scope("tasks:write")
    _validate_task_fields(priority)
    with db.connect() as conn:
        task = _row(
            conn,
            "SELECT id FROM tasks WHERE promoted_from = %s",
            (promoted_from,),
        )
        if task is not None:
            raise ValueError(f"already promoted: {promoted_from}")
        task = _insert_task(
            conn, title=title, description=description,
            owner_identity_id=owner_identity_id, due_at=due_at,
            source=source, project=project, priority=priority,
            promoted_from=promoted_from, mark_promoted=True,
        )
    return db.to_jsonable(task)


def _ledger_number(conn, task_id: str) -> int | None:
    """台帳番号（created_at 順、id でタイブレーク）を返す。"""
    row = _row(
        conn,
        "SELECT n FROM (SELECT id, ROW_NUMBER() OVER"
        " (ORDER BY created_at ASC, id ASC) AS n FROM tasks) ranked"
        " WHERE id = %s",
        (task_id,),
    )
    return int(row["n"]) if row else None


class TaskRevisionConflict(ValueError):
    """更新前提のタスク版が一致しない。"""


def _lock_selected_project(conn, project: str | None):
    if project:
        available = conn.execute("""
            SELECT singleton FROM project_repository_sync
             WHERE singleton AND repositories @> %s FOR SHARE
        """, (Jsonb([{"name": project}]),)).fetchone()
        if not available:
            raise ValueError("選んだリポジトリは共有候補にありません。一覧を開き直してください。")


def tasks_update(task_id: str, title: str | None = None,
                 description: str | None = None,
                 owner_identity_id: str | None = None,
                 due_at: str | None = None,
                 project: str | None = None,
                 priority: str | None = None,
                 completion_result: str | None = None,
                 revision: datetime | None = None, *,
                 validate_repository: bool = False) -> dict:
    """タスクの項目を部分的に修正する。

    None の項目は変更しない。due_at / owner_identity_id / project は
    空文字列を渡すと未設定（NULL）に戻す。状態の遷移は
    tasks_update_status を使うこと（ここでは扱わない）。
    """
    auth.require_scope("tasks:write")
    _validate_task_fields(priority)
    if title is not None and not title.strip():
        raise ValueError("title must not be empty")
    sets, params = [], []
    if title is not None:
        sets.append("title = %s")
        params.append(title)
    if description is not None:
        sets.append("description = %s")
        params.append(description or None)
    if owner_identity_id is not None:
        sets.append("owner_identity_id = %s")
        params.append(owner_identity_id or None)
    if due_at is not None:
        sets.append("due_at = %s")
        params.append(due_at or None)
    if project is not None:
        sets.append("project = %s")
        params.append(project or None)
    if priority is not None:
        sets.append("priority = %s")
        params.append(priority)
    if completion_result is not None:
        sets.append("completion_result = %s")
        params.append(completion_result or None)
    if not sets:
        raise ValueError("nothing to update")
    sets.append("updated_at = now()")
    where = "id = %s"
    params.append(task_id)
    if revision is not None:
        where += " AND updated_at = %s"
        params.append(revision)
    with db.connect() as conn:
        if validate_repository:
            _lock_selected_project(conn, project)
        task = _row(
            conn,
            f"UPDATE tasks SET {', '.join(sets)} WHERE {where} RETURNING {_TASK_COLUMNS}",
            params,
        )
        if task is None:
            if revision is not None:
                raise TaskRevisionConflict("タスクが更新されています。一覧を開き直して結果を確認してください。")
            raise ValueError(f"task not found: {task_id}")
    return db.to_jsonable(task)


def tasks_split(task_id: str, revision: str, remaining: str,
                title: str, description: str) -> None:
    auth.require_scope("tasks:write")
    if not title.strip():
        raise ValueError("分離するタスクのタイトルを入力してください。")
    with db.connect() as conn:
        source = _row(conn, f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s FOR UPDATE",
                      (task_id,))
        if not source or source["status"] == "archived":
            raise ValueError("このタスクは分離できません。")
        if revision != db.to_jsonable(source["updated_at"]):
            raise ValueError("元のタスクが更新されています。一覧を開き直してください。")
        child = _insert_task(
            conn, title=title.strip(), description=description,
            owner_identity_id=source["owner_identity_id"], due_at=source["due_at"],
            source=source["source"], project=source["project"], priority=source["priority"],
        )
        conn.execute(
            "INSERT INTO task_documents (task_id, document_id)"
            " SELECT %s, document_id FROM task_documents WHERE task_id = %s",
            (child["id"], task_id),
        )
        conn.execute("UPDATE tasks SET description = %s, updated_at = now() WHERE id = %s",
                     (remaining, task_id))


def tasks_merge(source_task_id: str, target_task_id: str) -> dict:
    """source タスクを target タスクへ統合する（2026-11-21 の手作業の定型化）。

    - target の説明末尾に、source の台帳番号・タイトル・説明を
      「統合された内訳」として追記する。
    - source に紐付く documents は target へ付け替える。
    - source は archived にし、説明末尾へ統合先の注記を残す
      （done にはしない。統合は完了ではないため）。
    戻り値は target（documents 付き）と source の要約。
    """
    auth.require_scope("tasks:write")
    if source_task_id == target_task_id:
        raise ValueError("cannot merge a task into itself")
    with db.connect() as conn:
        rows = _rows(conn, f"SELECT {_TASK_COLUMNS}, id = %s AS is_source FROM tasks "
                           "WHERE id IN (%s, %s) ORDER BY id FOR UPDATE",
                     (source_task_id, source_task_id, target_task_id))
        pair = {row["is_source"]: row for row in rows}
        source, target = pair.get(True), pair.get(False)
        if source is None:
            raise ValueError(f"task not found: {source_task_id}")
        if target is None:
            raise ValueError(f"task not found: {target_task_id}")
        if target["status"] in ("archived", "excluded"):
            raise ValueError("除外・アーカイブ済みのタスクには統合できません。")
        if source["status"] == "archived":
            raise ValueError("source task is already archived")
        source_no = _ledger_number(conn, source_task_id)
        target_no = _ledger_number(conn, target_task_id)

        breakdown = (
            f"\n\n【統合された内訳】#{source_no} {source['title']}"
        )
        if source.get("description"):
            breakdown += f"\n{source['description']}"
        new_target_desc = (target.get("description") or "") + breakdown
        conn.execute(
            "UPDATE tasks SET description = %s, updated_at = now()"
            " WHERE id = %s",
            (new_target_desc, target_task_id),
        )
        conn.execute(
            "INSERT INTO task_documents (task_id, document_id)"
            " SELECT %s, document_id FROM task_documents WHERE task_id = %s"
            " ON CONFLICT DO NOTHING",
            (target_task_id, source_task_id),
        )
        conn.execute(
            "DELETE FROM task_documents WHERE task_id = %s",
            (source_task_id,),
        )
        note = (
            f"\n\n【統合済み】#{target_no}「{target['title']}」へ統合されたため"
            "アーカイブ（完了ではない）。"
        )
        new_source_desc = (source.get("description") or "") + note
        merged_source = _row(
            conn,
            "UPDATE tasks SET status = 'archived', description = %s,"
            " updated_at = now()"
            f" WHERE id = %s RETURNING {_TASK_COLUMNS}",
            (new_source_desc, source_task_id),
        )
        docs = _rows(
            conn,
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents d"
            " JOIN task_documents td ON td.document_id = d.id"
            " WHERE td.task_id = %s ORDER BY d.created_at ASC",
            (target_task_id,),
        )
        target = _row(
            conn, f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s",
            (target_task_id,),
        )
    target = db.to_jsonable(target)
    target["documents"] = db.to_jsonable(docs)
    return {"target": target, "source": db.to_jsonable(merged_source)}


def tasks_complete(task_id: str, revision: datetime, result: str) -> dict:
    """表示時の版が一致するタスクの完了日時と結果を一括保存する。"""
    auth.require_scope("tasks:write")
    with db.connect() as conn:
        task = _row(
            conn, "UPDATE tasks SET status = 'done', completed_at = now(),"
                  " completion_result = %s, updated_at = now()"
                  " WHERE id = %s AND updated_at = %s AND status <> 'done'"
                  f" RETURNING {_TASK_COLUMNS}",
            (result or None, task_id, revision),
        )
        if task is None:
            raise TaskRevisionConflict("タスクが更新されています。一覧を開き直して内容を確認してください。")
    return db.to_jsonable(task)


def tasks_update_status(task_id: str, status: str) -> dict:
    auth.require_scope("tasks:write")
    if status not in TASK_STATUSES:
        raise ValueError(f"invalid status: {status}")
    with db.connect() as conn:
        task = _row(
            conn,
            "UPDATE tasks SET status = %s,"
            " completed_at = CASE WHEN %s = 'done' THEN now()"
            "                       WHEN status = 'done' THEN NULL"
            "                       ELSE completed_at END,"
            " updated_at = now()"
            f" WHERE id = %s RETURNING {_TASK_COLUMNS}",
            (status, status, task_id),
        )
        if task is None:
            raise ValueError(f"task not found: {task_id}")
    return db.to_jsonable(task)


# ------------------------------------------------------------ identities


def _identity_with_handles(conn, identity: dict) -> dict:
    handles = _rows(
        conn,
        "SELECT channel, handle, is_primary FROM identity_handles"
        " WHERE identity_id = %s ORDER BY channel, handle",
        (identity["id"],),
    )
    identity = dict(identity)
    identity["handles"] = handles
    return identity


def identities_list() -> list[dict]:
    auth.require_scope("identities:read")
    with db.connect() as conn:
        rows = _rows(
            conn,
            f"SELECT {_IDENTITY_COLUMNS} FROM identities ORDER BY created_at ASC",
        )
        result = [_identity_with_handles(conn, r) for r in rows]
    return db.to_jsonable(result)


def identities_resolve(handle: str, channel: str | None = None) -> dict:
    auth.require_scope("identities:read")
    clauses = ["h.handle = %s"]
    params: list = [handle]
    if channel:
        clauses.append("h.channel = %s")
        params.append(channel)
    with db.connect() as conn:
        row = _row(
            conn,
            f"SELECT i.id, i.kind, i.name, i.email, i.notes, i.status,"
            " i.created_at, i.updated_at FROM identities i"
            " JOIN identity_handles h ON h.identity_id = i.id"
            f" WHERE {' AND '.join(clauses)} LIMIT 1",
            tuple(params),
        )
        if row is None:
            raise ValueError(f"identity not found for handle: {handle}")
        result = _identity_with_handles(conn, row)
    return db.to_jsonable(result)


def identities_create(kind: str, name: str, email: str | None = None,
                      notes: str | None = None,
                      handles: list[dict] | None = None) -> dict:
    auth.require_scope("identities:write")
    if kind not in ("person", "agent", "service"):
        raise ValueError(f"invalid kind: {kind}")
    with db.connect() as conn:
        identity = _row(
            conn,
            "INSERT INTO identities (kind, name, email, notes)"
            f" VALUES (%s, %s, %s, %s) RETURNING {_IDENTITY_COLUMNS}",
            (kind, name, email, notes),
        )
        for h in handles or []:
            conn.execute(
                "INSERT INTO identity_handles"
                " (identity_id, channel, handle, is_primary)"
                " VALUES (%s, %s, %s, %s)",
                (identity["id"], h["channel"], h["handle"],
                 bool(h.get("is_primary", False))),
            )
        result = _identity_with_handles(conn, identity)
    return db.to_jsonable(result)


# ------------------------------------------------------------- documents


def documents_list(source: str | None = None, kind: str | None = None,
                   limit: int = 100, since: str | None = None,
                   order: str = "asc") -> list[dict]:
    auth.require_scope("documents:read")
    if order not in ("asc", "desc"):
        raise ValueError(f"invalid order: {order}")
    clauses, params = [], []
    if source:
        clauses.append("source = %s")
        params.append(source)
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    if since:
        clauses.append("created_at >= %s")
        params.append(since)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = max(1, min(int(limit), 500))
    with db.connect() as conn:
        rows = _rows(
            conn,
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents{where}"
            f" ORDER BY created_at {order.upper()} LIMIT %s",
            (*params, limit),
        )
    return db.to_jsonable(rows)


def documents_get(document_id: str) -> dict:
    auth.require_scope("documents:read")
    with db.connect() as conn:
        doc = _row(
            conn,
            f"SELECT {_DOCUMENT_COLUMNS}, body FROM documents WHERE id = %s",
            (document_id,),
        )
        if doc is None:
            raise ValueError(f"document not found: {document_id}")
    return db.to_jsonable(doc)


def documents_ingest(title: str, locator: str, kind: str | None = None,
                     source: str | None = None,
                     external_id: str | None = None,
                     task_id: str | None = None,
                     body: str | None = None) -> dict:
    """文書の登録。

    取り込む文書は原文ファイルを呼び出し側が VPS 上へ配置済みの前提で、
    locator だけを登録する。基盤の工程が生成する文書（朝の速報など）は
    body に本文を渡して DB に保存する（locator は参照名でよい）。

    source + external_id が既にあれば既存を返し、重複登録しない。
    """
    auth.require_scope("ingestion:write")
    with db.connect() as conn:
        created = True
        doc = None
        if source and external_id:
            doc = _row(
                conn,
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents"
                " WHERE source = %s AND external_id = %s",
                (source, external_id),
            )
            created = doc is None
        if doc is None:
            doc = _row(
                conn,
                "INSERT INTO documents (title, kind, locator, source,"
                " external_id, body) VALUES (%s, %s, %s, %s, %s, %s)"
                f" RETURNING {_DOCUMENT_COLUMNS}",
                (title, kind, locator, source, external_id, body),
            )
        if task_id:
            conn.execute(
                "INSERT INTO task_documents (task_id, document_id)"
                " VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (task_id, doc["id"]),
            )
    result = db.to_jsonable(doc)
    result["created"] = created
    return result


# ------------------------------------------------------------- ingestion


def ingestion_record_checkpoint(source: str,
                                last_external_id: str | None = None,
                                last_seen_at: str | None = None) -> dict:
    auth.require_scope("ingestion:write")
    with db.connect() as conn:
        row = _row(
            conn,
            "INSERT INTO ingestion_checkpoints"
            " (source, last_external_id, last_seen_at)"
            " VALUES (%s, %s, %s)"
            " ON CONFLICT (source) DO UPDATE SET"
            " last_external_id = COALESCE(EXCLUDED.last_external_id,"
            " ingestion_checkpoints.last_external_id),"
            " last_seen_at = COALESCE(EXCLUDED.last_seen_at,"
            " ingestion_checkpoints.last_seen_at),"
            " updated_at = now()"
            " RETURNING source, last_external_id, last_seen_at, updated_at",
            (source, last_external_id, last_seen_at),
        )
    return db.to_jsonable(row)


_RUN_REASONS = {
    1: {"config_invalid", "tool_unavailable"},
    2: {"history_invalid", "outbox_invalid", "state_io"},
    3: {"codex_failed", "codex_timeout", "codex_no_output"},
    4: {"invalid_json", "listing_incomplete", "invalid_result", "all_unprocessed"},
    5: {"publish_failed"},
}
_RUN_ERROR_TYPES = {
    "ValueError", "RuntimeError", "OSError", "PermissionError", "FileNotFoundError",
    "TimeoutError", "JSONDecodeError", "CalledProcessError", "TimeoutExpired",
    "KeyError", "TypeError", "URLError", "HTTPError", "UnicodeDecodeError", "Exception",
}

_INGESTION_RUN_COLUMNS = (
    "run_id, outcome, stage, reason_code, error_type, attempts, finished_at, received_at"
)


def ingestion_report_run(run_id: str, source: str, outcome: str, stage: int | None,
                         reason_code: str | None, error_type: str | None,
                         attempts: int, finished_at: str) -> dict:
    auth.require_scope("ingestion:write")
    if source != "meeting-minutes":
        raise ValueError("取得元が不正です。")
    if outcome not in ("success", "partial", "failure"):
        raise ValueError("実行結果が不正です。")
    if outcome == "success":
        if stage is not None or reason_code is not None:
            raise ValueError("成功時は段と理由コードを指定できません。")
    elif (type(stage) is not int or not 1 <= stage <= 5
          or not isinstance(reason_code, str) or not reason_code.strip()):
        raise ValueError("段と理由コードを指定してください。")
    if error_type is not None and (outcome != "failure" or error_type not in _RUN_ERROR_TYPES):
        raise ValueError("例外の種類は失敗時だけ、決まった名前で指定できます。")
    if outcome == "partial" and (stage, reason_code) != (4, "unprocessed_documents"):
        raise ValueError("一部失敗の段と理由コードが不正です。")
    if outcome == "failure" and reason_code not in _RUN_REASONS[stage]:
        raise ValueError("段と理由コードの組み合わせが不正です。")
    if type(attempts) is not int or not 0 <= attempts <= 3:
        raise ValueError("抽出の回数は0〜3の整数を指定してください。")
    try:
        parsed_id = UUID(run_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("実行 ID には UUID を指定してください。") from exc
    try:
        finished = datetime.fromisoformat(finished_at)
    except (ValueError, TypeError) as exc:
        raise ValueError("完了日時にはタイムゾーン付き ISO 日時を指定してください。") from exc
    if finished.utcoffset() is None:
        raise ValueError("完了日時にはタイムゾーン付き ISO 日時を指定してください。")
    try:
        finished = finished.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("完了日時が扱える範囲を外れています。") from exc
    if finished.year < 2000:
        raise ValueError("完了日時が扱える範囲を外れています。")
    with db.connect() as conn:
        # 先に確保した seq のコミットが遅れてページングから漏れるのを防ぐ。
        conn.execute("LOCK TABLE ingestion_runs IN SHARE ROW EXCLUSIVE MODE")
        conn.execute(
            "INSERT INTO ingestion_runs"
            " (run_id, source, outcome, stage, reason_code, error_type, attempts, finished_at, received_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())"
            " ON CONFLICT (run_id) DO NOTHING",
            (parsed_id, source, outcome, stage, reason_code, error_type, attempts, finished),
        )
    try:
        notifications_collect(lock_wait_seconds=5)
    except Exception as exc:
        print(f"notifications_collect: {type(exc).__name__}", flush=True)
    return {"id": run_id}


def ingestion_run_status(source: str) -> dict:
    auth.require_scope("tasks:read")
    with db.connect() as conn:
        row = _row(
            conn,
            f"""
            WITH last_success AS (
                SELECT seq, received_at FROM ingestion_runs
                WHERE source = %(source)s AND outcome = 'success'
                ORDER BY seq DESC LIMIT 1
            ), failing AS (
                SELECT seq, received_at FROM ingestion_runs
                WHERE source = %(source)s AND seq > COALESCE((SELECT seq FROM last_success), 0)
            )
            SELECT last_report.*,
                   (SELECT received_at FROM last_success) AS last_success_at,
                   (SELECT received_at FROM failing ORDER BY seq LIMIT 1) AS failing_since,
                   (SELECT count(*) FROM failing) AS consecutive_failures
            FROM (SELECT 1) AS status
            LEFT JOIN (
                SELECT {_INGESTION_RUN_COLUMNS} FROM ingestion_runs
                WHERE source = %(source)s ORDER BY seq DESC LIMIT 1
            ) AS last_report ON true
            """,
            {"source": source},
        )
    status = {key: row.pop(key) for key in ("last_success_at", "failing_since", "consecutive_failures")}
    status["last_report"] = row if row["run_id"] is not None else None
    return db.to_jsonable(status)


def ingestion_runs_list(source: str, after_seq: int = 0, limit: int = 100) -> list[dict]:
    auth.require_scope("tasks:read")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("取得件数は1〜500の整数を指定してください。")
    if type(after_seq) is not int:
        raise ValueError("after_seq は整数を指定してください。")
    with db.connect() as conn:
        rows = _rows(
            conn,
            f"SELECT seq, {_INGESTION_RUN_COLUMNS} FROM ingestion_runs"
            " WHERE source = %s AND seq > %s ORDER BY seq LIMIT %s",
            (source, after_seq, limit),
        )
    return db.to_jsonable(rows)


def _source_values(row):
    return db.to_jsonable({field: row[field] for field in
                           ("title", "description", "owner_identity_id", "project", "due_at")})


def _drive_revision(value):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        pass
    raise ValueError("議事録の更新日時にはタイムゾーンが必要です。")


def candidates_propose(document_id, item_key, title, description=None, owner_identity_id=None,
                       project="", due_at=None, owner_name=None, due_date=None, source_revision=None):
    auth.require_scope("tasks:write")
    if not item_key.strip() or not title.strip():
        raise ValueError("候補の識別子とタイトルが必要です。")
    timestamp = _drive_revision(source_revision)
    with db.connect() as conn:
        fields = resolve_fields(conn, owner_name, due_date)
        if owner_identity_id:
            fields["owner_identity_id"] = owner_identity_id
        if due_at:
            fields["due_at"] = _row(conn, "SELECT %s::timestamptz AS due_at", (due_at,))["due_at"]
        values = {"title": title.strip(), **fields}
        if description is not None:
            values["description"] = description
        if project:
            values["project"] = project
        source = db.to_jsonable(values)
        initial_source = {"description": "", **source}
        inserted = _row(conn, """INSERT INTO task_candidates
            (document_id,item_key,title,description,owner_identity_id,project,due_at,
             source_revision,reviewed_source,latest_source)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (document_id,item_key) DO NOTHING RETURNING id,state""",
            (document_id, item_key, title.strip(), description or "", fields.get("owner_identity_id"),
             project, fields.get("due_at"), timestamp, Jsonb(initial_source), Jsonb(initial_source)))
        if inserted:
            suggestions = suggested_task_ids(conn, title.strip(), description, project)
            conn.execute("UPDATE task_candidates SET suggested_task_ids=%s::uuid[] WHERE id=%s",
                         (suggestions, inserted["id"]))
            _record_candidate_event(
                conn, candidate_id=inserted["id"], document_id=document_id, kind="added",
                candidate_title=title.strip(), owner_identity_id=fields.get("owner_identity_id"),
                changed_fields=[],
            )
            return db.to_jsonable(inserted)
        row = _row(conn, "SELECT * FROM task_candidates WHERE document_id=%s AND item_key=%s "
                   "FOR UPDATE", (document_id, item_key))
        if timestamp and (not row["source_revision"] or timestamp > row["source_revision"]):
            # Pre-migration rows have no source snapshot. Their current human-reviewed values
            # are the conservative baseline; a new source can only propose differences.
            baseline = row["reviewed_source"] or _source_values(row)
            latest = {**(row["latest_source"] or baseline), **source}
            target = row
            if row["created_target"] and row["task_id"]:
                target = _row(conn, "SELECT * FROM tasks WHERE id=%s FOR SHARE", (row["task_id"],))
            current = _source_values(target)
            changes = {k: v for k, v in latest.items()
                       if baseline.get(k) != v and current.get(k) != v}
            reviewed = {key: baseline.get(key) if key in changes else value
                        for key, value in latest.items()}
            conn.execute("""UPDATE task_candidates SET source_revision=%s, reviewed_source=%s,
                    latest_source=%s, proposed_changes=%s,
                    revision=revision+CASE WHEN proposed_changes <> %s THEN 1 ELSE 0 END
                    WHERE id=%s""",
                    (timestamp, Jsonb(reviewed), Jsonb(latest),
                     Jsonb(changes), Jsonb(changes), row["id"]))
            if changes and changes != row["proposed_changes"]:
                _record_candidate_event(
                    conn, candidate_id=row["id"], document_id=document_id, kind="changed",
                    candidate_title=row["title"], owner_identity_id=row["owner_identity_id"],
                    changed_fields=list(changes),
                )
        return db.to_jsonable({"id": row["id"], "state": row["state"]})


def _record_candidate_event(conn, *, candidate_id, document_id, kind, candidate_title,
                            owner_identity_id, changed_fields):
    conn.execute(
        """
        INSERT INTO candidate_events
            (candidate_id, document_id, kind, document_title, candidate_title, owner_name, changed_fields)
        SELECT %s::uuid, documents.id, %s, documents.title, %s, identities.name, %s::text[]
        FROM documents
        LEFT JOIN identities ON identities.id = %s
        WHERE documents.id = %s
        """,
        (candidate_id, kind, candidate_title, changed_fields, owner_identity_id, document_id),
    )


def candidates_list():
    auth.require_scope("tasks:read")
    with db.connect() as conn:
        return db.to_jsonable(_rows(conn, """SELECT c.*, d.locator FROM task_candidates c
            JOIN documents d ON d.id=c.document_id WHERE c.state <> 'confirmed'
            ORDER BY c.created_at DESC, c.id"""))


def candidates_decide(candidate_id, revision, action, title, description, owner, project,
                      due_at, target_id, *, validate_repository: bool = False):
    auth.require_scope("tasks:write")
    if not title.strip() or action not in ("save", "held", "pending", "dismissed", "confirmed"):
        raise ValueError("タイトルまたは操作が無効です。")
    with db.connect() as conn:
        if validate_repository:
            _lock_selected_project(conn, project)
        row = _row(conn, "SELECT * FROM task_candidates WHERE id=%s FOR UPDATE", (candidate_id,))
        if not row or row["revision"] != revision or row["state"] == "confirmed":
            raise ValueError("他の操作で更新されています。一覧を開き直してください。")
        if project is None:
            project = row["project"]
        state = row["state"] if action == "save" else action
        task_id = None
        if state == "confirmed":
            if target_id:
                target = _row(conn, """UPDATE tasks SET description=concat_ws(E'\\n\\n',
                    NULLIF(description,''), %s::text), updated_at=now()
                    WHERE id=%s AND status NOT IN ('archived','excluded') RETURNING id""",
                    (title.strip() + ("\n" + description if description else ""), target_id))
                if not target:
                    raise ValueError("追記先のタスクを確認してください。")
            else:
                target = _insert_task(conn, title=title.strip(), description=description,
                                      owner_identity_id=owner, due_at=due_at, source="会議",
                                      project=project, priority="normal")
            task_id = target["id"]
            conn.execute("INSERT INTO task_documents VALUES (%s,%s) ON CONFLICT DO NOTHING",
                         (task_id, row["document_id"]))
        conn.execute("""UPDATE task_candidates SET state=%s,title=%s,description=%s,
                     owner_identity_id=%s,project=%s,due_at=%s,task_id=%s,created_target=%s,
                     suggested_task_ids=%s::uuid[],revision=revision+1
                     WHERE id=%s""",
                     (state, title.strip(), description, owner, project, due_at, task_id,
                      state == "confirmed" and not target_id,
                      suggested_task_ids(conn, title.strip(), description, project)
                      if state != "confirmed" else row["suggested_task_ids"], candidate_id))


def candidate_revisions_list():
    auth.require_scope("tasks:read")
    with db.connect() as conn:
        return db.to_jsonable(_rows(conn, """SELECT c.id,c.title,c.description,c.owner_identity_id,
            c.project,c.due_at,c.revision,c.created_target,c.state,c.task_id,c.source_revision,
            c.proposed_changes AS changes,d.locator,d.title AS document_title,
            t.updated_at AS task_version,t.title AS task_title,t.description AS task_description,
            t.owner_identity_id AS task_owner_identity_id,t.due_at AS task_due_at,
            t.project AS task_project,t.status AS task_status
            FROM task_candidates c JOIN documents d ON d.id=c.document_id
            LEFT JOIN tasks t ON t.id=c.task_id
            WHERE c.proposed_changes <> '{}'::jsonb ORDER BY c.source_revision DESC,c.id"""))


def candidate_revision_decide(candidate_id, revision, task_version, action):
    auth.require_scope("tasks:write")
    if action not in ("apply", "dismiss"):
        raise ValueError("操作を確認してください。")
    with db.connect() as conn:
        row = _row(conn, "SELECT * FROM task_candidates WHERE id=%s FOR UPDATE", (candidate_id,))
        if not row or row["revision"] != revision or not row["proposed_changes"]:
            raise ValueError("変更案が更新されています。一覧を開き直してください。")
        if row["task_id"]:
            task = _row(conn, "SELECT updated_at,status FROM tasks WHERE id=%s FOR UPDATE",
                        (row["task_id"],))
            if not task or db.to_jsonable(task["updated_at"]) != task_version:
                raise ValueError("正式タスクが更新されています。一覧を開き直してください。")
        if action == "apply":
            values = {**_source_values(row), **row["proposed_changes"]}
            if row["task_id"]:
                if task["status"] == "archived":
                    raise ValueError("正式タスクはアーカイブ済みです。変更案を見直してください。")
                if row["created_target"]:
                    # Keys come only from the fixed field list accepted by candidates_propose.
                    patch = row["proposed_changes"]
                    keys = [key for key in _source_values(row) if key in patch]
                    assignments = ", ".join(f"{key}=%s" for key in keys)
                    conn.execute(f"UPDATE tasks SET {assignments}, updated_at=now() WHERE id=%s",
                                 tuple(patch[key] for key in keys) + (row["task_id"],))
                else:
                    note = _revision_note(conn, row)
                    conn.execute("""UPDATE tasks SET description=concat_ws(E'\\n\\n',
                            NULLIF(description,''), %s::text), updated_at=now() WHERE id=%s""",
                                 (note, row["task_id"]))
            suggestions = suggested_task_ids(conn, values["title"], values["description"], values["project"])
            conn.execute("""UPDATE task_candidates SET title=%s,description=%s,owner_identity_id=%s,
                        project=%s,due_at=%s,suggested_task_ids=%s::uuid[] WHERE id=%s""",
                         (values["title"], values["description"], values["owner_identity_id"],
                          values["project"], values["due_at"], suggestions, candidate_id))
        conn.execute("""UPDATE task_candidates SET reviewed_source=latest_source,
                    proposed_changes='{}'::jsonb, revision=revision+1 WHERE id=%s""", (candidate_id,))


REVISION_FIELDS = {"title": "タイトル", "description": "説明", "owner_identity_id": "担当",
                   "project": "案件", "due_at": "期限"}


def _revision_note(conn, row):
    lines = [f"【議事録による訂正】{row['title']}"]
    for field, label in REVISION_FIELDS.items():
        if field in row["proposed_changes"]:
            value = row["proposed_changes"][field]
            if field == "owner_identity_id" and value:
                value = _row(conn, "SELECT name FROM identities WHERE id=%s", (value,))["name"]
            elif field == "due_at" and value:
                value = datetime.fromisoformat(value).astimezone(JST).strftime("%Y-%m-%d %H:%M")
            lines.append(f"{label}：{value or '未設定'}")
    return "\n".join(lines)


# ---------------------------------------------------------------- notifications

_CANDIDATE_FIELD_LABELS = {
    "title": "タイトル",
    "description": "説明",
    "owner_identity_id": "担当者",
    "due_at": "期日",
    "project": "プロジェクト",
}
_CANDIDATE_GRACE = timedelta(minutes=30)
_STALE_INTERVAL = timedelta(hours=48)
_REMINDER_INTERVAL = timedelta(hours=24)
_RUN_STAGE_LABELS = {1: "準備", 2: "ローカル状態", 3: "抽出の実行", 4: "抽出の結果", 5: "送信"}


def _notification_datetime(value):
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def _candidate_notification_message(events):
    by_candidate = defaultdict(list)
    for event in events:
        by_candidate[event["candidate_id"]].append(event)

    added, changed = [], []
    for candidate_events in by_candidate.values():
        first = candidate_events[0]
        addition = next((event for event in candidate_events if event["kind"] == "added"), None)
        fields = {field for event in candidate_events for field in event["changed_fields"]}
        labels = "、".join(label for field, label in _CANDIDATE_FIELD_LABELS.items() if field in fields)
        if addition:
            line = f"・{addition['candidate_title']}"
            if addition["owner_name"] is not None:
                line += f"（担当：{addition['owner_name']}）"
            added.append(line)
            if labels:
                added.append(f"  変わる項目：{labels}")
        else:
            changed.append(f"・{first['candidate_title']}（変わる項目：{labels}）")

    lines = [f"【議事メモのタスク案】{events[0]['document_title']}"]
    if added:
        lines.extend(["■ 新しい案", *added, "確認画面：https://xvps.tail90c25f.ts.net/?tab=candidates"])
    if changed:
        lines.extend(["■ 変更案", *changed, "確認画面：https://xvps.tail90c25f.ts.net/candidate-revisions"])
    return "\n".join(lines)


def _insert_notification(conn, kind, message, now) -> int:
    return _row(
        conn,
        "INSERT INTO notifications (kind, message, created_at) VALUES (%s, %s, %s) RETURNING seq",
        (kind, message, now),
    )["seq"]


def _mark_events(conn, event_ids, seq):
    conn.execute(
        "UPDATE candidate_events SET notification_seq = %s WHERE id = ANY(%s)",
        (seq, event_ids),
    )


def _save_notify_state(conn, state):
    conn.execute(
        """
        UPDATE notification_state SET
            last_run_seq = %(last_run_seq)s,
            last_success_at = %(last_success_at)s,
            reports_since_success = %(reports_since_success)s,
            problem_open = %(problem_open)s,
            problem_since = %(problem_since)s,
            problem_count = %(problem_count)s,
            problem_outcome = %(problem_outcome)s,
            problem_stage = %(problem_stage)s,
            problem_reason = %(problem_reason)s,
            stale_open = %(stale_open)s,
            stale_since = %(stale_since)s,
            last_status_notice_at = %(last_status_notice_at)s
        WHERE id
        """,
        state,
    )


def _last_success_text(state):
    last_success = state["last_success_at"]
    return _notification_datetime(last_success) if last_success is not None else "移行の後は無し"


def _status_notification_message(heading, state):
    lines = [f"【議事メモの処理】{heading}"]
    if state["problem_open"]:
        since = _notification_datetime(state["problem_since"])
        lines.append(f"・問題：最初の日時 {since}、続いた回数 {state['problem_count']}回")
    if state["stale_open"]:
        since = _notification_datetime(state["stale_since"])
        lines.append(
            f"・停止：始まった日時 {since}、最後の成功 {_last_success_text(state)}、"
            f"その後に受けた報告 {state['reports_since_success']}回"
        )
    return "\n".join(lines)


def _apply_notification_run(state, run):
    state["last_run_seq"] = run["seq"]
    if run["outcome"] == "success":
        message = None
        if state["problem_open"] or state["stale_open"]:
            message = _status_notification_message("復旧しました", state)
        state.update(
            last_success_at=run["received_at"], reports_since_success=0,
            problem_open=False, problem_since=None, problem_count=0,
            problem_outcome=None, problem_stage=None, problem_reason=None,
            stale_open=False, stale_since=None,
        )
        return "run_recovered", message

    stage, reason = run["stage"], run["reason_code"]
    new_problem = not state["problem_open"]
    signature_changed = (stage, reason) != (state["problem_stage"], state["problem_reason"])
    if new_problem:
        state.update(problem_open=True, problem_since=run["received_at"], problem_count=0)
    state["reports_since_success"] += 1
    state["problem_count"] += 1
    state.update(problem_outcome=run["outcome"], problem_stage=stage, problem_reason=reason)
    if not (new_problem or signature_changed):
        return "run_problem", None
    message = "\n".join([
        "【議事メモの処理】問題が起きています",
        f"結果：{run['outcome']}",
        f"段：{stage} {_RUN_STAGE_LABELS[stage]}",
        f"理由：{reason}",
        f"続いた回数：{state['problem_count']}回",
        f"最初の日時：{_notification_datetime(state['problem_since'])}",
        "対処：docs/meeting-minutes-runbook.md の「失敗したとき」",
    ])
    return "run_problem", message


def notifications_collect(now=None, *, from_worker=False, lock_wait_seconds=None) -> list[int]:
    created = []
    with db.connect() as conn:
        if lock_wait_seconds is not None:
            # set_config の第3引数 true は SET LOCAL と同じトランザクション内の設定。
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{lock_wait_seconds}s",))
        conn.execute("LOCK TABLE notifications IN SHARE ROW EXCLUSIVE MODE")
        state = _row(conn, "SELECT * FROM notification_state WHERE id FOR UPDATE")
        if now is None:
            now = _row(conn, "SELECT clock_timestamp() AS now")["now"]

        by_document = defaultdict(list)
        for event in _rows(conn, "SELECT * FROM candidate_events WHERE notification_seq IS NULL ORDER BY id"):
            by_document[event["document_id"]].append(event)
        for events in by_document.values():
            if from_worker and max(event["created_at"] for event in events) > now - _CANDIDATE_GRACE:
                continue
            seq = _insert_notification(conn, "candidates", _candidate_notification_message(events), now)
            _mark_events(conn, [event["id"] for event in events], seq)
            created.append(seq)

        status_notified = False
        for run in _rows(
            conn, "SELECT seq, outcome, stage, reason_code, received_at FROM ingestion_runs"
            " WHERE seq > %s ORDER BY seq", (state["last_run_seq"],),
        ):
            kind, message = _apply_notification_run(state, run)
            if message is not None:
                created.append(_insert_notification(conn, kind, message, now))
                if kind == "run_problem":
                    status_notified = True
                    state["last_status_notice_at"] = now

        monitor_started = state["monitor_started_at"]
        stale_start = max(monitor_started, state["last_success_at"] or monitor_started)
        if not state["stale_open"] and now - stale_start > _STALE_INTERVAL:
            last_success = _last_success_text(state)
            if state["last_success_at"] is None:
                last_success += f"（監視の開始：{_notification_datetime(monitor_started)}）"
            message = "\n".join([
                "【議事メモの処理】48時間、成功の報告がありません",
                f"最後の成功：{last_success}",
                f"その後に受けた報告：{state['reports_since_success']}回",
            ])
            created.append(_insert_notification(conn, "run_stale", message, now))
            state.update(stale_open=True, stale_since=now, last_status_notice_at=now)
            status_notified = True

        last_notice = state["last_status_notice_at"]
        if ((state["problem_open"] or state["stale_open"]) and not status_notified
                and last_notice is not None and now - last_notice > _REMINDER_INTERVAL):
            message = _status_notification_message("まだ直っていません", state)
            created.append(_insert_notification(conn, "run_reminder", message, now))
            state["last_status_notice_at"] = now

        _save_notify_state(conn, state)
    return created


def notifications_list(after_seq=0, limit=50) -> dict:
    agent = auth.require_scope("tasks:read")
    if type(after_seq) is not int or not 0 <= after_seq <= 2**63 - 1:
        raise ValueError("after_seq は0〜9223372036854775807の整数を指定してください。")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("取得件数は1〜200の整数を指定してください。")
    with db.connect() as conn:
        latest_seq = _row(conn, "SELECT COALESCE(max(seq), 0) AS seq FROM notifications")["seq"]
        rows = _rows(
            conn,
            "SELECT seq, kind, created_at, message FROM notifications"
            " WHERE seq > %s AND seq <= %s ORDER BY seq LIMIT %s",
            (after_seq, latest_seq, limit),
        )
        # 同時に読まれても200件に収まるよう、記録の追加と削除を直列化する。
        conn.execute("LOCK TABLE notification_reads IN SHARE ROW EXCLUSIVE MODE")
        conn.execute(
            "INSERT INTO notification_reads (agent_name, after_seq, last_seq) VALUES (%s, %s, %s)",
            (agent["name"], after_seq, rows[-1]["seq"] if rows else None),
        )
        conn.execute(
            "DELETE FROM notification_reads"
            " WHERE id < (SELECT id FROM notification_reads ORDER BY id DESC OFFSET 199 LIMIT 1)"
        )
    return db.to_jsonable({"notifications": rows, "latest_seq": latest_seq})


def _recent_notification_reads(conn):
    return _rows(
        conn, "SELECT agent_name, read_at, after_seq, last_seq FROM notification_reads"
        " ORDER BY id DESC LIMIT 20",
    )


def notifications_reads() -> dict:
    auth.require_scope("ingestion:write")
    with db.connect() as conn:
        reads = _recent_notification_reads(conn)
    return db.to_jsonable({"reads": reads})


def notifications_send_test() -> dict:
    auth.require_scope("ingestion:write")
    with db.connect() as conn:
        conn.execute("LOCK TABLE notifications IN SHARE ROW EXCLUSIVE MODE")
        row = _row(conn, "SELECT nextval(pg_get_serial_sequence('notifications', 'seq')) AS seq,"
                         " clock_timestamp() AS now")
        seq, now = row["seq"], row["now"]
        conn.execute(
            "INSERT INTO notifications (seq, kind, message, created_at) VALUES (%s, 'test', %s, %s)",
            (seq, f"テスト通知 {seq}\n作成：{_notification_datetime(now)}", now),
        )
        reads = _recent_notification_reads(conn)
    return db.to_jsonable({"seq": seq, "reads": reads})
