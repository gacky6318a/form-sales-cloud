# -*- coding: utf-8 -*-
"""在庫同期段（2026.12.18-5 新設）: シートの「送信リスト」タブを読み、
別フォルダで作られた送信リスト在庫をこのフォルダの送信対象へ取り込む。

背景: シートの送信リストには640行（ユニーク557社）あるのに、プログラムは
自分のフォルダのローカルCSVからしか送らず、フォルダが変わるたびに在庫が
リセットされて、未押下の会社がシート上に残り続けた（2026-12-18 実測で
未押下352社）。本段がシート在庫を正本として毎周取り込むことで解消する。

取り込み条件（全部を満たす会社だけ）:
- シート「送信リスト」タブに載っている（会社名・フォームURLあり）
- 押下済みでない: data/pressed_log.csv / data/sent_names.txt /
  ローカル送信ログの押下分（送信実行・送信未確認・送信失敗（エラー表示））
  → common.load_exclusions の names/domains が正本
- 送信不可確定（手動キュー・検証NG・入力不完全 等）でない
- 人力・架電リスト（data/manual_queue.csv）へ回した会社でない
- このフォルダで既にスクリーニング済み・送信リスト入りでない

取り込み先は2か所（冪等。何度実行しても同じ結果）:
1. data/screening_parallel_result.csv へ合成行（出典=シート在庫同期）を追記
   → screen の build_targets が毎周 targets_ready.csv を再構築しても
   取り込み分が消えない（再構築の入力に残り続けるため）。
2. data/targets_ready.csv へ直接マージ → screen の再構築を待たず、
   その周の送信ループから送れる。

未押下在庫の定義（正本表示用。data/inventory_state.json に記録し、
ハートビートと集計（PC計算）に載せる）:
  未押下在庫 = シート送信リストのユニーク社数 − 押下済みユニーク社数
  （押下済みはローカルで計算できる範囲: pressed_log + sent_names +
   ローカル送信ログの押下分と、シート掲載社との積集合）

読み取りに失敗した場合はローカル在庫を一切壊さず、その周はスキップして
data/inventory_sync_error.json と logs/inventory_sync_error.log に記録する。
通信エラーは終了コード3（daemon のネット断扱い）、それ以外はコード1。
読み取りは sheet_sync/Code.gs v4 の doGet?action=read が必要
（未デプロイだと応答に rows が無く、読み取り失敗として記録される）。

使い方: inventory_sync.py [--dry-run]
"""
import argparse
import csv
import json
import os
import sys
import time
import traceback
from pathlib import Path

APP = Path(__file__).resolve().parent
BASE = APP.parent
DATA = BASE / 'data'
LOGS = BASE / 'logs'
ERR_JSON = DATA / 'inventory_sync_error.json'
ERR_LOG = LOGS / 'inventory_sync_error.log'
STATE = DATA / 'inventory_state.json'
sys.path.insert(0, str(APP))

SOURCE_NAME = 'シート在庫同期'
TARGET_FIELDS = ['会社名', 'フォームURL', '件名', '本文', '本文（短縮）',
                 'セグメント', '業態分類', '出典']
SCREEN_FIELDS = ['会社名', 'ブランド名', '運営会社名', 'セグメント', '業態分類',
                 '店舗数', '公式サイトURL', '公式URL取得元', '検索順位',
                 '検索ドメイン', 'フォーム有無', '使用フォームURL',
                 'フォーム種別', 'reCAPTCHA', '営業お断り検出', '自動判定',
                 '備考', '出典']
SHEET_TAB = '送信リスト'
CANDIDATE_TAB = '候補'
UNKNOWN_FIELDS = ['会社名', 'ブランド名', '業態分類', '店舗数', '推定年商万円',
                  'セグメントA/B', '公式サイトURL', '判定', '備考', '出典',
                  '個別ページURL']


def write_error_record(exc):
    """例外を必ず残す（prefetch と同方式）。記録自体は例外を出さない。"""
    tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    summary = tb.strip().splitlines()[-1] if tb.strip() else str(exc)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(ERR_LOG, 'a', encoding='utf-8') as f:
            f.write('==== %s ====\n%s\n'
                    % (time.strftime('%Y-%m-%d %H:%M:%S'), tb))
    except OSError:
        pass
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = ERR_JSON.with_name(ERR_JSON.name + '.tmp%d' % os.getpid())
        tmp.write_text(json.dumps(
            {'stage': 'inventory_sync',
             'at': time.strftime('%Y-%m-%d %H:%M:%S'),
             'error': summary[:300]}, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, ERR_JSON)
    except OSError:
        pass
    return summary


def _clear_error_record():
    try:
        if ERR_JSON.exists():
            ERR_JSON.unlink()
    except OSError:
        pass


def _read_csv(path):
    try:
        with open(path, encoding='utf-8-sig', newline='') as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _load_bodies(base):
    """セグメント別本文（screen.py と同じ config 正本）。読めなければ空。"""
    bodies, shorts = {}, {}
    for seg in ('A', 'B'):
        try:
            bodies[seg] = (base / 'config' / f'COPY_FINAL_{seg}.txt') \
                .read_text(encoding='utf-8').strip()
        except OSError:
            bodies[seg] = ''
        try:
            shorts[seg] = (base / 'config' / f'COPY_FINAL_{seg}_SHORT.txt') \
                .read_text(encoding='utf-8').strip()
        except OSError:
            shorts[seg] = ''
    return bodies, shorts


def _norm_segment(value):
    v = (value or '').translate(
        str.maketrans('ＡＢａｂ', 'ABab')).strip().upper()
    for c in v:
        if c in 'AB':
            return c
    return 'B'


def parse_sheet_rows(rows):
    """シート全行 → [{会社名, フォームURL, セグメント}]（会社単位で重複排除）。

    ヘッダ行（会社名列を持つ行）があれば列名で対応付け、無ければ
    sync.py の書式 [日時, 会社名, フォームURL, 件名, セグメント, ...]
    の位置で読む。会社名・フォームURLが空の行は捨てる。
    """
    from common import norm_company
    if not rows:
        return []
    idx = {'会社名': 1, 'フォームURL': 2, 'セグメント': 4}
    body = rows
    for i, r in enumerate(rows[:3]):
        cells = [(c or '').strip() for c in r]
        if '会社名' in cells:
            for name in idx:
                if name in cells:
                    idx[name] = cells.index(name)
            body = rows[i + 1:]
            break
    out, seen = [], set()
    for r in body:
        def cell(name):
            j = idx[name]
            return (r[j] if j < len(r) else '') or ''
        company = cell('会社名').strip()
        form_url = cell('フォームURL').strip()
        if not company or not form_url.startswith('http'):
            continue
        k = norm_company(company)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append({'会社名': company, 'フォームURL': form_url,
                    'セグメント': _norm_segment(cell('セグメント'))})
    return out


def parse_candidate_rows(rows):
    """シート「候補」タブ全行 → 要店舗数確認の行だけを dict で返す。

    列は sync.py の候補書式 [日時, 会社名, ブランド名, 業態分類, 店舗数,
    推定年商万円, セグメント, 公式サイトURL, 個別ページURL, 判定, 備考,
    出典, キー]。ヘッダ行（会社名・判定を含む行）があれば列名で対応付ける。
    個別ページURLが無い行・判定が要店舗数確認でない行は対象外
    （対象候補は harvest_result/store_count_result 経由で既に流れている）。
    """
    if not rows:
        return []
    cols = ['会社名', 'ブランド名', '業態分類', '店舗数', '推定年商万円',
            'セグメント', '公式サイトURL', '個別ページURL', '判定',
            '備考', '出典']
    idx = {name: i + 1 for i, name in enumerate(cols)}
    body = rows
    for i, r in enumerate(rows[:3]):
        cells = [(c or '').strip() for c in r]
        if '会社名' in cells and '判定' in cells:
            for name in idx:
                for alias in (name, 'セグメントA/B' if name == 'セグメント'
                              else name):
                    if alias in cells:
                        idx[name] = cells.index(alias)
                        break
            body = rows[i + 1:]
            break
    out = []
    for r in body:
        def cell(name):
            j = idx[name]
            return ((r[j] if j < len(r) else '') or '').strip()
        if not cell('判定').startswith('要店舗数確認'):
            continue
        detail = cell('個別ページURL')
        if not detail.startswith('http'):
            continue
        if not cell('会社名') and not cell('ブランド名'):
            continue
        out.append({'会社名': cell('会社名'), 'ブランド名': cell('ブランド名'),
                    '業態分類': cell('業態分類'), '店舗数': cell('店舗数'),
                    '推定年商万円': cell('推定年商万円'),
                    'セグメントA/B': cell('セグメント'),
                    '公式サイトURL': cell('公式サイトURL'),
                    '判定': '要店舗数確認', '備考': cell('備考'),
                    '出典': cell('出典'), '個別ページURL': detail})
    return out


def plan_unknown_restore(parsed, data_dir):
    """復元すべき行を選ぶ（冪等）。

    除外するもの: 既に harvest_unknown.csv にある個別ページURL /
    store_count が処理済み（結果・除外・取得不可のいずれか）の
    個別ページURL / 同一シート内に重複する個別ページURL。
    """
    data_dir = Path(data_dir)
    have_urls = set()
    for r in _read_csv(data_dir / 'harvest_unknown.csv'):
        u = (r.get('個別ページURL') or '').strip()
        if u:
            have_urls.add(u)
    done_urls = set()
    import glob as _glob
    for pat in ('store_count_result*.csv', 'store_count_excluded*.csv',
                'store_count_still_unknown*.csv'):
        for path in _glob.glob(str(data_dir / pat)):
            for r in _read_csv(path):
                u = (r.get('個別ページURL') or '').strip()
                if u:
                    done_urls.add(u)
    picked, seen = [], set()
    for r in parsed:
        u = r['個別ページURL']
        if u in have_urls or u in done_urls or u in seen:
            continue
        seen.add(u)
        picked.append(r)
    return picked


def apply_unknown_restore(picked, data_dir):
    """harvest_unknown.csv へ追記する。戻り値: 追記件数。"""
    if not picked:
        return 0
    from common import atomic_write_csv
    data_dir = Path(data_dir)
    path = data_dir / 'harvest_unknown.csv'
    existing = _read_csv(path)
    if path.exists() and path.stat().st_size > 0:
        with open(path, 'a', newline='', encoding='utf-8-sig') as f:
            w = csv.DictWriter(f, fieldnames=UNKNOWN_FIELDS,
                               extrasaction='ignore')
            w.writerows(picked)
            f.flush()
            os.fsync(f.fileno())
    else:
        atomic_write_csv(path, UNKNOWN_FIELDS, list(existing) + picked)
    return len(picked)


def collect_exclusions(data_dir, log_dir):
    """除外集合を返す: (押下済み名前, 押下済みドメイン, 送信不可, 人力)。"""
    from common import load_exclusions, norm_company
    ex = load_exclusions(data_dir, log_dir)
    manual = {norm_company(r.get('会社名') or '')
              for r in _read_csv(Path(data_dir) / 'manual_queue.csv')}
    manual.discard('')
    return ex['names'], ex['domains'], ex.get('unsendable') or {}, manual


def plan_import(sheet_rows, names, domains, unsendable, manual,
                known_keys):
    """取り込み計画を作る。戻り値: (取り込み行, 内訳dict)。

    known_keys: 既にローカル（スクリーニング結果/送信リスト）に居る
    正規化会社名の集合。
    """
    from common import (is_external_form_domain, norm_company,
                        normalize_domain)
    picked, counts = [], {'pressed': 0, 'unsendable': 0, 'manual': 0,
                          'known': 0}
    pressed_in_sheet = 0
    for r in sheet_rows:
        k = norm_company(r['会社名'])
        d = normalize_domain(r['フォームURL'])
        is_pressed = k in names or (
            d and not is_external_form_domain(d) and d in domains)
        if is_pressed:
            pressed_in_sheet += 1
            counts['pressed'] += 1
            continue
        if k in unsendable:
            counts['unsendable'] += 1
            continue
        if k in manual:
            counts['manual'] += 1
            continue
        if k in known_keys:
            counts['known'] += 1
            continue
        picked.append(r)
    counts['pressed_in_sheet'] = pressed_in_sheet
    return picked, counts


def _known_keys(data_dir):
    """「取り込み不要」とみなせる会社名の集合。

    2026-12-21 修正: スクリーニング結果に名前があるだけでは既知扱いしない。
    過去に要確認・対象外で触った会社が、その後シート側で送信可能になって
    いても known 扱いで永久に取り込まれず、未押下在庫が送信可能へ変換
    されない不具合があった（実機で未押下在庫337件・送信可能0件を確認）。
    シートが正本なので、ローカル行が送信可能でない会社は取り込み対象に
    残す。送信可能行と targets_ready 在籍だけを既知とする。
    """
    from common import norm_company
    keys = set()
    for r in _read_csv(Path(data_dir) / 'screening_parallel_result.csv'):
        if (r.get('自動判定') or '').strip() != '送信可能':
            continue
        for c in ('会社名', 'ブランド名', '運営会社名'):
            v = (r.get(c) or '').strip()
            if v:
                keys.add(norm_company(v))
    for r in _read_csv(Path(data_dir) / 'targets_ready.csv'):
        v = (r.get('会社名') or '').strip()
        if v:
            keys.add(norm_company(v))
    keys.discard('')
    return keys


def _screen_row(r):
    """build_targets が確定行として再構築できる合成スクリーニング行。
    screen の再処理対象条件（旧検索・特定できず・フォーム未発見・
    取得失敗）に触れない文言にすること。"""
    return {'会社名': r['会社名'], 'ブランド名': '', '運営会社名': '',
            'セグメント': r['セグメント'], '業態分類': '', '店舗数': '',
            '公式サイトURL': '', '公式URL取得元': SOURCE_NAME,
            '検索順位': '', '検索ドメイン': '', 'フォーム有無': 'あり',
            '使用フォームURL': r['フォームURL'], 'フォーム種別': 'general',
            'reCAPTCHA': '', '営業お断り検出': '', '自動判定': '送信可能',
            '備考': 'シート送信リストから取り込み（inventory_sync）',
            '出典': SOURCE_NAME}


def _target_row(r, bodies, shorts):
    seg = r['セグメント']
    return {'会社名': r['会社名'], 'フォームURL': r['フォームURL'],
            '件名': '', '本文': bodies.get(seg, ''),
            '本文（短縮）': shorts.get(seg, ''), 'セグメント': seg,
            '業態分類': '', '出典': SOURCE_NAME}


def apply_import(picked, data_dir, bodies, shorts):
    """合成行をスクリーニング結果へ追記し、送信リストへ直接マージする。
    戻り値: (スクリーニング追記数, 送信リスト追加数)。"""
    from common import atomic_write_csv, norm_company
    data_dir = Path(data_dir)
    added_screen = 0
    if picked:
        path = data_dir / 'screening_parallel_result.csv'
        existing = _read_csv(path)
        picked_keys = {norm_company(r['会社名']) for r in picked}
        # 取り込み対象に同名の非送信可能行（要確認等）が残っていると、
        # build_targets が古い行を拾って送信可能化しない。シート正本の
        # 合成行に置き換えるため、該当する古い行は落としてから足す。
        stale = [r for r in existing
                 if norm_company(r.get('会社名') or '') in picked_keys
                 and (r.get('自動判定') or '').strip() != '送信可能']
        have = {norm_company(r.get('会社名') or '') for r in existing}
        new_rows = [row for row in (_screen_row(r) for r in picked)
                    if norm_company(row['会社名']) not in have]
        if stale:
            keep = [r for r in existing if r not in stale]
            atomic_write_csv(path, SCREEN_FIELDS,
                             keep + [_screen_row(r) for r in picked
                                     if norm_company(r['会社名'])
                                     not in {norm_company(x.get('会社名')
                                                          or '')
                                             for x in keep}])
            added_screen = len(picked)
        elif new_rows:
            if path.exists() and path.stat().st_size > 0:
                with open(path, 'a', newline='', encoding='utf-8-sig') as f:
                    w = csv.DictWriter(f, fieldnames=SCREEN_FIELDS,
                                       extrasaction='ignore')
                    w.writerows(new_rows)
                    f.flush()
                    os.fsync(f.fileno())
            else:
                atomic_write_csv(path, SCREEN_FIELDS, new_rows)
            added_screen = len(new_rows)
    added_ready = 0
    if picked:
        path = data_dir / 'targets_ready.csv'
        existing = _read_csv(path)
        have = {norm_company(r.get('会社名') or '') for r in existing}
        merged = list(existing)
        for r in picked:
            if norm_company(r['会社名']) in have:
                continue
            merged.append(_target_row(r, bodies, shorts))
            added_ready += 1
        if added_ready:
            atomic_write_csv(path, TARGET_FIELDS, merged)
    return added_screen, added_ready


def run(fetcher=None, data_dir=None, log_dir=None, base=None,
        dry_run=False, candidate_fetcher=None):
    """在庫同期の本体。終了コードを返す。

    fetcher: テスト用差し替え（シート全行を返す callable）。
    既定は SheetClient.read_tab('送信リスト')。
    candidate_fetcher: 候補タブ全行を返す callable。既定（実クライアント
    使用時）は SheetClient.read_tab('候補') で、要店舗数確認プールを
    harvest_unknown.csv へ復元する（2026-12-19 クラウド加速: プールは
    従来PCローカルにしか無く、クラウドの store_count が処理できなかった）。
    fetcher を差し替えたテスト等では candidate_fetcher が無ければ
    候補復元は行わない（従来動作）。
    """
    data_dir = Path(data_dir) if data_dir else DATA
    log_dir = Path(log_dir) if log_dir else LOGS
    base = Path(base) if base else BASE
    client = None
    if fetcher is None:
        from sheet_client import SheetClient
        client = SheetClient()
        fetcher = lambda: client.read_tab(SHEET_TAB)  # noqa: E731
    if candidate_fetcher is None and client is not None:
        candidate_fetcher = lambda: client.read_tab(CANDIDATE_TAB)  # noqa: E731
    try:
        rows = fetcher()
    except Exception as e:
        summary = write_error_record(e)
        traceback.print_exc()
        print(f'!!! 在庫同期: シート読み取りに失敗したためこの周は'
              f'スキップします（ローカル在庫は変更していません）: {summary}',
              flush=True)
        from common import is_net_error
        return 3 if is_net_error(e) else 1
    sheet_rows = parse_sheet_rows(rows)
    names, domains, unsendable, manual = collect_exclusions(
        data_dir, Path(log_dir) / 'send_logs')
    known = _known_keys(data_dir)
    picked, counts = plan_import(sheet_rows, names, domains, unsendable,
                                 manual, known)
    sheet_unique = len(sheet_rows)
    stock = sheet_unique - counts['pressed_in_sheet']
    bodies, shorts = _load_bodies(base)
    added_screen = added_ready = 0
    if not dry_run:
        added_screen, added_ready = apply_import(
            picked, data_dir, bodies, shorts)
    # 要店舗数確認プールの復元（候補タブ → harvest_unknown.csv）。
    # 失敗しても送信リスト取り込みは成立しているため、ここは独立に
    # 握って件数だけ state に残す（次周に再試行される）。
    unknown_restored = 0
    unknown_error = ''
    if candidate_fetcher is not None:
        try:
            cand_rows = candidate_fetcher()
            parsed = parse_candidate_rows(cand_rows)
            plan = plan_unknown_restore(parsed, data_dir)
            unknown_restored = len(plan) if dry_run else \
                apply_unknown_restore(plan, data_dir)
        except Exception as e:
            unknown_error = f'{type(e).__name__}: {e}'[:200]
            print(f'在庫同期: 候補プール復元をスキップ（次周再試行）: '
                  f'{unknown_error}', flush=True)
    state = {
        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'sheet_unique': sheet_unique,
        'pressed_unique': counts['pressed_in_sheet'],
        'stock_unpressed': stock,
        'excluded_unsendable': counts['unsendable'],
        'excluded_manual': counts['manual'],
        'already_local': counts['known'],
        'imported_last': added_ready,
        'imported_screen_added': added_screen,
        'local_ready_total': len(_read_csv(data_dir / 'targets_ready.csv')),
        'unknown_restored_last': unknown_restored,
        'unknown_restore_error': unknown_error,
        'unknown_pool_total': len(_read_csv(
            data_dir / 'harvest_unknown.csv')),
    }
    if not dry_run:
        try:
            from common import atomic_write_json
            atomic_write_json(data_dir / 'inventory_state.json', state)
        except Exception:
            pass
        _clear_error_record()
    print(f'在庫同期: シート送信リスト{sheet_unique}社 / 押下済み'
          f"{counts['pressed_in_sheet']}社 / 未押下在庫{stock}社 / "
          f"除外（送信不可{counts['unsendable']}・人力{counts['manual']}"
          f"・既存{counts['known']}）/ 今回取り込み{added_ready}社"
          f'（スクリーニング追記{added_screen}社）', flush=True)
    if candidate_fetcher is not None:
        print(f'在庫同期: 要店舗数確認プール復元{unknown_restored}件'
              f"（harvest_unknown 合計{state['unknown_pool_total']}件）",
              flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true',
                    help='取り込まず件数だけ表示する')
    args = ap.parse_args()
    try:
        return run(dry_run=args.dry_run)
    except Exception as e:
        summary = write_error_record(e)
        traceback.print_exc()
        print(f'!!! inventory_sync 予期せぬ例外: {summary}'
              '（全文は logs/inventory_sync_error.log）', flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
