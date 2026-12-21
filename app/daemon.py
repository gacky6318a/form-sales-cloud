# -*- coding: utf-8 -*-
"""無人運用ランナー: 在庫同期→送信→出典探索→収穫→店舗数確認→スクリーニングを短い周で回し続ける。
在庫同期（inventory_sync）はシートの送信リストを正本としてローカル在庫へ
取り込む段（2026.12.18-5）。フォルダが変わっても在庫がリセットされない。
出典探索（discover）は1日1回だけ実働し、新しい店舗数ランキング型・
ブランド一覧型の出典を探して未検証として分離する（source_discovery.py）。
流れ作業方式: 各段に1周あたりの上限（store_count 100件 / screen 100件 /
harvest 5分）を付け、確認できた分から次段へ流す。段の完了は待たない。
ネット断の段は終了コード3で短く切り、数分後に再試行する。他の段は止めない。

送信を各周の先頭に置く理由: 送信可能リストが既にあるのに収穫・店舗数確認
（数時間かかりうる）の後ろに回すと、送信時間帯（平日9〜17時）を逃す。
前倒し方針どおり、既存リストを先に送ってから母数補充に入る。次周でも
送信が先頭なので、スクリーニングで増えた分も翌周の頭で送られる。

- 各段は子プロセスで実行する。落ちても（異常終了・タイムアウト）全体は止まらず、
  その段をクールダウンに入れて次へ進み、時間を置いて再試行する（watchdog）。
- 検索ブロック等で段が異常終了しても同じ扱い。段の内部で再開できる作り
  （既存の再開ロジック）なので、再試行時は続きから処理される。
- 送信段（send）は config/send_config.json の enabled が true の場合のみ
  実際に送る。初期値は無効で、無効時は段を飛ばす。
- ログは logs/daemon_YYYYMMDD.log に日付別で残す。
- 進捗は各段の実行中60秒ごと＋段終了時にシート同期する（runner.py と同じ）。
- 停止は data/daemon.stop ファイルを作る（stop_daemon.bat がやる）。
  段の実行中でも、段が終わった時点で止まる。すぐ止めたい場合は
  stop_daemon.bat がタスク自体も終了させる。
- 二重起動防止: data/daemon.lock にPIDを書く。生きているPIDがあれば起動しない。
  あわせて共通ロック（%LOCALAPPDATA%\\form_sales\\daemon.lock、global_lock.py）
  を引き継ぎ、別フォルダの旧版 daemon が生きていれば終了させてから始める
  （2026.12.18-2。フォルダ単位のロックだけでは旧版が並行稼働し続けた）。
- 異常時の自己保全（2026.12.18-2）: メインループ外周と送信スレッドに例外
  保護を付け、未捕捉例外でもプロセスは死なず、traceback を
  logs/daemon_error.log と data/daemon_error.json に残し、ハートビートの
  エラー欄にも載せて継続する。万一プロセスが死んでも supervisor.py が
  再起動する。起動入口は supervisor 経由が正本。
- スリープ抑止: Windowsはスリープ中プログラムを実行できないため、daemon稼働中は
  SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) でシステム
  スリープを抑止する。画面は消えてよい（ES_DISPLAY_REQUIREDは付けない）。
  daemon終了時に抑止を解除する。

使い方: daemon.py [--once] [--max-cycles N] [--cloud] [--for-seconds N]
  --once        1周だけ回して終了（動作確認用）
  --max-cycles  指定周回で終了（テスト用）
  --cloud       クラウドモード（リスト作成専用。下記）
  --for-seconds N  時間予算モード: N秒経過するまで周回を続けてから終了
                   する（2026-12-21）。クラウドのワークフローが
                   「1ステップ=1周（--once）」だったため、段が無作業・
                   エラーで速く終わると実行全体が10〜20分で終了して
                   いた。予算モードでは段のエラー（ネット断 code=3 等）
                   や無作業でも即終了せず、既存のクールダウンと待機を
                   挟んで予算いっぱいまで周回を続ける。速く終わった周は
                   最低 BUDGET_IDLE_SLEEP_SEC 空ける（無作業の空回しで
                   出典へ負荷をかけない）。--once より優先される。

クラウドモード（2026-12-19、ユーザー決定「リスト作りだけクラウドで
24時間回す」）: ユーザーPCが止まっている間もリスト作成を止めないため、
Linux VM 上でリスト作成段だけを回すモード。切り替えは --cloud /
環境変数 FORM_SALES_CLOUD=1 / config/cloud_config.json の
"cloud_mode": true のいずれか（既定は無効で、PC側の従来動作は不変）。
クラウドモードでは:
- 送信段（send）は段一覧から除外し、run_one_cycle に明示指定されても
  実行しない（ハードガード）。_send_enabled() も常に False を返し、
  send_config.json の enabled=true が残っていても送らない。
- 送信スレッド（_send_loop）は起動しない。mail_check は daemon の段に
  元々含まれず、送信段経由でのみ動くため自動的に止まる。
- Windows前提の処理（SleepGuard によるスリープ抑止）をスキップする。
  supervisor / watchdog / schtasks / 電源設定は使わず、常駐と再起動は
  systemd が担う（cloud/form-sales-cloud.service）。
- 結果は従来どおり sync.py のシート push 同期で台帳へ送る。PC側の
  inventory_sync がシート送信リストを正本として取り込む前提。
- 二重送信防止は screen 段が従来どおり common.load_exclusions
  （data/pressed_log.csv / sent_names.txt、読み取り専用）で効く。
  クラウド側 data/ には起動前に PC側最新の pressed_log.csv /
  sent_names.txt を種として置くこと（cloud/README_CLOUD.md）。
"""
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

APP = Path(__file__).resolve().parent
BASE = APP.parent
DATA = BASE / 'data'
LOGS = BASE / 'logs'

STAGES = ['inventory_sync', 'send', 'discover', 'harvest', 'prefetch', 'brand_search', 'store_count', 'screen']  # 在庫同期→送信先行（前倒し）。sendは設定で無効化可
SUPPLY_STAGES = ['inventory_sync', 'discover', 'harvest', 'prefetch', 'brand_search', 'store_count', 'screen']  # 収集系（送信と並行/夜間）。在庫同期は送信スレッドが拾う前にローカル在庫を正本へ寄せる
CLOUD_STAGES = ['inventory_sync', 'discover', 'harvest', 'prefetch', 'brand_search', 'store_count', 'screen']  # クラウドモード（リスト作成専用）: send を含まない。SUPPLY_STAGES と同構成だが意味が違うため別名で固定する
# brand_search（2026-12-21）: 店舗数確認の前に置く検索段。公式URL未特定の
# 候補について、ブランド名検索で公式サイトと店舗一覧ページを特定し、
# data/brand_search_result.csv に残す（store_count のルートDが使う）。
# 特定条件は brand_search.py 側の厳格な v2 条件のまま（誤特定を増やさない）。
HEARTBEAT_SEC = 600        # 10分ごとにハートビートを書く
STALE_SEC = 1800           # 30分途絶で異常（シート側/メインchat側で検知）
STAGE_FILES = {
    'inventory_sync': 'inventory_sync.py',
    'discover': 'source_discovery.py',
    'harvest': 'harvest.py',
    'brand_search': 'brand_search.py',
    'store_count': 'store_count.py',
    'screen': 'screen.py',
    'send': 'send_stage.py',
    'prefetch': 'prefetch.py',
}
# 流れ作業: 1周を短く切り、確認できた分から次段へ流す。段の完了は待たない。
# store_count 100件 → screen 100件 → 次周の頭で send、を繰り返す。
# discover（出典探索）は段内蔵の日次ゲートで1日1回だけ実働し、それ以外は
# 即終了する。新しい出典は harvest の前に探すのが意味順序として正しい。
STAGE_ARGS = {
    'discover': ['--max-seconds', '240'],
    'harvest': ['--max-seconds', '120'],
    'prefetch': ['--limit', '1500', '--max-seconds', '300'],
    'brand_search': ['--limit', '60'],
    'store_count': ['--limit', '400'],
    'screen': ['--limit', '400'],
}
# クラウドモード専用の拡大値（2026-12-19 加速: 目標リスト+1,000件/日）。
# PC側は従来値のまま（実機の負荷・体感を変えない）。クラウドは公開
# リポジトリの Actions で実行時間が無制限のため、1周あたりの処理量を
# 引き上げ、出典探索も日次→6時間間隔にして供給を止めない。
STAGE_ARGS_CLOUD = {
    'discover': ['--max-seconds', '600', '--max-queries', '42',
                 '--interval-hours', '6'],
    'harvest': ['--max-seconds', '300'],
    'prefetch': ['--limit', '3000', '--max-seconds', '600'],
    'brand_search': ['--limit', '200', '--max-seconds', '900'],
    'store_count': ['--limit', '2000'],
    'screen': ['--limit', '2000'],
}
STAGE_TIMEOUT_SEC = 15 * 60
STAGE_TIMEOUTS = {'send': 35*60, 'inventory_sync': 5*60, 'discover': 6*60, 'harvest': 5*60, 'prefetch': 6*60, 'brand_search': 12*60, 'store_count': 15*60, 'screen': 15*60}  # sendはcycle_seconds(1800)+mail確認分
STAGE_TIMEOUTS_CLOUD = {'send': 35*60, 'inventory_sync': 10*60, 'discover': 12*60, 'harvest': 8*60, 'prefetch': 12*60, 'brand_search': 18*60, 'store_count': 25*60, 'screen': 25*60}  # store_count/screen は workflow のサイクルtimeout 30分以内に収める（32分だと段が終わる前にサイクルごと切られていた）
CYCLE_SLEEP_SEC = 5                 # 周の合間は30秒だけ。流れを止めない
FAST_CYCLE_SLEEP_SEC = 60        # 仕事が無い周が続くときだけ長めに休む
FAST_CYCLE_THRESHOLD_SEC = 60
COOLDOWN_BASE_SEC = 10 * 60          # 失敗した段の再試行までの基本待ち時間
COOLDOWN_MAX_SEC = 60 * 60           # クールダウン上限
NETWORK_EXIT_CODE = 3                # 段がネット断を検知したらこのコードで終わる
NETWORK_COOLDOWN_SEC = 3 * 60        # ネット断は数分で再試行（長時間止めない）
BUDGET_IDLE_SLEEP_SEC = 5 * 60       # 時間予算モードで速く終わった周の最低待機（無作業の空回し防止）
SYNC_INTERVAL_SEC = 60

# SetThreadExecutionState のフラグ（Windows API）
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
# ES_DISPLAY_REQUIRED (0x00000002) は付けない。画面は消えてよい。


class SleepGuard:
    """daemon稼働中、Windowsのシステムスリープを抑止する。

    Windowsはスリープ中プログラムを実行できないため、「スリープしても
    動く」のではなく「回っている間スリープさせない」対策。
    SetThreadExecutionState は呼び出したスレッドに紐づくので、
    daemonのメインスレッドから acquire/release すること。
    Windows以外では何もしない（no-op）。
    """

    def __init__(self, api=None, platform=None):
        # テスト用に差し替え可能。api は SetThreadExecutionState 互換の callable。
        self._api = api
        self._platform = platform if platform is not None else sys.platform
        self.active = False

    def _load_api(self):
        if self._api is not None:
            return self._api
        import ctypes
        self._api = ctypes.windll.kernel32.SetThreadExecutionState
        return self._api

    def acquire(self):
        """スリープ抑止を開始。成功したら True。"""
        if self.active:
            return True
        if not self._platform.startswith('win'):
            return False
        try:
            prev = self._load_api()(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception:
            return False
        if not prev:  # 失敗時は 0 が返る
            return False
        self.active = True
        return True

    def refresh(self):
        """抑止を再主張する。SetThreadExecutionState はスレッド単位の状態で、
        コンソールイベント等で解除されても気づけないため、長命なハートビート
        スレッドから定期的に呼び直す（このスレッドが生きている限り有効）。
        acquire 済みでなくても開始する。戻り値は有効かどうか。"""
        if not self._platform.startswith('win'):
            return False
        try:
            prev = self._load_api()(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception:
            return False
        if not prev:
            return self.active
        self.active = True
        return True

    def release(self):
        """スリープ抑止を解除。"""
        if not self.active:
            return
        self.active = False
        if not self._platform.startswith('win'):
            return
        try:
            self._load_api()(ES_CONTINUOUS)
        except Exception:
            pass


def cloud_mode():
    """クラウドモード（リスト作成専用）かどうかを解決する。

    有効化の口は2つ（daemon.py --cloud は Daemon(cloud=True) として
    渡されるためここでは扱わない）:
    - 環境変数 FORM_SALES_CLOUD が '1' / 'true' / 'yes'（大小文字不問）
    - config/cloud_config.json の "cloud_mode": true
    どちらも無ければ False（PC側の従来動作）。読み取り失敗時も False
    （クラウド化は明示的な設定があるときだけ）。
    """
    env = os.environ.get('FORM_SALES_CLOUD', '').strip().lower()
    if env in ('1', 'true', 'yes'):
        return True
    try:
        import json
        cfg = json.loads((BASE / 'config' / 'cloud_config.json')
                         .read_text(encoding='utf-8'))
        return bool(cfg.get('cloud_mode'))
    except Exception:
        return False


def _send_enabled():
    """config/send_config.json の enabled を読む。読めなければ無効（安全側）。
    クラウドモードでは設定ファイルの値に関わらず常に無効（多重防御:
    クラウド側に send_config.json のコピーが enabled=true のまま
    残っていても絶対に送らない）。"""
    if cloud_mode():
        return False
    try:
        import json
        cfg = json.loads((BASE / 'config' / 'send_config.json')
                         .read_text(encoding='utf-8'))
        return bool(cfg.get('enabled'))
    except Exception:
        return False


def now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


class Daemon:
    def __init__(self, stage_runner=None, sleeper=None, clock=None,
                 syncer=None, log_dir=None, data_dir=None, sleep_guard=None,
                 cloud=None, budget_seconds=None):
        # テスト用に差し替え可能。既定は実プロセス実行。
        # cloud: True/False で明示指定。None なら cloud_mode() で解決する。
        # budget_seconds: 時間予算（秒）。None は無制限（従来動作）。
        self.cloud = cloud_mode() if cloud is None else bool(cloud)
        self.budget_seconds = budget_seconds
        self._run_started_at = None
        self.stage_runner = stage_runner or self._run_stage_process
        self.sleeper = sleeper or time.sleep
        self.clock = clock or time.time
        self.syncer = syncer or self._sync_quiet
        self.sleep_guard = sleep_guard if sleep_guard is not None else SleepGuard()
        self.log_dir = Path(log_dir) if log_dir else LOGS
        self.data_dir = Path(data_dir) if data_dir else DATA
        self.failures = {s: 0 for s in STAGES}       # 連続失敗回数
        self.cooldown_until = {s: 0.0 for s in STAGES}
        self.last_errors = {}                        # 段 -> 直近エラー（ハートビート用）
        self.cycle = 0
        self._hb_stop = threading.Event()
        self._log_fh = None
        self._log_date = None

    # ---------- ログ ----------
    def log(self, msg):
        line = f'[{now_str()}] {msg}'
        print(line, flush=True)
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            today = datetime.now().strftime('%Y%m%d')
            if self._log_date != today:
                if self._log_fh:
                    self._log_fh.close()
                self._log_fh = open(self.log_dir / f'daemon_{today}.log',
                                    'a', encoding='utf-8')
                self._log_date = today
            self._log_fh.write(line + '\n')
            self._log_fh.flush()
        except OSError:
            pass  # ログが書けなくても運用は止めない

    # ---------- シート同期 ----------
    def _sync_quiet(self):
        try:
            subprocess.run([sys.executable, str(APP / 'sync.py')],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=120)
        except Exception:
            pass  # 同期失敗はキューに残り次回再送される。運用は止めない

    # ---------- 段の実行（実プロセス） ----------
    def stage_args(self, name):
        """段へ渡す引数。クラウドモードでは拡大値（STAGE_ARGS_CLOUD）。"""
        table = STAGE_ARGS_CLOUD if self.cloud else STAGE_ARGS
        return list(table.get(name, []))

    def stage_timeout(self, name):
        """段のタイムアウト秒。クラウドモードでは拡大値。"""
        table = STAGE_TIMEOUTS_CLOUD if self.cloud else STAGE_TIMEOUTS
        return table.get(name, STAGE_TIMEOUT_SEC)

    def _run_stage_process(self, name):
        """段を子プロセスで実行し、終了コードを返す。出力は日付別ログへ。"""
        # -u: 出力を即時ログへ。PYTHONIOENCODING: 子プロセスの日本語出力を
        # UTF-8で書かせる（既定のcp932だとログが文字化けして原因が読めない）
        cmd = [sys.executable, '-u', str(APP / STAGE_FILES[name])] + self.stage_args(name)
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1', FORM_SALES_UNATTENDED='1')
        self.log_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now().strftime('%Y%m%d')
        log_path = self.log_dir / f'daemon_{today}.log'
        stop = threading.Event()

        def ticker():
            while not stop.wait(SYNC_INTERVAL_SEC):
                self.syncer()

        t = threading.Thread(target=ticker, daemon=True)
        t.start()
        try:
            with open(log_path, 'a', encoding='utf-8') as fh:
                fh.write(f'[{now_str()}] ===== {name} 開始 =====\n')
                fh.flush()
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env,
                    start_new_session=not sys.platform.startswith('win'))
                try:
                    rc = proc.wait(timeout=self.stage_timeout(name))
                except subprocess.TimeoutExpired:
                    self.log(f'!!! {name} が{self.stage_timeout(name) // 60}分を'
                             f'超えたためプロセスツリーごと強制終了（固まった可能性）')
                    # 子だけkillするとsenderが孤児化して二重送信になる。ツリーごと切る
                    try:
                        sys.path.insert(0, str(APP))
                        from common import kill_process_tree
                        kill_process_tree(proc)
                    except Exception:
                        proc.kill()
                    rc = proc.wait()
                    rc = rc if rc != 0 else 124
                fh.write(f'[{now_str()}] ===== {name} 終了 (code={rc}) =====\n')
                fh.flush()
            return rc
        finally:
            stop.set()
            self.syncer()

    def _stage_error_detail(self, name):
        """段が data/<段名>_error.json に残した例外要約を読む（1時間以内のみ）。
        読めなければ空文字。ハートビートのエラー欄に実原因を載せるための口。"""
        try:
            import json
            p = self.data_dir / f'{name}_error.json'
            if not p.exists() or self.clock() - p.stat().st_mtime > 3600:
                return ''
            rec = json.loads(p.read_text(encoding='utf-8'))
            return str(rec.get('error') or '')[:200]
        except Exception:
            return ''

    # ---------- 停止・二重起動 ----------
    @property
    def stop_path(self):
        return self.data_dir / 'daemon.stop'

    @property
    def lock_path(self):
        return self.data_dir / 'daemon.lock'

    def stop_requested(self):
        return self.stop_path.exists()

    def acquire_lock(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                pid = int(self.lock_path.read_text(encoding='utf-8').strip())
            except (ValueError, OSError):
                pid = None
            if pid and pid != os.getpid() and _pid_alive(pid):
                return False
        self.lock_path.write_text(str(os.getpid()), encoding='utf-8')
        return True

    def release_lock(self):
        try:
            if self.lock_path.exists() and \
                    self.lock_path.read_text(encoding='utf-8').strip() == str(os.getpid()):
                self.lock_path.unlink()
        except OSError:
            pass

    # ---------- 進捗 ----------
    def progress_counts(self):
        """data/ と logs/ のCSVから進捗を数える（ネット不要・重複計上なし）。
        同じ会社が複数ファイルに居ても1件と数える。"""
        import csv as _csv
        sys.path.insert(0, str(APP))
        from common import norm_company

        def keys(path, cols=('会社名', 'ブランド名', '個別ページURL')):
            out = set()
            try:
                with open(path, encoding='utf-8-sig', newline='') as f:
                    for r in _csv.DictReader(f):
                        for c in cols:
                            v = (r.get(c) or '').strip()
                            if v:
                                out.add(norm_company(v) if c != '個別ページURL' else v)
                                break
            except OSError:
                pass
            return out

        def rows(path):
            try:
                with open(path, encoding='utf-8-sig') as f:
                    return max(0, sum(1 for _ in _csv.reader(f)) - 1)
            except OSError:
                return 0
        d, logs = self.data_dir, self.log_dir
        pressed = rows(d / 'pressed_log.csv')
        counts = {
            '候補': len(keys(d / 'harvest_result.csv')
                        | keys(d / 'store_count_result.csv')
                        | keys(d / 'candidates.csv')),
            '店舗数確認済み': len(keys(d / 'store_count_result.csv')
                                  | keys(d / 'store_count_excluded.csv')
                                  | keys(d / 'store_count_still_unknown.csv')),
            'スクリーニング済み': len(keys(d / 'screening_parallel_result.csv')),
            '送信可能': len(keys(d / 'targets_ready.csv')),
            '送信試行': pressed if pressed else rows(logs / 'send_logs' / 'send_log_latest.csv'),
        }
        # 未押下在庫（2026.12.18-5）: inventory_sync が data/inventory_state.json
        # に記録した「シート送信リストユニーク − 押下済みユニーク」。
        # 在庫の正本表示としてハートビートに載せる（定義は README 参照）。
        try:
            import json as _json
            inv = _json.loads((d / 'inventory_state.json')
                              .read_text(encoding='utf-8'))
            counts['未押下在庫'] = int(inv['stock_unpressed'])
        except Exception:
            pass
        return counts

    def write_heartbeat(self):
        """10分ごとに最終周回時刻・各段件数・エラーを data/heartbeat.json へ書き、
        シート同期（指示ボード）へ流す。30分途絶は pipeline.is_stale で検知する。"""
        try:
            sys.path.insert(0, str(APP))
            import pipeline
            payload = pipeline.heartbeat_payload(
                pipeline.read_version(BASE), self.cycle,
                self.progress_counts(), dict(self.last_errors))
            self.data_dir.mkdir(parents=True, exist_ok=True)
            from common import atomic_write_json
            atomic_write_json(self.data_dir / 'heartbeat.json', payload)
            self.syncer()
            return payload
        except Exception as e:
            self.log(f'!!! ハートビート書込失敗: {e}')
            return None

    # ---------- 異常記録（2026.12.18-2） ----------
    def record_fatal_error(self, context, exc=None):
        """未捕捉例外を「無言で死ぬ」状態にしないための記録口。

        traceback を logs/daemon_error.log へ、要約を data/daemon_error.json
        と last_errors['daemon']（=ハートビートのエラー欄）へ残す。
        呼び出し側は記録後に処理を継続する前提。
        """
        summary = f'{type(exc).__name__}: {exc}' if exc is not None else str(context)
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with open(self.log_dir / 'daemon_error.log', 'a',
                      encoding='utf-8') as fh:
                fh.write(f'[{now_str()}] {context}: {summary}\n')
                if exc is not None:
                    traceback.print_exception(
                        type(exc), exc, exc.__traceback__, file=fh)
                fh.write('\n')
        except OSError:
            pass
        try:
            import json
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / 'daemon_error.json').write_text(
                json.dumps({'stage': 'daemon', 'context': context,
                            'error': summary[:300], 'time': now_str()},
                           ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
        self.last_errors['daemon'] = f'{summary[:200]} {now_str()}'
        self.log(f'!!! {context} で例外を捕捉（継続します）: {summary}')

    def _heartbeat_loop(self):
        while not self._hb_stop.wait(HEARTBEAT_SEC):
            if self.stop_requested():
                return
            try:
                # スリープ抑止を定期的に再主張（解除されても復帰させる）
                # クラウドモードでは SleepGuard 自体を使わない。
                if not self.cloud:
                    try:
                        self.sleep_guard.refresh()
                    except Exception:
                        pass
                self.write_heartbeat()
            except Exception as e:
                self.record_fatal_error('ハートビートスレッド', e)

    def _send_loop(self):
        """送信段を分離して常時回す（9〜17時の判定はsend_stage側）。
        収集段の完了を待たないため、送信時間帯を逃さない。
        例外が出てもスレッドごと静かに死なせず、記録して継続する。"""
        if self.cloud:
            # クラウドモードでは送信スレッド自体を動かさない（多重防御。
            # run() 側でも起動しない）。
            self.log('クラウドモードのため送信ループは起動しません。')
            return
        while not self.stop_requested() and not self._hb_stop.is_set():
            try:
                if not _send_enabled():
                    self._sleep_interruptible(300)
                    continue
                started = self.clock()
                self.run_one_cycle(stages=['send'])
                # 対象が無く即終わった周は少し休む（空回り防止）
                if self.clock() - started < 60:
                    self._sleep_interruptible(60)
            except Exception as e:
                self.record_fatal_error('送信スレッド', e)
                self._sleep_interruptible(60)

    def log_progress(self):
        # 進捗指標は候補数でなく送信可能・押下・到達確認で見る（監査§3-1）
        try:
            sys.path.insert(0, str(APP))
            import pipeline
            stats = pipeline.compute_stats(self.data_dir, self.log_dir)
            self.log(f"進捗: 送信可能{stats['スクリーニング送信可能']}件 / "
                     f"送信リスト{stats['送信リスト']}件 / "
                     f"押下{stats['押下']}件（押下率{stats['押下率']:.1%}）/ "
                     f"到達確定フロア{stats['到達確定フロア']}件 / "
                     f"歩留まり{stats['歩留まり']:.1%} / "
                     f"人力リスト{stats.get('人力リスト', 0)}件")
        except Exception:
            c = self.progress_counts()
            self.log('進捗: ' + ' / '.join(f'{k}{v}件' for k, v in c.items()))

    # ---------- 本体ループ ----------
    def default_stages(self):
        """引数なし周回の段一覧。クラウドモードでは send を含まない。"""
        return list(CLOUD_STAGES) if self.cloud else list(STAGES)

    def run_one_cycle(self, stages=None):
        """1周分。実行した段のリストを返す。"""
        self.log_progress()
        ran = []
        for name in (stages or self.default_stages()):
            if self.stop_requested():
                self.log('停止ファイルを確認。段の実行を打ち切ります。')
                break
            if name == 'send' and self.cloud:
                # ハードガード: クラウドモードでは stages に明示指定
                # されても送信段は絶対に実行しない（設定ミスで送らない）。
                self.log('send はクラウドモードのため実行しません'
                         '（リスト作成専用）。')
                continue
            if name == 'send' and not _send_enabled():
                self.log('send は無効（config/send_config.json の enabled が '
                         'true でないため飛ばします）。')
                continue
            now = self.clock()
            if now < self.cooldown_until[name]:
                wait_min = int((self.cooldown_until[name] - now) / 60) + 1
                self.log(f'{name} はクールダウン中（あと約{wait_min}分）。飛ばします。')
                continue
            self.log(f'===== {name} 開始 =====')
            started = self.clock()
            try:
                rc = self.stage_runner(name)
            except Exception as e:  # 子プロセス起動失敗など。全体は止めない
                rc = -1
                self.log(f'!!! {name} の起動に失敗: {e}')
            elapsed = int(self.clock() - started)
            ran.append(name)
            if rc == 0:
                if self.failures[name]:
                    self.log(f'{name} 復旧（連続失敗{self.failures[name]}回から正常終了）')
                self.failures[name] = 0
                self.cooldown_until[name] = 0.0
                self.log(f'===== {name} 終了 (code=0, {elapsed}秒) =====')
            if rc != 0:
                self.last_errors[name] = f'code={rc} {now_str()}'
                detail = self._stage_error_detail(name)
                if detail:
                    # 段が残した例外要約をハートビートに載せる。「code=1」だけ
                    # では実機ログを開くまで原因が分からないため。
                    self.last_errors[name] += f' / {detail}'
            else:
                # 正常終了でも段がエラー記録を残していれば警告として載せる
                # （2026.12.18-5: prefetch は予期せぬ例外を記録した上で
                # code=0/3 に寄せるようになったため、rc だけでは見えない）。
                # 段が正常完了時に記録を消すので、残っている間だけ表示される。
                detail = self._stage_error_detail(name)
                if detail:
                    self.last_errors[name] = f'警告（継続）: {detail} {now_str()}'
                elif name in self.last_errors:
                    del self.last_errors[name]
            if rc == 0:
                pass
            elif rc == NETWORK_EXIT_CODE:
                # ネット断: 失敗回数を増やさず数分で再試行。他の段は通常どおり回す
                self.cooldown_until[name] = self.clock() + NETWORK_COOLDOWN_SEC
                self.log(f'!!! {name} ネット接続エラーのため中断 (code={rc}, {elapsed}秒)。'
                         f'{NETWORK_COOLDOWN_SEC // 60}分後に再試行します。次へ進みます。')
            else:
                self.failures[name] += 1
                cooldown = min(COOLDOWN_BASE_SEC * (2 ** (self.failures[name] - 1)),
                               COOLDOWN_MAX_SEC)
                self.cooldown_until[name] = self.clock() + cooldown
                self.log(f'!!! {name} 異常終了 (code={rc}, {elapsed}秒, '
                         f'連続失敗{self.failures[name]}回)。'
                         f'{cooldown // 60}分後に再試行します。次へ進みます。')
        return ran

    def _takeover_global_lock(self):
        """共通ロック（フォルダ不問）を引き継ぐ。旧版・別フォルダの
        daemon が生きていれば終了させてから始める（2026.12.18-2）。
        自分を起動した supervisor（親プロセス）は終了させない。
        戻り値: 常に True（2026.12.18-3 fail-open: 消滅を確認できない
        場合も警告を残して起動を続行する。例外時も従来どおり True）。"""
        try:
            sys.path.insert(0, str(APP))
            import global_lock
            import pipeline
            ok, killed = global_lock.takeover(
                BASE, pipeline.read_version(BASE), role='daemon',
                exclude_pids=(os.getppid(),))
            if killed:
                self.log(f'既存の daemon（旧版・別フォルダ含む）を終了しました: {killed}')
            if not ok:
                # 2026.12.18-3: fail-open。消滅確認の失敗だけで daemon を
                # 起動しない設計は、実機で「新版が一度も起動しない」事故に
                # つながった。自フォルダのローカルロック（acquire_lock）で
                # 同一フォルダの二重起動は防がれているため、警告を残して
                # 起動を続行する。
                self.log('!!! 既存daemonの消滅を確認できませんでした。'
                         '警告として記録し、起動を続行します'
                         '（2026.12.18-3 fail-open）。')
            return True
        except Exception as e:
            # 共通ロック処理の失敗だけで無人運用を止めない（従来動作へ）
            self.log(f'!!! 共通ロック引き継ぎで例外: {e}（続行します）')
            return True

    def _clear_global_lock(self):
        try:
            sys.path.insert(0, str(APP))
            import global_lock
            global_lock.clear_lock_if_mine(os.getpid())
        except Exception:
            pass

    def _budget_remaining(self):
        """時間予算の残り秒。予算未設定なら None（無制限）。
        run() 開始前は予算全量を返す。"""
        if self.budget_seconds is None:
            return None
        if self._run_started_at is None:
            return float(self.budget_seconds)
        return max(0.0, float(self.budget_seconds)
                   - (self.clock() - self._run_started_at))

    def run(self, max_cycles=None, budget_seconds=None):
        if budget_seconds is not None:
            self.budget_seconds = budget_seconds
        self._run_started_at = self.clock()
        if not self.acquire_lock():
            self.log('既に別のdaemonが動いています。二重起動を防ぐため終了します。')
            return 1
        if not self._takeover_global_lock():
            self.release_lock()
            return 1
        # 前回の停止ファイルが残っていたら消してから始める
        try:
            if self.stop_path.exists():
                self.stop_path.unlink()
        except OSError:
            pass
        if self.cloud:
            self.log(f'daemon開始 (pid={os.getpid()})。'
                     'クラウドモード（リスト作成専用・送信なし）。'
                     f'段の順序: {" → ".join(CLOUD_STAGES)}')
        else:
            self.log(f'daemon開始 (pid={os.getpid()})。'
                     f'段の順序: {" → ".join(STAGES)}（送信はsend_config.jsonで有効化した場合のみ）')
        if self.cloud:
            # スリープ抑止は Windows PC 向けの対策。クラウド（Linux VM）
            # では systemd 常駐が前提のため丸ごとスキップする。
            self.log('クラウドモードのためスリープ抑止（SleepGuard）は'
                     'スキップします。')
        elif self.sleep_guard.acquire():
            self.log('スリープ抑止を開始しました（daemon稼働中はPCが'
                     'スリープしません。画面は消えても動きます）。')
        elif sys.platform.startswith('win'):
            self.log('!!! スリープ抑止に失敗しました。PCがスリープすると'
                     'daemonも止まります。電源設定を確認してください。')
        try:
            self.write_heartbeat()
        except Exception as e:
            self.record_fatal_error('起動直後のハートビート', e)
        _hb = threading.Thread(target=self._heartbeat_loop, daemon=True)
        _hb.start()
        _send_thread = None
        if max_cycles is None and not self.cloud:
            # 本番: 送信ループを分離して並行実行。収集はメインで回す
            # （クラウドモードでは送信ループを起動しない）
            _send_thread = threading.Thread(target=self._send_loop, daemon=True)
            _send_thread.start()
            self.log('送信ループを分離して常時実行します（9〜17時、収集と並行）。')
        if self.budget_seconds is not None:
            self.log(f'時間予算モード: {self.budget_seconds}秒経過するまで'
                     '周回を続けます（段のエラー・無作業でも即終了しません）。')
        try:
            while True:
                if self.stop_requested():
                    self.log('停止ファイルを確認。daemonを終了します。')
                    break
                if self._budget_remaining() is not None \
                        and self._budget_remaining() <= 0:
                    self.log(f'時間予算（{self.budget_seconds}秒）を'
                             '使い切りました。daemonを終了します。')
                    break
                # ループ外周の例外保護（2026.12.18-2）: 1周のどこで
                # 未捕捉例外が出ても、記録して次の周へ進む。プロセスが
                # 無言で死ぬ経路を塞ぐ（万一死んでも supervisor が再起動）。
                try:
                    sleep_sec = self._run_cycle_body(max_cycles)
                except Exception as e:
                    self.record_fatal_error(
                        f'メインループ {self.cycle}周目', e)
                    if max_cycles is not None and self.cycle >= max_cycles:
                        self.log(f'{max_cycles}周完了。daemonを終了します。')
                        break
                    self._sleep_interruptible(60)
                    continue
                if sleep_sec is None:  # 終了指示（周回上限到達）
                    break
                remaining = self._budget_remaining()
                if remaining is not None:
                    if remaining <= 0:
                        self.log(f'時間予算（{self.budget_seconds}秒）を'
                                 '使い切りました。daemonを終了します。')
                        break
                    # 予算を超えて眠らない（終了が次周へずれ込まない）
                    sleep_sec = min(sleep_sec, remaining)
                self._sleep_interruptible(sleep_sec)
        except KeyboardInterrupt:
            self.log('Ctrl+Cで停止しました。')
        finally:
            self._hb_stop.set()
            self.sleep_guard.release()
            self._clear_global_lock()
            self.release_lock()
            if self._log_fh:
                self._log_fh.close()
        return 0

    def _run_cycle_body(self, max_cycles):
        """メインループ1周分。戻り値: 待つ秒数 / None=終了。"""
        self.cycle += 1
        cycle_started = self.clock()
        self.log(f'--- {self.cycle}周目 開始 ---')
        self.run_one_cycle(
            stages=None if max_cycles is not None else SUPPLY_STAGES)
        self.write_heartbeat()
        if max_cycles is not None and self.cycle >= max_cycles:
            self.log(f'{max_cycles}周完了。daemonを終了します。')
            return None
        if self.stop_requested():
            self.log('停止ファイルを確認。daemonを終了します。')
            return None
        elapsed = self.clock() - cycle_started
        # 全段クールダウン中なら、最短の解除時刻まで待つ
        now = self.clock()
        _loop_stages = self.default_stages() if max_cycles is not None else SUPPLY_STAGES
        pending = [self.cooldown_until[s] for s in _loop_stages
                   if self.cooldown_until[s] > now]
        if len(pending) == len(_loop_stages):
            sleep_sec = max(60, int(min(pending) - now))
            self.log(f'全段クールダウン中。{sleep_sec // 60}分待って再試行します。')
        elif elapsed < FAST_CYCLE_THRESHOLD_SEC:
            sleep_sec = FAST_CYCLE_SLEEP_SEC
            self.log(f'1周が速く終わったため{ sleep_sec // 60}分休みます'
                     f'（新しい仕事が無い可能性）。')
        else:
            sleep_sec = CYCLE_SLEEP_SEC
            self.log(f'{self.cycle}周目完了。{sleep_sec // 60}分休んで次周へ。')
        if self.budget_seconds is not None:
            # 時間予算モード（2026-12-21）: 速く終わった周は最低
            # BUDGET_IDLE_SLEEP_SEC 空ける。段のネット断クールダウン
            # （3分）や失敗クールダウンを同じプロセス内で跨いで再試行
            # するための間隔で、無作業の空回しも防ぐ。待機は予算の
            # 残りを超えない（run 側でも二重に絞る）。
            if elapsed < FAST_CYCLE_THRESHOLD_SEC:
                sleep_sec = max(sleep_sec, BUDGET_IDLE_SLEEP_SEC)
            remaining = self._budget_remaining()
            if remaining is not None:
                sleep_sec = min(sleep_sec, max(0.0, remaining))
        return sleep_sec

    def _sleep_interruptible(self, sec):
        """停止ファイルが出たら早く起きる。"""
        remaining = sec
        while remaining > 0:
            if self.stop_requested():
                return
            step = min(30, remaining)
            self.sleeper(step)
            remaining -= step


def _pid_alive(pid):
    if sys.platform.startswith('win'):
        try:
            out = subprocess.run(
                ['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                capture_output=True, text=True, timeout=10)
            return str(pid) in out.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main():
    args = sys.argv[1:]
    max_cycles = None
    budget_seconds = None
    if '--once' in args:
        max_cycles = 1
    elif '--max-cycles' in args:
        i = args.index('--max-cycles')
        max_cycles = int(args[i + 1])
    if '--for-seconds' in args:
        # 時間予算モードは周回上限より優先（--once と併記されても予算で回す）
        i = args.index('--for-seconds')
        budget_seconds = int(args[i + 1])
        max_cycles = None
    # --cloud があれば明示的にクラウドモード。無ければ cloud_mode()
    # （環境変数 / config/cloud_config.json）で解決する。
    cloud = True if '--cloud' in args else None
    return Daemon(cloud=cloud).run(max_cycles=max_cycles,
                                    budget_seconds=budget_seconds)


if __name__ == '__main__':
    sys.exit(main())
