# -*- coding: utf-8 -*-
"""店舗数確認プログラム（ユーザーのPCで実行）2026-12-15

harvest_unknown.csv の個別ページURLを巡回して店舗数を数え、
年商推定フィルタ（業態別下限〜49店・1億超え・10店境界A/B）を適用する。
公式HPリンクも個別ページから取る。検索エンジンには依存しない。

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


def _save_store_state(path, offset=None, retries=None):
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
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from common import atomic_write_json as _awj
        _awj(path, st)
    except Exception:
        pass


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
    rows = list(csv.DictReader(open(IN, encoding='utf-8-sig')))
    rows = [r for r in rows if (r.get('個別ページURL') or '').startswith('http')]
    if not rows:
        print('!!! 個別ページURL付きの行がありません。旧形式のunknownファイルの可能性があります。'
              '収穫を再実行してください !!!')
        sys.exit(1)
    done = done_detail_urls()
    # 取得不可は終端にせず、失敗回数が上限未満なら再試行対象に戻す
    retries = unknown_retry_counts()
    terminal = terminal_unknown_urls()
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
    _state_path = os.path.join(
        HERE, f'store_count_state{_suffix}.json')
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
        stores, official = extract(page) if page else (None, '')
        tried += 1
        rec = dict(r)
        if official and not rec.get('公式サイトURL'):
            rec['公式サイトURL'] = official
        if stores is None:
            rec['判定'] = '店舗数取得不可'
            retries[url] = retries.get(url, 0) + 1
            rec['備考'] = ((rec.get('備考') or '')
                          + f' 取得不可{retries[url]}回目'
                            f'（上限{MAX_UNKNOWN_RETRIES}回）').strip()
            ws['unk'].writerow(rec); total['unk'] += 1
        else:
            got += 1
            ok, est, seg, reason = judge(r.get('業態分類', ''), stores)
            rec.update({'店舗数': stores, '推定年商万円': est, 'セグメントA/B': seg})
            if ok:
                rec['判定'] = '対象候補'
                ws['ok'].writerow(rec); total['ok'] += 1
            else:
                rec['判定'] = '除外'; rec['備考'] = reason
                ws['ex'].writerow(rec); total['ex'] += 1
        for fh in fhs.values():
            fh.flush()
        if i % 20 == 0 or i == len(todo):
            print(f'  [{i}/{len(todo)}] 対象{total["ok"]} / 除外{total["ex"]} / '
                  f'取得不可{total["unk"]}（店舗数取得率 {got}/{tried}）', flush=True)
        if tried == 20 and got == 0:
            print('!!! 最初の20件で店舗数が1件も取れません。ページ構造変化かブロックの可能性。'
                  'この周は止めて次段へ進みます（次周は次の20件から） !!!', flush=True)
            _save_store_state(_state_path, offset=_offset + 20,
                              retries=retries)
            for fh in fhs.values():
                fh.close()
            sys.exit(3)
    for fh in fhs.values():
        fh.close()
    _save_store_state(_state_path, retries=retries)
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
