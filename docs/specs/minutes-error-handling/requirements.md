# 議事メモのタスク化：エラー処理

- 計画：`docs/plans/minutes-error-handling.md`（条件・失敗の分け方・テストの計画は計画を正とする。この仕様は、計画の条件を実装の約束事まで具体化したもの）
- Issue：作らない（公開のリポジトリ）

## 今の振る舞いと差

- 今の振る舞い：
  - 1回の実行で Codex を1回だけ呼び、チェックに落ちると止まる。
  - 失敗は PC の中のログにだけ残る。
  - 全件確認は Codex の `listed` に任せている。
- 期待：
  - AI の出力が原因の失敗は、同じ回の中で3回までやり直す。
  - 毎回の結果を VPS に報告し、Muse が読める。
  - 全件確認は、スクリプトが件数で判定する。

## 約束事

### Codex の結果の形（指示文で指示し、スクリプトが確かめる）

- `list_succeeded`（真偽値）と `listed_count`（`list_folder` が対象を絞る前に返した件数）を必ず返す。`listed` は使わない。
- `unread`：本文を読めなかった・空だった文書の配列。各要素は `{"id": <文書 ID>, "reason": <理由>}`（どちらも空でない文字列）。省略は空の配列とみなす。配列でない、要素の形が違う、配列の中で ID が重複する、`processed` と同じ ID がある、のどれかなら全体の失敗（段4、`invalid_result`）とする。
- `retry`：これまでどおり要再確認事項の文字列の配列。結果（成功・一部失敗）の判定には使わない。
- 全件確認が成立する条件は、`list_succeeded is True`、`type(listed_count) is int`、`0 <= listed_count < 1000` のすべて。満たさなければ、全体の失敗（段4、`listing_incomplete`）とする。

### 採用した結果の状態

- 処理済みの文書：チェックを通った文書（今の `accepted`）。
- 未処理の文書：`unread` の文書と、チェックで除外した文書（今の `excluded`）。
- スクリプトが付ける確認事項（別文書の `changed` を `new` に直したときの文）だけを、`retry` ではなく `notes` に入れ、`review` にも書く。除外した文書の理由は、今と同じく `retry`・`review`・`error.log` に残す。`unread` の文書の理由も `retry` に足す。
- 判定は次のとおり。
  - 未処理の文書が無い：success
  - 処理済みと未処理の文書がどちらもある：partial（段4、`unprocessed_documents`）
  - 処理済みの文書が0件で、未処理の文書がある：failure（段4、`all_unprocessed`）。送信は0件。結果は今と同じく、除外の理由を付けて履歴に保存する（`excluded` を持つ履歴は、次の回の `seen` に入らず `previous` にも入らない今の仕組みで、次の回に拾い直す）
- `pending` は、success のときだけ消す。

### 段と理由のコード

| 段 | 理由のコード | 起きる操作 | やり直し |
|---|---|---|---|
| 1 | `config_invalid` | `preflight()` の中の `connection_settings()` | しない |
| 1 | `tool_unavailable` | 抽出の前に `shutil.which` で `bwrap`・`codex` が見つからない。起動時の `FileNotFoundError`・`PermissionError` | しない |
| 2 | `history_invalid` | 履歴（`review-*.json`）の読み込み・解析、履歴からの `seen`・`previous`・`known` と指示文の組み立て | しない |
| 2 | `outbox_invalid` | 前の回の outbox の読み込み・解析 | しない |
| 2 | `state_io` | 状態フォルダの作成・ロックの取得・`pending`・一時フォルダ・`extract-stderr.log` の作成・outbox の保存と退避・`inbox.md`・履歴への移動 | しない |
| 3 | `codex_failed` | `codex exec` が0以外で終わる | する |
| 3 | `codex_timeout` | `codex exec` の時間切れ | する |
| 3 | `codex_no_output` | 結果のファイルが無い・空 | する |
| 4 | `invalid_json` | 結果のファイルの読み取り（文字コードの不備を含む）と JSON の解析 | する |
| 4 | `listing_incomplete` | 全件確認の不成立 | する |
| 4 | `invalid_result` | 全体の形・`has_changes` の食い違いなど（今 `normalize_result` が全体を止める場合） | する |
| 4 | `all_unprocessed` | 処理済みの文書が0件で、未処理の文書がある | する（3回目の結果で判定） |
| 5 | `publish_failed` | `documents.ingest`・`candidates.propose`（outbox の送り直しを含む） | しない |

- 抽出の前に `preflight()` を1回呼ぶ。`preflight()` は `connection_settings()` と、`shutil.which` による `bwrap`・`codex` の確認を行い、失敗には段1の理由（`config_invalid` か `tool_unavailable`）を付ける。
- 前の回の outbox の送り直しと、指示文の組み立ては、`preflight()` の後に行う。
- partial は段4・理由 `unprocessed_documents`。success は段も理由も無し（`null`）。
- `error_type` は、許可した例外の種類の名前（`ValueError`・`RuntimeError`・`OSError`・`PermissionError`・`FileNotFoundError`・`TimeoutError`・`JSONDecodeError`・`CalledProcessError`・`TimeoutExpired`・`KeyError`・`TypeError`・`URLError`・`HTTPError`・`UnicodeDecodeError`）。それ以外は `Exception`。success・partial では `null`。

### やり直しと採用

- 1回の実行で、抽出（`extract` から `normalize_result` まで）は最大3回。段3・段4の失敗と、未処理の文書が残った場合に、もう一度抽出する。
- 未処理の文書が無い回が出たら、その回を採用して、それ以上抽出しない。
- 3回目の結果が有効で未処理の文書が残るなら、3回目を採用する（partial。処理済みの文書が0件なら failure）。
- 3回目が全体の失敗なら、前の回の結果は送らない。
- 採用する前の結果は、outbox・履歴・`inbox.md` に保存しない。

### 終わり方

- `main()` は、success・partial なら例外を出さずに戻る（終了コード0）。
- failure なら、元の例外を出し直す（終了コード1）。`all_unprocessed` のように元の例外が無い失敗では、`RuntimeError` を出す。
- `--retry-on-startup` で処理を省いた回は、報告しない。

### VPS への報告

- スクリプトは `report_run(payload)`（引数は dict 1つ）で `call_tool("ingestion.report_run", payload)` を呼ぶ。返った ID が `run_id` と違えば、報告の失敗とする。
- `payload` の項目：
  - `run_id`：UUID の文字列
  - `source`：`"meeting-minutes"`
  - `outcome`：success・partial・failure
  - `stage`：整数1〜5、または `null`
  - `reason_code`：上の表のコード、または `null`
  - `error_type`：上の名前、または `null`
  - `attempts`：抽出の回数、0〜3
  - `finished_at`：タイムゾーン付きの ISO 日時
- 報告は、送信と履歴の確定の後に1回だけ行う。ロックを取った後の失敗では、ロックを持ったまま報告する。状態フォルダの作成やロックの取得そのものが失敗したときだけ、ロック無しで報告を試みる（段2、`state_io`）。
- 報告の失敗は `error.log` に「`報告に失敗: <例外の種類>`」と1行残し、書けなければ標準エラーに出す。どちらの失敗も、戻り値・例外・outbox・`pending` を変えない。

### VPS のツール（`app/services.py`・`app/mcp_server.py`）

- 表 `ingestion_runs`（`db/migrations/0010_ingestion_runs.sql`）の列と制約：
  - `seq BIGSERIAL`：並べ順
  - `run_id UUID PRIMARY KEY`
  - `source`、`outcome`
  - `stage`、`reason_code`、`error_type`：success のときは3つとも `null`。partial・failure のときは `stage` と `reason_code` が必須。`error_type` は failure のときだけ入りうる
  - `attempts`：0〜3
  - `finished_at`、`received_at DEFAULT now()`
  - 索引：`(source, seq)`
- `ingestion.report_run(run_id, source, outcome, stage, reason_code, error_type, attempts, finished_at)`：
  - 権限は `ingestion:write`。
  - 許可する `source` は `meeting-minutes` だけ。
  - 入力が不正なら ValueError（行は増えない）。`reason_code` は段の表のコード（partial は段4・`unprocessed_documents` だけ）、`error_type` は許可した名前と `Exception` だけを受け付ける（会議の内容や例外のメッセージを VPS に残さないため）。
  - 応答は `{"id": run_id}`。同じ `run_id` の2回目は行を増やさず、同じ応答を返す。
- `ingestion.run_status(source)`：
  - 権限は `tasks:read`。
  - 返すもの：
    - `last_report`：最後に受け取った報告（`run_id`・`outcome`・`stage`・`reason_code`・`error_type`・`attempts`・`finished_at`・`received_at`）。無ければ `null`。
    - `last_success_at`：最後の success の `received_at`。無ければ `null`。
    - `failing_since`：最後の success より後の、最初の failure・partial の `received_at`。無ければ `null`。
    - `consecutive_failures`：最後の success より後の failure・partial の数。
  - 「最後」の判断は `seq` で決める。
- `ingestion.runs_list(source, after_seq=0, limit=100)`：
  - 権限は `tasks:read`。
  - `seq` が `after_seq` より大きい報告を、`seq` の順に最大 `limit` 件（1〜500）返す。各要素は `last_report` と同じ項目に `seq` を足したもの。
  - Muse は、受け取った最後の `seq` を次の `after_seq` にし、返った件数が `limit` と同じなら続けて読む（取りこぼしが無い）。`seq` は VPS が受け取った順なので、受け取った日時の順と一致する。
- `docs/mcp-tools.md` に3つのツールを足す。

### 指示文

- `list_folder` を `top_k=1000` で呼ぶこと、`list_succeeded`・`listed_count`・`unread` を返すことを指示する。
- 「search は使わない」と明記する。`listed` の指示（「listed は」）は消す。
- 読めなかった文書は `retry` ではなく `unread` に入れるよう指示する。

## 非対象

計画の「範囲と非対象」のとおり。

## 変えるファイル

- `scripts/review_meeting_minutes.py`
- `scripts/test_review_meeting_minutes.py`
- `scripts/test_ingestion_runs.py`（新規）
- `db/migrations/0010_ingestion_runs.sql`（新規）
- `app/services.py`
- `app/mcp_server.py`
- `docs/mcp-tools.md`
- `docs/meeting-minutes-runbook.md`
- `docs/plans/minutes-error-handling.md`（計画のファイル）

## 完了条件と確認方法

- `python3 -m pytest -q scripts/test_review_meeting_minutes.py` がすべて通る。
- DB のテストは、Dockerfile のイメージの中で、検証用の PostgreSQL（`postgres:16-alpine`）に対して実行する。`MINUTES_TEST_DATABASE_URL=... python -m pytest -q scripts/test_ingestion_runs.py scripts/test_minutes_revisions.py` がすべて通ること。
- 手順書に、段1〜5と監視の扱い、読み取りツールの使い方、Muse への追記の指示文と受け入れの確認がある。
- 配備の後の手動の動作確認は、計画の「手動の動作確認」のとおり。実行の前に利用者が確認する。
