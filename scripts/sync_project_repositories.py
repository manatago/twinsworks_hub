"""このPCの gh 認証で候補を集め、VPSへ送る常駐プロセス。"""
import logging
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlsplit

import httpx

HEARTBEAT_SECONDS = 30


class RepositoryLookupError(ValueError):
    """共有候補の取得が完了しなかった。"""


def shared_repositories(client: httpx.Client):
    if client.get("/user").raise_for_status().json()["login"].casefold() != "masahikoshinya":
        raise RepositoryLookupError("GitHub のログインアカウントを確認してください。")

    def shared(repo):
        name = repo["full_name"]
        if repo["owner"]["login"].casefold() != "manatago":
            response = client.get(f"/repos/{name}/collaborators/manatago")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            if response.status_code != 204:
                raise RepositoryLookupError("GitHub の共同作業者情報を確認できません。")
        return {"id": repo["id"], "name": name}

    by_id = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        page = 1
        while True:
            repos = client.get("/user/repos", params={
                "affiliation": "owner,collaborator,organization_member", "visibility": "all",
                "sort": "full_name", "direction": "asc", "page": page, "per_page": 100,
            }).raise_for_status().json()
            if not isinstance(repos, list):
                raise RepositoryLookupError("GitHub の応答が不正です。")
            for repo in pool.map(shared, repos):
                if repo:
                    by_id[repo["id"]] = repo
            if len(repos) < 100:
                return sorted(by_id.values(), key=lambda r: r["name"].casefold())
            page += 1


def collect():
    token = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"],
                           check=True, capture_output=True, text=True, timeout=15).stdout.strip()
    with httpx.Client(base_url="https://api.github.com", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
    }, timeout=15) as client:
        return shared_repositories(client)


def synchronize(client: httpx.Client, force: bool):
    reply = client.post("sync/wait", params={"force": force}).raise_for_status().json()
    generation = reply["generation"]
    if generation is None:
        return False
    try:
        with ThreadPoolExecutor(max_workers=1) as collector:
            job = collector.submit(collect)
            while not wait([job], timeout=HEARTBEAT_SECONDS).done:
                client.post("sync/heartbeat", params={"generation": generation}).raise_for_status()
            rows = job.result()
    except (OSError, subprocess.SubprocessError, httpx.HTTPError, ValueError, KeyError, TypeError):
        client.post("sync/result", json={"generation": generation, "repositories": None}).raise_for_status()
        raise
    client.post("sync/result", json={"generation": generation, "repositories": rows}).raise_for_status()
    return True


def run():
    url = os.environ["REPOSITORY_HUB_URL"].rstrip("/")
    parsed = urlsplit(url)
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path or
            not (parsed.scheme == "https" or (loopback and parsed.scheme == "http"))):
        raise ValueError("基盤の HTTPS URL を指定してください。")
    key_path = Path(os.environ["MINUTES_MCP_KEY_FILE"])
    next_sync = 0
    backoff = 5
    with httpx.Client(base_url=url + "/projects/repositories/", timeout=45) as client:
        while True:
            try:
                key = key_path.read_text().strip()
                if not key:
                    raise ValueError("基盤キーが空です。")
                client.headers["Authorization"] = "Bearer " + key
                if synchronize(client, time.monotonic() >= next_sync):
                    next_sync = time.monotonic() + 3600
                backoff = 5
            except (OSError, subprocess.SubprocessError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                # Keep keys, response bodies and private repository names out of journal output.
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                logging.warning("同期失敗 (%s)。%s秒後に再試行します。", status, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)


if __name__ == "__main__":
    run()
