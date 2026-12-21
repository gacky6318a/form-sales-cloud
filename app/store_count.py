# -*- coding: utf-8 -*-
"""店舗数確認プログラム（ユーザーのPCで実行）2026-12-15

harvest_unknown.csv の個別ページURLを巡回して店舗数を数え、
年商推定フィルタ（業態別下限〜49店・1億超え・10店境界A/B）を適用する。

店舗数の確認は多段ルート（2026-12-21、resolve_stores）:
  A 個別ページ自体の表記 / B 公式サイト深掘り（店舗一覧ページ）/
  C 運営会社経由（会社概要・グループ店舗一覧。運営会社単位で集計）/
  D 検索フォールバック（brand_search 段の結果を使う）
再試行は同じページの再読ではなく未試行ルートの試行に寄せる。
個別ページURLが無い行は、brand_search 段の結果があるものだけ
ルートB/C/Dで処理する（受け皿なしで捨てない）。

出力: store_count_result.csv（対象候補）/ store_count_excluded.csv（除外・理由付き）
      store_count_still_unknown.csv（店舗数が取れなかった分）
- 進捗表示。最初の20件で店舗数が1件も取れなければ自動停止・警告（fail-fast）。
- 途中再開可（既存出力の個別ページURLでスキップ）。送信・入力は一切しない。
"""
import argparse, csv, html, os, re, ssl, sys, time
import urllib.error
import urllib.request, urllib.parse

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
IN = os.path.join(HERE, 'harvest_unknown.csv')
OUT = os.path.join(HERE, 'store_count_result.csv')
OUT_EX = os.path.join(HERE, 'store_count_excluded.csv')
OUT_UNK = os.path.join(HERE, 'store_count_still_unknown.csv')
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
TAG_RE = re.compile(r'<[^>]+>')
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)

SALES_PER_STORE = {
    '飲食': (3000, 4), '美容・サロン': (1800, 6), 'フィットネス・健康': (6000, 2),
    '教育・スクール': (2400, 5), '医療・ヘルスケア': (3000, 4),
    '生活サービス・その他': (3000, 4), '小売・専門店': (8000, 2),
}
MAX_STORES = 49
PORTAL_HOSTS = ['tabelog.com','hotpepper.jp','gnavi.co.jp','rakuten.co.jp','retown.net',
                'wikipedia.org','google.','facebook','instagram','twitter','x.com',
                'youtube','line.me','fc-hikaku.net','fc-mado.com','shisetsu-zukan.com']

# 店舗数パターン（優先順）: 食べログ「全 N 件」/ ビューティー「N件の美容院」/
# ぐるなび「掲載店舗数 N」/ 一般「全N店舗」「N店舗」
COUNT_PATS = [
    re.compile(r'全\s*([\d,]{1,6})\s*件'),
    re.compile(r'([\d,]{1,6})\s*件の(?:美容院|美容室|サロン|お店|店舗)'),
    re.compile(r'掲載店舗数[^0-9]{0,10}([\d,]{1,6})'),
    # ラベル付き表記（「店舗数：25」「店舗数 25店」）と展開表記
    # （「全国に30店舗を展開」）。汎用パターンより先に当てる
    # （2026-12-19 抽出率改善）。
    re.compile(r'店舗数[^0-9]{0,6}([\d,]{1,6})'),
    re.compile(r'([\d,]{1,6})\s*(?:店舗|店|教室|校|院)(?:を)?(?:展開|出店|運営)'),
    re.compile(r'(?:全|全国|合計)\s*([\d,]{1,6})\s*(?:店舗|店|教室|校|院)'),
    re.compile(r'([\d,]{1,6})\s*(?:店舗|教室|校|院)'),
]

NET_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, OSError)

# 並列拡大（2026-12-19）: 全体並列数は環境変数 FORM_SALES_STORE_WORKERS
# （既定16・上限32）。同一ホストへの同時接続は FORM_SALES_STORE_HOST_LIMIT
# （既定4）で抑え、特定ポータルへの集中によるブロックを避ける。
import threading as _threading
_HOST_SEMS = {}
_HOST_SEMS_LOCK = _threading.Lock()


def store_workers():
    try:
        n = int(os.environ.get('FORM_SALES_STORE_WORKERS') or 16)
    except ValueError:
        n = 16
    return max(1, min(32, n))


def host_limit():
    try:
        n = int(os.environ.get('FORM_SALES_STORE_HOST_LIMIT') or 4)
    except ValueError:
        n = 4
    return n


def _host_sem(host):
    lim = host_limit()
    if lim <= 0:
        return None
    with _HOST_SEMS_LOCK:
        sem = _HOST_SEMS.get(host)
        if sem is None:
            sem = _threading.Semaphore(lim)
            _HOST_SEMS[host] = sem
        return sem


def shard_of(url, shards):
    """個別ページURL → シャード番号（md5で決定的に分割）。
    同じURLは必ず同じシャードに入るため、シャード間で二重処理しない。"""
    import hashlib
    if shards <= 1:
        return 0
    return int(hashlib.md5((url or '').encode('utf-8')).hexdigest(), 16) % shards


def fetch(url, meta=None):
    """(本文, ネットエラーか, HTTPコード) を返す。
    403/429/503/5xxは一時的なブロック・障害として再試行対象（確定させない）。"""
    host = urllib.parse.urlparse(url).netloc.lower()
    sem = _host_sem(host)
    if sem is not None:
        sem.acquire()
    try:
        return _fetch_inner(url, meta)
    finally:
        if sem is not None:
            sem.release()


def _fetch_inner(url, meta=None):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import page_cache
        text, code = page_cache.fetch_cached(url, timeout=8, meta=meta)
        return text, False, code
    except urllib.error.HTTPError as e:
        print(f'  取得失敗 {url}: HTTP {e.code}', flush=True)
        return '', False, e.code
    except NET_ERRORS as e:
        print(f'  接続エラー {url}: {e}', flush=True)
        return '', True, 0
    except Exception as e:
        print(f'  取得失敗 {url}: {e}', flush=True)
        return '', False, 0

def clean(s):
    return re.sub(r'\s+', ' ', html.unescape(TAG_RE.sub(' ', s))).strip()

def extract(page_html):
    text = clean(page_html)
    stores = None
    for pat in COUNT_PATS:
        m = pat.search(text)
        if m:
            stores = int(m.group(1).replace(',', ''))
            break
    official = ''
    for href, label in LINK_RE.findall(page_html):
        if not href.startswith('http'):
            continue
        host = urllib.parse.urlparse(href).netloc.lower()
        if any(h in host for h in PORTAL_HOSTS):
            continue
        if any(w in clean(label) for w in ['公式', 'ホームページ', 'HP', 'ウェブサイト']):
            official = href
            break
    return stores, official

def judge(industry, stores):
    per, min_stores = SALES_PER_STORE.get(industry, (3000, 4))
    est = per * stores
    seg = 'B' if stores >= 10 else 'A'
    if stores > MAX_STORES:
        return False, est, seg, f'50店以上（{stores}店）'
    if stores < min_stores or est <= 10000:
        return False, est, seg, f'年商1億未満推定（{stores}店・推定{est}万円）'
    return True, est, seg, ''

# ----------------------------------------------------------------------
# 店舗数確認の多段ルート（2026-12-21）
#
# 従来は個別ページ1枚だけを正規表現で探し、取れなければ同じページを
# 最大3回読み直して終端していた。ユーザーの指摘（「ブランドを見つけた
# 後、ちゃんと店舗検索をしているのか」「別ブランドでも親会社が同じ
# ケースを取りこぼしているのではないか」）を受け、ルートを分ける:
#   A: 個別ページ自体の店舗数表記（従来）
#   B: 公式サイト深掘り — 公式トップ/個別ページから店舗一覧系リンクを
#      辿り、一覧ページの掲載件数表記か店舗詳細リンク数で数える
#   C: 運営会社経由 — 会社概要/運営会社ページでブランド近傍の店舗数を
#      読む。運営会社のグループ店舗一覧があれば、店名がバラバラでも
#      全店を数えて店舗数を運営会社に帰属させる（判定・統合は
#      judge_operator が運営会社単位で行う）
#   D: 検索フォールバック — brand_search 段の結果（公式サイトURL /
#      店舗一覧URL）を使う。特定条件は brand_search 側の厳格な
#      v2 条件のまま（誤特定を増やさない）
# 再試行は「同じページの再読」ではなく「次回は未試行ルートを試す」形に
# 寄せる。試行済みルートは store_count_state*.json の routes_tried に
# 残し、B・C・D が出尽くしたら終端にする。ネットブロック（接続
# エラー/403/429/5xx）で読めなかったルートは試行済みにしない。
# 店舗数は公式/運営会社のページで確認できた場合のみ採用し、推測で
# 埋めない。証拠（どのルート・どのページで数えたか）は備考に残す。
# ----------------------------------------------------------------------

STORE_LINK_WORDS = ['店舗一覧', '店舗情報', '店舗検索', '店舗案内',
                    '店舗を探す', 'ショップ一覧', 'ショップリスト',
                    '取扱店舗', '導入店舗', 'お店一覧', 'サロン一覧',
                    '教室一覧', 'スクール一覧']
STORE_HREF_HINTS = ('shop', 'store', 'tenpo')
OPERATOR_LINK_WORDS = ['会社概要', '運営会社', '企業情報', '会社案内',
                       '会社情報', '運営元', 'COMPANY', 'ABOUT']
OPERATOR_HREF_HINTS = ('/company', '/about', '/corporate', '/profile')
GROUP_LIST_WORDS = ['グループ店舗一覧', '運営店舗一覧', 'グループ店舗',
                    '運営店舗', '全店舗一覧', '店舗一覧']
JOB_PAGE_HINTS = ('求人', '採用', 'recruit', 'kyujin', 'バイトル',
                  'タウンワーク')
MAX_ROUTE_FETCHES = 4  # 1行あたりルート用追加取得の上限（暴走防止）
STORE_DETAIL_PATH_RE = re.compile(
    r'/(?:shop|shops|store|stores|tenpo|salon|school|clinic|gym)'
    r'[^/]*/[^/?#]+', re.I)


def _bs_module():
    """brand_search を遅延import（同一フォルダ前提）。失敗時は None。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import brand_search
        return brand_search
    except Exception:
        return None


def _norm_key(s):
    bs = _bs_module()
    if bs is not None:
        return bs.normalize(s or '')
    return (s or '').strip().lower()


def find_links(page_html, base_url, words, href_hints=(), cap=3):
    """ページ内リンクから、ラベルに words を含むかパスに href_hints を
    含むものを絶対URLで返す。同ホストのリンクはそのサイト自身の
    ナビゲーションとして常に許し、別ホストのポータルは除く。
    重複なし・上限 cap 件。"""
    out = []
    base_host = urllib.parse.urlparse(base_url).netloc.lower()
    for href, label in LINK_RE.findall(page_html or ''):
        u = urllib.parse.urljoin(base_url, href)
        if not u.startswith('http'):
            continue
        host = urllib.parse.urlparse(u).netloc.lower()
        if host != base_host and any(h in host for h in PORTAL_HOSTS):
            continue
        lab = clean(label)
        path = urllib.parse.urlparse(u).path.lower()
        if any(w in lab for w in words) or \
                any(h in path for h in href_hints):
            if u not in out:
                out.append(u)
        if len(out) >= cap:
            break
    return out


def count_on_list_page(page_html, page_url, allow_items=True):
    """店舗一覧ページで店舗数を数える。戻り値 (件数|None, 数え方)。
    優先順: 掲載件数表記（COUNT_PATS）→ 店舗詳細リンク数 → 店舗項目数。
    2件未満は一覧の総数として扱わない（単店表記の可能性）。"""
    text = clean(page_html or '')
    for pat in COUNT_PATS:
        m = pat.search(text)
        if m:
            n = int(m.group(1).replace(',', ''))
            if 2 <= n <= 10000:
                return n, '掲載件数表記'
            break  # 1件表記は項目数えへ進む
    if not allow_items:
        return None, ''
    host = urllib.parse.urlparse(page_url).netloc.lower()
    urls = set()
    for href, _label in LINK_RE.findall(page_html or ''):
        u = urllib.parse.urljoin(page_url, href).split('#')[0]
        if not u.startswith('http'):
            continue
        if urllib.parse.urlparse(u).netloc.lower() != host:
            continue
        if u.rstrip('/') == page_url.rstrip('/'):
            continue
        if STORE_DETAIL_PATH_RE.search(urllib.parse.urlparse(u).path):
            urls.add(u)
    if len(urls) >= 2:
        return len(urls), '店舗詳細リンク数'
    items = re.findall(r'class="[^"]*(?:shop|store)[^"]*(?:item|card)[^"]*"',
                       page_html or '', re.I)
    if len(items) >= 2:
        return len(items), '店舗項目数'
    return None, ''


def extract_brand_window_count(page_html, brand):
    """会社概要等のページで、ブランド名の近傍（前後120字）にある店舗数
    表記を読む。ページ全体の数字は他ブランド分と混ざるため使わない。"""
    bs = _bs_module()
    if bs is None or not brand:
        return None
    text = bs.normalize(clean(page_html or ''))
    for v in bs.brand_variants(brand):
        if not v:
            continue
        start = 0
        while True:
            i = text.find(v, start)
            if i < 0:
                break
            window = text[max(0, i - 120): i + len(v) + 120]
            for pat in COUNT_PATS:
                m = pat.search(window)
                if m:
                    n = int(m.group(1).replace(',', ''))
                    if 1 <= n <= 10000:
                        return n
            start = i + len(v)
    return None


def extract_operator_name(page_html):
    """会社概要ページから運営会社名（会社名/商号欄）を取る。無ければ ''。"""
    text = clean(page_html or '')
    m = re.search(r'(?:会社名|商号)\s*[:：]?\s*([^\s、。<]{2,40})', text)
    if m and ('会社' in m.group(1) or '法人' in m.group(1)):
        return m.group(1).strip()
    m = re.search(r'(株式会社[^\s、。<]{1,30}|[^\s、。<]{1,30}株式会社)',
                  text)
    return m.group(1).strip() if m else ''


def is_job_page(url, page_html):
    """求人・採用ページか。運営店舗の列挙が求人経由だけの場合は裏取り
    なしとして判定を確定させない（設計要件 2026-12-21 #5）。"""
    if any(h in (url or '').lower() for h in
           ('recruit', 'kyujin', 'indeed', 'townwork', 'baitoru')):
        return True
    m = re.search(r'<title>(.*?)</title>', page_html or '', re.I | re.S)
    title = clean(m.group(1)) if m else ''
    return any(h in title for h in JOB_PAGE_HINTS)


def load_brand_search_results(data_dir=None):
    """brand_search 段の結果（brand_search_result.csv）を
    (会社名, ブランド名) 正規化キー → 行 の辞書で返す。"""
    out = {}
    path = os.path.join(data_dir or HERE, 'brand_search_result.csv')
    try:
        for r in csv.DictReader(open(path, encoding='utf-8-sig')):
            key = (_norm_key(r.get('会社名') or ''),
                   _norm_key(r.get('ブランド名') or r.get('会社名') or ''))
            if key[1]:
                out[key] = r
    except OSError:
        pass
    return out


def brand_result_key(row):
    return (_norm_key(row.get('会社名') or ''),
            _norm_key(row.get('ブランド名') or row.get('会社名') or ''))


def resolve_stores(row, detail_html, detail_url, fetch,
                   brand_entry=None, routes_tried=frozenset()):
    """多段ルートで店舗数を探す（A→B→C→D の順）。

    fetch は store_count.fetch と同じ署名 (url, meta=None) ->
    (html, net_err, http_code)。戻り値 dict:
      stores    店舗数（None=取れず。ルートCの運営会社集計時は
                operator 側に載り、こちらは None のまま）
      official  公式サイトURL（分かった範囲）
      official_via  公式URLの出所（'' / '個別ページ' / 'ルートD…'）
      route     'A'|'B'|'C'|'D'|''（店舗数の出所ルート）
      evidence  店舗数を確認したページURL
      method    数え方（個別ページの表記 / 掲載件数表記 /
                店舗詳細リンク数 / 会社概要のブランド近傍表記 等）
      tried     今回新たに試行済みになったルートの集合
      blocked   ブロックで読めなかったページがあったか
      budget_out  ルート用取得上限に達したか
      operator  ルートCで運営会社のグループ店舗一覧から数えた場合の
                {name, key, stores, evidence, job_only, brand_level}
                （判定・統合は judge_operator が担う）
    """
    brand = (row.get('ブランド名') or row.get('会社名') or '').strip()
    company = (row.get('会社名') or '').strip()
    res = {'stores': None, 'official': '', 'official_via': '', 'route': '',
           'evidence': '', 'method': '', 'tried': set(), 'blocked': False,
           'budget_out': False, 'operator': None}
    # --- ルートA: 個別ページ自体 ---
    stores_a, official_a = extract(detail_html) if detail_html else (None, '')
    official = official_a or (row.get('公式サイトURL') or '').strip()
    if official_a:
        res['official_via'] = '個別ページ'
    if stores_a is not None:
        res.update(stores=stores_a, official=official, route='A',
                   evidence=detail_url, method='個別ページの表記')
        return res
    # 公式URLの補完（ルートDの検索結果）
    if not official and brand_entry:
        d_off = (brand_entry.get('公式サイトURL') or '').strip()
        if d_off:
            official = d_off
            res['official_via'] = 'ルートD（ブランド検索）'
    res['official'] = official

    budget = {'n': 0}

    def get(url):
        """(html|None, status) status: ''=成功 / 'blocked' / 'budget'"""
        if budget['n'] >= MAX_ROUTE_FETCHES:
            res['budget_out'] = True
            return None, 'budget'
        budget['n'] += 1
        try:
            page, net_err, code = fetch(
                url, meta={'source': row.get('出典', ''),
                           'industry': row.get('業態分類', ''),
                           'company': company, 'brand': brand,
                           'kind': '店舗数ルート'})
        except Exception:
            return None, 'blocked'
        if net_err or code in (403, 429, 503) or code >= 500 or not page:
            return None, 'blocked'
        return page, ''

    official_html = None
    # --- ルートB: 公式サイト深掘り ---
    if 'B' not in routes_tried:
        read_any = False
        for link in find_links(detail_html, detail_url,
                               STORE_LINK_WORDS, STORE_HREF_HINTS, cap=2):
            page, st = get(link)
            if page is None:
                if st == 'blocked':
                    res['blocked'] = True
                continue
            read_any = True
            n, method = count_on_list_page(page, link)
            if n is not None:
                res.update(stores=n, route='B', evidence=link,
                           method=method)
                return res
        if official:
            page, st = get(official)
            if page is None:
                if st == 'blocked':
                    res['blocked'] = True
            else:
                read_any = True
                official_html = page
                n, method = count_on_list_page(page, official)
                if n is not None:
                    res.update(stores=n, route='B', evidence=official,
                               method=method)
                    return res
                for link in find_links(page, official, STORE_LINK_WORDS,
                                       STORE_HREF_HINTS, cap=2):
                    lp, st2 = get(link)
                    if lp is None:
                        if st2 == 'blocked':
                            res['blocked'] = True
                        continue
                    read_any = True
                    n, method = count_on_list_page(lp, link)
                    if n is not None:
                        res.update(stores=n, route='B', evidence=link,
                                   method=method)
                        return res
        if read_any:
            res['tried'].add('B')
    # --- ルートC: 運営会社経由 ---
    if 'C' not in routes_tried:
        read_any = False
        op_links = []
        for src_html, src_url in ((detail_html, detail_url),
                                  (official_html, official)):
            if src_html:
                for u in find_links(src_html, src_url, OPERATOR_LINK_WORDS,
                                    OPERATOR_HREF_HINTS, cap=2):
                    if u not in op_links:
                        op_links.append(u)
        for link in op_links[:2]:
            page, st = get(link)
            if page is None:
                if st == 'blocked':
                    res['blocked'] = True
                continue
            read_any = True
            op_name = extract_operator_name(page) or company
            # ブランド近傍の店舗数（ブランド単位の数）
            n = extract_brand_window_count(page, brand)
            if n is not None:
                res.update(stores=n, route='C', evidence=link,
                           method='会社概要のブランド近傍表記',
                           operator={'name': op_name, 'brand_level': True})
                return res
            # グループ店舗一覧へのリンク（店名がバラバラでも全店数える）
            for glink in find_links(page, link, GROUP_LIST_WORDS,
                                    STORE_HREF_HINTS, cap=2):
                gp, gst = get(glink)
                if gp is None:
                    if gst == 'blocked':
                        res['blocked'] = True
                    continue
                read_any = True
                n, method = count_on_list_page(gp, glink)
                if n is not None:
                    res.update(
                        route='C', evidence=glink, method=method,
                        operator={'name': op_name,
                                  'key': _norm_key(op_name or company
                                                   or brand),
                                  'stores': n, 'evidence': glink,
                                  'job_only': is_job_page(glink, gp),
                                  'brand_level': False})
                    return res
            # 会社概要ページ自体に件数表記がある場合（項目数は使わない）
            n, _m = count_on_list_page(page, link, allow_items=False)
            if n is not None and any(w in clean(page) for w in
                                     ('店舗一覧', '運営店舗',
                                      'グループ店舗')):
                res.update(
                    route='C', evidence=link, method='会社概要の件数表記',
                    operator={'name': op_name,
                              'key': _norm_key(op_name or company or brand),
                              'stores': n, 'evidence': link,
                              'job_only': is_job_page(link, page),
                              'brand_level': False})
                return res
        if read_any:
            res['tried'].add('C')
    # --- ルートD: 検索で特定した店舗一覧ページ ---
    if 'D' not in routes_tried and brand_entry:
        list_url = (brand_entry.get('店舗一覧URL') or '').strip()
        if list_url:
            page, st = get(list_url)
            if page is None:
                if st == 'blocked':
                    # ブロック時は D を試行済みにしない（次回再試行）
                    res['blocked'] = True
            else:
                res['tried'].add('D')
                n, method = count_on_list_page(page, list_url)
                if n is not None:
                    res.update(stores=n, route='D', evidence=list_url,
                               method=method)
                    return res
        else:
            # 検索段は実行済みで一覧URLが無かった = D は試行済み
            res['tried'].add('D')
    return res


def judge_operator(op, row, operator_results, op_industries):
    """運営会社のグループ店舗一覧で数えた場合の、運営会社単位の判定。

    戻り値 (kind, note, stores, est, seg, key):
      kind: 'ok'（対象候補として書く）/ 'excluded'（除外）/
            'hold'（要確認: 業態混在 or 求人ページのみで裏取りなし）/
            'integrated'（同一運営会社の対象候補行に統合済み）
    operator_results（状態ファイルに保存される辞書）に既存結果があれば
    再利用し、無ければ今回の計数から判定して登録する。同一運営会社に
    複数ブランド/複数候補が紐づく場合は運営会社単位で1件に統合する
    （二重送信防止。送信リスト側の名寄せにも効く）。
    """
    stores = op['stores']
    op_key = op.get('key') or ''
    company_key = _norm_key(row.get('会社名') or '')
    for k in (op_key, company_key):
        if k and k in operator_results:
            prev = operator_results[k]
            _ok, est, seg, _r = judge(row.get('業態分類', ''),
                                      int(prev.get('stores') or stores))
            if prev.get('outcome') == 'ok':
                return ('integrated',
                        f"【統合】同一運営会社（{prev.get('name', '')}）の"
                        f"対象候補行に統合済み（二重送信・二重計上防止）。"
                        f"店舗数{prev.get('stores')}は運営会社単位で計数",
                        prev.get('stores'), est, seg, k)
            if prev.get('outcome') == 'hold':
                return ('hold', prev.get('reason', '要確認（運営会社）'),
                        prev.get('stores'), est, seg, k)
            return ('excluded',
                    f"同一運営会社（{prev.get('name', '')}）が除外判定済み: "
                    f"{prev.get('reason', '')}",
                    prev.get('stores'), est, seg, k)
    name = op.get('name') or (row.get('会社名') or '')
    key = op_key or company_key
    industries = set()
    for k in (key, company_key):
        industries |= op_industries.get(k, set())
    if not industries:
        industries = {row.get('業態分類', '')}
    if op.get('job_only'):
        reason = (f"要確認: 運営店舗一覧は求人ページでのみ確認"
                  f"（{op['evidence']}）。公式サイト/会社概要での裏取りが"
                  f"ないため判定を確定しない。店舗数{stores}は候補値")
        operator_results[key] = {'name': name, 'stores': stores,
                                 'outcome': 'hold', 'reason': reason,
                                 'evidence': op['evidence']}
        _ok, est, seg, _r = judge(row.get('業態分類', ''), stores)
        return 'hold', reason, stores, est, seg, key
    if len(industries) > 1:
        reason = (f"要確認（業態混在）: 運営会社が複数業態"
                  f"（{'・'.join(sorted(industries))}）を混在させており、"
                  f"運営会社単位の店舗数{stores}では業態別の1店舗平均"
                  f"年商が混ざるため自動判定しない")
        operator_results[key] = {'name': name, 'stores': stores,
                                 'outcome': 'hold', 'reason': reason,
                                 'evidence': op['evidence']}
        _ok, est, seg, _r = judge(row.get('業態分類', ''), stores)
        return 'hold', reason, stores, est, seg, key
    industry = next(iter(industries)) if industries else row.get('業態分類', '')
    ok, est, seg, reason = judge(industry, stores)
    if ok:
        operator_results[key] = {'name': name, 'stores': stores,
                                 'outcome': 'ok',
                                 'evidence': op['evidence']}
        return ('ok',
                f"運営会社単位で集計: {name}の運営店舗一覧 "
                f"{op['evidence']} で全{stores}店を確認"
                f"（店名が異なる店舗も含む）。同一運営会社の"
                f"他ブランド行は本行に統合する",
                stores, est, seg, key)
    operator_results[key] = {'name': name, 'stores': stores,
                             'outcome': 'excluded', 'reason': reason,
                             'evidence': op['evidence']}
    return ('excluded',
            f"{reason}（運営会社単位: {name} / {op['evidence']}）",
            stores, est, seg, key)


def _write_judged(rec, row, res, ws, total, operator_results,
                  op_industries):
    """店舗数が取れた行（ブランド単位・運営会社単位とも）を ok/ex へ
    書く。戻り値: 'ok' / 'ex' / None（店舗数が無く書かなかった）。
    要確認（hold）は ex ファイルへ 判定='要確認' で書く（終端扱いに
    なるが screen の対象には入らない）。"""
    op = res.get('operator')
    if op and not op.get('brand_level'):
        kind, note, o_stores, est, seg, _k = judge_operator(
            op, row, operator_results, op_industries)
        rec.update({'店舗数': o_stores, '推定年商万円': est,
                    'セグメントA/B': seg})
        if kind == 'ok':
            rec['判定'] = '対象候補'
            rec['備考'] = ((rec.get('備考') or '') + ' ' + note).strip()
            ws['ok'].writerow(rec)
            total['ok'] += 1
            return 'ok'
        rec['判定'] = '要確認' if kind == 'hold' else '除外'
        rec['備考'] = note
        ws['ex'].writerow(rec)
        total['ex'] += 1
        return 'ex'
    if res.get('stores') is None:
        return None
    stores = res['stores']
    ok, est, seg, reason = judge(row.get('業態分類', ''), stores)
    rec.update({'店舗数': stores, '推定年商万円': est, 'セグメントA/B': seg})
    note = (f"店舗数確認ルート{res['route']}: {res['evidence']}"
            f"（{res['method']}）で確認")
    if res.get('official_via', '').startswith('ルートD'):
        note += ' / 公式サイトはルートD（ブランド検索）で特定'
    if (res.get('operator') or {}).get('brand_level'):
        note += f" / 運営会社: {res['operator'].get('name', '')}"
    if ok:
        rec['判定'] = '対象候補'
        rec['備考'] = ((rec.get('備考') or '') + ' ' + note).strip()
        ws['ok'].writerow(rec)
        total['ok'] += 1
        return 'ok'
    rec['判定'] = '除外'
    rec['備考'] = reason + ' / ' + note
    ws['ex'].writerow(rec)
    total['ex'] += 1
    return 'ex'


def done_detail_urls(data_dir=None):
    """処理済み（終端）個別ページURLの集合 = 結果・除外のみ。
    取得不可（still_unknown）は終端に含めない。再試行は
    unknown_retry_counts と MAX_UNKNOWN_RETRIES で管理する
    （旧仕様は still_unknown 入りした時点で終端扱いとなり、抽出
    パターンを改善しても二度と当たらず凍結していた。2026-12-20）。
    シャード出力（store_count_result_shard*.csv 等）も含めるため、
    シャード実行の結果をメイン実行が二重処理しない（逆も同じ）。"""
    import glob as _glob
    data_dir = data_dir or HERE
    done = set()
    for pat in ('store_count_result*.csv', 'store_count_excluded*.csv'):
        for path in _glob.glob(os.path.join(data_dir, pat)):
            try:
                for r in csv.DictReader(open(path, encoding='utf-8-sig')):
                    u = (r.get('個別ページURL') or '').strip()
                    if u:
                        done.add(u)
            except OSError:
                pass
    return done


MAX_UNKNOWN_RETRIES = 3  # 取得不可の再試行上限。これに達したURLは終端


def unknown_retry_counts(data_dir=None):
    """取得不可（still_unknown）のURL別失敗回数を返す。
    正本は still_unknown*.csv の行数（失敗のたびに1行追記される）。
    store_count_state*.json の unknown_retries と突き合わせて大きい方を
    採る（状態ファイルが欠けてもCSVから復元でき、逆も同じ）。"""
    import glob as _glob
    import json as _json
    data_dir = data_dir or HERE
    counts = {}
    for path in _glob.glob(os.path.join(data_dir,
                                        'store_count_still_unknown*.csv')):
        try:
            for r in csv.DictReader(open(path, encoding='utf-8-sig')):
                u = (r.get('個別ページURL') or '').strip()
                if u:
                    counts[u] = counts.get(u, 0) + 1
        except OSError:
            pass
    for path in _glob.glob(os.path.join(data_dir, 'store_count_state*.json')):
        try:
            st = _json.load(open(path, encoding='utf-8'))
            for u, n in (st.get('unknown_retries') or {}).items():
                try:
                    counts[u] = max(counts.get(u, 0), int(n))
                except (TypeError, ValueError):
                    pass
        except (OSError, ValueError):
            pass
    return counts


def terminal_unknown_urls(data_dir=None):
    """再試行上限に達して終端になった取得不可URLの集合。"""
    return {u for u, n in unknown_retry_counts(data_dir).items()
            if n >= MAX_UNKNOWN_RETRIES}


def _save_store_state(path, offset=None, retries=None, routes=None,
                      operators=None, nourl=None):
    """store_count_state*.json を既存キーを保ったまま更新する。"""
    import json as _json
    st = {}
    try:
        st = _json.load(open(path, encoding='utf-8'))
        if not isinstance(st, dict):
            st = {}
    except Exception:
        st = {}
    if offset is not None:
        st['offset'] = offset
    if retries is not None:
        st['unknown_retries'] = retries
    if routes is not None:
        st['routes_tried'] = routes
    if operators is not None:
        st['operator_results'] = operators
    if nourl is not None:
        st['nourl_terminal'] = nourl
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from common import atomic_write_json as _awj
        _awj(path, st)
    except Exception:
        pass


def load_routes_tried(state_path):
    """URL → 試行済みルート集合（store_count_state*.json の routes_tried）。"""
    import json as _json
    try:
        st = _json.load(open(state_path, encoding='utf-8'))
        return {u: set(v) for u, v in (st.get('routes_tried') or {}).items()}
    except Exception:
        return {}


def load_operator_results(state_path):
    """運営会社単位の判定結果（同一運営会社の統合に使う）。"""
    import json as _json
    try:
        st = _json.load(open(state_path, encoding='utf-8'))
        r = st.get('operator_results')
        return r if isinstance(r, dict) else {}
    except Exception:
        return {}


def load_nourl_terminal(state_path):
    """URLなし行で終端になった (会社名|ブランド名) キーの集合。"""
    import json as _json
    try:
        st = _json.load(open(state_path, encoding='utf-8'))
        return set(st.get('nourl_terminal') or [])
    except Exception:
        return set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=100,
                    help='1回あたりの処理上限（流れ作業用。0=無制限）')
    ap.add_argument('--shard', type=int, default=0,
                    help='シャード番号（--shards と組で使う。URLハッシュ分割）')
    ap.add_argument('--shards', type=int, default=1,
                    help='シャード総数。2以上で出力を store_count_*_shard{i}.csv に分ける')
    args = ap.parse_args()
    limit = args.limit
    shard, shards = args.shard, max(1, args.shards)
    if not 0 <= shard < shards:
        print(f'!!! --shard は 0..{shards - 1} で指定してください !!!')
        sys.exit(1)
    _suffix = f'_shard{shard}' if shards > 1 else ''
    out_ok = os.path.join(HERE, f'store_count_result{_suffix}.csv')
    out_ex = os.path.join(HERE, f'store_count_excluded{_suffix}.csv')
    out_unk = os.path.join(HERE, f'store_count_still_unknown{_suffix}.csv')
    if not os.path.exists(IN):
        print(f'!!! {IN} がありません。先に収穫（harvest_fixed.py）を実行してください !!!')
        sys.exit(1)
    _all_rows = list(csv.DictReader(open(IN, encoding='utf-8-sig')))
    rows = [r for r in _all_rows
            if (r.get('個別ページURL') or '').startswith('http')]
    nourl_rows = [r for r in _all_rows
                  if not (r.get('個別ページURL') or '').startswith('http')]
    if not rows and not nourl_rows:
        print('!!! 対象行がありません。旧形式のunknownファイルの可能性があります。'
              '収穫を再実行してください !!!')
        sys.exit(1)
    # 運営会社単位の業態混在判定用: 会社名（正規化）→ 業態（正規化）集合。
    # 既存データは会社名とブランド名を両方保持しているのでそれを使う。
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pipeline as _pl_op
    op_industries = {}
    for _r in _all_rows:
        _k = _norm_key(_r.get('会社名') or '')
        if _k:
            op_industries.setdefault(_k, set()).add(
                _pl_op.normalize_industry(_r.get('業態分類')))
    done = done_detail_urls()
    # 取得不可は終端にせず、失敗回数が上限未満なら再試行対象に戻す
    retries = unknown_retry_counts()
    terminal = terminal_unknown_urls()
    _state_path = os.path.join(HERE, f'store_count_state{_suffix}.json')
    routes_map = load_routes_tried(_state_path)
    operator_results = load_operator_results(_state_path)
    nourl_terminal = load_nourl_terminal(_state_path)
    brand_results = load_brand_search_results()
    # 全ルート（B・C・D）試行済みも終端に含める: 同じページの再読を
    # 繰り返さず、別ルートが出尽くしたら確定させる（2026-12-21）
    _routes_done = {u for u, rt in routes_map.items()
                    if {'B', 'C', 'D'} <= set(rt)}
    terminal = terminal | _routes_done
    # URLなし行の処理済みキー（結果/除外に出力済みの会社名+ブランド名）
    nourl_done_keys = set()
    import glob as _glob_sc
    for _pat in ('store_count_result*.csv', 'store_count_excluded*.csv'):
        for _path in _glob_sc.glob(os.path.join(HERE, _pat)):
            try:
                for _r in csv.DictReader(open(_path, encoding='utf-8-sig')):
                    nourl_done_keys.add(brand_result_key(_r))
            except OSError:
                pass
    fields = ['会社名','ブランド名','業態分類','店舗数','推定年商万円','セグメントA/B',
              '公式サイトURL','判定','備考','出典','個別ページURL']
    fhs, ws = {}, {}
    for key, path in (('ok', out_ok), ('ex', out_ex), ('unk', out_unk)):
        fhs[key] = open(path, 'a', newline='', encoding='utf-8-sig')
        ws[key] = csv.DictWriter(fhs[key], fieldnames=fields, extrasaction='ignore')
        if os.path.getsize(path) == 0:
            ws[key].writeheader()
    total = {'ok': 0, 'ex': 0, 'unk': 0}
    tried = got = 0
    todo_all = [r for r in rows if r['個別ページURL'] not in done
                and r['個別ページURL'] not in terminal]
    if shards > 1:
        _before = len(todo_all)
        todo_all = [r for r in todo_all
                    if shard_of(r['個別ページURL'], shards) == shard]
        print(f'シャード {shard}/{shards}: 担当{_before}件中{len(todo_all)}件',
              flush=True)
    try:
        import json as _json
        _offset = int(_json.load(open(_state_path, encoding='utf-8')).get('offset', 0))
    except Exception:
        _offset = 0
    if todo_all and _offset:
        _offset %= len(todo_all)
        todo_all = todo_all[_offset:] + todo_all[:_offset]
    if limit > 0:
        # 業界枠均等固定＋占有50%上限。食べログ不明束は最後尾
        # （店舗数・会社名が取れる形になるまで枠を食わせない）
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import pipeline as _pl
        todo_all = sorted(todo_all, key=lambda r: (
            1 if '食べログ' in (r.get('出典') or '') else 0,
            1 if (r.get('出典') or '') in _pl.deferred_sources(HERE) else 0))
        todo, _alloc = _pl.balance_by_industry(
            todo_all, limit,
            lambda r: _pl.normalize_industry(r.get('業態分類')))
        print(f'業界配分: {_alloc}', flush=True)
    else:
        todo = todo_all
    print(f'店舗数確認: 残り{len(todo_all)}件中 今回{len(todo)}件'
          f'（処理済みスキップ{len(rows)-len(todo_all)}件'
          + (f'・取得不可の再試行上限到達で終端{len(terminal)}件'
             if terminal else '')
          + '）', flush=True)
    net_errors = 0
    # 個別ページ取得を並列化（逐次+sleep1.5が律速だった）。
    # wifi断中はキャッシュ済みだけが成功する。成功分を先に処理し、
    # 接続エラー分は確定させず残す（先頭の未キャッシュ束で後続の
    # キャッシュ済みが飢餓しないようにする）。進捗があればコード0で
    # 次周へ、進捗ゼロで接続エラーだけならコード3で待機する。
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=store_workers()) as _ex:
        _fetched = list(_ex.map(lambda r: fetch(
            r['個別ページURL'],
            meta={'source': r.get('出典', ''), 'industry': r.get('業態分類', ''),
                  'company': r.get('会社名', ''), 'brand': r.get('ブランド名', ''),
                  'kind': '個別ページ'}), todo))
    _order = sorted(range(len(todo)),
                    key=lambda i: 1 if (_fetched[i][1] or _fetched[i][2] in (403, 429, 503)
                                        or _fetched[i][2] >= 500) else 0)
    for i in _order:
        r = todo[i]
        i += 1
        url = r['個別ページURL']
        page, net_err, http_code = _fetched[i - 1]
        if http_code in (403, 429, 503) or http_code >= 500:
            # 一時ブロック・サーバー障害。取得不可で確定させず次回再試行
            net_errors += 1
            print(f'  HTTP {http_code} のため確定させず再試行対象（累計{net_errors}）', flush=True)
            continue
        if net_err:
            # ネット断/キャッシュなしの行は「取得不可」で確定させない
            net_errors += 1
            continue
        tried += 1
        rec = dict(r)
        # 多段ルート（A→B→C→D）で店舗数を探す。再試行時は前回までに
        # 試したルートを飛ばし、未試行ルートから試す。
        res = resolve_stores(
            r, page, url, fetch,
            brand_entry=brand_results.get(brand_result_key(r)),
            routes_tried=routes_map.get(url, set()))
        if res['official'] and not rec.get('公式サイトURL'):
            rec['公式サイトURL'] = res['official']
        if res['tried']:
            routes_map.setdefault(url, set()).update(res['tried'])
        written = _write_judged(rec, r, res, ws, total,
                                operator_results, op_industries)
        if written is not None:
            got += 1
        else:
            rec['判定'] = '店舗数取得不可'
            retries[url] = retries.get(url, 0) + 1
            _tried_routes = ''.join(sorted(routes_map.get(url, set())))
            rec['備考'] = ((rec.get('備考') or '')
                           + f' 取得不可{retries[url]}回目'
                             f'（上限{MAX_UNKNOWN_RETRIES}回）'
                             f' 試行済みルート: A'
                             + (f'/{_tried_routes}' if _tried_routes else '')
                           ).strip()
            ws['unk'].writerow(rec); total['unk'] += 1
        for fh in fhs.values():
            fh.flush()
        if i % 20 == 0 or i == len(todo):
            print(f'  [{i}/{len(todo)}] 対象{total["ok"]} / 除外{total["ex"]} / '
                  f'取得不可{total["unk"]}（店舗数取得率 {got}/{tried}）', flush=True)
        if tried == 20 and got == 0:
            print('!!! 最初の20件で店舗数が1件も取れません。ページ構造変化かブロックの可能性。'
                  'この周は止めて次段へ進みます（次周は次の20件から） !!!', flush=True)
            _save_store_state(
                _state_path, offset=_offset + 20, retries=retries,
                routes={u: sorted(v) for u, v in routes_map.items()},
                operators=operator_results,
                nourl=sorted(nourl_terminal))
            for fh in fhs.values():
                fh.close()
            sys.exit(3)
    # --- URLなし行（ルートB/C/D専用） ---
    # 個別ページURLが無い行は従来この段で処理できず受け皿が無かった。
    # brand_search 段の結果（公式サイトURL/店舗一覧URL）がある行だけ、
    # 公式サイト起点で店舗数を確認する。結果が無い行は検索段の処理
    # 待ちとして残す（終端にしない）。シャード実行時はURL行専用とし、
    # URLなし行は非シャード実行（daemon の通常サイクル）が担う。
    if shards <= 1 and nourl_rows:
        _n_done = 0
        for r in nourl_rows:
            if _n_done >= 50:
                break
            _key = brand_result_key(r)
            _tkey = f'{_key[0]}|{_key[1]}'
            if _tkey in nourl_terminal or _key in nourl_done_keys:
                continue
            entry = brand_results.get(_key)
            if not entry:
                continue  # 検索段の結果待ち（終端にしない）
            _n_done += 1
            res = resolve_stores(r, '', '', fetch, brand_entry=entry,
                                 routes_tried=set())
            rec = dict(r)
            if res['official'] and not rec.get('公式サイトURL'):
                rec['公式サイトURL'] = res['official']
            written = _write_judged(rec, r, res, ws, total,
                                    operator_results, op_industries)
            if written is not None:
                nourl_terminal.add(_tkey)
            elif res['blocked'] or res['budget_out']:
                pass  # 次回再試行（終端にしない）
            else:
                rec['判定'] = '店舗数取得不可'
                rec['備考'] = ((rec.get('備考') or '')
                               + ' URLなし行: ルートB/C/Dで取得不可'
                                 '（公式/運営会社ページで確認できず）'
                               ).strip()
                ws['unk'].writerow(rec)
                total['unk'] += 1
                nourl_terminal.add(_tkey)
            for fh in fhs.values():
                fh.flush()
        if _n_done:
            print(f'URLなし行: { _n_done}件をルートB/C/Dで処理', flush=True)
    for fh in fhs.values():
        fh.close()
    _save_store_state(
        _state_path, retries=retries,
        routes={u: sorted(v) for u, v in routes_map.items()},
        operators=operator_results, nourl=sorted(nourl_terminal))
    rest = len(todo_all) - len(todo)
    print(f'この周完了。対象候補{total["ok"]}件 / 除外{total["ex"]}件 / 取得不可{total["unk"]}件。'
          + (f'残り{rest}件は次の周で続きから処理します。' if rest else '全件処理済み。'))
    if net_errors:
        print(f'接続エラー/キャッシュなし{net_errors}件は確定させず残しました'
              '（wifi復旧後の先読みで埋まります）。', flush=True)
        if tried == 0:
            print('!!! 進捗ゼロで接続エラーのみ。ネット断とみなしてコード3で待機します !!!',
                  flush=True)
            sys.exit(3)

if __name__ == '__main__':
    main()
