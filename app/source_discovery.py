# -*- coding: utf-8 -*-
"""出典探索（PC側実行）2026-12-18 新設。

既存出典が枯れてきたため、新しい「店舗数ランキング型」「ブランド一覧型」の
出典ページを Bing 検索で自動探索し、機械判定でスコア付けして
data/discovered_sources.csv に「未検証」として分離記録する。

設計方針:
- 歩留まりが高いのは店舗数ランキング型（比較ネット等 30〜70%）と
  ブランド一覧型だけ。会員名簿型（店舗単位の羅列・住所/電話だらけで
  本部情報がない）は歩留まり5%未満なので、判定で低スコアにする。
- 判定の中核は「harvest の ranking_table パーサで店舗数付き行が何行
  取れるか」。取れる行数＝そのまま収穫可能性なので、推測でなく
  既存パーサの実抽出結果で測る。公式HPリンク・法人名の有無も加味する。
- 発見した出典は自動で本採用しない。CSVでは状態=未検証で分離し、
  harvest 側はスコア有望（>=50）の未検証分だけを出典名付きで
  ranking_table として取り込む。検証は既存の出典別歩留まり集計
  （pipeline.source_yield、出典列で集計）で測る。歩留まり5%未満に
  なれば既存の deferred_sources で自動後回しになる。
- 検索は brand_search の Bing 経由（fetch_bing / parse_bing）を再利用。
  ページ取得は page_cache.fetch_cached（先読みキャッシュと共有）。
- 頻度は1日1回。data/discovery_state.json に最終実行日とクエリ
  カーソルを持ち、daemon から毎周呼ばれても同日2回目は即終了する。
  クエリは業態ラウンドロビンで均等に回し、カーソルで日々回転させる。
- ネット断・検索ブロック時は終了コード3（daemon のネット断扱い）。
  オフライン指定（FORM_SALES_OFFLINE=1）でも同様にコード3で待機する。
"""
import argparse, csv, json, os, re, sys, time
import urllib.parse
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import brand_search
import harvest as _harvest

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
DISCOVERED_CSV = os.path.join(HERE, 'discovered_sources.csv')
STATE_PATH = os.path.join(HERE, 'discovery_state.json')

CSV_FIELDS = ['URL', '業態', 'スコア', '判定', '判定理由', '出典名',
              'タイトル', '発見日', '状態']
MIN_SCORE_TO_RECORD = 30     # これ未満は記録しない（ノイズ削減）
HARVEST_MIN_SCORE = 50       # harvest が未検証として取り込む下限（有望）
MAX_QUERIES_PER_RUN = 140     # 1回あたりの検索数（7業態×2クエリで均等）
MAX_PAGES_PER_QUERY = 10      # 1クエリで実際に取得・判定するページ数

# 型ゲート（2026-12-22）: 店舗数ランキング型・ブランド一覧型だけを採用する。
# 対象外の型（スポーツリーグ順位表・カレンダー等）は URL/タイトルで落とし、
# 型シグナル（店舗/チェーン/ブランド/フランチャイズ/加盟）のないページは
# 有望判定（harvest 取り込み）に乗せない。
NEGATIVE_TYPE_RE = re.compile(
    r'順位表|勝敗表|試合日程|リーグ|standings|league|calendar', re.I)
POSITIVE_TYPE_RE = re.compile(r'店舗|チェーン|ブランド|フランチャイズ|加盟')

# 業態別ジャンルキーワード（7業態均等）
# 2026-12-19: 弱い業態（フィットネス・医療・教育・小売・生活）の
# ジャンルを厚くした。業態間の均等はラウンドロビンで保たれる。
GENRES = {
    '飲食': ['ラーメン', '居酒屋', 'カフェ', '焼肉', '寿司', '弁当', 'カレー', 'うどん', '唐揚げ', 'ピザ'],
    '美容・サロン': ['美容室', 'エステ', 'ネイルサロン', 'まつエク', '脱毛サロン', '理容室', 'ヘアサロン'],
    'フィットネス・健康': ['フィットネスジム', 'ヨガ', 'ピラティス', 'パーソナルジム', 'ゴルフスクール', '24時間ジム', 'ホットヨガ'],
    '教育・スクール': ['学習塾', '英会話', 'プログラミング教室', 'そろばん', 'ピアノ教室', '個別指導塾', '子ども英会話'],
    '医療・ヘルスケア': ['整骨院', '歯科', '鍼灸院', '整体院', '接骨院', '調剤薬局', 'リラクゼーション'],
    '生活サービス・その他': ['クリーニング', '買取', 'リフォーム', '中古車', 'コインランドリー', 'ペットサロン', 'ハウスクリーニング'],
    '小売・専門店': ['ドラッグストア', 'スーパーマーケット', 'ホームセンター', 'コンビニ', '眼鏡店', 'リサイクルショップ', '100円ショップ'],
}
# ランキング型・一覧型に寄せたクエリ型
QUERY_TEMPLATES = [
    '{g} 店舗数ランキング',
    '{g} ブランド一覧 店舗数',
    '{g} チェーン 一覧 店舗数',
    '{g} 店舗数 ランキング TOP50',
    '全国 {g} 店舗数ランキング',
    '東京 {g} 店舗数ランキング',
    '関西 {g} 店舗数ランキング',
    '{g} 店舗数ランキング TOP10',
    '{g} チェーン店 店舗数 一覧',
    '{g} フランチャイズ 店舗数ランキング',
]
# 既に専用出典がある/出典になり得ないホスト断片（harvest.PORTAL_HOSTS と同趣旨）
BLOCKED_HOST_PARTS = list(_harvest.PORTAL_HOSTS) + [
    'bing.com', 'google.', 'yahoo.co.jp', 'duckduckgo', 'wikipedia.org',
    'youtube', 'facebook', 'instagram', 'twitter', 'x.com', 'tiktok',
    'indeed', 'rikunabi', 'mynavi', 'townwork', 'baitoru',
    'amazon', 'rakuten.co.jp', 'mercari', 'suumo', 'homes.co.jp',
    # ロケーションズDBは県別ページが「県内店舗数」を全国店舗数と誤読
    # させるため発見経由では取り込まない（専用集計出典でのみ使う）。
    # ※ PORTAL_HOSTS 経由でも入るが、意図を明示するため重ねて書く
    'locationsdb.com',
]
ADDR_RE = re.compile(r'(北海道|東京都|大阪府|京都府|.{2,3}県|〒)')
PHONE_RE = re.compile(r'0\d{1,4}-\d{1,4}-\d{4}')
TITLE_RE = re.compile(r'<title[^>]*>(.*?)</title>', re.I | re.S)


def build_query_plan():
    """(業態, クエリ) の全計画を業態ラウンドロビン順で返す。

    業態ごとに [ジャンル×テンプレート] のクエリ列を作り、7業態を
    1件ずつ交互に並べる。1回の実行が途中まででも業態が偏らない。
    """
    per_ind = {}
    for ind, genres in GENRES.items():
        qs = []
        for g in genres:
            for t in QUERY_TEMPLATES:
                qs.append(t.format(g=g))
        per_ind[ind] = qs
    plan = []
    idx = {ind: 0 for ind in per_ind}
    while any(idx[ind] < len(per_ind[ind]) for ind in per_ind):
        for ind in per_ind:
            if idx[ind] < len(per_ind[ind]):
                plan.append((ind, per_ind[ind][idx[ind]]))
                idx[ind] += 1
    return plan


def normalize_url(url):
    """重複判定用にURLを正規化（末尾スラッシュ・フラグメント除去）。"""
    p = urllib.parse.urlparse((url or '').strip())
    path = p.path.rstrip('/') or '/'
    return f'{p.scheme.lower()}://{p.netloc.lower()}{path}'


def url_key(url):
    p = urllib.parse.urlparse(normalize_url(url))
    return (p.netloc, p.path)


def known_url_keys(extra_paths=()):
    """既存出典（harvest.SOURCES）と既発見CSVから重複判定キーを作る。

    harvest_fc.py のFCポータル出典（比較ネット・窓口・JFA）は
    ドメインが PORTAL_HOSTS に含まれ、探索側では丸ごと対象外になる。
    """
    keys = set()
    for src in _harvest.SOURCES:
        u = src.get('url', '')
        if u:
            keys.add(url_key(u))
    for path in extra_paths:
        keys |= _csv_url_keys(path)
    return keys


def _csv_url_keys(path):
    keys = set()
    try:
        with open(path, encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                u = (r.get('URL') or '').strip()
                if u:
                    keys.add(url_key(u))
    except OSError:
        pass
    return keys


def is_blocked_host(host):
    host = (host or '').lower()
    return any(p in host for p in BLOCKED_HOST_PARTS)


def is_duplicate(url, known_keys):
    """完全一致 or 同一ドメイン＋パス前方一致（上位2セグメント）なら重複。"""
    host, path = url_key(url)
    if (host, path) in known_keys:
        return True
    segs = [s for s in path.split('/') if s]
    prefix = '/' + '/'.join(segs[:2]) if segs else '/'
    for (h, p) in known_keys:
        if h != host:
            continue
        pfx = '/' + '/'.join([s for s in p.split('/') if s][:2]) if p != '/' else '/'
        if prefix == pfx:
            return True
    return False


def analyze_page(page_html, url):
    """候補ページを機械判定する。戻り値 (score, verdict, reasons, title)。

    中核: harvest の ranking_table パーサで店舗数付き行が取れるか。
    会員名簿型シグナル（住所・電話の大量出現、店舗詳細リンクの山）は減点。
    """
    if not page_html:
        return 0, '低スコア', 'ページ取得失敗', ''
    rows = _harvest.parse_list(dict(kind='ranking_table'), page_html, url)
    n = len(rows)
    with_url = sum(1 for r in rows if r.get('url'))
    with_company = sum(1 for r in rows if r.get('company'))
    parts = []
    if n >= 20:
        score = 50
    elif n >= 10:
        score = 42
    elif n >= 5:
        score = 32
    elif n >= 3:
        score = 18
    elif n >= 1:
        score = 8
    else:
        score = 0
    parts.append(f'ランキング表抽出{n}行({score:+d})')
    if n:
        url_ratio = with_url / n
        bonus = 20 if url_ratio >= 0.5 else 12 if url_ratio >= 0.2 else 6 if with_url else 0
        score += bonus
        parts.append(f'公式URL率{url_ratio:.0%}({bonus:+d})')
        comp_ratio = with_company / n
        bonus = 10 if comp_ratio >= 0.5 else 5 if with_company else 0
        score += bonus
        parts.append(f'法人名率{comp_ratio:.0%}({bonus:+d})')
    text = _harvest.clean(page_html)
    m = TITLE_RE.search(page_html)
    title = _harvest.clean(m.group(1)) if m else ''
    if ('ランキング' in title or '一覧' in title) and '店舗' in text[:3000]:
        score += 5
        parts.append('タイトルにランキング/一覧(+5)')
    if _harvest.ROW_RE.search(page_html):
        score += 5
        parts.append('表形式(+5)')
    # 会員名簿型シグナル（店舗単位の羅列で本部情報がないページ）
    addr_n = len(ADDR_RE.findall(text))
    phone_n = len(PHONE_RE.findall(text))
    if addr_n >= 15:
        score -= 25
        parts.append(f'住所表記{addr_n}件=店舗羅列の疑い(-25)')
    elif addr_n >= 8:
        score -= 12
        parts.append(f'住所表記{addr_n}件(-12)')
    if phone_n >= 10:
        score -= 15
        parts.append(f'電話番号{phone_n}件=名簿型の疑い(-15)')
    elif phone_n >= 5:
        score -= 8
        parts.append(f'電話番号{phone_n}件(-8)')
    host = urllib.parse.urlparse(url).netloc.lower()
    same_host_links = sum(
        1 for href, _ in _harvest.LINK_RE.findall(page_html)
        if href.startswith('http')
        and urllib.parse.urlparse(href).netloc.lower() == host)
    if same_host_links >= 60 and n < 5:
        score -= 20
        parts.append(f'同ドメイン詳細リンク{same_host_links}件=店舗一覧型の疑い(-20)')
    if n == 0:
        score = min(score, 20)
        parts.append('店舗数付き行なし(上限20)')
    # 型ゲート（2026-12-22）: 採用は店舗数ランキング型・ブランド一覧型だけ。
    # 実績ではスポーツリーグの順位表・カレンダーが表の数字を店舗数と誤認
    # されて有望判定を通り、候補流入の大半を占めた（2026-12-21: 52件中
    # 49件）。対象外の型は記録下限未満に抑え、型シグナルのないページは
    # 記録はするが harvest 取り込み（有望>=50）には乗せない。
    if NEGATIVE_TYPE_RE.search(url) or NEGATIVE_TYPE_RE.search(title):
        score = min(score, 20)
        parts.append('対象外の型=リーグ/順位/カレンダー(上限20)')
    elif not POSITIVE_TYPE_RE.search(title + text[:3000]):
        score = min(score, 42)
        parts.append('型シグナルなし=店舗/チェーン/ブランド/加盟(上限42)')
    score = max(0, min(100, score))
    verdict = '有望' if score >= HARVEST_MIN_SCORE else \
        '要確認' if score >= MIN_SCORE_TO_RECORD else '低スコア'
    return score, verdict, ' '.join(parts), title


def make_source_name(url, taken_names):
    """harvest の出典名（出典列に残り、出典別歩留まりの集計キーになる）。"""
    p = urllib.parse.urlparse(url)
    tail = p.path.strip('/').replace('/', ':')
    name = f'発見:{p.netloc}/{tail}' if tail else f'発見:{p.netloc}'
    name = name[:48]
    base, i = name, 2
    while name in taken_names:
        name = f'{base}#{i}'
        i += 1
    taken_names.add(name)
    return name


def load_state(path=STATE_PATH):
    try:
        return json.load(open(path, encoding='utf-8'))
    except Exception:
        return {}


def save_state(state, path=STATE_PATH):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from common import atomic_write_json
        atomic_write_json(path, state)
    except Exception:
        pass


def _default_page_fetcher(url):
    import page_cache
    text, code = page_cache.fetch_cached(url, timeout=8, meta={'kind': '出典探索'})
    return text, code


def run_discovery(data_dir=None, search_fetcher=None, page_fetcher=None,
                  max_queries=MAX_QUERIES_PER_RUN,
                  max_pages_per_query=MAX_PAGES_PER_QUERY,
                  min_score=MIN_SCORE_TO_RECORD, force=False,
                  max_seconds=240, today=None, interval_hours=0,
                  now_ts=None):
    """出典探索を1回分実行し、サマリ dict を返す。

    search_fetcher: query -> Bing結果HTML（既定 brand_search.fetch_bing）
    page_fetcher: url -> (本文, HTTPコード)（既定 page_cache.fetch_cached）
    テストではモックを差し替える。実サイト取得は行わない。
    interval_hours: 0より大きい場合は日次ゲートの代わりに「前回実行から
    N時間」ゲートにする（2026-12-19 クラウド加速: 供給を止めないため
    6時間ごとに実働させる）。0（既定）は従来の日次ゲート（PC動作不変）。
    """
    data_dir = data_dir or HERE
    csv_path = os.path.join(data_dir, 'discovered_sources.csv')
    state_path = os.path.join(data_dir, 'discovery_state.json')
    search_fetcher = search_fetcher or brand_search.fetch_bing
    page_fetcher = page_fetcher or _default_page_fetcher
    today = today or datetime.now().strftime('%Y-%m-%d')
    now_ts = time.time() if now_ts is None else now_ts
    state = load_state(state_path)
    summary = {'queries': 0, 'candidates': 0, 'added': 0, 'duplicates': 0,
               'low': 0, 'blocked': False, 'skipped_daily': False}
    if not force and interval_hours and interval_hours > 0:
        last_ts = 0.0
        try:
            last_ts = float(state.get('last_run_ts') or 0)
        except (TypeError, ValueError):
            last_ts = 0.0
        if last_ts and now_ts - last_ts < interval_hours * 3600:
            summary['skipped_daily'] = True
            summary['skipped_interval'] = True
            print(f'出典探索は前回から{interval_hours}時間未満のため'
                  '省略します。', flush=True)
            return summary
    elif not force and state.get('last_run') == today:
        summary['skipped_daily'] = True
        print(f'出典探索は本日分（{today}）を実行済みのため省略します。', flush=True)
        return summary
    deadline = time.time() + max_seconds if max_seconds else None
    plan = build_query_plan()
    cursor = int(state.get('cursor') or 0) % len(plan)
    known = known_url_keys(extra_paths=(csv_path,))
    taken_names = {s['name'] for s in _harvest.SOURCES}
    try:
        with open(csv_path, encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                if r.get('出典名'):
                    taken_names.add(r['出典名'])
    except OSError:
        pass
    new_rows = []
    blocked = False
    for step in range(max_queries):
        if deadline and time.time() > deadline:
            print('出典探索: 時間上限のためこの回はここまで。', flush=True)
            break
        ind, query = plan[(cursor + step) % len(plan)]
        summary['queries'] += 1
        try:
            page = search_fetcher(query)
        except brand_search.SearchBlocked:
            blocked = True
            break
        results = brand_search.parse_bing(page)
        fetched = 0
        for res in results:
            if fetched >= max_pages_per_query:
                break
            url = res.get('url', '')
            host = res.get('domain', '')
            if not url.startswith('http') or is_blocked_host(host):
                continue
            if is_duplicate(url, known):
                summary['duplicates'] += 1
                continue
            fetched += 1
            try:
                text, code = page_fetcher(url)
            except brand_search.SearchBlocked:
                blocked = True
                break
            except Exception:
                continue
            if code and code >= 400:
                continue
            summary['candidates'] += 1
            score, verdict, reasons, title = analyze_page(text, url)
            known.add(url_key(url))  # 同一実行内の重複取得も防ぐ
            if score < min_score:
                summary['low'] += 1
                continue
            new_rows.append({
                'URL': url, '業態': ind, 'スコア': score, '判定': verdict,
                '判定理由': reasons,
                '出典名': make_source_name(url, taken_names),
                'タイトル': title[:80], '発見日': today, '状態': '未検証',
            })
            summary['added'] += 1
        if blocked:
            break
        if step < max_queries - 1:
            time.sleep(0.2)
    state['cursor'] = (cursor + summary['queries']) % len(plan)
    if blocked:
        summary['blocked'] = True
        print('出典探索: 検索ブロック/接続エラーのため中断（コード3）。'
              '本日分として記録せず、復旧後に再試行します。', flush=True)
    else:
        state['last_run'] = today
        state['last_run_ts'] = now_ts
    state['last_summary'] = {k: v for k, v in summary.items()}
    save_state(state, state_path)
    if new_rows:
        exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
        with open(csv_path, 'a', newline='', encoding='utf-8-sig') as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if not exists:
                w.writeheader()
            w.writerows(new_rows)
    print(f"出典探索 完了: 検索{summary['queries']}件 / 判定{summary['candidates']}件 / "
          f"新規出典{summary['added']}件（未検証）/ 重複{summary['duplicates']}件 / "
          f"低スコア{summary['low']}件", flush=True)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--max-queries', type=int, default=MAX_QUERIES_PER_RUN)
    ap.add_argument('--max-pages', type=int, default=MAX_PAGES_PER_QUERY)
    ap.add_argument('--max-seconds', type=int, default=240)
    ap.add_argument('--min-score', type=int, default=MIN_SCORE_TO_RECORD)
    ap.add_argument('--force', action='store_true', help='本日実行済みでも再実行する')
    ap.add_argument('--interval-hours', type=float, default=0,
                    help='0より大きい場合は日次ゲートの代わりに前回からN時間ゲート')
    args = ap.parse_args()
    if os.environ.get('FORM_SALES_OFFLINE') == '1':
        print('オフライン指定のため出典探索は待機（コード3）。', flush=True)
        sys.exit(3)
    summary = run_discovery(max_queries=args.max_queries,
                            max_pages_per_query=args.max_pages,
                            min_score=args.min_score, force=args.force,
                            max_seconds=args.max_seconds,
                            interval_hours=args.interval_hours)
    if summary.get('blocked'):
        sys.exit(3)
    sys.exit(0)


if __name__ == '__main__':
    main()
