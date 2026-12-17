# 議事メモの知らせ：VPS の一覧にまとめ、Muse は読んで送るだけにする

- 計画：`docs/plans/minutes-notifications.md`（条件・テストの計画は計画を正とする。この仕様は、計画の条件を実装の約束事まで具体化したもの）
- Issue：作らない（公開のリポジトリ）

## 今の振る舞いと差

- 今：タスク案の登録・変更と、処理の失敗・停止を Muse に知らせる判断が Muse 側の設定に散っている。VPS には Muse が読める「知らせ」が無い。
- 期待：VPS が知らせを作って番号順の一覧に置き、Muse はそれを読んで送るだけにする。

## 約束事

### 表（`db/migrations/0011_notifications.sql`）

ファイル全体を `BEGIN;` 〜 `COMMIT;` で包む。どの文も再び流してよい形（`IF NOT EXISTS`・`ON CONFLICT DO NOTHING`）にする。

- `candidate_events`：`id BIGSERIAL PRIMARY KEY`、`candidate_id UUID NOT NULL REFERENCES task_candidates(id)`、`document_id UUID NOT NULL REFERENCES documents(id)`、`kind TEXT NOT NULL CHECK (kind IN ('added','changed'))`、`document_title TEXT NOT NULL`、`candidate_title TEXT NOT NULL`、`owner_name TEXT`、`changed_fields TEXT[] NOT NULL DEFAULT '{}'`、`created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()`、`notification_seq BIGINT`（まとめた知らせの番号。未処理は NULL）。
- `notifications`：`seq BIGSERIAL PRIMARY KEY`、`kind TEXT NOT NULL CHECK (kind IN ('candidates','run_problem','run_stale','run_reminder','run_recovered','test'))`、`message TEXT NOT NULL`、`created_at TIMESTAMPTZ NOT NULL`。
- `notification_state`：1行だけ（`id BOOLEAN PRIMARY KEY DEFAULT true CHECK (id)`）。列：`last_run_seq BIGINT NOT NULL`、`monitor_started_at TIMESTAMPTZ NOT NULL`、`last_success_at TIMESTAMPTZ`、`reports_since_success INTEGER NOT NULL DEFAULT 0`、`problem_open BOOLEAN NOT NULL DEFAULT false`、`problem_since TIMESTAMPTZ`、`problem_count INTEGER NOT NULL DEFAULT 0`、`problem_outcome TEXT`、`problem_stage INTEGER`、`problem_reason TEXT`、`stale_open BOOLEAN NOT NULL DEFAULT false`、`stale_since TIMESTAMPTZ`、`last_status_notice_at TIMESTAMPTZ`。初期化は `INSERT ... SELECT true, COALESCE((SELECT max(seq) FROM ingestion_runs), 0), now() ON CONFLICT (id) DO NOTHING`。
- `notification_reads`：`id BIGSERIAL PRIMARY KEY`、`agent_name TEXT`、`read_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()`、`after_seq BIGINT NOT NULL`、`last_seq BIGINT`（返した最後の番号。0件なら NULL）。

### 出来事の記録（`candidates_propose`）

- 新しい行を入れたとき、同じトランザクションで `_record_candidate_event(conn, candidate_id=..., document_id=..., kind="added", candidate_title=<タイトル>, owner_identity_id=<担当の ID か None>, changed_fields=[])` を呼ぶ。
- 既存の行を更新したとき、新しい `changes` が空でなく、更新前の `proposed_changes` と違えば、`kind="changed"`・`candidate_title=<候補の今のタイトル>`・`owner_identity_id=<候補の今の担当>`・`changed_fields=<changes のキー>` で呼ぶ。
- `_record_candidate_event` は、会議名（`documents.title`）と担当者の名前（`identities.name`、ID が無ければ NULL）を引いて写し、1行入れる。
- 項目の名前と順：`title` タイトル、`description` 説明、`owner_identity_id` 担当者、`due_at` 期日、`project` プロジェクト。

### まとめ：`notifications_collect(now=None, *, from_worker=False, lock_wait_seconds=None) -> list[int]`

- 権限を検査しない内部の処理。作った知らせの `seq` を作った順に返す。`now` が None なら DB の `clock_timestamp()` を使う。
- 1つの接続・1つのトランザクションで行う：`lock_wait_seconds` があれば `SET LOCAL lock_timeout` を設定し、`LOCK TABLE notifications IN SHARE ROW EXCLUSIVE MODE`、`notification_state` を `FOR UPDATE` で読み、下の順に処理して commit する。例外はそのまま上げる（何も残らない）。
- 知らせは `_insert_notification(conn, kind, message, now) -> int`、出来事の番号付けは `_mark_events(conn, event_ids, seq)`、状態の保存は `_save_notify_state(conn, state)` を通す（テストが途中の失敗を起こすため）。
- 順：(1) タスク案、(2) 報告を `seq` の順にたどる、(3) 停止、(4) 念押し。
  1. タスク案：`notification_seq IS NULL` の出来事を `id` の順に読み、会議ごとにまとめる。`from_worker` なら、会議の最後の出来事の `created_at` が `now - 30分` 以前の会議だけを使う。会議ごとに `candidates` を1件作り、その会議の出来事に番号を付ける。
  2. 報告：`last_run_seq` より大きい `ingestion_runs` を `seq` の順にたどる（計画の条件8・9・12）。success：問題か停止が開いていれば、更新前の状態から `run_recovered` を1件作り、両方閉じる。その後に `last_success_at=received_at`、`reports_since_success=0` とする。failure・partial：`reports_since_success+=1`。問題が閉じていれば開き（`problem_since=received_at`、`problem_count=1`）、`run_problem` を作る。開いていれば `problem_count+=1` し、`(stage, reason_code)` が直前と違えば `run_problem` を作る。どちらも直前の outcome・段・理由を更新する。最後に `last_run_seq` を進める。
  3. 停止：停止が閉じていて、`now - max(last_success_at, monitor_started_at) > 48時間` なら開き（`stale_since=now`）、`run_stale` を作る。
  4. 念押し：問題か停止が開いていて、このまとめで `run_problem`・`run_stale` を作っておらず、`now - last_status_notice_at > 24時間`（NULL なら作らない）なら、`run_reminder` を1件作る。
  - `run_problem`・`run_stale`・`run_reminder` を作ったら `last_status_notice_at=now` にする。
- 報告の後のまとめ：`ingestion_report_run` は報告を commit した後に `notifications_collect(lock_wait_seconds=5)` を呼び、どんな例外も握って（標準出力に種類だけ出して）応答を変えない。
- ワーカー：`workers.runner` は各回、取得の後に（取得の成否にかかわらず、取得の権限を外した後で）`services.notifications_collect(from_worker=True)` を呼ぶ。例外でもループを続ける。

### 本文（日時は日本時間 `YYYY-MM-DD HH:MM`）

- `candidates`：
  ```
  【議事メモのタスク案】<会議名>
  ■ 新しい案
  ・<タイトル>（担当：<名前>）        ← 担当が分からなければ「（担当：…）」を付けない
    変わる項目：<項目、…>             ← 同じ案に変更案の出来事もあるときだけ
  確認画面：https://xvps.tail90c25f.ts.net/?tab=candidates
  ■ 変更案
  ・<タイトル>（変わる項目：<項目、…>）
  確認画面：https://xvps.tail90c25f.ts.net/candidate-revisions
  ```
  見出しは出来事のある方だけ。同じ案の出来事が複数あれば1行にまとめ、変わる項目は和集合を決まった順で書く。新しい案の出来事があれば新しい案として、その出来事の写しのタイトル・担当で載せる。変更案だけなら最初の変更案の出来事のタイトルで載せる。
- `run_problem`：`【議事メモの処理】問題が起きています` / `結果：<outcome>` / `段：<段> <段の名前>` / `理由：<reason_code>` / `続いた回数：<n>回` / `最初の日時：<日時>` / `対処：docs/meeting-minutes-runbook.md の「失敗したとき」`。段の名前は 1 準備・2 ローカル状態・3 抽出の実行・4 抽出の結果・5 送信。
- `run_stale`：`【議事メモの処理】48時間、成功の報告がありません` / `最後の成功：<日時>`（無ければ `最後の成功：移行の後は無し（監視の開始：<日時>）`）/ `その後に受けた報告：<n>回`。
- `run_reminder`：`【議事メモの処理】まだ直っていません` の後に、開いている期間ごとに `・問題：最初の日時 <日時>、続いた回数 <n>回`、`・停止：始まった日時 <stale_since>、最後の成功 <日時か「移行の後は無し」>、その後に受けた報告 <n>回`。
- `run_recovered`：`【議事メモの処理】復旧しました` の後に、閉じた期間ごとに上と同じ形の行。
- `test`：`テスト通知 <seq>` / `作成：<日時>`。

### 一覧と試験

- `notifications_list(after_seq=0, limit=50) -> {"notifications": [{"seq", "kind", "created_at", "message"}], "latest_seq": int}`：`tasks:read`。引数は `type(x) is int` で検査（`0 <= after_seq <= 2**63 - 1`（BIGINT の範囲内）、`1 <= limit <= 200`）、外れたら ValueError で、読まれた記録は残さない。権限と引数の検査の後で、`notification_reads` に1行入れ、直近200件より古い行を消す（同じトランザクション）。
- `notifications_reads() -> {"reads": [...]}`：`ingestion:write`。`notification_reads` の直近20件を新しい順に返す。項目は `agent_name`・`read_at`・`after_seq`・`last_seq`。どの表も変えない。
- `notifications_send_test() -> {"seq": int, "reads": [...]}`：`ingestion:write`。`notifications` をまとめと同じロックで1件作る（ほかの表を変えない）。`reads` は `notifications_reads` と同じ取得処理で作る。
- MCP ツール：`notifications.list(after_seq: int = 0, limit: int = 50)`、`notifications.reads()`、`notifications.send_test()`。

### 配備

- `scripts/deploy_main.sh` でイメージを先に作り、`docker compose stop app worker` の直後に `bash scripts/apply_migrations.sh` を実行する。移行後に新しいアプリとワーカーを起動する。停止中に失敗した PC の送信は、次の回に outbox から再送され、新しいアプリが案の出来事を記録する。`docs/deploy.md` の手動の更新手順と処理順の説明も同じにする。
- 移行が失敗したときは、アプリとワーカーは止まったままにする（古いアプリを起こし直すと、出来事が抜ける時間が戻るため）。直して main を更新すれば次の確認で配備し直す。
- cron が動かすのはホスト側のコピー（`~/.local/bin/twinsworks-deploy-main`）なので、この PR の merge の前に、コピーを新しい `scripts/deploy_main.sh` に入れ替える（入れ替えないと、この配備は古い順で動く）。確かめ方：VPS で `diff ~/.local/bin/twinsworks-deploy-main <新しい scripts/deploy_main.sh>` が差分なし。本番のファイルを変える操作なので、実行の直前に利用者が決める（merge の指示と同じ時にまとめて聞く）。

## 計画から変えた条件

- F1（配備の順）：移行の直前にアプリとワーカーを止め、移行後に起動する。移行後に古いアプリが案を受け付けて出来事の記録が抜けるのを防ぐ。
- F2（条件17・22）：受け入れ確認では、表を更新しない `notifications.reads()` で読まれた記録を見る。試験の知らせは2通だけ作る。
- F3（条件16）：`after_seq` の上限を BIGINT の最大値にし、範囲外は ValueError にする。
- F4（条件11・12）：念押しと復旧の停止の行に、停止が始まった日時（`stale_since`）を含める。

- K4 の時刻：計画の「72h+2s で無し」は、念押しの条件11（最後の状態の知らせから24時間を超えたら作る）と合わない（48h+1s の停止から 24h+1s たつので作られる）。条件11を正とし、K4 のまとめの時刻を 0h・24h+1s・48h+1s・72h+1s・96h+3s にする（72h+1s は停止からちょうど24時間なので作らない）。計画の K4 も同じに直した。

## 変えるファイル

`db/migrations/0011_notifications.sql`、`app/services.py`、`app/mcp_server.py`、`workers/runner.py`、`docs/mcp-tools.md`、`docs/meeting-minutes-runbook.md`、`scripts/test_notifications.py`、`scripts/deploy_main.sh`、`docs/plans/minutes-notifications.md`、`docs/deploy.md`、この仕様。`docker-compose.yml` は変えない（ワーカーはすでに `DATABASE_URL` を持つ）。

## 完了条件と確かめ方

- 計画のテスト項目 T1〜T24・K1〜K5 が `scripts/test_notifications.py` で通り、`-rs` で skip が0件。
- 既存の `scripts/test_ingestion_runs.py`・`scripts/test_minutes_revisions.py`・`scripts/test_review_meeting_minutes.py` が通る。
- 手順書の Muse への指示文が1通だけで、計画の条件18の中身を持つ。`docs/mcp-tools.md` の名前・引数・権限・既定値がツールと一致する。
