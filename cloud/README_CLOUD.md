# クラウドモード（リスト作成専用）運用メモ

ユーザー決定（2026-12-19）: 「リスト作りだけクラウドで24時間回す」。
ユーザーのPCが止まっている間もリスト作成（候補収集→店舗数確認→
スクリーニング→送信リスト化）を止めないためのモード。
**送信は従来どおりユーザーのPC側プログラムが行う**（送信元の回線を
変えない）。クラウド側は絶対に送信しない。

## 仕組み

- 起動: `cloud/run_cloud.sh` → `python3 -u app/daemon.py --cloud`
  （常駐は `cloud/form-sales-cloud.service`、systemd ユーザーユニット）
- クラウドモードの切り替え口（daemon.py `cloud_mode()` / `--cloud`）:
  `--cloud` 引数 / 環境変数 `FORM_SALES_CLOUD=1` /
  `config/cloud_config.json` の `"cloud_mode": true` のいずれか。
  既定は無効で、PC側の従来動作は変わらない。
- 段構成（CLOUD_STAGES）: inventory_sync → discover → harvest →
  prefetch → store_count → screen。send は含まれない。
- 送信防止は多重化してある:
  1. CLOUD_STAGES に send が無い
  2. `run_one_cycle` がクラウドモードでは send を明示指定されても
     スキップする（ハードガード）
  3. `_send_enabled()` がクラウドモードでは常に False
     （send_config.json の enabled=true コピーが残っていても送らない）
  4. 送信スレッド（_send_loop）を起動しない
- Windows前提の処理はスキップ: SleepGuard（スリープ抑止）、
  supervisor / watchdog / schtasks / 電源設定 / setup_once
  （playwright 導入は送信専用なので不要）。
- 結果の受け渡し: 従来どおり sync.py がシートへ push 同期し、
  候補／スクリーニング／送信リストの各タブへ書く。PC側 -5 の
  inventory_sync がシート「送信リスト」タブを正本として取り込む。
  - 前提: **Code.gs v4 の再デプロイ**（doGet?action=read の読み取り口）。
    未デプロイの間は PC側の在庫同期が効かない（クラウド側の push は
    従来の書き込み口で動く）。
- 二重送信防止: screen 段が `common.load_exclusions` で
  data/pressed_log.csv / sent_names.txt を読み取り専用で参照し、
  押下済み会社を送信リストに載せない。最終防衛線は PC側
  （PC の pressed_log が生きた正本で、inventory_sync の取り込み時と
  送信時に効く）。

## 起動前の手作業（初回のみ）

1. **種データの配置**: PC側の最新 `data/pressed_log.csv` と
   `data/sent_names.txt` をクラウド側 `form_sales/data/` へコピーする。
   古い種だと「PCでは押下済みだがクラウドは知らない」会社が送信
   リストに載りうる（PC側の取り込み・送信時に二重防止が効くため
   実送信は防がれるが、在庫表示がずれる）。種は定期的に差し替える。
2. **Code.gs v4 の再デプロイ**（PC側 inventory_sync の前提。従来から
   の未了事項）。
3. systemd ユニットの配置と有効化（service ファイル冒頭の手順）。
   `loginctl enable-linger` が無いとログアウトで止まる。

## 注意

- クラウドとPCの両方が同じシートへ heartbeat を書く。版は同じ
  （2026.12.18-5）ため、指示ボード上ではフォルダパス
  （Linux パス = クラウド / C:\... = PC）で見分ける。
- クラウド側 data/ はクラウド専用の作業状態になる。今後 PC版の
  一括zipを作るときは、クラウドで増えた data/ をそのまま同梱
  しないこと（特に pressed_log.csv は PC側が正本）。
- 企業サイトへのアクセスは PC版と同じくプログラムの収穫・確認段が
  行う（HTTP のみ、ブラウザ不使用）。Muse 環境からの直接確認は
  従来ルールどおり行わない。
- 月額コスト: この VM の範囲で動かす限り追加費用なし。外部の
  VPS 等へ移す場合はその分の費用が別途かかる。
