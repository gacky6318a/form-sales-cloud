# form-sales-cloud

フォーム営業のリスト作成だけを GitHub Actions で回すためのリポジトリ（公開）。

- `.github/workflows/list-build.yml` が2時間ごとに起動する。先に
  `storecount` ジョブが店舗数確認を個別ページURLのハッシュで4シャードに
  分割して並列実行し（結果は artifact で受け渡し）、続く `build` ジョブが
  シャード結果を取り込んで `app/daemon.py --cloud --once`
  （inventory_sync → discover → harvest → prefetch → store_count →
  screen）を繰り返し回す（2026-12-19 加速対応）。
- 「要店舗数確認」プールはシートの候補タブ経由で受け渡す: PC側の sync が
  `harvest_unknown.csv` を候補タブへ同期し、クラウドの inventory_sync が
  候補タブから `harvest_unknown.csv` へ復元する（処理済みURLは除外、
  冪等）。シートへの書き込みは build ジョブの sync だけが行う。
- **送信は絶対にしない。** クラウドモードでは送信段が段一覧から除外され、
  ハードガードと `_send_enabled()` の常時 False で多重に止めてある。
  あわせてこのリポジトリの `config/send_config.json` は `enabled: false`
  にしてある（PC側の正本とは別コピー）。
- 結果はシートへ push 同期され、PC側プログラムがシートの送信リストを
  取り込んで送信する。
- `data/`（候補・スクリーニング結果・押下記録などの事業データ）は
  リポジトリにコミットしない。`actions/cache` で実行間に引き継ぎ、
  サイクル毎にスナップショットを保存する。初回実行は空の data から
  始まり、シート読み取り（inventory_sync）で再構築する。
- `config/sheet_config.json`（シート同期用 Webhook URL とトークン）は
  リポジトリに置かない。Settings → Secrets and variables → Actions に
  `SHEET_WEBHOOK_URL` と `SHEET_TOKEN` を登録し、ワークフローが実行時に
  ファイルを生成する。
- `config/sender_config.json` はダミー値（クラウドでは送信しないため
  実在の送信者情報は入れない）。
- `config/mail_config.json`（メールパスワードを含む）は入れていない
  （クラウドモードではメール確認は動かない）。
