"""担当者が追記先を選ぶための、日本語の正式タスク照合。"""
import re
import unicodedata

from . import auth, db

GENERIC_ACTION = re.compile(r"(?:確認|レビュー|調査|検討|対応|作業|実施|修正|更新|登録|整理|チェック)(?:を?(?:する|します))?")


def dashboard_tasks():
    """台帳番号と同じ順序で全件を返し、MCP のページ上限と分離する。"""
    auth.require_scope("tasks:read")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at, id"
        ).fetchall()
    return db.to_jsonable(rows)


def _normalized_text(value):
    text = unicodedata.normalize("NFKC", value or "").casefold().strip()
    text = text.strip("。、，,.!?！？「」『』（）()【】[]：:；;・ ").strip()
    return text


def _title_key(value):
    text = "".join(char for char in _normalized_text(value)
                   if not char.isspace() and not unicodedata.category(char).startswith("P"))
    remainder, actions = GENERIC_ACTION.subn(" ", text)
    words = re.findall(r"[^\W_]+", remainder)
    connectors = {"と", "の", "を", "し", "して", "や", "及び", "および", "または"}
    if actions:
        words = [word for word in words if word not in connectors]
    return text if words else ""


def _terms(value):
    # 同じ議事録のURLや「確認する」のような共通の語尾だけで追記を提案しない。
    text = _normalized_text(value)
    text = re.sub(r"https?://\S+", " ", text)
    text = GENERIC_ACTION.sub(" ", text)
    text = re.sub(r"(?:について|します|する)", " ", text)
    words = re.findall(r"[a-z0-9]+|[一-龥々ぁ-んァ-ヶー]+", text)
    terms = set()
    for word in words:
        if word.isascii():
            if len(word) >= 2:
                terms.add(word)
        else:
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
    return terms


def _similarity(a, b, minimum_shared=3):
    shared = len(a & b)
    if shared < minimum_shared:
        return 0
    return 2 * shared / (len(a) + len(b))


class TaskMatcher:
    """正式タスクの検索語は画面リクエストごとに一度だけ計算する。"""

    def __init__(self, tasks):
        self.records = [
            (task["id"], task.get("project") or "", _title_key(task["title"]), _terms(task["title"]),
             _terms(task.get("description")))
            for task in tasks if task["status"] not in ("archived", "excluded")
        ]

    def suggestions(self, candidate):
        title_key = _title_key(candidate["title"])
        title = _terms(candidate["title"])
        description = _terms(candidate.get("description"))
        project = candidate.get("project")
        matches = []
        for task_id, task_project, task_key, task_title, task_description in self.records:
            if project and task_project and project != task_project:
                continue
            # 長い説明に偶然同じ語が出た場合は、タイトル同士より強い類似を求める。
            rank = max(1 if title_key and title_key == task_key else 0,
                       _similarity(title, task_title),
                       0.8 * _similarity(description, task_title),
                       0.8 * _similarity(title, task_description),
                       0.7 * _similarity(description, task_description, minimum_shared=8))
            if rank >= 0.48:
                matches.append((rank, task_id))
        matches.sort(key=lambda pair: (-pair[0], pair[1]))
        return [task_id for _, task_id in matches[:3]]


def suggested_task_ids(conn, title, description, project):
    """候補の取込と同じトランザクション内で正式タスクを照合する。"""
    records = conn.execute(
        "SELECT id, title, description, project, status FROM tasks WHERE status NOT IN ('archived','excluded')"
    ).fetchall()
    candidate = {"title": title, "description": description, "project": project}
    return [str(task_id) for task_id in TaskMatcher(records).suggestions(candidate)]
