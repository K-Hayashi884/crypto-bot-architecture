# 07. 秘密鍵プロセス分離（隔離署名サービス）設計・移行手順

最終更新: 2026-12-07 JST

本ページは、Qiita「botter／AI投資 Advent Calendar 2026」Series 2 Day 4（`@project_bbb` 氏）の「AI実行環境から秘密鍵を追放する」設計知見を受け、本プロジェクト向けに実装した隔離署名モジュール（[isolated_signer.py](../../src/crypto_bot/security/isolated_signer.py)）の境界設計と、本番切替時の Windows 別OSユーザー移行手順をまとめたものである。

---

## 1. 解決したい脅威モデル

AIエージェントが外部Web閲覧・依存パッケージ導入・コマンド実行を行うホスト上では、プロンプトインジェクション（外部文書に仕込まれた不正指示）や依存ライブラリ侵害によって、エージェントと同一OSユーザーで読める `.env` が読み取られるリスク（T1脅威）がある。コード側の二重ゲート（`--mainnet` + `ALLOW_MAINNET_TRADING=1`）は誤操作には有効だが、同一権限プロセスからの直接ファイル読取は防げない。

---

## 2. 実装済みモジュールと安全境界（`src/crypto_bot/security/isolated_signer.py`）

本番執行領域（`src/crypto_bot/execution/`）や `.env` には一切触れず、独立モジュールとしてドライラン試作および攻撃シナリオ検証を完了している（`tests/test_isolated_signer.py`）。

| コンポーネント | 保有するもの | 許可される操作 | 禁止される操作 |
| :--- | :--- | :--- | :--- |
| リクエスタ側（`IsolatedSignerClient` / AI・戦略プロセス） | ローカルHMAC共有鍵（署名鍵なし） | `127.0.0.1` への型付き `intent/v1` 送信のみ | 取引所秘密鍵の読取、任意トランザクション署名、出金依頼 |
| 隔離署名サービス（`IsolatedSignerHTTPServer` / 別OSユーザー常駐） | 取引専用API秘密鍵（出金権限なし）、ポリシー設定、冪等台帳 | 許可銘柄・固定アクション・上限・期限・緊急停止・冪等性を検証のうえ署名・発注 | `127.0.0.1` 以外へのバインド、未定義フィールド・未知銘柄・上限超過・出金系アクションの受理 |

### ハード強制する不変条件（Policy Invariants）
1. **固定アクション列挙のみ許可**：`OPEN_LONG` / `OPEN_SHORT` / `CLOSE_REDUCE_ONLY` / `CANCEL_ORDER` / `SET_SL_TP` に限定。`WITHDRAW` や任意アドレス送金は `403 FORBIDDEN_ACTION`。未知プロパティ混入は `400 UNKNOWN_FIELDS`。
2. **銘柄・金額・スリッページ・期限の上限**：許可銘柄（`LIGHTER_13`）、1回上限（`max_notional_per_call_usd`）、日次累計上限（`max_daily_notional_usd`）、許容スリッページ上限、有効期限 `1..120秒` を署名側で再検証。
3. **緊急停止連動**：`data/emergency_stop.json` が有効（または破損）時は新規建玉（`OPEN_*`）をフェイルクローズで拒否し、決済（`CLOSE_REDUCE_ONLY`）と取消（`CANCEL_ORDER`）のみ通す。
4. **`(requester_id, request_id)` 冪等性と `execution_id` 紐付け**：同一本文の再送は同一 `execution_id` を返却（`200`・二重発注ゼロ）、内容改ざん再送は `409 IDEMPOTENCY_CONFLICT`。
5. **HMAC-SHA256 認証＋30秒リプレイ防止**：タイムスタンプずれ・署名不一致は `401`。

---

## 3. 本番切替時の Windows 別OSユーザー分離手順（人間承認後に実施）

1. Windows で専用標準ユーザー（例：`cryptobot_signer`）を作成し、取引所 API 秘密鍵（必ず**出金不可・取引専用**鍵）を専用フォルダ（例：`C:\ProgramData\CryptoBotSigner\secrets.env`）へ配置する。
2. `icacls` で `secrets.env` の読取権限を `cryptobot_signer` と `SYSTEM` のみに絞り、普段の作業ユーザーおよび AI エージェント実行ユーザーからの読取を OS レベルで拒否する。
3. Windows タスクスケジューラで `cryptobot_signer` 権限の常駐サービス（`IsolatedSignerHTTPServer`, `127.0.0.1` 固定ポート）を起動する。
4. `@verifier [accepted]` と人間承認を得たうえで、`lighter_pool.py` 側に `IsolatedSignerClient` 経由のオプトイン経路を追加し、作業ユーザー側 `.env` から取引所秘密鍵を削除する。
