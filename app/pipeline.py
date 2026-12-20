# -*- coding: utf-8 -*-
"""監査（AUDIT_2026-12-16）対応の中核: 正規状態名・集計・業界配分・出典歩留まり。

シート集計タブの数式が数える状態名（実シートで確認済み）:
  スクリーニング!K = "送信可能*" / 送信ログ!D = "送信実行*" "送信未確認*"
  "送信失敗*" / メール確認!C = "自動返信*" "先方からの返信*" "要対応*"
  候補!J = "対象候補" "要店舗数確認*" "除外*"
PC側CSVの生の状態名（有望(Bコア) 等）をそのままシートへ書くと集計が0になる。
シートへ書くときは必ずこのモジュールの canonical_* を通す。

到達確定フロアの数式はシート側 B18 が =B12+B16（送信未確認+先方返信）で
参照行がずれている。正しくは =B11+B15（送信実行+自動返信）。
PC側では compute_stats() が正しい値を計算し、指示ボードへ書く。
"""
import csv
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# 指定業態（固定。年商1億以上・50店舗以上除外とあわせて変更不可）
INDUSTRIES = ('飲食', '美容・サロン', 'フィットネス・健康', '教育・スクール',
              '医療・ヘルスケア', '生活サービス・その他', '小売・専門店')
INDUSTRY_ALIASES = {
    '美容': '美容・サロン', 'サロン': '美容・サロン',
    'フィットネス': 'フィットネス・健康', '健康': 'フィットネス・健康',
    '教育': '教育・スクール', 'スクール': '教育・スクール', '学習塾': '教育・スクール',
    '医療': '医療・ヘルスケア', 'ヘルスケア': '医療・ヘルスケア',
    '生活サービス': '生活サービス・その他', 'その他': '生活サービス・その他',
    '小売': '小売・専門店', '専門店': '小売・専門店',
}
UNKNOWN_INDUSTRY = '業態不明'

# 受け入れ基準（監査 §5）
TARGETS = {
    'trial_per_hour': 130,      # 送信試行/時（9〜17時で1,000件/日）
    'press_rate': 0.70,         # 押下率（reCAPTCHA手動キューは母数外）
    'yield_rate': 0.25,         # 歩留まり = 送信リスト/スクリーニング
    'candidate_per_day': 3000,  # 公式URL＋店舗数付き候補/日
    'industry_max_share': 0.50,  # 特定業界の候補占有率上限（過半禁止）
    'source_min_yield': 0.05,   # これ未満の出典は自動後回し
    'heartbeat_sec': 600,       # ハートビート間隔
    'stale_sec': 1800,          # 30分途絶で異常
}


def normalize_industry(value):
    v = (value or '').strip()
    if v in INDUSTRIES:
        return v
    if v in INDUSTRY_ALIASES:
        return INDUSTRY_ALIASES[v]
    for ind in INDUSTRIES:
        if ind.split('・')[0] in v:
            return ind
    return UNKNOWN_INDUSTRY


# ---------- 正規状態名（シート集計数式と一致させる） ----------
def canonical_screen_status(row):
    """スクリーニング行 → シート判定列の正規名。
    送信可能 = build_targets の確定条件（フォームあり・要確認/対象外/除外でない・
    営業お断りなし・reCAPTCHA v2でない）。"""
    j = (row.get('自動判定') or row.get('判定') or '').strip()
    if j.startswith('除外'):
        return '除外（送信済み）'
    if j.startswith('対象外'):
        return '対象外'
    if '営業お断り' in (row.get('営業お断り検出') or ''):
        return '対象外（営業お断り）'
    if (row.get('reCAPTCHA') or '').startswith('v2'):
        return '手動キュー（reCAPTCHA）'
    form = (row.get('使用フォームURL') or row.get('フォームURL') or '').strip()
    if form and (row.get('フォーム有無') or '') in ('あり', '') \
            and not j.startswith('要確認'):
        return '送信可能'
    return '要確認'


_SEND_MAP = {
    '送信実行': '送信実行', '手動送信（完了確認）': '送信実行',
    '送信未確認': '送信未確認', '手動送信（未確認）': '送信未確認',
    '送信失敗（エラー表示）': '送信失敗', '送信失敗': '送信失敗',
}
PRESSED_STATUSES = ('送信実行', '送信未確認', '送信失敗')
MANUAL_STATUSES = ('手動キュー',)


def infer_send_status_from_detail(detail):
    """状態が空の送信ログ行（旧syncの列名バグでシートに残った行）を
    詳細文から復元する。文言は sender.py の status/detail 対応そのまま。
    判定できないものは '不明'（推測で押下扱いにしない）。"""
    d = detail or ''
    if 'reCAPTCHA' in d:
        return '手動キュー（reCAPTCHA）'
    if '完了画面を確認' in d or '手動で送信 /' in d:
        return '送信実行'
    if 'エラー表示を確認' in d:
        return '送信失敗'
    if '完了画面の文言を確認できず' in d or '完了文言は未確認' in d:
        return '送信未確認'
    if d.startswith('未入力:') or 'メール・本文のみ入力' in d:
        return '入力不完全'
    if d.startswith('問題:'):
        return '検証NG（送信中止）'
    if '個人属性の必須欄が空欄' in d or d.startswith('入力の問題'):
        return '手動キュー'
    if '二重送信防止' in d:
        return 'スキップ（送信済み）'
    if re.match(r'^[A-Za-z_]+(Error|Exception)?:', d) or 'クリックに失敗' in d:
        return 'エラー'
    return '不明'


def canonical_send_status(status, detail=''):
    s = (status or '').strip()
    if s in _SEND_MAP:
        return _SEND_MAP[s]
    if s == '手動キュー' and 'reCAPTCHA' in (detail or ''):
        return '手動キュー（reCAPTCHA）'
    if not s:
        return infer_send_status_from_detail(detail)
    return s


def canonical_screen_label(label, has_form=True):
    """シートに残った旧判定名（有望(Bコア)等）→ 正規名。バックフィル用。
    有望系は screener 側でフォームあり確定済み。慎重枠はフォームURLが
    ある行だけ送信可能（無い行は要確認のままにする）。"""
    j = (label or '').strip()
    if j.startswith('有望'):
        return '送信可能'
    if j.startswith('慎重枠'):
        return '送信可能' if has_form else '要確認'
    if j.startswith('対象外(営業お断り)') or j.startswith('対象外（営業お断り）'):
        return '対象外（営業お断り）'
    if j.startswith('対象外'):
        return '対象外'
    return j or '要確認'


def canonical_mail_status(judge):
    j = (judge or '').strip()
    if j.startswith('自動返信'):
        return '自動返信（到達の証拠）'
    if j.startswith('先方からの返信'):
        return '先方からの返信'
    if j.startswith('要対応'):
        return '要対応（停止・クレーム疑い）'
    return j or '不明'


def is_manual_queue(status, detail=''):
    """reCAPTCHA等の手動キュー。試行母数から外す。"""
    return canonical_send_status(status, detail).startswith('手動キュー')


# ---------- 業界配分（均等＋占有上限） ----------
def industry_cap(limit, max_share=None):
    """1業界が1バッチで占めてよい上限。過半禁止（limit=400 → 200）。"""
    share = TARGETS['industry_max_share'] if max_share is None else max_share
    if limit <= 0:
        return 0
    return max(1, int(limit * share))


def balance_by_industry(rows, limit, industry_of, max_share=None):
    """業界均等に配分して limit 件選ぶ。入力順（優先順位）は業界内で保持。

    1) 各業界に均等枠 ceil(limit/業界数) を配る
    2) 余りは残りの多い業界へ回すが、1業界上限（過半禁止）は超えない。
       他業界の供給が無ければ枠は空ける（飲食で埋めない）。
    戻り値: (選ばれた行リスト, 業界別件数dict)
    """
    if limit <= 0:
        return list(rows), dict(Counter(industry_of(r) for r in rows))
    groups = defaultdict(list)
    for r in rows:
        groups[industry_of(r)].append(r)
    cap = industry_cap(limit, max_share)
    quota = {ind: 0 for ind in groups}
    # 均等配分をラウンドロビンで（供給の多い業界が先に枠を食わない）
    remaining = limit
    order = [ind for ind in INDUSTRIES if ind in groups] + \
            [ind for ind in groups if ind not in INDUSTRIES]
    while remaining > 0:
        progressed = False
        for ind in order:
            if remaining <= 0:
                break
            if quota[ind] < min(cap, len(groups[ind])):
                quota[ind] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    picked = []
    for ind in order:
        picked.extend(groups[ind][:quota[ind]])
    # 元の優先順位を保ったまま返す（呼び出し側のソートを壊さない）
    pos = {id(r): i for i, r in enumerate(rows)}
    picked.sort(key=lambda r: pos[id(r)])
    return picked, {ind: quota[ind] for ind in order if quota[ind]}


def occupancy(counts):
    """業界別件数 → (最大占有率, 最大業界)。"""
    total = sum(counts.values())
    if not total:
        return 0.0, ''
    ind, n = max(counts.items(), key=lambda kv: kv[1])
    return n / total, ind


# ---------- 出典別歩留まり ----------
def source_yield(screen_rows, ready_names=None):
    """出典別に スクリーニング数/送信可能数/歩留まり を出す。
    歩留まり5%未満（母数50以上）は deferred=True（自動後回し）。"""
    agg = {}
    for r in screen_rows:
        src = (r.get('出典') or '出典不明').strip() or '出典不明'
        a = agg.setdefault(src, {'screened': 0, 'ready': 0})
        a['screened'] += 1
        if canonical_screen_status(r) == '送信可能':
            a['ready'] += 1
    for src, a in agg.items():
        a['yield'] = (a['ready'] / a['screened']) if a['screened'] else 0.0
        a['deferred'] = (a['screened'] >= 50
                         and a['yield'] < TARGETS['source_min_yield'])
    return agg


def save_source_yield(data_dir, screen_rows):
    agg = source_yield(screen_rows)
    path = Path(data_dir) / 'source_yield.json'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f'.tmp{os.getpid()}')
        tmp.write_text(json.dumps(
            {'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
             'sources': agg}, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        pass
    return agg


def deferred_sources(data_dir):
    """歩留まり5%未満で後回しにする出典名の集合。"""
    try:
        data = json.loads((Path(data_dir) / 'source_yield.json')
                          .read_text(encoding='utf-8'))
        return {s for s, a in (data.get('sources') or {}).items()
                if a.get('deferred')}
    except (OSError, ValueError):
        return set()


# ---------- 送信メトリクス ----------
def send_metrics(rows):
    """送信ログ行（状態/ステータス列）→ 試行・押下・押下率。
    reCAPTCHA手動キューとスキップは試行母数から外す。"""
    counts = Counter()
    for r in rows:
        st = canonical_send_status(r.get('状態') or r.get('ステータス') or '',
                                   r.get('詳細') or '')
        counts[st] += 1
    manual = sum(n for s, n in counts.items() if s.startswith('手動キュー'))
    skip = sum(n for s, n in counts.items() if s.startswith('スキップ'))
    pressed = sum(counts[s] for s in PRESSED_STATUSES)
    trials = sum(counts.values()) - manual - skip
    return {
        'counts': dict(counts), 'trials': trials, 'pressed': pressed,
        'manual_queue': manual, 'skipped': skip,
        'press_rate': (pressed / trials) if trials else 0.0,
        'incomplete': counts.get('入力不完全', 0),
        'validation_ng': counts.get('検証NG（送信中止）', 0),
    }


def parse_send_time(value):
    """送信ログの日時文字列 → datetime。読めなければ None。"""
    v = (value or '').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            continue
    return None


def load_send_rows(log_dir):
    """logs/send_logs/ の送信ログを全部読む（send_log_latest.csv だけではない）。

    sender は実行ごとに send_log_YYYYMMDD_HHMMSS.csv を残し、latest は
    直近実行分で上書きされる。latest だけ読むと、新フォルダ移行直後や
    小さい実行の後で集計が0/激減する（2026-12-16 実測: 試行0・内訳{}）。
    日時列が無い旧ログはファイル名の実行時刻（latest は更新時刻）を使う。
    各行に _時刻(datetime|None) と _出所(ファイル名) を付ける。
    latest の行は、時刻付きログに同じ（会社名・状態・詳細）があれば重複として除く。
    """
    send_dir = Path(log_dir) / 'send_logs'
    if not send_dir.is_dir():
        # log_dir 自体が send_logs を指す呼び方にも対応
        send_dir = Path(log_dir)
    stamped, latest = [], []
    for p in sorted(send_dir.glob('send_log_*.csv')):
        m = re.search(r'(\d{8})_(\d{6})', p.name)
        file_time = None
        if m:
            try:
                file_time = datetime.strptime(m.group(1) + m.group(2),
                                              '%Y%m%d%H%M%S')
            except ValueError:
                file_time = None
        elif p.name == 'send_log_latest.csv':
            try:
                file_time = datetime.fromtimestamp(p.stat().st_mtime)
            except OSError:
                file_time = None
        else:
            continue
        rows = []
        for r in _read_csv(p):
            if not (r.get('会社名') or '').strip():
                continue
            r = dict(r)
            r['_時刻'] = parse_send_time(r.get('日時')) or file_time
            r['_出所'] = p.name
            rows.append(r)
        (latest if p.name == 'send_log_latest.csv' else stamped).extend(rows)
    seen = {(r.get('会社名'), canonical_send_status(
        r.get('状態') or r.get('ステータス'), r.get('詳細')),
        r.get('詳細') or '') for r in stamped}
    out = list(stamped)
    for r in latest:
        k = (r.get('会社名'), canonical_send_status(
            r.get('状態') or r.get('ステータス'), r.get('詳細')),
            r.get('詳細') or '')
        if k not in seen:
            out.append(r)
            seen.add(k)
    out.sort(key=lambda r: (r['_時刻'] is None, r['_時刻'] or datetime.min))
    return out


def recent_send_metrics(rows, now=None, minutes=30):
    """直近 minutes 分の試行・押下・完了確認などの内訳。
    「この30分で何社送れたか」に即答するための集計。時刻不明行は数えない。"""
    now = now or datetime.now()
    since = now - timedelta(minutes=minutes)
    window = [r for r in rows
              if r.get('_時刻') and since <= r['_時刻'] <= now]
    m = send_metrics(window)
    counts = m['counts']
    return {
        '分': minutes, '試行': m['trials'], '押下': m['pressed'],
        '完了確認': counts.get('送信実行', 0),
        '未確認': counts.get('送信未確認', 0),
        '失敗': counts.get('送信失敗', 0),
        '入力不完全': counts.get('入力不完全', 0),
        '検証NG': counts.get('検証NG（送信中止）', 0),
        '手動キュー': m['manual_queue'], 'エラー': counts.get('エラー', 0),
        'スキップ': m['skipped'], '内訳': counts,
    }


# ---------- 集計（PC側正本。シート集計と突き合わせる） ----------
def _read_csv(path):
    try:
        with open(path, encoding='utf-8-sig', newline='') as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def compute_stats(data_dir, log_dir=None, now=None):
    """data/ と logs/ のCSVから実態集計を作る。重複は会社名キーで除く。

    母数は「このフォルダのローカルCSVのみ」。シート集計タブは過去分を
    含む累計行数なので、そのままでは一致しない（2026-12-16 実測で
    スクリーニング456 vs シート2,690）。一致検証は stats_lines の
    母数注記と、シート側のユニーク会社数行で行う。"""
    data_dir = Path(data_dir)
    log_dir = Path(log_dir) if log_dir else data_dir.parent / 'logs'
    cand_rows = _read_csv(data_dir / 'harvest_result.csv') + \
        _read_csv(data_dir / 'store_count_result.csv') + \
        _read_csv(data_dir / 'candidates.csv')
    unknown_rows = _read_csv(data_dir / 'harvest_unknown.csv')
    screen_rows = _read_csv(data_dir / 'screening_parallel_result.csv')
    ready_rows = _read_csv(data_dir / 'targets_ready.csv')
    send_rows = load_send_rows(log_dir)
    pressed_rows = _read_csv(data_dir / 'pressed_log.csv')
    mail_rows = _read_csv(data_dir / 'mail_check_result.csv')
    manual_rows = _read_csv(data_dir / 'manual_queue.csv')

    def uniq(rows):
        seen, out = set(), []
        for r in rows:
            k = (r.get('会社名') or r.get('ブランド名') or '').strip()
            if k and k not in seen:
                seen.add(k)
                out.append(r)
        return out

    cand = uniq(cand_rows)
    # 店舗数不明プールの内訳（2026-12-20）: URL付き未処理（store_count の
    # 処理対象。取得不可の再試行中も含む）と URLなし（store_count では
    # 処理できない）に分ける。プール総数だけでは「あと何件捌けるか」が
    # 読めなかったため。
    import glob as _glob
    _sc_done = set()
    for _pat in ('store_count_result*.csv', 'store_count_excluded*.csv'):
        for _p in _glob.glob(str(data_dir / _pat)):
            for _r in _read_csv(Path(_p)):
                _u = (_r.get('個別ページURL') or '').strip()
                if _u:
                    _sc_done.add(_u)
    _unk_u = uniq(unknown_rows)
    pool_url_pending = sum(
        1 for r in _unk_u
        if (r.get('個別ページURL') or '').startswith('http')
        and (r.get('個別ページURL') or '').strip() not in _sc_done)
    pool_no_url = sum(
        1 for r in _unk_u
        if not (r.get('個別ページURL') or '').startswith('http'))
    screen_u = uniq(screen_rows)
    ready_u = uniq(ready_rows)
    sendable = [r for r in screen_u
                if canonical_screen_status(r) == '送信可能']
    metrics = send_metrics(send_rows)
    mail_counts = Counter(canonical_mail_status(r.get('判定'))
                          for r in mail_rows)
    auto_reply = mail_counts.get('自動返信（到達の証拠）', 0)
    executed = metrics['counts'].get('送信実行', 0)

    def by_industry(rows):
        return dict(Counter(normalize_industry(
            r.get('業態分類') or r.get('業態')) for r in rows))

    industry = {
        '候補': by_industry(cand),
        '候補（店舗数不明・後回し）': by_industry(uniq(unknown_rows)),
        'スクリーニング': by_industry(screen_u),
        '送信可能': by_industry(sendable),
        '送信リスト': by_industry(ready_u),
    }
    share, top = occupancy(industry['候補'])
    # 未押下在庫（2026.12.18-5）: inventory_sync が記録した正本表示。
    # 定義 = シート送信リストのユニーク社数 − 押下済みユニーク社数
    # （押下済みは pressed_log + sent_names + ローカル送信ログの押下分のうち
    # シート掲載社と重なる分。ローカルで計算できる範囲の実数）
    inventory = {}
    try:
        inventory = json.loads((data_dir / 'inventory_state.json')
                               .read_text(encoding='utf-8'))
    except (OSError, ValueError):
        inventory = {}
    return {
        '候補総数': len(cand),
        '候補（店舗数不明・後回し）': len(uniq(unknown_rows)),
        '店舗数不明プール（URL付き未処理）': pool_url_pending,
        '店舗数不明プール（URLなし）': pool_no_url,
        '公式URL＋店舗数付き候補': sum(
            1 for r in cand
            if (r.get('公式サイトURL') or '').strip()
            and str(r.get('店舗数') or '').strip()),
        'スクリーニング済み': len(screen_u),
        'スクリーニング送信可能': len(sendable),
        '送信リスト': len(ready_u),
        '歩留まり': (len(ready_u) / len(screen_u)) if screen_u else 0.0,
        '送信ログ': len(send_rows),
        '送信内訳': metrics['counts'],
        '試行（手動キュー除く）': metrics['trials'],
        '押下': metrics['pressed'],
        '押下率': metrics['press_rate'],
        '手動キュー（reCAPTCHA等）': metrics['manual_queue'],
        '人力リスト': len(uniq(manual_rows)),
        '押下記録（pressed_log）': len(pressed_rows),
        'メール自動返信': auto_reply,
        'メール先方返信': mail_counts.get('先方からの返信', 0),
        'メール要対応': mail_counts.get('要対応（停止・クレーム疑い）', 0),
        # 到達確定フロア = 送信実行 + 自動返信（重複含む上限）。シートB18の正しい式
        '到達確定フロア': executed + auto_reply,
        '直近30分': recent_send_metrics(send_rows, now=now, minutes=30),
        '直近60分': recent_send_metrics(send_rows, now=now, minutes=60),
        '当日': recent_send_metrics(
            send_rows, now=now,
            minutes=int(((now or datetime.now())
                         - (now or datetime.now()).replace(
                             hour=0, minute=0, second=0,
                             microsecond=0)).total_seconds() // 60) or 1),
        '送信ログ出所': dict(Counter(r.get('_出所', '') for r in send_rows)),
        '未押下在庫': inventory.get('stock_unpressed'),
        'シート送信リストユニーク': inventory.get('sheet_unique'),
        'シート内押下済みユニーク': inventory.get('pressed_unique'),
        '在庫同期日時': inventory.get('updated_at', ''),
        '業界別': industry,
        '候補最大占有率': share,
        '候補最大業界': top,
        '出典別歩留まり': source_yield(screen_u),
    }


def stats_lines(stats):
    """指示ボードへ書く集計スナップショット行（人が読める形）。"""
    def _recent(label, r):
        return (f"{label} 試行{r['試行']} / 押下{r['押下']}"
                f"（完了確認{r['完了確認']}・未確認{r['未確認']}"
                f"・失敗{r['失敗']}）/ 入力不完全{r['入力不完全']}"
                f" / 検証NG{r['検証NG']} / 手動キュー{r['手動キュー']}"
                f" / エラー{r['エラー']}")
    lines = [
        '母数=PCローカル（このフォルダのCSVのみ・会社名ユニーク）'
        '。シート集計タブは過去分含む累計行数で別母数',
        _recent('直近30分', stats['直近30分']),
        _recent('直近60分', stats['直近60分']),
        _recent('当日', stats['当日']),
        f"候補{stats['候補総数']}（公式URL＋店舗数付き"
        f"{stats['公式URL＋店舗数付き候補']}）/ 店舗数不明・後回し"
        f"{stats['候補（店舗数不明・後回し）']}"
        + (f"（URL付き未処理{stats['店舗数不明プール（URL付き未処理）']}"
           f"・URLなし{stats['店舗数不明プール（URLなし）']}）"
           if '店舗数不明プール（URL付き未処理）' in stats else ''),
        f"スクリーニング{stats['スクリーニング済み']} / 送信可能"
        f"{stats['スクリーニング送信可能']} / 送信リスト{stats['送信リスト']}"
        f" / 歩留まり{stats['歩留まり']:.1%}",
        *([f"未押下在庫{stats['未押下在庫']}社（シート送信リスト"
           f"{stats['シート送信リストユニーク']}社 − 押下済み"
           f"{stats['シート内押下済みユニーク']}社 / 在庫同期"
           f"{stats.get('在庫同期日時', '')}）"]
          if stats.get('未押下在庫') is not None else []),
        f"試行{stats['試行（手動キュー除く）']} / 押下{stats['押下']}"
        f" / 押下率{stats['押下率']:.1%} / 手動キュー"
        f"{stats['手動キュー（reCAPTCHA等）']} / 内訳{stats['送信内訳']}",
        f"人力リスト{stats.get('人力リスト', 0)}（送信不可分の自動切り分け）",
        f"送信ログ出所{stats.get('送信ログ出所', {})}",
        f"到達確定フロア{stats['到達確定フロア']}"
        f"（送信実行{stats['送信内訳'].get('送信実行', 0)}"
        f"＋自動返信{stats['メール自動返信']}）/ 先方返信"
        f"{stats['メール先方返信']} / 要対応{stats['メール要対応']}",
        f"候補最大占有: {stats['候補最大業界']} "
        f"{stats['候補最大占有率']:.1%}（上限50%）",
    ]
    if stats.get('送信ログ', 0) == 0 and stats.get('押下記録（pressed_log）', 0):
        lines.append(
            f"警告: 送信ログCSVが空なのにpressed_logが"
            f"{stats['押下記録（pressed_log）']}件ある。送信が別フォルダで"
            '動いているか、logs/send_logs/ が移行されていない可能性')
    for stage in ('候補', 'スクリーニング', '送信可能', '送信リスト'):
        counts = stats['業界別'][stage]
        body = ' / '.join(f"{ind}{counts.get(ind, 0)}"
                          for ind in INDUSTRIES)
        extra = counts.get(UNKNOWN_INDUSTRY, 0)
        lines.append(f"業界別[{stage}] {body}"
                     + (f" / {UNKNOWN_INDUSTRY}{extra}" if extra else ''))
    for src, a in sorted(stats['出典別歩留まり'].items(),
                         key=lambda kv: -kv[1]['screened']):
        lines.append(
            f"出典別[{src}] スクリーニング{a['screened']} / 送信可能"
            f"{a['ready']} / 歩留まり{a['yield']:.1%}"
            + (' / 後回し（5%未満）' if a['deferred'] else ''))
    return lines


# ---------- ハートビート ----------
def heartbeat_payload(version, cycle, counts, errors, now=None):
    now = now or datetime.now()
    return {
        '時刻': now.strftime('%Y-%m-%d %H:%M:%S'),
        '版': version, '周回': cycle, '各段件数': counts,
        'エラー': errors,
    }


def is_stale(last_heartbeat, now=None, stale_sec=None):
    """最終ハートビートから30分以上途絶したら True（異常報告対象）。"""
    if not last_heartbeat:
        return True
    now = now or datetime.now()
    if isinstance(last_heartbeat, str):
        try:
            last_heartbeat = datetime.strptime(
                last_heartbeat, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return True
    limit = TARGETS['stale_sec'] if stale_sec is None else stale_sec
    return (now - last_heartbeat).total_seconds() > limit


def read_version(base):
    try:
        return (Path(base) / 'VERSION').read_text(
            encoding='utf-8').strip().splitlines()[0].strip()
    except (OSError, IndexError):
        return 'unknown'


# ---------- 受け入れ基準の逆算（実測見込み） ----------
def estimate(press_rate, yield_rate, trial_per_hour,
             screen_per_hour=300, hours=8, pressed_goal=500):
    """現在の実測値から日500押下に必要な能力を逆算する。楽観値は入れない。"""
    trials_needed = pressed_goal / press_rate if press_rate else float('inf')
    screen_needed = trials_needed / yield_rate if yield_rate else float('inf')
    return {
        '押下目標': pressed_goal,
        '必要試行/日': trials_needed,
        '必要試行/時': trials_needed / hours,
        '現行試行能力/日': trial_per_hour * hours,
        '現行押下見込み/日': trial_per_hour * hours * press_rate,
        '必要スクリーニング/日': screen_needed,
        '必要スクリーニング時間': (screen_needed / screen_per_hour
                                   if screen_per_hour else float('inf')),
        '必要候補/日': screen_needed,
    }
