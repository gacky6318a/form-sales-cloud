# -*- coding: utf-8 -*-
"""ブランド名検索フォールバック（PC側実行）v2。

プラットフォーム（個別ページ）に公式URLの記載がない候補について、
ブランド名＋「公式サイト」でBing検索し、公式HP候補を特定する。

v1の実測（2026-12-15）: 285件検索し247件「公式特定」したが、辞書・メディア・
無関係サイトへの誤特定が大半だった（甘太郎→minkabu.jp、うっとり→kotobank.jp、
卵と私→xvideos.com 等）。誤特定先のフォームに送るのは致命的なので、
v2では「特定できなければ落とす」を原則に、採用条件を厳しくした:
- 除外ドメインを大幅拡張（辞書/メディア/官公庁/大学/金融/求人/地図/通販/
  動画/SNS/ポータル/海外TLD等）。実測ログの誤特定ドメインは全て除外対象
- タイトル一致必須: 検索結果タイトルにブランド名（正規化後）が含まれる
  候補だけを公式候補とする。含まれなければ採用しない
- 順位上限: 公式サイトは「公式サイト」クエリで上位に来るはずなので
  6位以下は採用しない（実測の誤特定は下位順位にも多かった）
- キャッシュにバージョンを持たせ、旧バージョン（v1）の誤特定は
  無効化して再検索対象に戻す

- CAPTCHA / 429 / 403 を検知したら SearchBlocked を投げる（呼び出し側でfail-fast）
- 検索結果0件は status='zero' で返し、連続したら呼び出し側で止める
"""
import base64, html, json, os, re, ssl, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from datetime import datetime

CACHE_VERSION = 4  # v4: キャッシュキーを会社名+ブランド名の組に（同名別会社の衝突防止）
MAX_RANK = 5  # これより下位の検索結果は公式として採用しない

# 公式ではないドメイン断片（部分一致）
EXCLUDE_HOST_PARTS = [
    # 飲食・美容・予約ポータル
    'tabelog', 'hotpepper', 'gnavi', 'retty', 'ekiten', 'jalan', 'ikyu',
    'ozmall', 'tripadvisor', 'yelp', 'foursquare', 'retown', 'beauty-park',
    'minimodel', 'epark', 'booking.com', 'agoda', 'expedia', 'owst.jp',
    'ramendb', 'supleks', 'coinplus', 'tabiiro', 'ginza.jp',
    'tokyoeki-1bangai', 'hibiya.tokyo-midtown', 'numazukanko',
    # 地図・電話帳・住所系
    'mapion', 'navitime', 'mapfan', 'its-mo', 'google.', 'goo.ne.jp',
    'itp.ne.jp', 'townpage', 'chizumaru', 'postaljp', 'japanpost',
    'carsensor', 'rental-car', 'city.', '.pref.',
    # SNS・ブログ・動画・配信
    'facebook', 'instagram', 'twitter', 'x.com', 'youtube', 'tiktok',
    'line.me', 'pinterest', 'linkedin', 'ameblo', 'hatena', 'note.com',
    'fc2', 'livedoor', 'seesaa', 'wordpress.com', 'blogspot', 'booth.pm',
    'xvideos', 'unext', 'dmm.com', 'imdb', 'zhihu', 'baidu',
    'hypixel', 'kamigame', 'umamusume', '1kuji',
    # 百科・辞書・Q&A・まとめ・歌詞・レシピ
    'wikipedia', 'wikimedia', 'chiebukuro', 'oshiete', 'togetter',
    'matome', '5ch', '2ch', 'girlschannel', 'bakusai',
    'kotobank', 'jitenon', 'weblio', 'namedic', 'zukan-bouz',
    'uta-net', 'utaten', 'cookpad', 'kurashiru', 'hananokotoba',
    'yachozukan', 'jpnculture', 'image-search', 'gigafile',
    'fmworld', 'benricho', 'birdfan', 'castle-journey',
    # メディア・ニュース・雑誌・株式情報
    'minkabu', 'precious.jp', 'asahi.com', 'yomiuri', 'mainichi',
    'nikkei', 'sankei', 'impress', 'itmedia', 'toyokeizai', 'diamond.jp',
    'president.jp', 'bunshun', 'news.', '1242.com', 'msn.com',
    'lanscope', 'whitescorpion', 'mamastar', 'creatorfans',
    'mommy-movie', 'tabilapin', 'medicalonline', 'sapientica',
    '60millions', 'twdesk', 'starwalk', 'navycoffeeroaster',
    'pc-evidence', 'bisyoku-fukui', 'souda-kyoto', 'jo-sys',
    'gate02', 'kyoukaikenpo', 'tobutoptours', 'kagakucook',
    'shinrin-ringyou', 'tokyo-zoo', 'kaggle', 'sonymusic',
    # 金融機関・大手メーカー等（ブランド名の同名衝突で誤特定しやすい）
    'smbc', 'mizuho', 'mufg', 'resona', 'shigagin', 'chugin',
    'bank.', 'docomo', 'kikkoman', 'meiji.co.jp', 'housefoods',
    'keycoffee', 'kirin.co.jp', 'otsuka-shokai', 'sumitomo-rd',
    'fujii-denko', 'deere.com', 'mos.jp', 'pizzahut', 'skylark',
    'tanaka.co.jp', 'visvim', 'ninas-paris', 'ameensoven',
    'jtb-forum', 'hotmail', 'who.int',
    # 求人
    'indeed', 'rikunabi', 'mynavi', 'doda', 'en-gage', 'engage',
    'townwork', 'baitoru', 'hatalike', 'kyujin', 'recruit',
    'wantedly', 'green-japan', 'type.jp', 'stanby', '求人',
    # 通販・価格比較・フリマ
    'amazon', 'rakuten', 'yahoo', 'kakaku', 'mercari', 'shopping',
    'paypay', 'auctions', 'monotaro',
    # 検索エンジン・大手プラットフォーム・翻訳・学習
    'bing.com', 'microsoft', 'apple.com', 'play.google', 'apps.apple',
    'qiita', 'zenn.dev', 'github', 'papago', 'eikaiwa',
]
# ドメイン末尾で除外（官公庁・自治体・大学・学校・協会等）
EXCLUDE_HOST_SUFFIXES = [
    '.go.jp', '.lg.jp', '.ac.jp', '.ed.jp', '.or.jp', '.ad.jp', '.gr.jp',
]
# サブドメインで除外（認証・ヘルプ等の公式トップではないページ）
EXCLUDE_SUBDOMAIN_PREFIXES = ['auth.', 'help.', 'support.', 'login.', 'mypage.']
# 許可するTLD（海外ccTLDや珍しいTLDは誤特定の温床なので落とす）
ALLOWED_TLDS = {'jp', 'com', 'net', 'org', 'info', 'biz'}
# タイトルで除外する語（辞書・メディア・集約ページ）
EXCLUDE_TITLE_WORDS = [
    'まとめ', '口コミ・評判', '評判・口コミ', 'クチコミサイト', '口コミ',
    '辞書', '意味', '読み方', '株価', '決算', '歌詞', 'レシピ',
    'ランキング', '求人', '採用サイト', 'ニュース', 'Wikipedia',
]
# ブランド名の部分一致で単独採用しない一般語
GENERIC_TOKENS = {
    'カフェ', 'レストラン', '居酒屋', 'ラーメン', '寿司', 'すし', '焼肉',
    '食堂', '酒場', 'バー', 'bar', 'cafe', 'キッチン', 'ダイニング',
    'クリーニング', 'ランドリー', 'コインランドリー', '塾', '学院',
    '公式', '店舗', '本店', 'グループ', 'ホールディングス',
}

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
      'Accept-Language': 'ja-JP,ja;q=0.9'}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE

ALGO_RE = re.compile(r'<li[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>(.*?)</li>', re.I | re.S)
H2A_RE = re.compile(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r'<[^>]+>')
BLOCK_MARKERS = ['captcha', 'verify you are human', 'unusual traffic',
                 'ロボットではない', '異常なトラフィック', 'are you a robot']


class SearchBlocked(Exception):
    """CAPTCHA/429/403 等、検索がブロックされた疑い。"""


def normalize(text):
    """NFKC・小文字化・空白と記号除去。タイトル一致判定用。"""
    s = unicodedata.normalize('NFKC', text or '').lower()
    s = re.sub(r'[\s　・\-_~〜!！?？.,。、:：;；/／\\|｜()（）\[\]【】「」『』"\'’“”&＆+＋*＊#＃@＠]', '', s)
    return s


def brand_display(brand):
    """検索クエリ用のブランド名。店舗数等の括弧書きを除く（例: 開倫塾（42）→開倫塾）。"""
    s = re.sub(r'[（(][^）)]*[）)]', '', brand or '').strip()
    return s or (brand or '').strip()


def brand_variants(brand):
    """タイトル一致に使うブランド名の正規化バリアント一覧。

    全体名を基本とし、空白・中点で区切られた部分（3文字以上・一般語でない）
    も許容する（例: 大阪新世界串カツ いっとく → いっとく）。
    """
    disp = brand_display(brand)
    variants = []
    whole = normalize(disp)
    if whole:
        variants.append(whole)
    for tok in re.split(r'[\s　・/／]+', disp):
        n = normalize(tok)
        if len(n) >= 3 and n not in GENERIC_TOKENS and n not in variants:
            variants.append(n)
    return variants


def title_matches_brand(title, brand):
    """タイトルにブランド名（正規化後）が含まれるか。"""
    t = normalize(title)
    if not t:
        return False
    return any(v and v in t for v in brand_variants(brand))


def _decode_bing_redirect(href):
    """Bingのリダイレクトリンク (bing.com/ck/a?...&u=a1<base64>) を実URLに戻す。"""
    if 'bing.com/ck/' not in href:
        return href
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
    u = (qs.get('u') or [''])[0]
    if u.startswith('a1'):
        raw = u[2:]
        raw += '=' * (-len(raw) % 4)
        try:
            return base64.urlsafe_b64decode(raw).decode('utf-8', 'ignore')
        except Exception:
            return href
    return href


def parse_bing(page):
    """Bing検索結果HTMLから [{rank, url, domain, title}] を順位順に返す。"""
    results = []
    for block in ALGO_RE.findall(page):
        m = H2A_RE.search(block)
        if not m:
            continue
        url = _decode_bing_redirect(html.unescape(m.group(1)).strip())
        if not url.startswith('http'):
            continue
        title = html.unescape(TAG_RE.sub('', m.group(2))).strip()
        domain = urllib.parse.urlparse(url).netloc.lower()
        snippet = html.unescape(TAG_RE.sub(' ', block)).strip()
        results.append(dict(rank=len(results) + 1, url=url, domain=domain, title=title,
                            snippet=snippet))
    return results


def is_excluded(result):
    host = (result.get('domain', '') or '').lower()
    if not host:
        return True
    if any(p in host for p in EXCLUDE_HOST_PARTS):
        return True
    if any(host.endswith(s) for s in EXCLUDE_HOST_SUFFIXES):
        return True
    if any(host.startswith(p) for p in EXCLUDE_SUBDOMAIN_PREFIXES):
        return True
    tld = host.rsplit('.', 1)[-1]
    if tld not in ALLOWED_TLDS:
        return True
    title = result.get('title', '')
    return any(w in title for w in EXCLUDE_TITLE_WORDS)


def pick_official(results, brand):
    """公式候補を返す。条件を満たさなければ None（誤特定より未特定）。

    採用条件: 除外ドメインでない / 順位が MAX_RANK 以内 /
    タイトルにブランド名が含まれる。
    タイトルに「公式」を含む候補を優先し、なければ最上位の一致候補。
    """
    cands = [r for r in results
             if r.get('rank', 99) <= MAX_RANK
             and not is_excluded(r)
             and title_matches_brand(r.get('title', ''), brand)]
    if not cands:
        return None
    for r in cands:
        if '公式' in r.get('title', ''):
            return r
    return cands[0]


OPERATOR_WORDS = ['会社概要', '運営会社', '企業情報', '会社案内', '事業内容', 'ブランド']

def pick_operator_candidates(results, brand):
    """運営会社候補: 除外でなく順位上限内、タイトル/スニペットにブランド名。
    会社概要・運営会社等の語を含むものを優先。最大3件。"""
    cands = [r for r in results
             if r.get('rank', 99) <= MAX_RANK
             and not is_excluded(r)
             and (title_matches_brand(r.get('title', ''), brand)
                  or title_matches_brand(r.get('snippet', ''), brand))]
    cands.sort(key=lambda r: (0 if any(w in (r.get('title','') + r.get('snippet',''))
                                       for w in OPERATOR_WORDS) else 1,
                              r.get('rank', 99)))
    return cands[:3]

def verify_operator_page(page_text, brand):
    """ページ本文でブランド保有を確認: ブランド名＋会社概要系の語が両方あること。"""
    t = normalize(page_text)
    if not t:
        return False
    if not any(v and v in t for v in brand_variants(brand)):
        return False
    return any(normalize(w) in t for w in OPERATOR_WORDS)

def fetch_page_text(url):
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import page_cache
    page, _code = page_cache.fetch_cached(url, timeout=6)
    return html.unescape(TAG_RE.sub(' ', page))

def fetch_bing(query):
    """Bing検索HTMLを取得する。ブロック時は SearchBlocked。
    検索はネット必須段。オフライン指定時は取得を試みず待機扱いにする。"""
    import os as _os
    if _os.environ.get('FORM_SALES_OFFLINE') == '1':
        raise SearchBlocked('接続エラー: オフライン指定（検索はwifi復旧後に再開）')
    url = 'https://www.bing.com/search?q=' + urllib.parse.quote(query) + '&setlang=ja&cc=JP'
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=6, context=CTX) as resp:
            page = resp.read(3_000_000).decode(
                resp.headers.get_content_charset() or 'utf-8', 'ignore')
    except urllib.error.HTTPError as e:
        if e.code in (403, 429, 503):
            raise SearchBlocked(f'HTTP {e.code}')
        raise
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        # wifi断等の接続エラー。異常終了(コード1)で長時間クールダウンに
        # 入らないよう、ブロックと同じ扱いにして呼び出し側でコード3にする
        raise SearchBlocked(f'接続エラー: {e}')
    low = page.lower()
    if any(m in low for m in BLOCK_MARKERS):
        raise SearchBlocked('CAPTCHA/ブロック画面を検知')
    return page


class BrandSearcher:
    """キャッシュ付きブランド名検索。cache_path は data/brand_search_cache.json 等。

    キャッシュにはバージョンを持たせ、旧バージョンの記録は無効として
    再検索する（v1の誤特定をそのまま使わないため）。
    """

    def __init__(self, cache_path, fetcher=None, sleep_range=(0.05, 0.2), page_fetcher=None):
        self.cache_path = cache_path
        self.fetcher = fetcher or fetch_bing
        self.page_fetcher = page_fetcher or fetch_page_text
        self.sleep_range = sleep_range
        self.cache = {}
        self._lock = threading.Lock()
        if os.path.exists(cache_path):
            try:
                self.cache = json.load(open(cache_path, encoding='utf-8'))
            except Exception:
                self.cache = {}

    def _save(self):
        from common import atomic_write_json
        with self._lock:
            atomic_write_json(self.cache_path, dict(self.cache))

    @staticmethod
    def cache_key(brand, company=''):
        # 同名ブランドでも運営会社が違えば別物。会社名なしはブランド名のみ。
        b = normalize(brand_display(brand))
        c = normalize(company)
        return f'{c}|{b}' if c else b

    def cached(self, brand, company=''):
        hit = self.cache.get(self.cache_key(brand, company))
        if hit is None and not company:
            hit = self.cache.get(brand)  # 旧形式（ブランド名キー）は会社名なしの場合のみ流用
        if hit and hit.get('v') == CACHE_VERSION:
            return dict(hit, cached=True)
        # v2/v3で公式特定済みの分は有効（再検索しない）。未特定とv1は再検索対象。
        if hit and hit.get('v') in (2, 3) and hit.get('status') == 'found':
            return dict(hit, cached=True, via=hit.get('via') or 'ブランド公式')
        return None

    def search(self, brand, company=''):
        """{status: found|not_found|zero, url, rank, domain, title, cached} を返す。
        ブロック時は SearchBlocked（キャッシュには残さない）。"""
        hit = self.cached(brand, company)
        if hit:
            return hit
        query = f'{brand_display(brand)} 公式サイト'
        page = self._fetch(query)  # SearchBlocked はそのまま伝播
        results = parse_bing(page)
        if not results:
            # 結果0件はブロックの可能性もあるのでキャッシュしない（再試行可）
            return dict(status='zero', url='', rank='', domain='', title='',
                        v=CACHE_VERSION, cached=False)
        pick = pick_official(results, brand)
        if pick:
            rec = dict(status='found', url=pick['url'], rank=pick['rank'],
                       domain=pick['domain'], title=pick['title'])
        else:
            rec = dict(status='not_found', url='', rank='', domain='', title='')
        rec.update(v=CACHE_VERSION, query=query, brand=brand, company=company,
                   searched_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
        with self._lock:
            self.cache[self.cache_key(brand, company)] = rec
        self._save()
        if self.sleep_range:
            import random
            time.sleep(random.uniform(*self.sleep_range))
        return dict(rec, cached=False)

    def _fetch(self, query):
        try:
            return self.fetcher(query)
        except SearchBlocked:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise SearchBlocked(f'接続エラー: {e}')

    def _search_query(self, query, match_name):
        """1クエリ検索して pick_official。戻り値 (pick|None, results)。"""
        page = self._fetch(query)
        results = parse_bing(page)
        return pick_official(results, match_name), results

    def search_with_operator(self, brand, company=''):
        """ブランド公式→会社名公式→ブランド名＋運営会社/会社概要 の順に特定。

        運営会社経路は、候補ページ本文でブランド保有（ブランド名＋会社概要系）
        が確認できた場合のみ、その会社の公式サイト（ドメインのトップ）を採用。
        確認できなければ未特定で落とす。ブロック時は SearchBlocked。
        """
        hit = self.cached(brand, company)
        if hit:
            return hit
        brand_q = brand_display(brand)
        queries = []
        pick, results = self._search_query(f'{brand_q} 公式サイト', brand)
        queries.append(f'{brand_q} 公式サイト')
        via = 'ブランド公式'
        if not pick and company and normalize(company) != normalize(brand):
            pick, _ = self._search_query(f'{brand_display(company)} 公式サイト', company)
            queries.append(f'{brand_display(company)} 公式サイト')
            via = '会社名検索'
        zero = not results
        if not pick:
            for suffix in ('運営会社', '会社概要'):
                q = f'{brand_q} {suffix}'
                queries.append(q)
                page = self._fetch(q)
                oresults = parse_bing(page)
                if oresults:
                    zero = False
                for cand in pick_operator_candidates(oresults, brand):
                    try:
                        text = self.page_fetcher(cand['url'])
                    except Exception:
                        continue
                    if verify_operator_page(text, brand):
                        root = f"{urllib.parse.urlparse(cand['url']).scheme}://{cand['domain']}/"
                        pick = dict(url=root, rank=cand['rank'], domain=cand['domain'],
                                    title=cand['title'])
                        via = '運営会社経由'
                        break
                if pick:
                    break
        if not pick and zero:
            return dict(status='zero', url='', rank='', domain='', title='',
                        v=CACHE_VERSION, cached=False)
        if pick:
            rec = dict(status='found', url=pick['url'], rank=pick['rank'],
                       domain=pick['domain'], title=pick['title'], via=via)
        else:
            rec = dict(status='not_found', url='', rank='', domain='', title='', via='')
        rec.update(v=CACHE_VERSION, query=' / '.join(queries), brand=brand, company=company,
                   searched_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
        with self._lock:
            self.cache[self.cache_key(brand, company)] = rec
        self._save()
        if self.sleep_range:
            import random
            time.sleep(random.uniform(*self.sleep_range))
        return dict(rec, cached=False)

    def search_store_list_page(self, brand, company=''):
        """「ブランド名＋店舗一覧」で公式の店舗一覧ページを直接探す
        （2026-12-21、store_count ルートD用）。採用条件は pick_official と
        同じ厳格さ（順位上限・除外ドメイン・タイトル一致）に、タイトル
        かURLに店舗一覧系の語があることを加える。店舗数は数えない
        （数えるのは store_count 側。ここはURLの特定だけ）。
        戻り値: dict(status, url, rank, domain, title) / 結果0件は zero。
        ブロック時は SearchBlocked。"""
        query = f'{brand_display(brand)} 店舗一覧'
        page = self._fetch(query)  # SearchBlocked はそのまま伝播
        results = parse_bing(page)
        if not results:
            return dict(status='zero', url='', rank='', domain='', title='')
        pick = pick_store_list_page(results, brand)
        if not pick:
            return dict(status='not_found', url='', rank='', domain='',
                        title='')
        return dict(status='found', url=pick['url'], rank=pick['rank'],
                    domain=pick['domain'], title=pick['title'])


STORE_LIST_WORDS = ('店舗一覧', '店舗情報', '店舗検索', '取扱店舗', 'ショップ',
                    'shop', 'store', 'tenpo')


def pick_store_list_page(results, brand):
    """店舗一覧ページ候補を返す。条件を満たさなければ None。

    採用条件: 除外ドメインでない / 順位が MAX_RANK 以内 / タイトルに
    ブランド名が含まれる / タイトルかURLに店舗一覧系の語がある。
    ポータルの店舗一覧（食べログ等）は除外ドメインで落ちる。
    """
    for r in results:
        if r.get('rank', 99) > MAX_RANK or is_excluded(r):
            continue
        if not title_matches_brand(r.get('title', ''), brand):
            continue
        hay = (r.get('title', '') + ' ' + r.get('url', '')).lower()
        if any(w.lower() in hay for w in STORE_LIST_WORDS):
            return r
    return None


# ----------------------------------------------------------------------
# daemon の段としての入口（2026-12-21）
#
# harvest_unknown.csv の「公式サイトURLが空」の行について、公式サイトと
# 店舗一覧ページを検索で特定し、data/brand_search_result.csv に残す。
# store_count はこの結果をルートD（検索フォールバック）として使う。
# 既に結果ファイルにある（会社名, ブランド名）は再処理しない。
# SearchBlocked（CAPTCHA/429/403/接続エラー）が出たら、その時点で
# 書き込みを確定して終了コード3で終わる（daemon 側はネット断として
# 短いクールダウンで再試行する）。検索結果0件が3回続いた場合も同じ。
# ----------------------------------------------------------------------

RESULT_FIELDS = ['会社名', 'ブランド名', '業態分類', '公式サイトURL',
                 '店舗一覧URL', '取得元', 'status', '検索日時', '出典',
                 '個別ページURL']


def _result_key(company, brand):
    return (normalize(company or ''), normalize(brand or company or ''))


def load_result_keys(path):
    import csv as _csv
    keys = set()
    if os.path.exists(path):
        try:
            for r in _csv.DictReader(open(path, encoding='utf-8-sig')):
                keys.add(_result_key(r.get('会社名'), r.get('ブランド名')))
        except OSError:
            pass
    return keys


# 検索結果0件の再試行上限（2026-12-22 ユーザー決定）: 上限まで
# 0件が続く会社は「到達手段なし」（HPが無い規模感）として行列から外す。
ZERO_RETRY_CAP = 3


def _zero_key(company, brand):
    return '|'.join(_result_key(company, brand))


def load_zero_counts(path):
    try:
        data = json.load(open(path, encoding='utf-8'))
        return {k: int(v) for k, v in data.items()}
    except Exception:
        return {}


def save_zero_counts(path, counts):
    try:
        from common import atomic_write_json
        atomic_write_json(path, counts)
    except Exception:
        pass


def prioritize(targets):
    """特定の優先順位: 店舗数が多い順（不明は最後）。"""
    def _stores(r):
        try:
            return int(float(r.get('店舗数') or -1))
        except (TypeError, ValueError):
            return -1
    return sorted(targets, key=lambda r: -_stores(r))


def main(argv=None):
    import argparse
    import csv as _csv
    import sys as _sys
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=60,
                    help='1回あたりの処理上限（流れ作業用。0=無制限）')
    ap.add_argument('--max-seconds', type=int, default=0,
                    help='この秒数を超えたら残りを次回に回して終了（0=無制限）')
    args = ap.parse_args(argv)
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..',
                        'data')
    in_path = os.path.join(here, 'harvest_unknown.csv')
    out_path = os.path.join(here, 'brand_search_result.csv')
    if not os.path.exists(in_path):
        print(f'!!! {in_path} がありません。先に収穫（harvest）を'
              '実行してください !!!', flush=True)
        return 1
    rows = list(_csv.DictReader(open(in_path, encoding='utf-8-sig')))
    done_keys = load_result_keys(out_path)
    targets = []
    for r in rows:
        if (r.get('公式サイトURL') or '').strip():
            continue  # 公式特定済みは検索段の対象外
        brand = (r.get('ブランド名') or r.get('会社名') or '').strip()
        if not brand:
            continue
        if _result_key(r.get('会社名'), r.get('ブランド名')) in done_keys:
            continue
        targets.append(r)
    # 優先順位（2026-12-22 ユーザー決定）: 店舗数が多い会社から特定する。
    # HPが無い規模感の会社は後回し。特定失敗が続く会社は到達手段なし
    # として行列から外す（下の zero 上限）。
    targets = prioritize(targets)
    if args.limit > 0:
        targets = targets[:args.limit]
    print(f'ブランド検索: 公式URL未特定{len(targets)}件を処理します'
          '（店舗数の多い順）', flush=True)
    if not targets:
        print('ブランド検索: 対象なし。この周は終了します。', flush=True)
        return 0
    searcher = BrandSearcher(os.path.join(here, 'brand_search_cache.json'))
    zero_path = os.path.join(here, 'brand_search_zero.json')
    zero_counts = load_zero_counts(zero_path)
    started = time.time()
    fh = open(out_path, 'a', newline='', encoding='utf-8-sig')
    w = _csv.DictWriter(fh, fieldnames=RESULT_FIELDS, extrasaction='ignore')
    if os.path.getsize(out_path) == 0:
        w.writeheader()
    n_found = n_list = n_miss = n_zero = n_unreach = 0
    blocked = False

    def work(r):
        brand = (r.get('ブランド名') or r.get('会社名') or '').strip()
        company = (r.get('会社名') or '').strip()
        rec = searcher.search_with_operator(brand, company)
        if rec.get('status') == 'zero':
            return r, rec, {'status': 'skip', 'url': ''}
        lst = searcher.search_store_list_page(brand, company)
        return r, rec, lst

    from concurrent.futures import ThreadPoolExecutor, as_completed
    WAVE = 16  # 並列4×4件ずつ流し、波の合間に時間・ブロックを判定
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for i in range(0, len(targets), WAVE):
                if blocked:
                    break
                if args.max_seconds and \
                        time.time() - started > args.max_seconds:
                    print('ブランド検索: 時間上限に達したため残りは'
                          '次回に回します', flush=True)
                    break
                futs = [ex.submit(work, r) for r in targets[i:i + WAVE]]
                for fut in as_completed(futs):
                    try:
                        r, rec, lst = fut.result()
                    except SearchBlocked as e:
                        print(f'!!! 検索ブロックを検知（{e}）。書き込みを'
                              '確定してコード3で待機します !!!', flush=True)
                        blocked = True
                        continue
                    brand = (r.get('ブランド名')
                             or r.get('会社名') or '').strip()
                    company = (r.get('会社名') or '').strip()
                    key = _zero_key(company, brand)
                    if rec.get('status') == 'zero':
                        n_zero += 1
                        zero_counts[key] = zero_counts.get(key, 0) + 1
                        if zero_counts[key] < ZERO_RETRY_CAP:
                            continue  # 次回再試行（上限までは行列に残す）
                        # 到達手段なし: HPが無い規模感として行列から外す
                        rec = dict(rec, status='unreachable',
                                   via='到達手段なし')
                        n_unreach += 1
                    official = rec.get('url', '') \
                        if rec.get('status') == 'found' else ''
                    list_url = lst.get('url', '') \
                        if lst.get('status') == 'found' else ''
                    w.writerow({
                        '会社名': company, 'ブランド名': brand,
                        '業態分類': r.get('業態分類', ''),
                        '公式サイトURL': official, '店舗一覧URL': list_url,
                        '取得元': rec.get('via', ''),
                        'status': rec.get('status', ''),
                        '検索日時': datetime.now().strftime('%Y-%m-%d %H:%M'),
                        '出典': r.get('出典', ''),
                        '個別ページURL': r.get('個別ページURL', '')})
                    fh.flush()
                    if official:
                        n_found += 1
                    else:
                        n_miss += 1
                    if list_url:
                        n_list += 1
                if n_zero >= 3 and n_found + n_miss == 0:
                    print('!!! 検索結果0件が続く。ブロックの可能性が'
                          'あるためコード3で待機します !!!', flush=True)
                    blocked = True
    finally:
        fh.close()
        save_zero_counts(zero_path, zero_counts)
    print(f'ブランド検索完了: 公式特定{n_found}件 / 店舗一覧特定{n_list}件 / '
          f'未特定{n_miss}件 / 到達手段なし{n_unreach}件', flush=True)
    return 3 if blocked else 0


if __name__ == '__main__':
    import sys as _sys
    _sys.exit(main())
