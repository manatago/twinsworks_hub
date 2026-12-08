# 売上ダッシュボード（uriage）

manatago の売上ダッシュボード（リポジトリ `manatago/manga_uriage`、Mac の `~/uriage`）を、
ポータルの `/uriage/` で閲覧専用に出す。共有情報として扱う（2026-12-08 合意）。

## 構成

```
Mac（~/uriage）                                   xvps
  launchd: DLsite/FANZA 取得（HTTP。保存済み Cookie を使い、常駐ブラウザなし）
  launchd: hub-sync（30分ごと）
    sqlite3 .backup → rsync over Tailscale  ──▶  /srv/uriage/{src,data/sales.db,data/thumbs,sync_status.json}
                                                    │ 読み取り専用マウント
                                                    ├─ uriage コンテナ（Streamlit, 127.0.0.1:8501, baseUrlPath=/uriage）
                                                    └─ app コンテナ（サイドバーの最終同期表示）
                                                  Tailscale Serve: /uriage → 127.0.0.1:8501/uriage
```

- 取得を VPS に移さない理由: 取得自体は HTTP だけで動くが、ログインが切れたときの再ログイン
  （DLsite は Google OAuth、FANZA は reCAPTCHA 付きで 5〜10 日ごと）は人が Mac 上で
  `scripts/login.sh` を実行して行うため。
- VPS 版は `URIAGE_READONLY=1` で動く。取得ボタンとキャラ属性の編集・保存は出さない
  （DB は同期のたびに上書きされるので、VPS 側で書いても消える）。
- コードもイメージに入れず同期で送る。ライブラリだけ `deploy/uriage/requirements.txt` で固定する。
  Mac 側でライブラリを上げたらここも揃えて main に入れる（自動デプロイで再ビルドされる）。

## 初回セットアップ（xvps、root）

```bash
install -d -o satoshi -g satoshi -m 755 /srv/uriage
# Mac から初回同期（~/uriage で）: scripts/sync_to_hub.sh --force
tailscale serve --bg --set-path /uriage http://127.0.0.1:8501/uriage
```

Mac 側は `scripts/install_launchd.sh` で `com.satoshi.uriage.hub-sync` を入れる。

## 確認

- `curl -s http://127.0.0.1:8501/uriage/_stcore/health`（xvps 上）→ `ok`
- Mac の同期ログ: `~/uriage/logs/launchd.hub-sync.{out,err}.log`
- 手動同期: `~/uriage/scripts/sync_to_hub.sh --force`
