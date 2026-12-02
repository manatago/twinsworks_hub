"""議事メモに明示された担当・期限を候補欄の値に変換する。"""
from datetime import date, datetime, time, timezone, timedelta

JST = timezone(timedelta(hours=9))

# 共有台帳と Meet の表示名が異なるこの事業の参加者。
MEETING_NAMES = {
    "新谷昌彦": "新谷",
    "湯山弘": "manatago（田子森）",
    "manatago": "manatago（田子森）",
}


def resolve_fields(conn, owner_name: str | None = None, due_date: str | None = None) -> dict:
    fields = {}
    if due_date is not None:
        if not isinstance(due_date, str):
            raise ValueError("期限は YYYY-MM-DD で指定してください。")
        day = date.fromisoformat(due_date)
        if day.isoformat() != due_date:
            raise ValueError("期限は YYYY-MM-DD で指定してください。")
        fields["due_at"] = datetime.combine(day, time.min, tzinfo=JST)
    if owner_name:
        name = owner_name.strip()
        owners = conn.execute(
            """SELECT DISTINCT i.id FROM identities i
               LEFT JOIN identity_handles h ON i.id=h.identity_id
               WHERE i.status='active' AND (i.name IN (%s,%s) OR h.handle=%s)
               LIMIT 2""",
            (name, MEETING_NAMES.get(name, name), name),
        ).fetchall()
        if len(owners) == 1:
            fields["owner_identity_id"] = owners[0]["id"]
    return fields
