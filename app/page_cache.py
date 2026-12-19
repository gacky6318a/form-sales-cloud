# -*- coding: utf-8 -*-
"""先読みページキャッシュ: wifi接続中に生HTMLを貯め、wifi断中は解析だけ進める。

保存先 data/cache/<sha256(url)[:2]>/<sha256(url)>.html + .json(メタ:
URL・取得時刻・出典・業界・会社名・ブランド名・種別)。取得失敗は
data/cache/failures.jsonl に追記する（確定させず次周で再試行）。
- 成功(200)は7日、404/410は1日キャッシュ。403/429/5xx・接続エラーは保存しない
  （一時ブロックを確定させない）。
- FORM_SALES_OFFLINE=1 でネット取得を一切しない（オフライン模擬・wifi断相当）。
  キャッシュに無いURLは OfflineMiss を投げ、呼び出し側がコード3で待機する。
- キャッシュ済みは再取得しない（TTL内）。
- 容量上限 FORM_SALES_CACHE_MAX_MB（既定2048MB）。cleanup() がTTL切れを
  先に消し、それでも上限超過なら取得時刻の古い順に上限の90%まで削る。
  failures.jsonl は10MB超で末尾半分だけ残す。prefetch段の開始・終了で呼ぶ。
"""
import hashlib
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent
DATA = APP.parent / 'data'
CACHE_DIR = Path(os.environ.get('FORM_SALES_CACHE_DIR') or (DATA / 'cache'))
_FAIL_LOCK = threading.Lock()
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'}
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
TTL_OK = 7 * 24 * 3600
TTL_GONE = 24 * 3600
MAX_BYTES = 3_000_000
FAILURES_MAX_BYTES = 10 * 1024 * 1024


def max_cache_bytes():
    try:
        mb = int(os.environ.get('FORM_SALES_CACHE_MAX_MB') or 2048)
    except ValueError:
        mb = 2048
    return max(mb, 1) * 1024 * 1024


class OfflineMiss(ConnectionError):
    """オフラインでキャッシュにも無い。ネット必須段は待機（コード3）する。"""


def offline_forced():
    return os.environ.get('FORM_SALES_OFFLINE') == '1'


def _paths(url):
    h = hashlib.sha256(url.encode('utf-8')).hexdigest()
    d = CACHE_DIR / h[:2]
    return d / (h + '.html'), d / (h + '.json')


def get(url, now=None):
    """(本文, HTTPコード) or None。TTL切れは None。"""
    html_path, meta_path = _paths(url)
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        age = (now or time.time()) - float(meta.get('fetched_at') or 0)
        ttl = TTL_OK if meta.get('status') == 200 else TTL_GONE
        if age > ttl:
            return None
        return html_path.read_text(encoding='utf-8', errors='ignore'), int(meta.get('status') or 200)
    except (OSError, ValueError):
        return None


def get_meta(url):
    """保存済みメタデータ dict or None（出典・業界・会社名等）。"""
    _html, meta_path = _paths(url)
    try:
        return json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def record_failure(url, error, meta=None):
    """取得失敗を data/cache/failures.jsonl へ追記（再試行対象の記録）。"""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        rec = {'url': url, 'error': str(error)[:200],
               'failed_at': time.strftime('%Y-%m-%d %H:%M:%S')}
        for k, v in (meta or {}).items():
            if v:
                rec[k] = v
        with _FAIL_LOCK:
            with open(CACHE_DIR / 'failures.jsonl', 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        return True
    except OSError:
        return False


def put(url, text, status=200, final_url='', meta=None):
    if status not in (200, 404, 410):
        return False
    html_path, meta_path = _paths(url)
    try:
        html_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = html_path.with_name(html_path.name + f'.tmp{os.getpid()}.{threading.get_ident()}')
        tmp.write_text(text or '', encoding='utf-8', errors='ignore')
        os.replace(tmp, html_path)
        old = get_meta(url) or {}
        merged = {k: old.get(k) for k in
                  ('source', 'industry', 'company', 'brand', 'kind') if old.get(k)}
        for k, v in (meta or {}).items():
            if v:
                merged[k] = v
        meta = {'url': url, 'final_url': final_url or url, 'status': status,
                'fetched_at': time.time(),
                'fetched_at_str': time.strftime('%Y-%m-%d %H:%M:%S'),
                'bytes': len((text or '').encode('utf-8', 'ignore')), **merged}
        tmp = meta_path.with_name(meta_path.name + f'.tmp{os.getpid()}.{threading.get_ident()}')
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, meta_path)
        return True
    except OSError:
        return False


def _decode(raw, charset):
    for enc in (charset, 'utf-8', 'shift_jis', 'euc_jp'):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode('utf-8', 'ignore')


def fetch_live(url, timeout=8):
    """実取得。(本文, HTTPコード)。接続エラーは例外をそのまま投げる。"""
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            raw = r.read(MAX_BYTES)
            return _decode(raw, r.headers.get_content_charset()), r.status, r.geturl()
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(MAX_BYTES)
        except Exception:
            raw = b''
        return _decode(raw, None), e.code, url


def fetch_cached(url, timeout=8, raise_http=False, meta=None):
    """キャッシュ優先取得。(本文, HTTPコード)。
    raise_http=True なら HTTPエラーで HTTPError を投げる（screener_v2互換）。"""
    hit = get(url)
    if hit is not None:
        text, status = hit
        if raise_http and status >= 400:
            raise urllib.error.HTTPError(url, status, 'cached', None, None)
        return text, status
    if offline_forced():
        raise OfflineMiss(f'オフラインでキャッシュなし: {url}')
    text, status, final_url = fetch_live(url, timeout=timeout)
    put(url, text, status, final_url, meta=meta)
    if final_url and final_url != url:
        put(final_url, text, status, final_url, meta=meta)
    if raise_http and status >= 400:
        raise urllib.error.HTTPError(url, status, 'http', None, None)
    return text, status


def stats():
    n = total = 0
    try:
        for p in CACHE_DIR.rglob('*.html'):
            n += 1
            total += p.stat().st_size
    except OSError:
        pass
    return {'pages': n, 'bytes': total, 'max_bytes': max_cache_bytes()}


def cleanup(now=None, max_bytes=None):
    """古いキャッシュ掃除。TTL切れ→古い順に削除し容量上限内に収める。
    戻り値 {'removed':件数,'freed':バイト,'pages':残件数,'bytes':残バイト}。
    削除失敗は無視して続行（掃除で段を止めない）。"""
    now = now or time.time()
    limit = max_bytes if max_bytes is not None else max_cache_bytes()
    target = int(limit * 0.9)
    entries = []  # (fetched_at, size, html_path, meta_path, expired)
    try:
        metas = list(CACHE_DIR.rglob('*.json'))
    except OSError:
        metas = []
    seen_html = set()
    for meta_path in metas:
        html_path = meta_path.with_suffix('.html')
        seen_html.add(html_path)
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
            fetched = float(meta.get('fetched_at') or 0)
            ttl = TTL_OK if meta.get('status') == 200 else TTL_GONE
            size = html_path.stat().st_size if html_path.exists() else 0
            size += meta_path.stat().st_size
            entries.append((fetched, size, html_path, meta_path,
                            now - fetched > ttl))
        except (OSError, ValueError):
            try:
                entries.append((0, meta_path.stat().st_size, html_path,
                                meta_path, True))  # 壊れたメタは掃除対象
            except OSError:
                pass
    try:
        for html_path in CACHE_DIR.rglob('*.html'):
            if html_path not in seen_html:  # メタ無しの孤児HTML
                try:
                    entries.append((html_path.stat().st_mtime,
                                    html_path.stat().st_size, html_path,
                                    html_path.with_suffix('.json'), True))
                except OSError:
                    pass
        for tmp in CACHE_DIR.rglob('*.tmp*'):  # 書きかけ残骸
            try:
                if now - tmp.stat().st_mtime > 3600:
                    tmp.unlink()
            except OSError:
                pass
    except OSError:
        pass
    total = sum(e[1] for e in entries)
    removed = freed = 0
    # TTL切れを先に、次に古い順（上限超過時のみ）
    ordered = sorted(entries, key=lambda e: (not e[4], e[0]))
    for fetched, size, html_path, meta_path, expired in ordered:
        if not expired and total <= target:
            break
        if expired or total > target:
            ok = False
            for p in (html_path, meta_path):
                try:
                    p.unlink()
                    ok = True
                except OSError:
                    pass
            if ok:
                removed += 1
                freed += size
                total -= size
    # failures.jsonl 肥大防止: 10MB超なら末尾半分だけ残す
    try:
        fp = CACHE_DIR / 'failures.jsonl'
        if fp.exists() and fp.stat().st_size > FAILURES_MAX_BYTES:
            data = fp.read_bytes()
            tail = data[len(data) // 2:]
            nl = tail.find(b'\n')
            tmp = fp.with_name('failures.jsonl.tmp%d' % os.getpid())
            tmp.write_bytes(tail[nl + 1:] if nl >= 0 else tail)
            os.replace(tmp, fp)
    except OSError:
        pass
    st = stats()
    return {'removed': removed, 'freed': freed,
            'pages': st['pages'], 'bytes': st['bytes']}
