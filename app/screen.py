# -*- coding: utf-8 -*-
"""並行スクリーニング: 収穫途中の対象候補CSVから送信リストを作る（PC側実行）。
入力: 同フォルダの harvest_result.csv / store_count_result.csv / candidates.csv（あるもの全部）
出力: screening_parallel_result.csv（判定）/ targets_ready.csv（送信リスト）
- 公式URLが空の行は、まず個別ページURLから公式HPリンクを拾い、
  それでも空ならブランド名＋「公式」でBing検索して公式HPを特定する
  （結果は data/brand_search_cache.json にキャッシュ、再検索しない。
   CAPTCHA/429/結果0連続時は検索だけを止め、公式URL付き行の処理は継続する）
- 処理順は公式URL付き行が先、公式URLなし行（検索が必要）は後回し
- 送信済み（sent_names.txt / sent_domains.txt）は除外
- 途中再開可。最初の20件でフォームが1件も見つからなければ自動停止・警告
"""
import argparse, csv, html, importlib.util, os, re, ssl, sys, time
import urllib.request, urllib.parse

APP = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.join(APP, '..', 'data')
os.chdir(BASE)
sys.path.insert(0, APP)
from brand_search import BrandSearcher, SearchBlocked, is_excluded, normalize, title_matches_brand
from common import (atomic_write_csv, is_external_form_domain, load_exclusions,
                    norm_company)
import pipeline
spec = importlib.util.spec_from_file_location("s4", os.path.join(APP, "screener_v4.py"))
s4 = importlib.util.module_from_spec(spec); spec.loader.exec_module(s4)
src = open(os.path.join(APP, "run_batch4.py"), encoding="utf-8").read()
ns = {"__file__": os.path.join(APP, "run_batch4.py")}
exec(src.split("FILES =")[0], ns)
map_ind = ns["map_ind"]
s4.s3.FERMI.update(ns["s3"].FERMI)

SUBJ = {"A": "", "B": ""}  # 件名なし（2026-12-15ユーザー指示。メール営業ではない）

def _load_copy(seg, short=False):
    """文面（config正本）を読む。読めなければ空文字（fail-soft）。
    クラウド版リポジトリは無害化のため文面ファイルを置かない。文面を
    使うのは targets_ready の本文欄だけで、クラウドは送信しないため
    空でも実害はない。import 時点で FileNotFoundError で落ちて screen
    全体が毎サイクル即死する事故（2026-12-20切り分け）の再発防止。
    inventory_sync._load_bodies と同方式。"""
    name = f"COPY_FINAL_{seg}{'_SHORT' if short else ''}.txt"
    try:
        with open(os.path.join(APP, "..", "config", name),
                  encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ''

BODY = {s: _load_copy(s) for s in "AB"}
BODY_S = {s: _load_copy(s, short=True) for s in "AB"}
PORTAL = ['tabelog.com','hotpepper.jp','gnavi.co.jp','rakuten.co.jp','retown.net',
          'wikipedia.org','google.','facebook','instagram','twitter','x.com','youtube','line.me']
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r'<[^>]+>')

def normalize_domain(value):
    """www有無・ポート・末尾ドット・大文字を吸収してドメイン比較する（5）。"""
    v = (value or '').strip().lower()
    if '://' in v:
        v = urllib.parse.urlparse(v).netloc.lower()
    v = v.split('/')[0].split(':')[0].rstrip('.')
    if v.startswith('www.'):
        v = v[4:]
    return v

def _fetch_text(url):
    import page_cache
    text, _code = page_cache.fetch_cached(url, timeout=6)
    return text

def official_from_detail(url, brand='', company='', fetcher=None):
    """個別ページの公式リンク候補を、遷移先にブランド名/会社名がある場合のみ採用（6）。
    名前が渡されない場合は従来通り先頭候補（後方互換）。検証は最大3候補まで。"""
    fetch = fetcher or _fetch_text
    try:
        page = fetch(url)
    except Exception:
        return ''
    cands = []
    for href, label in LINK_RE.findall(page):
        if not href.startswith('http'):
            continue
        host = urllib.parse.urlparse(href).netloc.lower()
        if any(h in host for h in PORTAL):
            continue
        text = html.unescape(TAG_RE.sub(' ', label))
        if any(w in text for w in ['公式', 'ホームページ', 'HP', 'ウェブサイト', 'サイト']):
            if href not in cands:
                cands.append(href)
    if not cands:
        return ''
    names = [n for n in (brand, company) if n]
    if not names:
        return cands[0]
    for href in cands[:2]:
        try:
            dest = fetch(href)
        except Exception:
            continue
        text = html.unescape(TAG_RE.sub(' ', dest))
        if any(title_matches_brand(text, n) or normalize(n) in normalize(text) for n in names):
            return href
    return ''

def _cand_score(c):
    score = 0
    if c.get('url') and not is_excluded(
            {'domain': urllib.parse.urlparse(c['url']).netloc.lower(), 'title': ''}):
        score += 4
    if c.get('company'):
        score += 2
    if str(c.get('stores') or '').strip():
        score += 1
    if c.get('detail'):
        score += 1
    return score

def load_candidates(base=None):
    """重複排除は会社名+ブランド名の組（1）。
    同名ブランドでも運営会社が違えば別行、同一会社の複数ブランドも別行。
    同一とみなせる行同士では URL付き・会社名付きなど情報の多い行を優先して統合する。"""
    base = base or BASE
    import glob as _glob
    import pipeline  # 関数単体で切り出されても動くよう自己完結させる
    rows = []
    index = {}  # key_brand -> [rowsの添字]（全件走査のO(n^2)をやめる）
    # store_count のシャード出力（store_count_result_shard*.csv）も候補に含める
    _sc = sorted(os.path.basename(p)
                 for p in _glob.glob(os.path.join(base, 'store_count_result*.csv')))
    for fn in ('harvest_result.csv',) + tuple(_sc) + (
            'candidates.csv', 'seeds_f_fcportal2.csv'):
        path = os.path.join(base, fn)
        if not os.path.exists(path):
            continue
        for r in csv.DictReader(open(path, encoding='utf-8-sig')):
            company = (r.get('会社名') or '').strip()
            brand = (r.get('ブランド名') or '').strip()
            name = brand or company
            if not name:
                continue
            stores = r.get('店舗数') or ''
            if not stores and r.get('店舗数メモ'):
                _m = re.search(r'(\d[\d,]*)', r['店舗数メモ'])
                stores = _m.group(1).replace(',', '') if _m else ''
            seg = (r.get('セグメントA/B') or '').strip()
            if seg not in ('A', 'B'):
                try: seg = 'B' if int(re.search(r'\d+', str(stores)).group()) >= 10 else 'A'
                except Exception: seg = 'B'
            cand = dict(name=name, company=company, brand=brand,
                        industry=pipeline.normalize_industry(
                            r.get('業態分類') or r.get('業態') or ''),
                        stores=stores, seg=seg,
                        url=(r.get('公式サイトURL') or '').strip(),
                        detail=(r.get('個別ページURL') or '').strip(),
                        source=(r.get('出典') or
                                ('FCポータル' if fn.startswith('seeds_')
                                 else '出典不明')).strip())
            # 同一判定: ブランド名（無ければ会社名）が一致し、会社名が両方ある場合は会社名も一致
            key_brand = normalize(brand or company)
            merged = False
            for i in index.get(key_brand, []):
                ex = rows[i]
                if ex['company'] and company and normalize(ex['company']) != normalize(company):
                    continue  # 同名別会社は潰さない
                if ex['brand'] and brand and normalize(ex['brand']) != normalize(brand):
                    continue
                # 情報の多い方を残し、欠けている項目は相手から補う
                keep, other = (cand, ex) if _cand_score(cand) > _cand_score(ex) else (ex, cand)
                for k in ('company', 'brand', 'industry', 'stores', 'url', 'detail', 'source'):
                    if not keep.get(k) and other.get(k):
                        keep[k] = other[k]
                keep['name'] = keep['brand'] or keep['company']
                rows[i] = keep
                merged = True
                break
            if not merged:
                index.setdefault(key_brand, []).append(len(rows))
                rows.append(cand)
    return rows

def candidate_key(c):
    return (normalize(c.get('company') or ''), normalize(c.get('brand') or c.get('name') or ''))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=100,
                    help='1回あたりの処理上限（流れ作業用。0=無制限）')
    limit = ap.parse_args().limit
    # ネット不要な処理を先に: 既存の判定結果から送信リストを再構築する。
    # ネットが無くても、確認済み分は送信可能リストに反映される。
    if os.path.exists(os.path.join(BASE, 'screening_parallel_result.csv')):
        try:
            build_targets()
        except Exception as e:
            print(f'既存結果からの送信リスト再構築をスキップ: {e}', flush=True)
    _ex = load_exclusions(BASE, os.path.join(BASE, '..', 'logs', 'send_logs'))
    sent_names = _ex['names']       # 正規化会社名（法人格・全角半角ゆれ吸収）
    sent_domains = _ex['domains']   # 外部フォームドメインは含まない
    cands = load_candidates()
    if not cands:
        print('!!! 候補CSVがありません。harvest_result.csv / store_count_result.csv をこのフォルダにコピーしてください !!!')
        sys.exit(1)
    out_path = os.path.join(BASE, 'screening_parallel_result.csv')
    fields = ['会社名', 'ブランド名', '運営会社名', 'セグメント', '業態分類', '店舗数', '公式サイトURL', '公式URL取得元',
              '検索順位', '検索ドメイン', 'フォーム有無',
              '使用フォームURL', 'フォーム種別', 'reCAPTCHA', '営業お断り検出', '自動判定', '備考', '出典']
    # 再開: 次の行を再処理対象に戻す。
    # (a) 公式URLなしの要確認（ブランド名検索で拾い直す）
    # (b) 旧検索ロジック（v1）で公式特定した行。v1は辞書・メディア等への
    #     誤特定が大半だったため、判定確定分・送信リスト入り分も含めて
    #     全て再処理し、誤特定分は送信リストから外れるようにする。
    #     新ロジックで処理した行は備考に「検索v2」が入るので再処理しない。
    # 検索v2でも特定できなかった行はスキップする。
    done, kept, retry = set(), [], 0
    retry_keys = set()
    retry_counts = {}  # フォーム未発見・取得失敗の再処理回数（無限ループ防止）
    if os.path.exists(out_path):
        for r in csv.DictReader(open(out_path, encoding='utf-8-sig')):
            note = r.get('備考') or ''
            search_derived = ((r.get('公式URL取得元') or '') == 'ブランド名検索'
                              or 'ブランド名検索' in note)
            old_search = search_derived and '検索v2' not in note and '検索v3' not in note
            # v2で未特定だった行は、運営会社経路（v3）で拾い直す
            v2_not_found = '特定できず' in note and '検索v3' not in note
            # (c) フォーム未発見・トップ取得失敗は確定扱いにせず再処理する（4）。
            #     ただし検索でも公式特定できなかった行（公式URLなし）は再検索しない。
            _rc_m = re.search(r'再試行(\d+)回', note)
            _rc = int(_rc_m.group(1)) if _rc_m else 0
            form_missing = _rc < 2 and bool((r.get('公式サイトURL') or '').strip()) and (
                not (r.get('使用フォームURL') or '').strip()
                or (r.get('フォーム有無') or '') in ('候補リンクなし', 'ページはあるがform要素なし', ''))
            top_failed = _rc < 2 and ('top取得失敗' in note or '取得失敗' in note)
            retryable = old_search or v2_not_found or form_missing or top_failed or (
                (r.get('自動判定') or '') == '要確認'
                and not (r.get('公式サイトURL') or '').strip()
                and '特定できず' not in note)
            if retryable:
                retry += 1
                _k = (normalize(r.get('運営会社名') or ''),
                      normalize(r.get('ブランド名') or r.get('会社名') or ''))
                retry_keys.add(_k)
                retry_counts[_k] = _rc + 1
                continue
            kept.append({k: r.get(k, '') for k in fields})
            done.add((normalize(r.get('運営会社名') or ''),
                      normalize(r.get('ブランド名') or r.get('会社名') or '')))
            if not (r.get('運営会社名') or r.get('ブランド名')):
                done.add(('', normalize(r.get('会社名') or '')))  # 旧形式行
        if retry:
            atomic_write_csv(out_path, fields, kept)
            print(f'{retry}件を再処理対象に戻しました（公式URLなし要確認＋旧検索ロジック分）', flush=True)
    todo = [c for c in cands if candidate_key(c) not in done
            and ('', normalize(c['name'])) not in done]
    # 公式URL付き行を先に処理し、検索が必要な公式URLなし行は後回しにする。
    # 検索がブロックされても、送れるリストに直結するURL付き行を先に消化する。
    def has_usable_url(c):
        u = c['url']
        return bool(u) and not is_excluded(
            {'domain': urllib.parse.urlparse(u).netloc.lower(), 'title': ''})
    # 公式URL付き先行＋新規優先（再処理行が上限を食い潰して新規が進まないのを防ぐ）
    _deferred = pipeline.deferred_sources(BASE)
    todo.sort(key=lambda c: (0 if has_usable_url(c) else 1,
                             1 if c.get('source') in _deferred else 0,
                             1 if candidate_key(c) in retry_keys else 0))
    # fail-fastで止まった次の周は、その20件の次から始める（同じ20件の無限ループ防止）
    _state_path = os.path.join(BASE, 'screen_state.json')
    try:
        import json as _json
        _offset = int(_json.load(open(_state_path, encoding='utf-8')).get('offset', 0))
    except Exception:
        _offset = 0
    # 前進量の加算は剰余を取る前の値に対して行う（剰余後の値に足すと
    # 周回ごとに増えず、同じ開始位置へ戻ってしまう）。
    _offset_raw = _offset
    if todo and _offset:
        _offset %= len(todo)
        todo = todo[_offset:] + todo[:_offset]
    n_url = sum(1 for c in todo if has_usable_url(c))
    rest = len(todo)
    if limit > 0:
        # 業界枠均等固定＋1業界占有50%上限。他業界の供給が無ければ枠は
        # 空ける（飲食で埋めない）。URL付き先行の順序は業界内で保持される。
        todo, _alloc = pipeline.balance_by_industry(
            todo, limit, lambda c: c['industry'])
        print(f'業界配分: {_alloc}', flush=True)
    print(f'候補{len(cands)}件 / 未処理{rest}件 / 今回{len(todo)}件'
          f'（公式URL付き{n_url}件を先に処理、残りは次の周で続きから）', flush=True)
    fh = open(out_path, 'a', newline='', encoding='utf-8-sig')
    w = csv.DictWriter(fh, fieldnames=fields, extrasaction='ignore')
    if os.path.getsize(out_path) == 0:
        w.writeheader()
    # 公式URL付き行の解析を並列化（1社あたり複数fetchの逐次が律速だった）。
    # 検索が必要な行は従来どおり逐次（ブロック対策）。結果は元の順で書き込む。
    from concurrent.futures import ThreadPoolExecutor
    def _analyze(c):
        try:
            return s4.analyze5(c['name'], c['url'], map_ind(c['industry']),
                               candidate_stores=c.get('stores'))
        except Exception as e:
            from common import is_net_error as _is_net
            return {'自動判定': '要確認', 'エラー': type(e).__name__,
                    '_net_error': _is_net(e)}
    tried = found = 0
    net_streak = 0
    search_net_down = False
    searcher = BrandSearcher(os.path.join(BASE, 'brand_search_cache.json'))
    # URLなし行の公式URL特定（個別ページ取得＋ブランド名検索）を並列プリフェッチ。
    # 逐次だと1社で最大10回超のfetchを直列に待ち、100件390秒が律速だった。
    def _resolve(c):
        try:
            hit = searcher.cached(c.get('brand') or c['name'], c.get('company') or '')
            if hit is None and c['detail']:
                u = official_from_detail(c['detail'],
                                         brand=c.get('brand') or c['name'],
                                         company=c.get('company') or '')
                if u:
                    return {'url': u, 'source': '個別ページ', 'hit': None}
            if hit is None:
                hit = searcher.search_with_operator(c.get('brand') or c['name'],
                                                    c.get('company') or '')
            return {'url': '', 'source': '', 'hit': hit}
        except SearchBlocked as e:
            return {'url': '', 'source': '', 'hit': None, 'blocked': str(e)}
        except Exception as e:
            return {'url': '', 'source': '', 'hit': None, 'blocked': f'接続エラー: {e}'}
    _resolved = {}
    _nourl_idx = [i for i, c in enumerate(todo)
                  if not has_usable_url(c)
                  and norm_company(c['name']) not in sent_names]
    if _nourl_idx:
        with ThreadPoolExecutor(max_workers=6) as _ex2:
            for i, r in zip(_nourl_idx, _ex2.map(lambda i: _resolve(todo[i]), _nourl_idx)):
                _resolved[i] = r
    # 公式URLが判明した全行（候補CSV分＋特定分）の解析を並列化
    def _row_url(i, c):
        if has_usable_url(c):
            return c['url']
        r = _resolved.get(i) or {}
        if r.get('url'):
            return r['url']
        hit = r.get('hit') or {}
        return hit.get('url', '') if hit.get('status') == 'found' else ''
    _url_idx = [i for i, c in enumerate(todo)
                if _row_url(i, c) and norm_company(c['name']) not in sent_names]
    _pre = {}
    if _url_idx:
        with ThreadPoolExecutor(max_workers=12) as _ex:
            for i, r in zip(_url_idx, _ex.map(
                    lambda i: _analyze(dict(todo[i], url=_row_url(i, todo[i]))),
                    _url_idx)):
                _pre[i] = r
    zero_streak = 0
    searched = search_found = 0
    search_disabled = False  # ブロック検知後は検索だけ止め、URL付き行は継続する
    search_skipped = 0
    for i, c in enumerate(todo, 1):
        row = {'会社名': c['name'], 'ブランド名': c.get('brand', ''),
               '運営会社名': c.get('company', ''), 'セグメント': c['seg'],
               '業態分類': c['industry'], '店舗数': c['stores'],
               '公式サイトURL': c['url'], '出典': c.get('source', '')}
        if norm_company(c['name']) in sent_names or (c.get('company') and norm_company(c['company']) in sent_names):
            row.update(自動判定='除外（送信済み）', 備考='既存targetsと重複')
            w.writerow(row); fh.flush(); continue
        url = c['url']
        if url and is_excluded({'domain': urllib.parse.urlparse(url).netloc.lower(), 'title': ''}):
            url = ''  # 候補CSVのURLがポータル等なら公式扱いしない
        if url:
            row['公式URL取得元'] = '候補CSV'
        hit = None
        if not url:
            _res = _resolved.pop(i - 1, None)
            if _res is None:
                _res = _resolve(c)
            if _res.get('url'):
                url = _res['url']
                row['公式URL取得元'] = _res['source']
            hit = _res.get('hit')
            if _res.get('blocked') and not url and hit is None:
                if '接続エラー' in _res['blocked']:
                    search_net_down = True
                search_disabled = True
                search_skipped += 1
                row.update(自動判定='要確認',
                           備考='公式URLなし（検索ブロックのため未処理・再試行可）')
                w.writerow(row); fh.flush()
                continue
        if not url and search_disabled and hit is None:
            search_skipped += 1
            row.update(自動判定='要確認',
                       備考='公式URLなし（検索停止中のため未処理・再試行可）')
            w.writerow(row); fh.flush()
            print(f'[{i}/{len(todo)}] {c["name"]}: 検索停止中のため後回し（再実行で再試行）', flush=True)
            continue
        if not url:
            if hit is None:
                hit = {'status': 'zero', 'cached': False}
            if not hit.get('cached'):
                searched += 1
            if hit['status'] == 'zero':
                zero_streak += 1
                row.update(自動判定='要確認', 備考='公式URLなし（検索結果0件・再試行可）')
                w.writerow(row); fh.flush()
                print(f'[{i}/{len(todo)}] {c["name"]}: 検索結果0件（連続{zero_streak}）', flush=True)
                if zero_streak >= 5 and not search_disabled:
                    search_disabled = True
                    print('!!! 検索結果0件が5件連続。ブロックか構造変化の可能性。'
                          '検索だけ止めて、公式URL付き行の処理は続けます !!!', flush=True)
                continue
            zero_streak = 0
            if hit['status'] == 'found':
                url = hit['url']; search_found += 1
                via = hit.get('via') or 'ブランド公式'
                row.update(公式URL取得元='運営会社検索' if via == '運営会社経由' else 'ブランド名検索',
                           検索順位=hit['rank'], 検索ドメイン=hit['domain'],
                           備考=f"{via}で公式特定（検索v3, 順位{hit['rank']}, {hit['domain']}"
                                f"{', 会社名=' + c['company'] if c.get('company') else ''}）")
                print(f'[{i}/{len(todo)}] {c["name"]}: {via}で公式特定 {hit["domain"]}（順位{hit["rank"]}）', flush=True)
            else:
                row.update(自動判定='要確認', 公式URL取得元='ブランド名検索',
                           備考='公式URLなし（ブランド名検索・運営会社経路でも特定できず・検索v3）')
                w.writerow(row); fh.flush()
                print(f'[{i}/{len(todo)}] {c["name"]}: 検索・運営会社経路でも公式特定できず', flush=True); continue
        row['公式サイトURL'] = url
        if normalize_domain(url) in sent_domains and not is_external_form_domain(url):
            row.update(自動判定='除外（送信済み）', 備考='ドメイン重複')
            w.writerow(row); fh.flush(); continue
        tried += 1
        r = _pre.pop(i - 1, None)
        if r is None:
            r = _analyze(dict(c, url=url))
        if r.get('_net_error') or any(k in str(r.get('エラー') or '') for k in
                                      ('URLError', 'TimeoutError', 'ConnectionError',
                                       'OfflineMiss', 'gaierror', 'ConnectionReset',
                                       'RemoteDisconnected')):
            # wifi断/キャッシュなし: 行を確定させない。後続のキャッシュ済み行は
            # そのまま処理を続ける（先頭の未キャッシュ束で飢餓させない）。
            # 進捗ゼロのときだけ最後にコード3で待機する。
            net_streak += 1
            tried -= 1
            print(f'[{i}/{len(todo)}] {c["name"]}: 接続エラー/キャッシュなし（累計{net_streak}）。確定させず次回再試行', flush=True)
            continue
        for k in ('フォーム有無', '使用フォームURL', 'フォーム種別', 'reCAPTCHA', '営業お断り検出', '自動判定'):
            row[k] = r.get(k, '')
        if r.get('エラー'):
            row['備考'] = ((row.get('備考') or '') + ' ' + str(r['エラー'])).strip()
        if not str(row.get('店舗数') or '').strip() and r.get('店舗数_明記') not in (None, ''):
            row['店舗数'] = r['店舗数_明記']
        if row.get('使用フォームURL'):
            found += 1
        _rcn = retry_counts.get(candidate_key(c))
        if _rcn:
            row['備考'] = ((row.get('備考') or '') + f' 再試行{_rcn}回').strip()
        w.writerow(row); fh.flush()
        print(f'[{i}/{len(todo)}] {c["name"]}: {row["自動判定"]} / form={row.get("フォーム有無","")}({row.get("フォーム種別","")})', flush=True)
        if tried == 20 and found == 0:
            print('!!! 最初の20件でフォームが1件も見つかりません。ネット断かブロックの可能性。'
                  'この周は止めて、既存結果から送信リストを作って次段へ進みます !!!', flush=True)
            try:
                from common import atomic_write_json as _awj
                _awj(_state_path, {'offset': _offset_raw + 20})
            except Exception:
                pass
            fh.close()
            try:
                build_targets()
            except Exception:
                pass
            sys.exit(3)
    fh.close()
    print(f'ブランド名検索: 実施{searched}件 / 公式特定{search_found}件'
          f' / 検索停止による後回し{search_skipped}件（再実行で再試行）', flush=True)
    build_targets()
    if net_streak:
        print(f'接続エラー/キャッシュなし{net_streak}件は確定させず残しました'
              '（wifi復旧後の先読みで埋まります）。', flush=True)
    if (search_net_down or net_streak) and tried == 0 and found == 0:
        # キャッシュから1件も進めなかったときだけ待機。進捗があれば
        # コード0で次周もキャッシュ解析を続ける。
        print('!!! 進捗ゼロで接続エラーのみ。ネット断とみなしてコード3で終わります !!!', flush=True)
        # 次の周は処理開始位置をずらす。ずらさないと、接続できない先頭の
        # 束が上限枠を占有し続け、後ろの到達可能な会社に永遠に届かない
        # （2026-12-21 クラウドでスクリーニングが凍結した実害への対策。
        # fail-fast側の offset 前進と対にする）。
        try:
            from common import atomic_write_json as _awj
            _awj(_state_path, {'offset': _offset_raw + max(20, net_streak)})
        except Exception:
            pass
        sys.exit(3)

def build_targets(base=None):
    """送信リストを「確定（送れる）」と「未確認込み」に分けて数える（3・10）。

    確定 = フォームURLあり・種別適合・営業お断りなし・対象外でない・
           自動判定が要確認でない（A/B両方、件名は空欄）。
    未確認込み = 上記以外でフォームURLはある行（要確認）。targets_ready.csv には確定分だけを入れ、
           未確認分は targets_hold.csv に分離する（誤って送らないため）。
    戻り値: 件数dict（テスト・報告用）。
    """
    base = base or BASE
    rows = list(csv.DictReader(open(os.path.join(base, 'screening_parallel_result.csv'), encoding='utf-8-sig')))
    def old_search_row(r):
        return (((r.get('公式URL取得元') or '') == 'ブランド名検索'
                 or 'ブランド名検索' in (r.get('備考') or ''))
                and '検索v2' not in (r.get('備考') or '')
                and '検索v3' not in (r.get('備考') or ''))
    # 送信済み・押下済み・除外ドメインはここで落とす。再構築で復活させない。
    ex = load_exclusions(base, os.path.join(base, '..', 'logs', 'send_logs'))
    def _sent(r):
        for nm in (r.get('会社名'), r.get('ブランド名'), r.get('運営会社名')):
            if nm and norm_company(nm) in ex['names']:
                return True
        d = normalize_domain(r.get('使用フォームURL') or '')
        return bool(d) and not is_external_form_domain(d) and d in ex['domains']
    unsendable = ex.get('unsendable') or {}
    def _unsendable(r):
        return any(nm and norm_company(nm) in unsendable
                   for nm in (r.get('会社名'), r.get('ブランド名'), r.get('運営会社名')))
    # 送れないと確定した会社は人力リストへ記録して送信可能から外す
    try:
        from common import record_manual_queue
        for r in rows:
            if _unsendable(r) and r.get('使用フォームURL'):
                st = next(unsendable[norm_company(nm)] for nm in
                          (r.get('会社名'), r.get('ブランド名'), r.get('運営会社名'))
                          if nm and norm_company(nm) in unsendable)
                record_manual_queue(base, r.get('会社名') or '',
                                    r.get('使用フォームURL') or '', st)
    except Exception:
        pass
    rows = [r for r in rows if not _sent(r) and not _unsendable(r)
             and not (r.get('自動判定') or '').startswith('除外')]
    # reCAPTCHA v2は自動送信できない。確定リストに入れず手動キューへ分離し、
    # 送信試行の母数から外す（押下率の分母を汚さない）
    try:
        from common import record_manual_queue as _rmq
        for r in rows:
            if (r.get('reCAPTCHA') or '').startswith('v2') and r.get('使用フォームURL'):
                _rmq(base, r.get('会社名') or '', r['使用フォームURL'],
                     '手動キュー', 'reCAPTCHA v2（スクリーニングで検出）')
    except Exception:
        pass
    usable = [r for r in rows if r.get('使用フォームURL')
              and (r.get('フォーム有無') or '') in ('あり', '')
              and (r.get('フォーム種別') in ('general', 'fc', 'other') or not r.get('フォーム種別'))
              and '営業お断り' not in (r.get('営業お断り検出') or '')
              and not (r.get('reCAPTCHA') or '').startswith('v2')
              and not (r.get('自動判定') or '').startswith('対象外')
              and not old_search_row(r)]
    # ドメイン正規化して重複排除（5）。確定行を優先して残す
    def is_confirmed(r):
        seg = r.get('セグメント') if r.get('セグメント') in ('A', 'B') else 'B'
        return (r.get('フォーム有無') == 'あり'
                and not (r.get('自動判定') or '').startswith('要確認'))
    usable.sort(key=lambda r: 0 if is_confirmed(r) else 1)
    seen_dom, uniq = set(), []
    for r in usable:
        d = normalize_domain(r['使用フォームURL'])
        # 外部フォームサービスは多数の会社が同ドメインを使う。会社名で重複排除する
        key = ('company', norm_company(r.get('運営会社名') or r.get('会社名') or '')) \
            if is_external_form_domain(d) else ('domain', d)
        if key in seen_dom:
            continue
        seen_dom.add(key); uniq.append(r)
    confirmed = [r for r in uniq if is_confirmed(r)]
    hold = [r for r in uniq if not is_confirmed(r)]
    hold_b = []  # 件名なし運用のためB保留は廃止
    hold_youkakunin = [r for r in hold if (r.get('自動判定') or '').startswith('要確認')]
    def write(fn, items, with_reason=False):
        head = ['会社名', 'フォームURL', '件名', '本文', '本文（短縮）', 'セグメント',
                '業態分類', '出典']
        if with_reason:
            head.append('保留理由')
        out_rows = []
        for r in items:
            seg = r.get('セグメント') if r.get('セグメント') in ('A', 'B') else 'B'
            row = {'会社名': r['会社名'], 'フォームURL': r['使用フォームURL'],
                   '件名': SUBJ[seg], '本文': BODY[seg], '本文（短縮）': BODY_S[seg],
                   'セグメント': seg,
                   '業態分類': pipeline.normalize_industry(r.get('業態分類')),
                   '出典': r.get('出典', '')}
            if with_reason:
                reasons = []
                if (r.get('自動判定') or '').startswith('要確認'):
                    reasons.append('自動判定が要確認')
                row['保留理由'] = '・'.join(reasons)
            out_rows.append(row)
        atomic_write_csv(os.path.join(base, fn), head, out_rows)
    write('targets_ready.csv', confirmed)
    write('targets_hold.csv', hold, with_reason=True)
    from collections import Counter as _C
    counts = dict(confirmed=len(confirmed), hold=len(hold),
                  hold_youkakunin=len(hold_youkakunin), hold_subject_b=len(hold_b),
                  total_with_unconfirmed=len(uniq),
                  confirmed_by_industry=dict(_C(
                      pipeline.normalize_industry(r.get('業態分類'))
                      for r in confirmed)),
                  confirmed_by_source=dict(_C(
                      (r.get('出典') or '出典不明') for r in confirmed)))
    print(f'送信リスト targets_ready.csv: 確定{len(confirmed)}社（送れる件数）。'
          f'未確認込み合計{len(uniq)}社（保留{len(hold)}社: 要確認{len(hold_youkakunin)}社・'
          f'→ targets_hold.csv）。')
    return counts

if __name__ == '__main__':
    main()
