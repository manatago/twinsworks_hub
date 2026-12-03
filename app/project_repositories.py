"""VPS に保存した共有リポジトリの候補と PC からの更新受付。"""
import os

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

from . import auth, db

router = APIRouter(prefix="/projects/repositories")
NO_CACHE = {"Cache-Control": "no-store"}


def snapshot():
    with db.connect() as conn:
        row = conn.execute("""
            SELECT repositories, requested, claimed, completed, synced_at, failed,
                   coalesce(last_seen > now() - interval '90 seconds', false) AS online
            FROM project_repository_sync WHERE singleton
        """).fetchone()
    return db.to_jsonable(row)


def load_repositories(selected: str | None = None):
    with db.connect() as conn:
        rows = conn.execute("""
            SELECT r->>'name' AS name FROM project_repository_sync,
                   jsonb_array_elements(repositories) AS r
             WHERE singleton AND (%s::text IS NULL OR r->>'name' = %s)
             ORDER BY lower(r->>'name')
        """, (selected, selected)).fetchall()
    return [r["name"] for r in rows]


def project_change(value: str) -> str | None:
    if not value:
        return None
    if value == "@clear":
        return ""
    if value not in load_repositories(value):
        raise ValueError("選んだリポジトリは共有候補にありません。一覧を開き直してください。")
    return value


@router.get("")
def repository_options():
    return JSONResponse(load_repositories(), headers=NO_CACHE)


@router.get("/status")
def repository_status():
    return JSONResponse(snapshot(), headers=NO_CACHE)


@router.post("/refresh")
def refresh(x_requested_with: str = Header("")):
    if x_requested_with != "fetch":
        raise HTTPException(403, "ダッシュボードから更新を要求してください。")
    with db.connect() as conn:
        row = conn.execute("""
            UPDATE project_repository_sync SET requested = greatest(requested, claimed + 1)
             WHERE singleton RETURNING requested
        """).fetchone()
        conn.execute("NOTIFY project_repository_refresh")
    return row


def require_sync_key(authorization: str | None = Header(None)):
    agent = auth.authenticate(authorization)
    if agent is None:
        raise HTTPException(401, "基盤の認証が必要です。")
    if "repositories:sync" not in agent["scopes"]:
        raise HTTPException(403, "repositories:sync 権限が必要です。")


@router.post("/sync/wait", dependencies=[Depends(require_sync_key)])
async def wait_for_work(force: bool = False):
    # Register before reading the durable cursor so a racing refresh cannot be missed.
    async with await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        await conn.execute("LISTEN project_repository_refresh")
        await conn.execute("""
            UPDATE project_repository_sync SET last_seen = now(),
                   requested = greatest(requested, completed + %s)
             WHERE singleton
        """, (int(force),))
        claim = """
            UPDATE project_repository_sync SET claimed = requested, last_seen = now(), failed = false
             WHERE singleton AND requested > completed RETURNING claimed
        """
        row = await (await conn.execute(claim)).fetchone()
        if not row:
            async for _ in conn.notifies(timeout=30, stop_after=1):
                break
            row = await (await conn.execute(claim)).fetchone()
    return {"generation": row[0] if row else None}


@router.post("/sync/heartbeat", dependencies=[Depends(require_sync_key)])
def heartbeat(generation: int):
    with db.connect() as conn:
        conn.execute("""
            UPDATE project_repository_sync SET last_seen = now()
             WHERE singleton AND claimed = %s AND completed < claimed
        """, (generation,))
    return {"ok": True}


class Repository(BaseModel):
    id: int = Field(gt=0, strict=True)
    name: str = Field(max_length=180, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class SyncResult(BaseModel):
    generation: int = Field(gt=0)
    # A null payload is a failed lookup. An empty list is a successful empty snapshot.
    repositories: list[Repository] | None

    @model_validator(mode="after")
    def unique_repositories(self):
        rows = self.repositories or []
        if len({r.id for r in rows}) != len(rows) or len({r.name.lower() for r in rows}) != len(rows):
            raise ValueError("リポジトリが重複しています。")
        return self


@router.post("/sync/result", dependencies=[Depends(require_sync_key)])
def receive_result(result: SyncResult):
    with db.connect() as conn:
        condition = " WHERE singleton AND claimed = %s AND completed < %s"
        generation = result.generation
        if result.repositories is None:
            updated = conn.execute("UPDATE project_repository_sync SET failed = true, last_seen = now()"
                                   + condition, (generation, generation))
        else:
            rows = [r.model_dump() for r in result.repositories]
            updated = conn.execute("""
                UPDATE project_repository_sync SET repositories = %s, completed = claimed,
                       synced_at = now(), last_seen = now(), failed = false
            """ + condition, (Jsonb(rows), generation, generation))
    return {"applied": updated.rowcount == 1}
