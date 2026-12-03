# ダッシュボード（人間用）

- 共有タスクの一覧画面。アプリの `/` で表示する（https://xvps.tail90c25f.ts.net/ 、テールネット内のみ）。
- v1 は読み取り専用だったが、**2026-11-25 から状態変更・編集・統合もこの画面から行える**（タスクの新規登録はエージェント（MCP）経由のまま）。
- 表示・操作ともサービス層（app/services.py）経由。ダッシュボード内部では合成エージェントとしてサービス層を呼び、読み取りは読み取りスコープ（tasks:read / identities:read / documents:read）のみ、書き込みのときだけ tasks:write を加える。
- 一覧は「未完了」「完了」の2タブに分ける（2026-11-10 決定）。各タスクはどちらか一方のタブにだけ表示する。未完了タブの並び順は「期限切れ → 48時間以内に期限 → 進行中 → その他（期限順）」、完了タブは完了した順（新しい順）。長期タスクも含め未完了は常に全件見える。優先度は並び順と一覧内の強調（期限切れの赤字、期限の相対表記）で示す。要約セクションのような二重表示は作らない。
- 絞り込みは status / owner / project のクエリパラメータと、完了・アーカイブを隠す指定。
- 見た目は試作モック（docs/shared-tasks.html）のデザインに合わせる（ダークヘッダー、件数カード、状態の色分けバッジ、台帳番号チップ、期限の相対表記）。モックの localStorage の仕組みは持ち込まない（操作はすべてサービス層経由で DB に反映される）。台帳番号は登録順（created_at 順）で固定し、絞り込みでは変わらない。
- 朝の速報ページ（2026-11-25 追加）：サイドバーの「朝の速報」から `/digest` で、基盤 DB に保存された速報（documents、source = "morning_digest"）を日付チップで切り替えて読める。既定は最新の日付。本文はプレーンテキストとして表示し、URL はリンク化する。
- 左サイドバー（2026-11-11 追加）：共有タスクへの導線と、Research サマリーへのリンクを置く。サマリーは xvps 上の clone（`~/research/<repo>`、manatago の GitHub 認証で毎時 Pull）をアプリへ読み取り専用マウントし、`/research/<repo>/` で配信フォルダだけを静的配信する（対象は ResearchJanken の Ci-en ウォッチと DLsite 販売サマリー、ResearchLiveChat）。サイドバーの「最終更新」は Pull スクリプトが書く `pull_status.json` の HEAD 日時を表示する。clone が無い環境では配信マウント自体を行わない。サマリーの HTML は生成物なので変更せず、サイドバーからの導線はコンソール側のラッパーページ（`/research/view/<repo>/<file>`、サイドバー＋iframe）で受ける。静的 URL に直接アクセスした場合は、配信時にだけ `<body>` 直後へ「← twins works コンソール」の戻るバーを差し込む（app/main.py の ResearchNavMiddleware。iframe 内表示は embed=1 でバーを付けない）。DLsite 販売サマリーには同ミドルウェアで操作性拡張も注入する（線にホバーで商品名のツールチップ、線をクリックで同じ data-series の凡例へスクロールして強調）。

### 編集画面のプロジェクト

タスクの「編集」または議事録のタスク候補を開くと、GitHub から取得した共有リポジトリを選べます。現在の設定値は選び直すまで保持されます。過去の案件名での絞り込みも引き続き利用できます。

VPS の Compose 用 `.env` の `PROJECT_GITHUB_TOKEN` に、MasahikoShinya の名前で GitHub に認証できるトークンを設定してください。初回の導入では[本番の更新手順](deploy.md)に従い、アプリのビルドと DB マイグレーションを実行します。導入後にトークンだけを変更した場合は `docker compose up -d app` で再作成します。トークンは共有対象の非公開リポジトリを列挙でき、共同作業者を照会できるものを使います。`GET /user/repos` に含まれ、manatago が所有するか `GET /repos/{owner}/{repo}/collaborators/manatago` が 204 を返すものが選択対象です。取得に失敗すると編集欄に表示され、他の項目は引き続き保存できます。

### タスクの統合

まとめたいタスクの行を、残したいタスクの行にドラッグします。両方の件名を確認して確定すると、説明と関連文書が統合先にまとまり、元の行はアーカイブされます。キーボードやタッチ操作では、元の行を開き「統合先を選ぶ」で宛先行を選びます。この一覧には、別タブや現在の絞り込みの外にある統合可能なタスクも表示します。

### 行のドラッグ統合をローカルで検証する

リポジトリのルートで以下を実行します。Linux で Chromium の共有ライブラリも必要な場合は、ブラウザーの導入コマンドを `python -m playwright install --with-deps chromium` に置き換えてください。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt playwright
python -m playwright install chromium
python -m scripts.test_row_drag_merge
```
