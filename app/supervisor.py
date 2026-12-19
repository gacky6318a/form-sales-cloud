# -*- coding: utf-8 -*-
"""daemon のスーパーバイザ（2026.12.18-2）。

旧版までの起動入口は daemon.py の直接実行のみで、プロセスが未捕捉例外
などで死ぬと誰も再起動せず、ハートビートが途絶して初めて気づく状態だった
（2026-12-18朝: 新版が周回0の1件で停止、10:14の停止後も自動復帰なし）。

このスーパーバイザは daemon を子プロセスとして起動・監視し:

- 起動時に共通ロック（global_lock）を引き継ぎ、旧版・別フォルダ含め
  既存の daemon/supervisor を終了させてから始める（二重稼働の解消）
- 子が異常終了したら再起動する。短時間で死に続ける場合は再起動間隔を
  指数的に伸ばす（30秒→60→120→…→最大10分）。5分以上動いたら
  「正常に動いていた」とみなして間隔をリセットする
- 子が正常終了（code=0）したら再起動せず自分も終わる
- data/daemon.stop の扱い（stop_daemon.bat 互換）: 起動時に残っていたら
  解除して起動する（旧 daemon と同じ。停止は「次回ログオン/手動起動まで」）。
  稼働中に新しく作られたら子を止めて終了する。ウォッチドッグは停止
  ファイルがある間は supervisor を起動しないので、停止状態は保たれる
- 自分の動きは logs/supervisor.log に残す。子の標準出力は
  logs/daemon_console.log へ（daemon 自身のログは従来どおり
  logs/daemon_YYYYMMDD.log）

使い方: supervisor.py [--once] [--max-cycles N]
  daemon.py へそのまま渡す（--once/--max-cycles は1回だけ起動し、
  再起動せず子の終了コードを返す。テスト・動作確認用）。
"""
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

APP = Path(__file__).resolve().parent
BASE = APP.parent
DATA = BASE / 'data'
LOGS = BASE / 'logs'

sys.path.insert(0, str(APP))

RESTART_BASE_SEC = 30        # 異常終了後の最初の再起動待ち
RESTART_MAX_SEC = 600        # 再起動待ちの上限（10分）
HEALTHY_RUN_SEC = 300        # これ以上動いたら連続クラッシュ扱いをリセット
POLL_SEC = 5                 # 停止ファイルの確認間隔


def now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


class Supervisor:
    def __init__(self, base=None, child_cmd=None, sleeper=None,
                 manage_global=True, max_restarts=None, log_dir=None,
                 data_dir=None):
        # テスト用に差し替え可能。既定は実プロセス実行。
        self.base = Path(base) if base else BASE
        self.data_dir = Path(data_dir) if data_dir else self.base / 'data'
        self.log_dir = Path(log_dir) if log_dir else self.base / 'logs'
        self.child_cmd = child_cmd  # None なら daemon.py を組み立てる
        self.sleeper = sleeper or time.sleep
        self.manage_global = manage_global
        self.max_restarts = max_restarts  # None=無制限（本番）
        self.restarts = 0
        self._log_fh = None

    # ---------- ログ ----------
    def log(self, msg):
        line = f'[{now_str()}] supervisor: {msg}'
        print(line, flush=True)
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if self._log_fh is None:
                self._log_fh = open(self.log_dir / 'supervisor.log',
                                    'a', encoding='utf-8')
            self._log_fh.write(line + '\n')
            self._log_fh.flush()
        except OSError:
            pass

    # ---------- 停止判定 ----------
    @property
    def stop_path(self):
        return self.data_dir / 'daemon.stop'

    def stop_requested(self):
        return self.stop_path.exists()

    # ---------- 子プロセス ----------
    def build_child_cmd(self, passthrough):
        if self.child_cmd is not None:
            return list(self.child_cmd)
        return [sys.executable, '-u', str(APP / 'daemon.py')] + list(passthrough)

    def _run_child(self, passthrough):
        cmd = self.build_child_cmd(passthrough)
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1',
                   FORM_SALES_UNATTENDED='1')
        self.log_dir.mkdir(parents=True, exist_ok=True)
        console_path = self.log_dir / 'daemon_console.log'
        with open(console_path, 'a', encoding='utf-8') as fh:
            fh.write(f'[{now_str()}] ===== daemon 起動: {" ".join(cmd)} =====\n')
            fh.flush()
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=fh,
                stderr=subprocess.STDOUT, env=env,
                start_new_session=not sys.platform.startswith('win'))
            # 停止ファイルが出たら子をツリーごと止める（stop_daemon.bat 互換）
            while proc.poll() is None:
                if self.stop_requested():
                    self.log('停止ファイルを確認。daemonを終了させます。')
                    try:
                        from common import kill_process_tree
                        kill_process_tree(proc)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    break
                try:
                    return_code = proc.wait(timeout=POLL_SEC)
                    return return_code
                except subprocess.TimeoutExpired:
                    continue
            return proc.wait()

    def _sleep_interruptible(self, sec):
        remaining = sec
        while remaining > 0:
            if self.stop_requested():
                return
            step = min(5, remaining)
            self.sleeper(step)
            remaining -= step

    # ---------- 本体 ----------
    def run(self, passthrough=()):
        single = bool(passthrough)  # --once/--max-cycles 時は再起動しない
        if self.stop_requested():
            # 起動時に残っている停止ファイルは前回セッションのもの。
            # 解除して起動する（旧 daemon の動作と一致させる）。
            # 稼働中に作られた停止ファイルはこの後の判定で効く。
            try:
                self.stop_path.unlink()
                self.log('前回の停止ファイルを解除して起動します。')
            except OSError:
                pass
        if self.manage_global:
            try:
                import global_lock
                import pipeline
                ok, killed = global_lock.takeover(
                    self.base, pipeline.read_version(self.base),
                    role='supervisor')
                if killed:
                    self.log(f'既存の daemon/supervisor を終了しました: {killed}')
                if not ok:
                    # 2026.12.18-3: fail-open。引き継ぎ確認の失敗で無人運用
                    # 自体を止めない（-2 ではここで return 1 し、新版が
                    # 一度も起動しない経路があった）。daemon 側にも同じ
                    # 引き継ぎがあり、自フォルダのローカルロックでも
                    # 二重起動は防がれるため、警告を残して起動する。
                    self.log('!!! 既存プロセスの消滅を確認できませんでした。'
                             '警告として記録し、起動を続行します'
                             '（2026.12.18-3 fail-open）。')
            except Exception as e:
                # 共通ロック処理の失敗で無人運用自体を止めない（旧来動作へ）
                self.log(f'!!! 共通ロック引き継ぎで例外: {e}（続行します）')
        delay = RESTART_BASE_SEC
        while True:
            if self.stop_requested():
                self.log('停止ファイルを確認。supervisorを終了します。')
                return 0
            started = time.time()
            try:
                rc = self._run_child(passthrough)
            except Exception as e:
                self.log(f'!!! daemonの起動に失敗: {e}')
                rc = -1
            elapsed = time.time() - started
            if self.stop_requested():
                self.log('停止ファイルを確認。supervisorを終了します。')
                return 0
            if rc == 0:
                self.log('daemonが正常終了しました。再起動しません。')
                return 0
            if single:
                self.log(f'daemon終了 (code={rc})。単発モードのため再起動しません。')
                return rc
            if elapsed >= HEALTHY_RUN_SEC:
                delay = RESTART_BASE_SEC
            self.restarts += 1
            if self.max_restarts is not None and self.restarts > self.max_restarts:
                self.log(f'再起動上限（{self.max_restarts}回）に達しました。'
                         f'最終コード={rc} で終了します。')
                return rc
            self.log(f'daemon異常終了 (code={rc}, {int(elapsed)}秒稼働)。'
                     f'{delay}秒後に再起動します（再起動{self.restarts}回目）。')
            self._sleep_interruptible(delay)
            delay = min(delay * 2, RESTART_MAX_SEC)


def main():
    args = sys.argv[1:]
    passthrough = [a for a in args if a in ('--once', '--max-cycles')
                   or a.isdigit()]
    # --max-cycles の引数（数字）も含めて素通しする
    if '--max-cycles' in args:
        i = args.index('--max-cycles')
        passthrough = args[i:i + 2]
    elif '--once' in args:
        passthrough = ['--once']
    return Supervisor().run(passthrough=tuple(passthrough))


if __name__ == '__main__':
    sys.exit(main())
