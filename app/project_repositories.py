"""共有タスクで選べる GitHub リポジトリ。認証と所属判定はサーバー側で行う。"""
import os
from concurrent.futures import ThreadPoolExecutor

import httpx


class RepositoryLookupError(ValueError):
    """GitHub から共有候補を取得できなかった。"""


def shared_repositories(client: httpx.Client, selected: str | None = None) -> list[str]:
    try:
        user = client.get("/user").raise_for_status().json()
        if user["login"].casefold() != "masahikoshinya":
            raise RepositoryLookupError("GitHub の認証アカウントを確認してください。")

        def shared(repo):
            name = repo["full_name"]
            if repo["owner"]["login"].casefold() == "manatago":
                return name
            response = client.get(f"/repos/{name}/collaborators/manatago")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            if response.status_code != 204:
                raise RepositoryLookupError("GitHub の共同作業者情報を確認できません。")
            return name

        names = set()
        page = 1
        while True:
            repos = client.get("/user/repos", params={
                "affiliation": "owner,collaborator,organization_member", "visibility": "all",
                "sort": "full_name", "direction": "asc", "page": page, "per_page": 100,
            }).raise_for_status().json()
            matches = [r for r in repos if selected is None or r["full_name"] == selected]
            with ThreadPoolExecutor(max_workers=4) as pool:
                names.update(name for name in pool.map(shared, matches) if name)
            if len(repos) < 100 or (selected is not None and matches):
                return sorted(names, key=str.casefold)
            page += 1
    except RepositoryLookupError:
        raise
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise RepositoryLookupError("GitHub の共有リポジトリを取得できません。") from exc


def load_repositories(selected: str | None = None) -> list[str]:
    token = os.environ.get("PROJECT_GITHUB_TOKEN")
    if not token:
        raise RepositoryLookupError("共有リポジトリ用の GitHub 認証を設定してください。")
    with httpx.Client(base_url="https://api.github.com", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
    }, timeout=10) as client:
        return shared_repositories(client, selected)


def project_change(value: str) -> str | None:
    if not value:
        return None
    if value == "@clear":
        return ""
    if value not in load_repositories(value):
        raise ValueError("選んだリポジトリは共有候補にありません。一覧を開き直してください。")
    return value
