"""MCP サーバー（エージェント向けの主窓口）。

ツールは21個。実処理はサービス層（app.services）に委譲し、
権限チェックはサービス層で強制する。
"""

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field

from . import services

mcp = FastMCP(
    "twinsworks_hub",
    instructions=(
        "共有基盤（twinsworks_hub）の MCP サーバー。"
        "共有タスク・身元・共有文書の読み書きと、取り込みの記録に使う。"
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/mcp",
    # 公開は Tailscale Serve（テールネット内のみ）が担い、認証は API キーで
    # 行うため、SDK 側の Host 検証（DNS リバインディング保護）は無効化する。
    # これを有効にしたままだと *.ts.net のホスト名で接続できない。
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    ),
)


# ------------------------------------------------------------------ tasks


@mcp.tool(name="tasks.list")
def tasks_list(status: str | None = None, project: str | None = None,
               limit: int = 100) -> list[dict]:
    """共有タスク一覧。status・project で絞り込みできる。（要 tasks:read）"""
    return services.tasks_list(status=status, project=project, limit=limit)


@mcp.tool(name="tasks.get")
def tasks_get(task_id: str) -> dict:
    """タスク1件と、紐付く documents を返す。（要 tasks:read）"""
    return services.tasks_get(task_id)


@mcp.tool(name="tasks.create")
def tasks_create(title: str, description: str | None = None,
                 owner_identity_id: str | None = None,
                 due_at: str | None = None, source: str | None = None,
                 project: str | None = None,
                 priority: str = "normal") -> dict:
    """共有タスクを作成する。project は事業の区別。（要 tasks:write）"""
    return services.tasks_create(
        title=title, description=description,
        owner_identity_id=owner_identity_id, due_at=due_at, source=source,
        project=project, priority=priority,
    )


@mcp.tool(name="tasks.update")
def tasks_update(task_id: str, title: str | None = None,
                 description: str | None = None,
                 owner_identity_id: str | None = None,
                 due_at: str | None = None,
                 project: str | None = None,
                 priority: str | None = None,
                 completion_result: str | None = None) -> dict:
    """タスクの項目を修正する。渡した項目だけが変わる。
    due_at / owner_identity_id / project は空文字列で未設定に戻す。
    状態の変更は tasks.update_status を使う。（要 tasks:write）"""
    return services.tasks_update(
        task_id, title=title, description=description,
        owner_identity_id=owner_identity_id, due_at=due_at,
        project=project, priority=priority, completion_result=completion_result,
    )


@mcp.tool(name="tasks.merge")
def tasks_merge(source_task_id: str, target_task_id: str) -> dict:
    """source タスクを target タスクへ統合する。source の説明は target の
    説明末尾に「統合された内訳」として残り、紐付く documents は target へ
    付け替わる。source は archived になる（done にはならない）。
    （要 tasks:write）"""
    return services.tasks_merge(source_task_id, target_task_id)


@mcp.tool(name="tasks.update_status")
def tasks_update_status(task_id: str, status: str) -> dict:
    """タスクの状態を遷移させる（open / in_progress / done / archived / excluded）。
    （要 tasks:write）"""
    return services.tasks_update_status(task_id, status)


@mcp.tool(name="tasks.promote")
def tasks_promote(promoted_from: str, title: str,
                  description: str | None = None,
                  owner_identity_id: str | None = None,
                  due_at: str | None = None, source: str | None = None,
                  project: str | None = None,
                  priority: str = "normal") -> dict:
    """個人側タスクを共有化（昇格）し、共有側に正本を作る。
    promoted_from は個人側の参照情報。個人側にリンクだけ残す処理は
    呼び出し側で行う。（要 tasks:write）"""
    return services.tasks_promote(
        promoted_from=promoted_from, title=title, description=description,
        owner_identity_id=owner_identity_id, due_at=due_at, source=source,
        project=project, priority=priority,
    )


# ------------------------------------------------------------- identities


@mcp.tool(name="identities.list")
def identities_list() -> list[dict]:
    """身元一覧（handles を含む）。（要 identities:read）"""
    return services.identities_list()


@mcp.tool(name="identities.resolve")
def identities_resolve(handle: str, channel: str | None = None) -> dict:
    """handle（Slack ID・メールアドレス等）から身元を引く。
    （要 identities:read）"""
    return services.identities_resolve(handle, channel=channel)


@mcp.tool(name="identities.create")
def identities_create(kind: str, name: str, email: str | None = None,
                      notes: str | None = None,
                      handles: list[dict] | None = None) -> dict:
    """身元と handles を登録する。kind は person / agent / service。
    handles は {channel, handle, is_primary} の列。（要 identities:write）"""
    return services.identities_create(
        kind=kind, name=name, email=email, notes=notes, handles=handles,
    )


# -------------------------------------------------------------- documents


@mcp.tool(name="documents.list")
def documents_list(source: str | None = None, kind: str | None = None,
                   limit: int = 100, since: str | None = None,
                   order: str = "asc") -> list[dict]:
    """共有文書一覧。source・kind で絞り込みできる。since（ISO日時）を
    渡すと登録がそれ以降のものだけを返す。order="desc" で新しい順。
    蓄積が多い source の新着確認には since と desc を使うこと
    （既定の asc は古い方から limit 件で、新着が埋もれる）。
    （要 documents:read）"""
    return services.documents_list(
        source=source, kind=kind, limit=limit, since=since, order=order,
    )


@mcp.tool(name="documents.get")
def documents_get(document_id: str) -> dict:
    """文書1件のメタ情報と locator、本文（body、基盤内で生成した文書
    のみ）を返す。（要 documents:read）"""
    return services.documents_get(document_id)


@mcp.tool(name="documents.ingest")
def documents_ingest(title: str, locator: str, kind: str | None = None,
                     source: str | None = None,
                     external_id: str | None = None,
                     task_id: str | None = None,
                     body: str | None = None) -> dict:
    """文書を登録する。取り込み文書は原文ファイルを VPS 上へ配置し、
    locator で参照する。基盤内で生成した文書（朝の速報など）は body に
    本文を渡して DB に保存する。source + external_id で重複排除する
    （既存があればそれを返し、created=false になる）。
    （要 ingestion:write）"""
    return services.documents_ingest(
        title=title, locator=locator, kind=kind, source=source,
        external_id=external_id, task_id=task_id, body=body,
    )


# -------------------------------------------------------------- ingestion


@mcp.tool(name="ingestion.record_checkpoint")
def ingestion_record_checkpoint(source: str,
                                last_external_id: str | None = None,
                                last_seen_at: str | None = None) -> dict:
    """定期取得の最終位置（チェックポイント）を記録する。
    （要 ingestion:write）"""
    return services.ingestion_record_checkpoint(
        source=source, last_external_id=last_external_id,
        last_seen_at=last_seen_at,
    )


@mcp.tool(name="ingestion.report_run")
def ingestion_report_run(run_id: str, source: str, outcome: str, stage: int | None,
                         reason_code: str | None, error_type: str | None,
                         attempts: int, finished_at: str) -> dict:
    """議事メモの実行結果を記録する。同じ実行 ID の報告は1件だけ保存する。
    （要 ingestion:write）"""
    return services.ingestion_report_run(
        run_id, source, outcome, stage, reason_code, error_type, attempts, finished_at,
    )


@mcp.tool(name="ingestion.run_status")
def ingestion_run_status(source: str) -> dict:
    """最新の実行結果と、最後の成功以降の連続失敗を取得する。
    （要 tasks:read）"""
    return services.ingestion_run_status(source)


@mcp.tool(name="ingestion.runs_list")
def ingestion_runs_list(source: str, after_seq: int = 0, limit: int = 100) -> list[dict]:
    """指定した seq より後の実行結果を seq 順に取得する。
    （要 tasks:read）"""
    return services.ingestion_runs_list(source, after_seq, limit)


@mcp.tool(name="notifications.list")
def notifications_list(after_seq: Annotated[int, Field(strict=True)] = 0,
                       limit: Annotated[int, Field(strict=True)] = 50) -> dict:
    """議事メモの知らせを after_seq より後から番号順に取得する（tasks:read）。"""
    return services.notifications_list(after_seq, limit)


@mcp.tool(name="notifications.reads")
def notifications_reads() -> dict:
    """直近20件の読み取り記録を新しい順に返す（ingestion:write）。"""
    return services.notifications_reads()


@mcp.tool(name="notifications.send_test")
def notifications_send_test() -> dict:
    """試験の知らせを作り、通知番号と直近の読み取り記録を返す（ingestion:write）。"""
    return services.notifications_send_test()


@mcp.tool(name="candidates.propose")
def candidates_propose(document_id: str, item_key: str, title: str, description: str | None = None,
                       owner_identity_id: str | None = None, project: str = "",
                       due_at: str | None = None, owner_name: str | None = None,
                       due_date: str | None = None, source_revision: str | None = None) -> dict:
    """議事録から確認待ち候補を登録。更新版の同一項目は変更案として本人の確認を待つ。"""
    return services.candidates_propose(document_id, item_key, title, description,
                                      owner_identity_id, project, due_at, owner_name,
                                      due_date, source_revision)
