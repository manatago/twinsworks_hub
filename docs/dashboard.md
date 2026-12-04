# ダッシュボード（人間用）

- 共有タスクの一覧画面。アプリの `/` で表示する（https://xvps.tail90c25f.ts.net/ 、テールネット内のみ）。
- 公開先を変える場合は、Compose の `.env` に `DASHBOARD_PUBLIC_ORIGIN` を設定します。値はブラウザーから見えるスキーム・ホスト・必要ならポートまで（末尾のスラッシュなし）です。
- 各タブの「新規登録」からタイトルを入力して登録すると、「未完了」タブにタスクが表示される。エージェント（MCP）からも登録できる。状態変更・編集・統合も一覧画面から行える。
- 表示・操作ともサービス層（app/services.py）経由。ダッシュボード内部では合成エージェントとしてサービス層を呼び、読み取りは読み取りスコープ（tasks:read / identities:read / documents:read）のみ、書き込みのときだけ tasks:write を加える。
- 一覧は「未完了」「完了」の2タブに分ける（2026-11-10 決定）。各タスクはどちらか一方のタブにだけ表示する。未完了タブの並び順は「期限切れ → 48時間以内に期限 → 進行中 → その他（期限順）」、完了タブは完了した順（新しい順）。長期タスクも含め未完了は常に全件見える。優先度は並び順と一覧内の強調（期限切れの赤字、期限の相対表記）で示す。要約セクションのような二重表示は作らない。
- 絞り込みは status / owner / project のクエリパラメータと、完了・アーカイブを隠す指定。
- 見た目は試作モック（docs/shared-tasks.html）のデザインに合わせる（ダークヘッダー、件数カード、状態の色分けバッジ、台帳番号チップ、期限の相対表記）。モックの localStorage の仕組みは持ち込まない（操作はすべてサービス層経由で DB に反映される）。台帳番号は登録順（created_at 順）で固定し、絞り込みでは変わらない。
- 朝の速報ページ（2026-11-25 追加）：サイドバーの「朝の速報」から `/digest` で、基盤 DB に保存された速報（documents、source = "morning_digest"）を日付チップで切り替えて読める。既定は最新の日付。本文はプレーンテキストとして表示し、URL はリンク化する。
- 左サイドバー（2026-11-11 追加）：共有タスクへの導線と、Research サマリーへのリンクを置く。サマリーは xvps 上の clone（`~/research/<repo>`、manatago の GitHub 認証で毎時 Pull）をアプリへ読み取り専用マウントし、`/research/<repo>/` で配信フォルダだけを静的配信する（対象は ResearchJanken の Ci-en ウォッチと DLsite 販売サマリー、ResearchLiveChat）。サイドバーの「最終更新」は Pull スクリプトが書く `pull_status.json` の HEAD 日時を表示する。clone が無い環境では配信マウント自体を行わない。サマリーの HTML は生成物なので変更せず、サイドバーからの導線はコンソール側のラッパーページ（`/research/view/<repo>/<file>`、サイドバー＋iframe）で受ける。静的 URL に直接アクセスした場合は、配信時にだけ `<body>` 直後へ「← twins works コンソール」の戻るバーを差し込む（app/main.py の ResearchNavMiddleware。iframe 内表示は embed=1 でバーを付けない）。DLsite 販売サマリーには同ミドルウェアで操作性拡張も注入する（線にホバーで商品名のツールチップ、線をクリックで同じ data-series の凡例へスクロールして強調）。

### 編集画面のプロジェクト

タスクの「編集」と議事録候補のプロジェクト欄は、VPSに最後に同期した共有リポジトリの一覧を使います。新しい共有リポジトリは「候補を更新」で同期できます。編集内容は開いたまま保持し、PCの接続待ちや最終同期日時を表示します。登録済み案件を変更するには、候補を選んで保存してください。

#### VPSでの準備

[本番の更新手順](deploy.md)で `0009_repository_sync.sql` を適用し、appを更新します。VPS用のGitHubトークンは不要です。以前この用途で発行したトークンがあれば、用途を確認して外してください。

PCからの書き込みには基盤APIキーの `repositories:sync` スコープを使用します。議事録PC用キーを再利用する場合は、以下のSQLで対象の有効なキーのIDを確認し、その1件に権限を追加します。SQLは基盤DBで実行します。

```sql
SELECT id, name, scopes FROM agent_api_keys WHERE NOT revoked;
UPDATE agent_api_keys SET scopes = array_append(scopes, 'repositories:sync')
 WHERE id = '<議事録PC用キーのUUID>' AND NOT revoked
   AND NOT ('repositories:sync' = ANY(scopes));
```

#### このPCでの常駐設定

このPCのLinuxユーザーで `gh api user --jq .login` が `MasahikoShinya` となること、`/usr/bin/python3 -c 'import httpx'` が成功することを確認します。Ubuntuでhttpxがなければ `sudo apt install python3-httpx` で導入できます。リポジトリのルートで次を実行します。

```bash
install -Dm755 scripts/sync_project_repositories.py ~/.local/lib/twinsworks-hub/sync_project_repositories.py
install -Dm644 deploy/systemd/twinsworks-repository-sync.service ~/.config/systemd/user/twinsworks-repository-sync.service
systemctl --user daemon-reload
systemctl --user enable --now twinsworks-repository-sync.service
systemctl --user restart twinsworks-repository-sync.service
journalctl --user -u twinsworks-repository-sync.service -n 20
```

ユニットは `~/.config/twinsworks-minutes/mcp.key` を読み、テールネットのVPSへHTTPSで接続します。キーの保存先が異なる場合は `systemctl --user edit twinsworks-repository-sync.service` の `[Service]` に `Environment=MINUTES_MCP_KEY_FILE=/絶対パス` を指定して再起動します。ユーザーのログイン前から実行するLinux環境では `loginctl enable-linger "$USER"` を有効にします。WSL上ではディストリビューションとsystemdが稼働している必要があります。

PCは起動時と1時間ごとに一覧を取得します。その間も基盤の更新要求を30秒単位で待ち受けます。ボタンが押されるとDBの通知で接続が応答し、要求の世代を取得します。同期失敗時は前回の一覧を保持し、再接続時に保留分を処理します。401はキーの失効、403はスコープ、GitHub側の失敗はこのユーザーのgh認証・所属権限・API制限を確認してください。導入後は本番で「候補を更新」を押し、同期時刻と両オーナーの候補を確認します。

### タスクの統合

まとめたいタスクの行を、残したいタスクの行にドラッグします。両方の件名を確認して確定すると、説明と関連文書が統合先にまとまり、元の行はアーカイブされます。

### 行のドラッグ統合をローカルで検証する

リポジトリのルートで以下を実行します。Linux で Chromium の共有ライブラリも必要な場合は、ブラウザーの導入コマンドを `python -m playwright install --with-deps chromium` に置き換えてください。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt playwright
python -m playwright install chromium
python -m scripts.test_row_drag_merge
```
