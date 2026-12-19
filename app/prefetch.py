# -*- coding: utf-8 -*-
"""先読み段: wifi接続中に候補個別ページ・公式サイト・フォーム候補ページを
大量先読みして data/cache へ保存する。wifi断中はここがコード3で待機し、
store_count/screen はキャッシュから解析を続ける。

優先順位: 1) 店舗数不明の個別ページ 2) 公式サイト 3) 公式トップ内の
問い合わせ/フォーム系リンク 4) 既知フォームURL。
同優先度内は tier順（歩留まり5%未満・食べログ等の後回し出典は最後）→
業界ラウンドロビン（業界均等）。キャッシュ済みは再取得しないので
中断しても続きから再開できる。取得失敗は data/cache/failures.jsonl に
記録して次へ進む（確定させず次周で再試行）。1周の上限は件数と秒数で切る。
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

APP = Path(__file__).resolve().parent
DATA = APP.parent / 'data'
LOGS = APP.parent / 'logs'
ERR_JSON = DATA / 'prefetch_error.json'
ERR_LOG = LOGS / 'prefetch_error.log'
sys.path.insert(0, str(APP))
try:
    import page_cache
    _IMPORT_ERROR = None
except Exception as e:  # モジュール読込失敗でも code=1 で黙って落ちない
    page_cache = None
    _IMPORT_ERROR = e


def write_error_record(exc):
    """予期せぬ例外を必ず残す。traceback全文を logs/prefetch_error.log へ、
    要約（最終行）を data/prefetch_error.json へ。daemonが要約を拾って
    ハートビート（シート）に載せるので、実機ログを開かなくても原因が分かる。
    記録自体の失敗で段を二重に落とさないよう、ここでは例外を出さない。"""
    tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    summary = tb.strip().splitlines()[-1] if tb.strip() else str(exc)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(ERR_LOG, 'a', encoding='utf-8') as f:
            f.write('==== %s ====\n%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), tb))
    except OSError:
        pass
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = ERR_JSON.with_name(ERR_JSON.name + '.tmp%d' % os.getpid())
        tmp.write_text(json.dumps(
            {'stage': 'prefetch', 'at': time.strftime('%Y-%m-%d %H:%M:%S'),
             'error': summary[:300]}, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, ERR_JSON)
    except OSError:
        pass
    return summary


def _safe_cleanup():
    """キャッシュ掃除は本処理ではない。失敗しても先読みを止めない。"""
    if page_cache is None:
        return {'removed': 0, 'freed': 0, 'pages': 0, 'bytes': 0}
    try:
        return page_cache.cleanup()
    except Exception as e:
        print('キャッシュ掃除をスキップ（%s: %s）' % (type(e).__name__, e), flush=True)
        return {'removed': 0, 'freed': 0, 'pages': 0, 'bytes': 0}


def _clear_error_record():
    """正常完了時に前回のエラー記録を消す（daemon の警告表示を解除する）。"""
    try:
        if ERR_JSON.exists():
            ERR_JSON.unlink()
    except OSError:
        pass


def _shutdown_executor(ex):
    """ThreadPoolExecutor.shutdown の互換ラッパ。
    cancel_futures は Python 3.9+ でしか使えない。同梱runtimeが無い実機では
    システムPython（版不明）に落ちるため、TypeError なら引数なしで再試行する
    （旧版では finally の TypeError が伝播して毎回 code=1 になっていた）。"""
    try:
        ex.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        try:
            ex.shutdown(wait=False)
        except Exception:
            pass
    except Exception:
        pass

LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r'<[^>]+>')
CONTACT_HINTS = ('contact', 'inquiry', 'form', 'toiawase', 'otoiawase', 'mail')
CONTACT_TEXT = ('問い合わせ', 'お問合せ', 'コンタクト', '会社概要', '店舗一覧')


def _rows(name):
    p = DATA / name
    if not p.exists():
        return []
    try:
        with open(p, encoding='utf-8-sig', newline='') as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _meta(row, kind):
    return {'source': (row.get('出典') or '').strip(),
            'industry': (row.get('業態分類') or row.get('業態') or '').strip(),
            'company': (row.get('会社名') or row.get('運営会社名') or '').strip(),
            'brand': (row.get('ブランド名') or '').strip(),
            'kind': kind}


def _tier(source, deferred):
    if not source:
        return 2
    if source in deferred or '食べログ' in source:
        return 3
    try:
        import harvest as _h
        for src in getattr(_h, 'SOURCES', []):
            if src.get('name') == source:
                return int(src.get('tier', 2))
    except Exception:
        pass
    return 2


def collect_queue():
    """先読みキュー [{pri,tier,industry,url,meta}]。優先度→tier→業界均等順。
    重複除去済み、キャッシュ済みは含めない（再開可能）。"""
    try:
        import pipeline
        deferred = pipeline.deferred_sources(DATA)
    except Exception:
        deferred = set()
    seen, items = set(), []

    def add(pri, url, row, kind):
        url = (url or '').strip()
        if url.startswith('http') and url not in seen \
                and page_cache.get(url) is None:
            seen.add(url)
            meta = _meta(row, kind)
            items.append({'pri': pri, 'tier': _tier(meta['source'], deferred),
                          'industry': meta['industry'] or '不明',
                          'url': url, 'meta': meta})

    done_detail = set()
    for name in ('store_count_result.csv', 'store_count_excluded.csv',
                 'store_count_still_unknown.csv'):
        for r in _rows(name):
            done_detail.add((r.get('個別ページURL') or '').strip())
    for r in _rows('harvest_unknown.csv'):
        if (r.get('個別ページURL') or '').strip() not in done_detail:
            add(1, r.get('個別ページURL'), r, '個別ページ')
    for name in ('harvest_result.csv', 'store_count_result.csv', 'candidates.csv'):
        for r in _rows(name):
            add(2, r.get('公式サイトURL'), r, '公式サイト')
            add(2, r.get('個別ページURL'), r, '個別ページ')
    for r in _rows('screening_parallel_result.csv'):
        add(4, r.get('使用フォームURL'), r, 'フォーム')
        add(2, r.get('公式サイトURL'), r, '公式サイト')
    for r in _rows('targets_ready.csv'):
        add(4, r.get('フォームURL'), r, 'フォーム')
    out = []
    for pri in sorted({i['pri'] for i in items}):
        for tier in sorted({i['tier'] for i in items if i['pri'] == pri}):
            by_ind = {}
            for i in items:
                if i['pri'] == pri and i['tier'] == tier:
                    by_ind.setdefault(i['industry'], []).append(i)
            while any(by_ind.values()):
                for ind in list(by_ind):
                    if by_ind[ind]:
                        out.append(by_ind[ind].pop(0))
    return out


def collect_urls():
    """後方互換: (優先度, url) リスト。"""
    return [(i['pri'], i['url']) for i in collect_queue()]


def contact_links(top_html, base_url):
    out = []
    # 巨大・不正なHTMLで正規表現が暴走しないよう走査範囲を絞る
    for href, label in LINK_RE.findall((top_html or '')[:1_000_000]):
        if not href or href.startswith(('javascript:', 'mailto:', 'tel:', '#')):
            continue
        text = TAG_RE.sub(' ', label)
        if any(k in href.lower() for k in CONTACT_HINTS) or \
                any(t in text for t in CONTACT_TEXT):
            full = urllib.parse.urljoin(base_url, href)
            if full.startswith('http') and full not in out:
                out.append(full)
    return out[:5]


def _one(item):
    url = item['url']
    try:
        text, status = page_cache.fetch_cached(url, timeout=8, meta=item['meta'])
        if status >= 400:
            page_cache.record_failure(url, 'HTTP %s' % status, item['meta'])
        return item, status, text, ''
    except Exception as e:
        page_cache.record_failure(url, '%s: %s' % (type(e).__name__, e), item['meta'])
        return item, 0, '', type(e).__name__


def _run_batch(batch, deadline, label):
    """期限内で並列取得。期限超過分はキャンセルして次周へ（待ち続けない）。"""
    done = ok = net_err = 0
    successes = []
    if not batch:
        return done, ok, net_err, successes
    ex = ThreadPoolExecutor(max_workers=12)
    try:
        futs = [ex.submit(_one, item) for item in batch]
        for fut in as_completed(futs):
            try:
                item, status, text, err = fut.result()
            except Exception as e:
                # _one は例外を握る設計だが、万一 future 側で漏れても
                # バッチ全体を落とさず1件の接続エラーとして数える
                print('  先読み1件で例外（継続）: %s: %s'
                      % (type(e).__name__, e), flush=True)
                done += 1
                net_err += 1
                continue
            done += 1
            if status == 200:
                ok += 1
                successes.append((item, text))
            elif status == 0:
                net_err += 1
            if done % 100 == 0:
                print('  %s %d/%d 成功%d 接続エラー%d' % (label, done, len(batch), ok, net_err), flush=True)
            if time.time() > deadline:
                print('  %s: 時間上限のため残り%d件は次周へ' % (label, len(batch) - done), flush=True)
                break
    finally:
        _shutdown_executor(ex)
    return done, ok, net_err, successes


def _main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=1500)
    ap.add_argument('--max-seconds', type=int, default=300)
    args = ap.parse_args()
    c = _safe_cleanup()
    if c['removed']:
        print('キャッシュ掃除: %d件削除（%dMB解放）/ 残り%dページ %dMB・上限%dMB'
              % (c['removed'], c['freed'] // 1024 // 1024, c['pages'],
                 c['bytes'] // 1024 // 1024,
                 page_cache.max_cache_bytes() // 1024 // 1024), flush=True)
    if page_cache.offline_forced():
        print('オフライン指定のため先読み待機（コード3）。解析段はキャッシュで継続', flush=True)
        return 3
    queue = collect_queue()
    from collections import Counter
    by_ind = dict(Counter(i['industry'] for i in queue[:args.limit]))
    print('先読み対象（未キャッシュ）%d件 / 今回上限%d件・%d秒 / 業界内訳%s / キャッシュ現在%dページ'
          % (len(queue), args.limit, args.max_seconds, by_ind, page_cache.stats()['pages']), flush=True)
    if not queue:
        print('先読み完了: 未キャッシュなし', flush=True)
        return 0
    deadline = time.time() + args.max_seconds
    batch = queue[:args.limit]
    done, ok, net_err, successes = _run_batch(batch, deadline, '先読み')
    second, seen2 = [], set()
    for item, text in successes:
        for link in contact_links(text, item['url']):
            if link not in seen2 and page_cache.get(link) is None:
                seen2.add(link)
                meta = dict(item['meta'], kind='フォーム候補')
                second.append({'pri': 3, 'tier': item['tier'],
                               'industry': item['industry'],
                               'url': link, 'meta': meta})
    if second and time.time() < deadline:
        second = second[:args.limit]
        print('フォーム候補ページ第2波 %d件を先読み' % len(second), flush=True)
        d2, ok2, err2, _ = _run_batch(second, deadline, '先読み第2波')
        done += d2; ok += ok2; net_err += err2
    c = _safe_cleanup()
    if c['removed']:
        print('キャッシュ掃除: %d件削除（%dMB解放）' % (c['removed'], c['freed'] // 1024 // 1024), flush=True)
    st = page_cache.stats()
    print('先読みこの周: 試行%d 成功%d 接続エラー%d（失敗は data/cache/failures.jsonl に記録）/ キャッシュ合計%dページ %dMB（上限%dMB）'
          % (done, ok, net_err, st['pages'], st['bytes'] // 1024 // 1024,
             st['max_bytes'] // 1024 // 1024), flush=True)
    if done and net_err / max(done, 1) > 0.8:
        print('!!! 接続エラーが大半。wifi断とみなしてコード3で待機 !!!', flush=True)
        return 3
    return 0


def main():
    """入口。終了コード方針（2026.12.18-5）:
    - code=1 のまま終わる経路をなくす。予期せぬ例外は traceback を必ず
      logs/prefetch_error.log と data/prefetch_error.json に残した上で、
      通信系なら code=3（ネット断扱い）、それ以外は code=0 に寄せる。
      daemon は正常終了でもエラー記録が残っていれば警告として
      ハートビートに載せるため、原因はシート側で見える。
    - 正常完了（code=0）時は前回のエラー記録を消し、警告を解除する。
    2026.12.18-1 の互換対策後も実機で code=1 が再発した（2026-12-18
    14:32）ため、記録→分類→継続の形に改めた。"""
    if _IMPORT_ERROR is not None:
        summary = write_error_record(_IMPORT_ERROR)
        print('!!! prefetch 依存モジュールの読込に失敗: %s'
              '（全文は logs/prefetch_error.log）。コード3で待機します'
              % summary, flush=True)
        return 3
    try:
        rc = _main()
    except SystemExit:
        raise
    except Exception as e:
        summary = write_error_record(e)
        traceback.print_exc()
        try:
            from common import is_net_error
            net = is_net_error(e)
        except Exception:
            net = False
        print('!!! prefetch 予期せぬ例外: %s（全文は logs/prefetch_error.log）。'
              '%s' % (summary, '通信系のためコード3で待機します' if net
                      else '記録した上でコード0で継続します'), flush=True)
        return 3 if net else 0
    if rc == 0:
        _clear_error_record()
    return rc


if __name__ == '__main__':
    sys.exit(main())
