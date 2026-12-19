# -*- coding: utf-8 -*-
"""フォルダを問わない共通ロック（2026.12.18-2）。

旧版までの二重起動防止は各フォルダの data/daemon.lock しか見ておらず、
別フォルダに解凍された旧版 daemon が並行稼働し続けた（実機で確認）。
このモジュールは %LOCALAPPDATA%\\form_sales\\daemon.lock を唯一の正本とし、

- 起動時に既存ホルダー（旧版・別フォルダ含む）をツリーごと終了させて引き継ぐ
- ウォッチドッグ（watchdog.bat）が「いま誰が動いているか」を判定できる

ための口を提供する。ロックファイルは bat からも読めるよう key=value 形式:

    pid=1234
    version=2026.12.18-2
    folder=C:\\...\\form_sales
    role=daemon
    started=2026-12-18 10:50:00

環境変数 FORM_SALES_LOCK_DIR があればその配下に置く（テスト用）。
プロセス列挙・強制終了は Windows では taskkill /T /F と PowerShell
(Get-CimInstance) を使い、それ以外では os.kill / killpg で代替する。
"""
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

LOCK_NAME = 'daemon.lock'


def lock_dir(override=None):
    """共通ロックを置くディレクトリ。"""
    if override:
        return Path(override)
    env = os.environ.get('FORM_SALES_LOCK_DIR')
    if env:
        return Path(env)
    if sys.platform.startswith('win'):
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        return Path(base) / 'form_sales'
    return Path.home() / '.local' / 'share' / 'form_sales'


def lock_path(override=None):
    return lock_dir(override) / LOCK_NAME


def read_lock(override=None):
    """ロックを dict で返す。無ければ/壊れていれば None。"""
    try:
        text = lock_path(override).read_text(encoding='utf-8')
    except OSError:
        return None
    rec = {}
    for line in text.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            rec[k.strip()] = v.strip()
    if 'pid' not in rec:
        return None
    try:
        rec['pid'] = int(rec['pid'])
    except ValueError:
        return None
    return rec


def write_lock(pid, version, folder, role='daemon', override=None):
    p = lock_path(override)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = (f'pid={pid}\n'
            f'version={version}\n'
            f'folder={folder}\n'
            f'role={role}\n'
            f'started={datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n')
    tmp = p.with_suffix('.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, p)
    return p


def clear_lock_if_mine(pid, override=None):
    rec = read_lock(override)
    if rec and rec.get('pid') == pid:
        try:
            lock_path(override).unlink()
        except OSError:
            pass
        return True
    return False


def pid_alive(pid):
    if not pid:
        return False
    if sys.platform.startswith('win'):
        try:
            out = subprocess.run(
                ['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
                capture_output=True, text=True, timeout=10)
            for line in out.stdout.splitlines():
                parts = [x.strip('"') for x in line.split('","')]
                if len(parts) >= 2 and parts[1] == str(pid):
                    return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # ゾンビ（終了済み・未回収）は生存とみなさない
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        if stat.rsplit(')', 1)[-1].split()[0] == 'Z':
            return False
    except OSError:
        pass
    return True


def kill_pid_tree(pid):
    """プロセスを子ごと終了させる。成功/既に死亡なら True。"""
    if not pid or pid == os.getpid():
        return False
    if sys.platform.startswith('win'):
        try:
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                           capture_output=True, timeout=30)
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            try:
                os.kill(pid, 9)
            except Exception:
                pass
    return not pid_alive(pid)


def list_foreign_daemons(own_folder, exclude_pids=()):
    """form_sales 配下の daemon.py / supervisor.py を実行中のプロセスを列挙する。
    自フォルダのものと exclude_pids は除く（自分の supervisor を殺さないため）。
    戻り値: [{'pid': int, 'command_line': str}, ...]。列挙できない環境では []。
    """
    out = []
    own = str(own_folder).rstrip('\\/').lower()
    excl = {os.getpid()} | {int(p) for p in exclude_pids if p}
    if sys.platform.startswith('win'):
        ps = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match 'form_sales' -and "
            "$_.CommandLine -match '(daemon|supervisor)\\.py' -and "
            "$_.CommandLine -notmatch 'Get-CimInstance' } | "
            "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
        )
        try:
            r = subprocess.run(
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                 '-Command', ps],
                capture_output=True, text=True, timeout=30)
            lines = r.stdout.splitlines()
        except Exception:
            return []
        for line in lines:
            if '\t' not in line:
                continue
            pid_s, cmd = line.split('\t', 1)
            try:
                pid = int(pid_s.strip())
            except ValueError:
                continue
            if pid in excl:
                continue
            if own and own in cmd.rstrip('\\/').lower():
                continue  # 自フォルダ（supervisor配下のdaemon等）は対象外
            out.append({'pid': pid, 'command_line': cmd})
        return out
    # Windows以外: ps で代替（テスト/開発用。本番は Windows 前提）
    try:
        r = subprocess.run(['ps', '-eo', 'pid=,args='],
                           capture_output=True, text=True, timeout=15)
        lines = r.stdout.splitlines()
    except Exception:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        pid_s, _, cmd = line.partition(' ')
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid in excl or 'form_sales' not in cmd:
            continue
        if 'daemon.py' not in cmd and 'supervisor.py' not in cmd:
            continue
        if own and own in cmd.rstrip('/'):
            continue
        out.append({'pid': pid, 'command_line': cmd})
    return out


def takeover(own_folder, version, role='daemon', override=None,
             wait_sec=15.0, poll_sec=0.5, sleeper=None, killer=None,
             lister=None, exclude_pids=()):
    """共通ロックを引き継ぐ。

    既存ホルダー（PIDが生きていれば）と、列挙できた他フォルダの
    daemon/supervisor をツリーごと終了させ、消滅を確認してから
    自分のPIDでロックを書く。戻り値: (ok, killed_pids)。
    消滅を確認できない場合は ok=False（この場合は起動すべきでない）。

    exclude_pids は終了させないPID（例: 自分を起動した supervisor）。
    ロックホルダーが exclude_pids の場合は殺さず、ロックだけ自分の
    PIDで上書きする（ウォッチドッグの生存判定は daemon のPIDで行う）。
    """
    sleeper = sleeper or time.sleep
    killer = killer or kill_pid_tree
    lister = lister or list_foreign_daemons
    excl = {int(p) for p in exclude_pids if p}
    killed = []

    rec = read_lock(override)
    if rec and rec.get('pid') and rec['pid'] != os.getpid() \
            and rec['pid'] not in excl and pid_alive(rec['pid']):
        killer(rec['pid'])
        killed.append(rec['pid'])

    try:
        foreign = lister(own_folder, exclude_pids=tuple(excl))
    except Exception:
        foreign = []
    for f in foreign:
        if f['pid'] != os.getpid() and pid_alive(f['pid']):
            killer(f['pid'])
            killed.append(f['pid'])

    # 消滅確認
    deadline = time.time() + wait_sec
    while True:
        alive = [p for p in killed if pid_alive(p)]
        rec = read_lock(override)
        if rec and rec.get('pid') and rec['pid'] != os.getpid() \
                and rec['pid'] not in excl \
                and pid_alive(rec['pid']) and rec['pid'] not in killed:
            killer(rec['pid'])
            killed.append(rec['pid'])
            alive.append(rec['pid'])
        if not alive:
            break
        if time.time() >= deadline:
            return False, killed
        sleeper(poll_sec)

    write_lock(os.getpid(), version, own_folder, role=role, override=override)
    return True, killed
