# -*- coding: utf-8 -*-
"""data/ のCSVをスプレッドシート台帳へ差分同期する。

監査対応（2026-12-16）:
- 状態名は pipeline.canonical_* でシート集計数式が数える正規名に変換する
  （有望(Bコア)→送信可能、送信失敗（エラー表示）→送信失敗 等）。
  旧syncは送信ログの列名を「ステータス」と誤り、状態が空で書かれていた。
- PC側で計算した集計スナップショット（業界別・出典別・到達フロア）と
  ハートビートを指示ボードへ書く（既存Apps Scriptのままで書けるタブ）。
  集計タブB18の数式ずれ（=B12+B16 → 正しくは =B11+B15）は
  sheet_sync/Code.gs v2 で直す。PC計算値が実態の正本。
- 同時実行ロック（送信ループと収集ループの並行化に伴うキュー競合防止）。
"""
import csv, hashlib, json, os, sys, time
from datetime import datetime
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
from sheet_client import SheetClient
import pipeline

DATA = APP / '..' / 'data'
LOGS = APP / '..' / 'logs'
STATE = DATA / '.sync_state.json'
LOCK = DATA / '.sync.lock'


def key(*parts):
    return hashlib.md5('|'.join(str(p) for p in parts).encode('utf-8')).hexdigest()[:16]


def read_csv(p):
    try:
        with open(p, encoding='utf-8-sig', newline='') as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def collect(now=None, data_dir=None, log_dir=None):
    """(tab, key, row) のリストを返す。now はテスト用。"""
    now = now or datetime.now().strftime('%Y-%m-%d %H:%M')
    data = Path(data_dir) if data_dir else DATA
    logs = Path(log_dir) if log_dir else LOGS
    out = []
    # store_count のシャード出力（store_count_result_shard*.csv）も候補に含める
    _sc_files = ['store_count_result.csv'] + sorted(
        p.name for p in data.glob('store_count_result_shard*.csv'))
    for fn in ('harvest_result.csv',) + tuple(_sc_files):
        for r in read_csv(data / fn):
            name = r.get('会社名', '') or r.get('ブランド名', '')
            if not name:
                continue
            k = key('cand', name, r.get('出典', ''))
            out.append(('候補', k, [now, r.get('会社名', ''), r.get('ブランド名', ''),
                        pipeline.normalize_industry(r.get('業態分類')),
                        r.get('店舗数', ''), r.get('推定年商万円', ''),
                        r.get('セグメントA/B', '') or r.get('セグメント', ''),
                        r.get('公式サイトURL', ''), r.get('個別ページURL', '') or r.get('詳細URL', ''),
                        r.get('判定', ''), r.get('備考', ''), r.get('出典', ''), k]))
    # 要店舗数確認プール（harvest_unknown.csv）も候補タブへ同期する
    # （2026-12-19 クラウド加速）。従来はこのプールがPCローカルにしか
    # 存在せず、クラウド側の store_count が処理できなかった。判定は
    # 集計数式が数える正規名「要店舗数確認」で固定し、キーは
    # 会社名+出典+個別ページURL で決定的にする（再送してもシート側で
    # 重複排除される）。クラウド側は inventory_sync が候補タブから
    # harvest_unknown.csv へ復元して store_count に渡す。
    for r in read_csv(data / 'harvest_unknown.csv'):
        name = r.get('会社名', '') or r.get('ブランド名', '')
        detail = r.get('個別ページURL', '') or r.get('詳細URL', '')
        if not name or not detail.startswith('http'):
            continue
        k = key('unk', name, r.get('出典', ''), detail)
        out.append(('候補', k, [now, r.get('会社名', ''), r.get('ブランド名', ''),
                    pipeline.normalize_industry(r.get('業態分類')),
                    r.get('店舗数', ''), r.get('推定年商万円', ''),
                    r.get('セグメントA/B', '') or r.get('セグメント', ''),
                    r.get('公式サイトURL', ''), detail,
                    '要店舗数確認', r.get('備考', ''), r.get('出典', ''), k]))
    screen_rows = read_csv(data / 'screening_parallel_result.csv')
    for r in screen_rows:
        name = r.get('会社名', '') or r.get('ブランド名', '')
        if not name:
            continue
        k = key('scr', name, r.get('使用フォームURL', '') or r.get('フォームURL', ''))
        canon = pipeline.canonical_screen_status(r)
        note = r.get('備考', '')
        orig = (r.get('自動判定') or '').strip()
        if orig and orig != canon:
            note = (f'[{orig}] ' + note).strip()
        if r.get('出典'):
            note = (note + f" 出典:{r['出典']}").strip()
        out.append(('スクリーニング', k, [now, r.get('会社名', ''), r.get('ブランド名', ''),
                    pipeline.normalize_industry(r.get('業態分類')),
                    r.get('店舗数', ''), r.get('推定年商万円', ''),
                    r.get('セグメント', ''), r.get('公式サイトURL', ''),
                    r.get('使用フォームURL', '') or r.get('フォームURL', ''),
                    r.get('フォーム種別', ''), canon, note, k]))
    for r in read_csv(data / 'targets_ready.csv'):
        if not r.get('会社名'):
            continue
        k = key('tgt', r['会社名'], r.get('フォームURL', ''))
        # F列=未送信 / G列=キー は集計数式が参照する。業界・出典はキーに含めず
        # 集計スナップショット側で出す（列を増やすと既存数式がずれるため）
        out.append(('送信リスト', k, [now, r['会社名'], r.get('フォームURL', ''),
                    r.get('件名', ''), r.get('セグメント', ''), '未送信', k]))
    # 送信ログは latest だけでなく時刻付きログ全部を読む（latest上書きで
    # 集計が0になる問題の修正）。日時は行の日時列→ファイル名の実行時刻。
    for r in pipeline.load_send_rows(logs):
        if not r.get('会社名'):
            continue
        raw_status = r.get('状態', '') or r.get('ステータス', '')
        canon = pipeline.canonical_send_status(raw_status, r.get('詳細', ''))
        when = (r['_時刻'].strftime('%Y-%m-%d %H:%M')
                if r.get('_時刻') else (r.get('日時', '') or now))
        k = key('log', r['会社名'], when, canon, r.get('詳細', ''))
        detail = r.get('詳細', '')
        if raw_status and raw_status != canon:
            detail = (f'[{raw_status}] ' + detail).strip()
        # キーはF列とG列の両方に書く。旧Code.gsはキー列を7(G)と誤っており、
        # F列だけだと重複排除が効かず同じ行が何度も追記される（実測: 同キー重複）。
        # Code.gs v3（キー列6）でもF列で排除できる。
        out.append(('送信ログ', k, [when, r['会社名'],
                    r.get('フォームURL', ''), canon, detail, k, k]))
    for r in read_csv(data / 'mail_check_result.csv'):
        k = key('mail', r.get('日時', ''), r.get('会社名', ''), r.get('件名', ''))
        out.append(('メール確認', k, [r.get('日時', ''), r.get('会社名', ''),
                    pipeline.canonical_mail_status(r.get('判定')),
                    r.get('件名', ''), r.get('発信者', ''), k]))
    # 送信不可分（人力リスト）: PC側で自動切り分け済みの分をシートへ出す
    for r in read_csv(data / 'manual_queue.csv'):
        if not r.get('会社名'):
            continue
        k = key('manual', r['会社名'], r.get('フォームURL', ''))
        out.append(('指示ボード', k,
                    [r.get('日時', '') or now, '人力リスト',
                     f"{r['会社名']} / {r.get('フォームURL', '')} / "
                     f"{r.get('送信できなかった理由', '')} / "
                     f"{r.get('詳細', '')}", k]))
    # ハートビート（daemonが data/heartbeat.json に書く）
    hb_path = data / 'heartbeat.json'
    if hb_path.exists():
        try:
            hb = json.loads(hb_path.read_text(encoding='utf-8'))
            # フォルダを出す: 旧フォルダと新フォルダが両方動くと集計が
            # 食い違う（送信ログ空・状態空の行が混ざる）ため、発生源を特定できるように
            body = (f"版{hb.get('版', '')} 周回{hb.get('周回', '')} "
                    f"各段{hb.get('各段件数', {})} エラー{hb.get('エラー', {})} "
                    f"フォルダ{APP.parent}")
            k = key('heartbeat', hb.get('時刻', ''))
            out.append(('指示ボード', k,
                        [hb.get('時刻', ''), 'ハートビート', body, k]))
        except (ValueError, OSError):
            pass
    # 集計スナップショット（値が変わったときだけ新規行になるキー）
    try:
        stats = pipeline.compute_stats(
            data, logs, now=pipeline.parse_send_time(now))
        pipeline.save_source_yield(data, screen_rows)
        lines = pipeline.stats_lines(stats)
        k = key('stats', '|'.join(lines))
        out.append(('指示ボード', k,
                    [now, '集計（PC計算）', ' / '.join(lines), k]))
    except Exception as e:
        print(f'[sync] 集計スナップショット作成失敗: {e}')
    seen, uniq = set(), []
    for tab, k, row in out:
        if k not in seen:
            seen.add(k)
            uniq.append((tab, k, row))
    return uniq


def _acquire_lock(timeout_sec=30):
    DATA.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + timeout_sec
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 300:
                    LOCK.unlink()  # 5分以上前のロックは死んだプロセスの残骸
                    continue
            except OSError:
                continue
            if time.time() >= deadline:
                return False
            time.sleep(0.5)


def _release_lock():
    try:
        if LOCK.exists() and LOCK.read_text(encoding='utf-8').strip() == str(os.getpid()):
            LOCK.unlink()
    except OSError:
        pass


def main():
    if not _acquire_lock():
        print('[sync] 別の同期が実行中のため今回は飛ばします')
        return 0
    try:
        sent = set(json.loads(STATE.read_text(encoding='utf-8'))) if STATE.exists() else set()
        items = [(t, k, row) for t, k, row in collect() if k not in sent]
        if not items:
            print('[sync] 新規なし')
            return 0
        c = SheetClient()
        for tab, k, row in items:
            c.append(tab, [row])
        ok = c.flush()
        if ok:
            sent.update(k for _, k, _ in items)
            from common import atomic_write_json
            atomic_write_json(STATE, sorted(sent))
            print(f'[sync] {len(items)}件をシートへ送信')
        else:
            print(f'[sync] {len(items)}件はローカルキューに保存（次回再送）')
        return len(items)
    finally:
        _release_lock()


if __name__ == '__main__':
    main()
