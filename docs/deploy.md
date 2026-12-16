# デプロイ手順

対象: manatago の VPS（本番）。開発時は手元の PC でも同じ手順で立てられる。

```bash
git clone https://github.com/manatago/twinsworks_hub.git
cd twinsworks_hub
cp .env.example .env   # パスワード等を設定する（.env は Git に入れない）
docker compose build app worker uriage
docker compose up -d --wait db
bash scripts/apply_migrations.sh && docker compose up -d --no-deps app worker uriage
```

- イメージビルドはデプロイ先で行う（Mac の ARM と VPS の x86 でアーキテクチャが違うため）
- アプリはホストの `127.0.0.1:8000` で待ち受ける。テールネット内への公開は Tailscale Serve で行う
- Postgres のポートは公開しない
- `uriage` コンテナは `/srv/uriage`（Mac から同期）が無いと起動しない。初回は [uriage.md](uriage.md) の手順で用意する

## バックアップ

```bash
bash scripts/backup_db.sh   # backups/ にダンプを出す（Git 管理外）
```

定期実行の方法（cron 等）と保管先は、運用開始時に決める。

## 更新

```bash
git pull &&
docker compose build app worker uriage &&
docker compose up -d --wait db &&
docker compose stop app worker &&
bash scripts/apply_migrations.sh &&
docker compose up -d --no-deps app worker uriage
```

どこかで失敗したら、その先へ進まない（ビルドや停止に失敗したまま移行しない）。

## main の自動反映

本番ユーザーの cron が毎分 GitHub の main を確認する。PCの起動やSSH共有接続は初回設定後の動作に不要。VPSにはリポジトリの読み取り権限と Docker Compose の実行権限が必要。

本番ホストにこのリポジトリの `scripts/deploy_main.sh` を `~/.local/bin/twinsworks-deploy-main` としてインストールし、既存の crontab に以下を1行追加する。デプロイスクリプト自体を変更した場合はホスト側のコピーも更新する。

```cron
* * * * * /bin/bash "$HOME/.local/bin/twinsworks-deploy-main" "$HOME/twinsworks_hub" 2>&1 | /usr/bin/logger -t twinsworks-deploy
```

ビルド、DBの起動・準備完了待ち、DBバックアップ、アプリとワーカーの停止、未適用の移行、Compose更新、DBを含むヘルスチェックの順で実行する。移行の間はアプリとワーカーを止める（移行の後に古いアプリが書き込むと、新しい表に残すべき記録が抜けるため）。移行が失敗したときは、アプリとワーカーは止まったままになる（PC の定期処理の送信は失敗し、outbox に残って次の回に送り直される）。原因を直して main を更新すれば、次の確認で配備し直す。成功したコミットを本番チェックアウトの `.git/production-deploy/verified` に記録し、失敗した場合は次の確認で再試行する。自動バックアップは `backups/automatic/` に成功した最新7件を保持する。手動バックアップは別に保管する。同時実行はロックで防ぐ。更新履歴は `journalctl -t twinsworks-deploy` で確認できる。
