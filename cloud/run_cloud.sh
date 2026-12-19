#!/usr/bin/env bash
# フォーム営業 クラウドモード（リスト作成専用）起動スクリプト。
#
# daemon.py を --cloud で起動する。送信段はクラウドモードのハード
# ガードで絶対に実行されない（daemon.py の docstring 参照）。
# systemd ユニット（form-sales-cloud.service）からの起動が正本。
# 手動確認用に直接実行してもよい（Ctrl+C で停止）。
#
# 前提:
# - システムの python3（3.9+）を使う。同梱 runtime/ は Windows 専用
#   バイナリのため Linux では使わない。リスト作成段は標準ライブラリ
#   のみで動き、playwright 等の追加ライブラリは不要（送信専用）。
# - 起動前に data/ へ PC側最新の pressed_log.csv / sent_names.txt を
#   種として置くこと（README_CLOUD.md の手順）。
set -euo pipefail

cd "$(dirname "$0")/.."
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export FORM_SALES_CLOUD=1
export FORM_SALES_UNATTENDED=1

exec python3 -u app/daemon.py --cloud "$@"
