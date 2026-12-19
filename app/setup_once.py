# -*- coding: utf-8 -*-
"""初回セットアップ（install_autostart.bat から呼ばれる）。

1. playwright が無ければ pip install する（sender.py の必須部品）
2. config/send_config.json を有効化済みの内容で上書き生成する
   （enabled:true / segment AB / 平日9-17時 / 1日上限500）
   ※ ユーザー決定済みの条件。古い無効設定が残って送信が飛ぶ事故を防ぐ。

終了コード 0=完了、1=playwright導入失敗（送信できないため明示して止める）
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CONFIG = BASE / 'config'

SEND_CONFIG = {
    'enabled': True,
    'daily_limit': 500,       # 1日押下上限（目標500件）
    'cycle_limit': 200,       # 送信ループ1周の試行上限（分離ループで常時回す）
    'cycle_seconds': 1800,    # 200件を30分以内 = 試行400件/時が上限設計
    'weekday_only': True,
    'start_hour': 9,
    'end_hour': 17,
    'segment': 'AB',
    'resend_interval_days': 14,
    'mail_check_after': True,
    'stop_on_attention': True,
}


def ensure_playwright(installer=None, finder=None):
    """playwright が import できれば True。無ければ pip install して再確認。"""
    finder = finder or (lambda: importlib.util.find_spec('playwright'))
    if finder() is not None:
        print('playwright: 導入済み')
        return True
    print('playwright: 未導入のため pip install します...')
    installer = installer or (
        lambda: subprocess.run(
            [sys.executable, '-m', 'pip', 'install', 'playwright']).returncode)
    rc = installer()
    importlib.invalidate_caches()
    if rc == 0 and finder() is not None:
        print('playwright: 導入完了')
        return True
    print('!!! playwright の導入に失敗しました。インターネット接続を確認して'
          'install_autostart.bat をもう一度実行してください。')
    return False


def write_send_config(config_dir=None):
    """send_config.json を有効化済み内容で上書き生成し、パスを返す。"""
    config_dir = Path(config_dir) if config_dir else CONFIG
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / 'send_config.json'
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import atomic_write_json
    atomic_write_json(path, SEND_CONFIG)
    print(f'send_config.json: 有効化済みで生成（{path}）')
    return path


def main():
    ok = ensure_playwright()
    write_send_config()
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
