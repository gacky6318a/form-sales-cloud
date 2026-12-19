# -*- coding: utf-8 -*-
"""無人送信段: 確定リスト（targets_ready.csv）だけを条件付きで送信する。

デフォルト無効。config/send_config.json の "enabled": true をユーザーが
明示的に立てた場合のみ送信する（sender.py のYES入力の代替フラグ）。
有効化は条件提示後、ユーザーの最終確認を取ってから行う前提。

条件（既存決定を踏襲）:
- セグメントA/B両方、件名は空欄（2026-12-15ユーザー指示「件名なしで進めて。
  メール営業じゃない」。◯を含む旧行は件名を空に置き換えて送る）
- 確定リスト（targets_ready.csv）のみ。要確認・保留（targets_hold.csv）は送らない
- 送信は平日9〜17時（設定で変更可）。1日上限は設定ファイル（初期値500）
- 送信後にメール確認段（mail_check.py）を回し、要対応（停止・クレーム疑い）が
  新しく出たら data/send.stop を作って自動停止し、ログに警告を出す。
  send.stop がある間は送信しない（再開はユーザーがファイルを確認して消す）
- 二重送信防止は sender.py の既存dedup（過去ログで押下済みをスキップ）を維持。
  あわせて本段でも、直近14日以内に押下済みの会社を除外する（再送間隔2週間）。
  14日を超えた会社も sender.py 側dedupでスキップされるため、無人送信では
  実質「一度押した会社には二度と送らない」安全側の挙動になる。

使い方: send_stage.py [--dry-run]
  --dry-run  条件判定と対象件数だけ表示し、送信しない
"""
import csv
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent
BASE = APP.parent
DATA = BASE / 'data'
CONFIG = BASE / 'config'
LOGS = BASE / 'logs'

DEFAULTS = {
    'enabled': False,            # 無人送信の明示フラグ。初期値は無効
    'daily_limit': 500,          # 1日上限（押下試行ベース）
    'cycle_limit': 50,           # 1周あたり上限（件）。流れ作業を止めない
    'cycle_seconds': 1500,       # 1周あたり上限（秒）。超えたらツリーごと終了。
                                 # 旧600秒では約8件で打ち切られ、周ごとの
                                 # mail_check+再起動が試行速度を目減りさせていた。
                                 # daemon側のsendタイムアウト35分（mail確認込み）に収まる値
    'weekday_only': True,        # 平日のみ
    'start_hour': 9,             # 送信開始時刻（時）
    'end_hour': 17,              # 送信終了時刻（時、この時刻以降は開始しない）
    'segment': 'AB',             # 送るセグメント（A/B両方）
    'resend_interval_days': 14,  # 再送間隔（日）
    'mail_check_after': True,    # 送信後にメール確認を回す
    'stop_on_attention': True,   # 要対応メールで自動停止
}

SENT_STATUSES = ('送信実行', '送信未確認', '手動送信（完了確認）', '手動送信（未確認）')
ATTENTION = '要対応'


def load_config(path=None):
    cfg = dict(DEFAULTS)
    p = Path(path) if path else CONFIG / 'send_config.json'
    if p.exists():
        try:
            cfg.update(json.loads(p.read_text(encoding='utf-8')))
        except (ValueError, OSError) as e:
            print(f'!!! send_config.json が読めません（{e}）。安全側で無効として扱います。')
            cfg['enabled'] = False
    return cfg


def in_window(cfg, now):
    """送信時間帯かどうか。(可否, 理由) を返す。"""
    if cfg.get('weekday_only') and now.weekday() >= 5:
        return False, '週末のため送信しません'
    if not (int(cfg['start_hour']) <= now.hour < int(cfg['end_hour'])):
        return False, (f"送信時間帯（{cfg['start_hour']}〜{cfg['end_hour']}時）"
                       f'の外のため送信しません（現在{now.hour}時）')
    return True, ''


def pressed_history(log_dir=None, data_dir=None):
    """押下履歴 {正規化会社名: 最後に押した日付}。根拠は pressed_log.csv +
    過去送信ログ + sent_names（common.load_exclusions）。表記ゆれ吸収済み。"""
    from common import load_exclusions
    ex = load_exclusions(data_dir or DATA,
                         log_dir or (LOGS / 'send_logs'))
    return ex['pressed_dates']
    for p in sorted(log_dir.glob('*.csv')):
        day = None
        stem = p.stem  # send_log_20261215_110404 / qa_log_... / send_log_latest
        parts = stem.split('_')
        for part in parts:
            if len(part) == 8 and part.isdigit():
                try:
                    day = datetime.strptime(part, '%Y%m%d').date()
                except ValueError:
                    day = None
                break
        if stem.startswith('qa_log'):
            continue
        if day is None:
            try:
                day = datetime.fromtimestamp(p.stat().st_mtime).date()
            except OSError:
                continue
        try:
            with open(p, encoding='utf-8-sig', newline='') as f:
                for r in csv.DictReader(f):
                    if (r.get('状態') or '') in SENT_STATUSES:
                        name = (r.get('会社名') or '').strip()
                        if name and (name not in hist or day > hist[name]):
                            hist[name] = day
        except OSError:
            continue
    return hist


def count_attention(mail_csv=None):
    """mail_check_result.csv の要対応行数。"""
    p = Path(mail_csv) if mail_csv else DATA / 'mail_check_result.csv'
    if not p.exists():
        return 0
    n = 0
    try:
        with open(p, encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                if ATTENTION in (r.get('判定') or ''):
                    n += 1
    except OSError:
        return 0
    return n


def select_targets(rows, cfg, hist, now, today_pressed, unsendable=None):
    """送信対象を選ぶ。(対象行リスト, 除外内訳dict) を返す。"""
    seg = cfg.get('segment') or 'AB'
    segs = set(seg) if isinstance(seg, str) else set(seg)
    interval = int(cfg.get('resend_interval_days') or 14)
    limit = max(0, int(cfg.get('daily_limit') or 0) - today_pressed)
    cycle_limit = int(cfg.get('cycle_limit') or 50)
    if cycle_limit > 0:
        limit = min(limit, cycle_limit)  # 1周50件まで。残りは次周
    excluded = {'segment': 0, 'subject_unfixed': 0, 'recent': 0, 'over_limit': 0,
                'unsendable': 0, 'industry_cap': 0}
    picked = []
    for r in rows:
        # セグメント表記ゆれ（全角・「セグメントA/B」列・空欄）で全件除外に
        # ならないよう正規化する。本文は確定リスト生成時点で入っているため、
        # 不明な場合は送る側に倒す（A/B両方送る決定済み）
        raw = (r.get('セグメント') or r.get('セグメントA/B') or '')
        raw = raw.translate(str.maketrans('ＡＢａｂ', 'ABab')).strip().upper()
        seg_val = next((c for c in raw if c in 'AB'), '')
        if seg_val and seg_val not in segs:
            excluded['segment'] += 1
            continue
        r['件名'] = ''  # 件名なし運用。◯含む旧行も空に置き換える
        from common import norm_company as _nc
        if unsendable and _nc(r.get('会社名') or '') in unsendable:
            # 検証NG・手動キュー等で送れないと確定済み。毎周処理しない
            excluded['unsendable'] += 1
            continue
        last = hist.get(_nc(r.get('会社名') or '')) or hist.get((r.get('会社名') or '').strip())
        if last is not None and (now.date() - last) < timedelta(days=interval):
            excluded['recent'] += 1
            continue
        if len(picked) >= limit:
            excluded['over_limit'] += 1
            continue
        picked.append(r)
    # 業界枠均等: 1業界が今回分を過半占めないよう配分し直す
    # （業態列が無い旧リストはそのまま）
    if any(r.get('業態分類') for r in picked):
        import pipeline as _pl
        _cap_limit = len(picked)
        picked, _alloc = _pl.balance_by_industry(
            picked, _cap_limit,
            lambda r: _pl.normalize_industry(r.get('業態分類')))
        excluded['industry_cap'] = _cap_limit - len(picked)
    return picked, excluded


def _run(cmd, timeout=None):
    # 出力はdaemonログへそのまま流す。-u相当の即時出力とUTF-8を強制し、
    # ログだけで原因が分かるようにする（文字化け・バッファ滞留防止）
    # タイムアウト時はプロセスツリーごと終了する（sender孤児化→二重送信防止）
    import os
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    if len(cmd) > 1 and cmd[1].endswith('.py'):
        cmd = [cmd[0], '-u'] + cmd[1:]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, env=env,
                            start_new_session=not sys.platform.startswith('win'))
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f'!!! {timeout}秒を超えたためプロセスツリーごと終了します: {cmd[1] if len(cmd) > 1 else cmd[0]}')
        from common import kill_process_tree
        kill_process_tree(proc)
        return 124


def run_stage(cfg=None, now=None, runner=None, mail_runner=None,
              data_dir=None, log_dir=None, dry_run=False):
    """無人送信段の本体。終了コードを返す（0=正常/見送り、2=要対応で自動停止）。

    runner / mail_runner はテスト用差し替え。既定は実プロセス実行。
    """
    cfg = cfg if cfg is not None else load_config()
    now = now or datetime.now()
    data_dir = Path(data_dir) if data_dir else DATA
    runner = runner or _run
    mail_runner = mail_runner or _run

    if not cfg.get('enabled'):
        print('無人送信は無効です（config/send_config.json の "enabled" が '
              'true でないため送信しません）。')
        return 0

    stop_path = data_dir / 'send.stop'
    if stop_path.exists():
        print('!!! data/send.stop があるため無人送信を停止しています。'
              '要対応メール等を確認し、再開する場合はこのファイルを消してください。')
        return 0

    ok, reason = in_window(cfg, now)
    if not ok:
        print(reason)
        return 0

    targets_path = data_dir / 'targets_ready.csv'
    if not targets_path.exists():
        print('確定リスト targets_ready.csv がありません。送信しません。')
        return 0
    with open(targets_path, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    from common import load_exclusions as _load_ex
    _ex = _load_ex(data_dir, log_dir or (LOGS / 'send_logs'))
    hist = _ex['pressed_dates']
    today_pressed = _ex['pressed_today']
    picked, excluded = select_targets(rows, cfg, hist, now, today_pressed,
                                     unsendable=_ex.get('unsendable'))
    print(f'確定リスト{len(rows)}社 → 今回対象{len(picked)}社'
          f'（除外: 送信不可確定{excluded["unsendable"]}・セグメント違い{excluded["segment"]}・{cfg.get("resend_interval_days")}日以内に'
          f'押下済み{excluded["recent"]}・1日上限超過{excluded["over_limit"]}。'
          f'本日押下済み{today_pressed}社／上限{cfg.get("daily_limit")}社）')
    if dry_run:
        print('--dry-run のため送信しません。')
        return 0
    if not picked:
        print('今回送る対象がありません。')
        return 0

    today_csv = data_dir / 'targets_send_today.csv'
    from common import atomic_write_csv as _awc
    _awc(today_csv, fieldnames, picked)

    attention_before = count_attention(data_dir / 'mail_check_result.csv')
    print(f'無人送信を開始します: {len(picked)}社（セグメント{cfg.get("segment")}・'
          f'確定リストのみ）')
    try:
        rc = runner([sys.executable, str(APP / 'sender.py'), str(today_csv),
                     '--submit', '--cdp', '--unattended'],
                    timeout=int(cfg.get('cycle_seconds') or 600))
    except TypeError:
        rc = runner([sys.executable, str(APP / 'sender.py'), str(today_csv),
                     '--submit', '--cdp', '--unattended'])
    print(f'sender.py 終了 (code={rc})')

    if cfg.get('mail_check_after'):
        try:
            mrc = mail_runner([sys.executable, str(APP / 'mail_check.py')], timeout=180)
        except TypeError:
            mrc = mail_runner([sys.executable, str(APP / 'mail_check.py')])
        print(f'mail_check.py 終了 (code={mrc})')
        attention_after = count_attention(data_dir / 'mail_check_result.csv')
        new_attention = attention_after - attention_before
        if new_attention > 0 and cfg.get('stop_on_attention'):
            stop_path.write_text(
                f'{now.strftime("%Y-%m-%d %H:%M:%S")} 要対応メール'
                f'{new_attention}件を検知し無人送信を自動停止。\n'
                '内容を確認し、再開する場合はこのファイルを消してください。\n',
                encoding='utf-8')
            print(f'!!! 要対応（停止・クレーム疑い）メールが{new_attention}件'
                  '出たため、無人送信を自動停止しました（data/send.stop を作成）。'
                  'メールボックスと mail_check_result.csv を確認してください。')
            return 2
    return 0 if rc == 0 else rc


def main():
    dry = '--dry-run' in sys.argv[1:]
    import os
    if os.environ.get('FORM_SALES_OFFLINE') == '1' and not dry:
        # 送信はネット必須段。wifi断中は待機（コード3）し復旧後自動再開
        print('オフライン指定のため送信待機（コード3）。解析段はキャッシュで継続')
        return 3
    return run_stage(dry_run=dry)


if __name__ == '__main__':
    sys.exit(main())
