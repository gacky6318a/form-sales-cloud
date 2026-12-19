# -*- coding: utf-8 -*-
"""各段の実行入口。実行中60秒ごとにシート同期し、終了時にも同期する。
使い方: runner.py harvest|prefetch|store_count|screen|send|mail|sync|all
send は data/targets_ready.csv を対象に実送信モードで起動する
（sender側でYES入力と設定確認が必須。開始自体は別途承認）。"""
import subprocess, sys, threading
from pathlib import Path

APP = Path(__file__).parent
DATA = APP / '..' / 'data'
STAGES = {
    'harvest': ['harvest.py'],
    'prefetch': ['prefetch.py'],
    'store_count': ['store_count.py'],
    'screen': ['screen.py'],
    'send': ['sender.py', str(DATA / 'targets_ready.csv'), '--submit', '--cdp'],
    'mail': ['mail_check.py'],
}
ORDER = ['harvest', 'prefetch', 'store_count', 'screen', 'mail']  # all は送信を含めない

def sync_quiet():
    subprocess.run([sys.executable, str(APP / 'sync.py')])

def run_stage(name):
    print(f'===== {name} 開始 =====', flush=True)
    stop = threading.Event()
    def ticker():
        while not stop.wait(60):
            sync_quiet()
    t = threading.Thread(target=ticker, daemon=True)
    t.start()
    try:
        rc = subprocess.run([sys.executable, str(APP / STAGES[name][0])] + STAGES[name][1:]).returncode
    finally:
        stop.set()
    sync_quiet()
    print(f'===== {name} 終了 (code={rc}) =====', flush=True)
    return rc

def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else 'all'
    if arg == 'sync':
        sync_quiet(); return
    if arg == 'all':
        for name in ORDER:
            rc = run_stage(name)
            if rc == 3:
                # ネット断待機。解析段はキャッシュから続けられるので止めない
                print(f'{name} はネット断のため待機（コード3）。次の段へ進みます。')
                continue
            if rc != 0:
                print(f'{name} で停止。画面を確認してください。')
                return
        print('全部完了。送信は run_send.bat から（別途承認）。')
        return
    if arg not in STAGES:
        print('使い方: runner.py harvest|prefetch|store_count|screen|send|mail|sync|all')
        return
    run_stage(arg)

if __name__ == '__main__':
    main()
