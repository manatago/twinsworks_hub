#!/usr/bin/env bash
# 実行場所は本番の Compose チェックアウト。コミットと稼働確認を別々に記録する。
set -euo pipefail
umask 077
export GIT_TERMINAL_PROMPT=0
cd "${1:?本番チェックアウトのパスが必要です}"
state=$(git rev-parse --absolute-git-dir)/production-deploy
mkdir -p "$state"
exec 9>"$state/lock"
flock -n 9 || exit 0
[[ $(git branch --show-current) == main ]] || { echo "Deployment paused: expected main branch" >&2; exit 1; }
[[ -z $(git status --porcelain --untracked-files=normal) ]] || { echo "Deployment paused: checkout has local changes" >&2; exit 1; }
git fetch --quiet origin refs/heads/main:refs/remotes/origin/main
target=$(git rev-parse refs/remotes/origin/main)
if [[ -f "$state/verified" && $(cat "$state/verified") == "$target" && $(git rev-parse HEAD) == "$target" ]]; then
    exit 0
fi
git merge --ff-only "$target"
[[ $(git rev-parse HEAD) == "$target" ]]
docker compose build app worker uriage
docker compose up -d --wait --no-recreate db
backup_dir=backups/automatic
mkdir -p "$backup_dir"
if [[ ! -s "$backup_dir/$target.sql" ]]; then
    partial="$backup_dir/current.partial"
    trap 'rm -f -- "$partial"' EXIT
    docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$partial"
    [[ -s "$partial" ]]
    mv "$partial" "$backup_dir/$target.sql"
    trap - EXIT
    # この処理専用のダンプだけを新しい順に7件保持する。
    mapfile -t backups < <(ls -1t "$backup_dir"/*.sql)
    for old in "${backups[@]:7}"; do
        rm -- "$old"
    done
fi
docker compose up -d --wait db
docker compose stop app worker
bash scripts/apply_migrations.sh
docker compose up -d --no-deps app worker uriage
for attempt in {1..30}; do
    if curl --silent --fail --max-time 3 http://127.0.0.1:8000/health |
        python3 -c 'import json,sys; h=json.load(sys.stdin); sys.exit(not (h.get("status")=="ok" and h.get("db") is True))' 2>/dev/null &&
        docker compose ps --status running --services | grep -qx worker &&
        curl --silent --fail --max-time 3 http://127.0.0.1:8501/uriage/_stcore/health >/dev/null; then
        echo "$target" > "$state/verified.tmp"
        mv "$state/verified.tmp" "$state/verified"
        echo "Production verified: $target"
        exit 0
    fi
    sleep 2
done
echo "Production verification failed: $target" >&2
exit 1
