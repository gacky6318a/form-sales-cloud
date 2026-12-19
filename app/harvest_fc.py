#!/usr/bin/env python3
"""FCポータル（フランチャイズ比較ネット / フランチャイズの窓口）から
FC本部リストを収集する（LLM不使用）。
- hikaku: /{slug}_fc（業態・加盟店舗数）と /{slug}_fc/data（運営会社・本社・FC本部URL）
- mado: /detail/{id}（ブランド名・業態）と /detail/{id}/company_information（運営会社・住所）
  madoは公式URLを載せていないため、hikakuとの突合でURLが付いたものだけ採用する。
中間結果はJSONに逐次保存し、再実行時は続きから処理する。
"""
import csv, json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from screener_v2 import fetch

BASE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
SLEEP = 0.6
DEADLINE = None          # --max-seconds で設定。超えたら未完了で終了する
FAILURES = [0]           # 取得失敗件数。1件でもあれば完了扱いにしない
NET_STREAK = [0]


class TimeUp(Exception):
    pass


class NetDown(Exception):
    pass


def _check_deadline():
    if DEADLINE is not None and time.time() > DEADLINE:
        raise TimeUp()


def _atomic_json(path, obj):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import atomic_write_json
    atomic_write_json(path, obj)
HIKAKU = "https://www.fc-hikaku.net"
MADO = "https://www.fc-mado.com"

def clean_text(html):
    html = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    html = re.sub(r"<style.*?</style>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text)

def norm(name):
    if not name:
        return ""
    n = name
    n = re.sub(r"(株式会社|有限会社|合同会社|一般社団法人|特定非営利活動法人|NPO法人|\(株\)|（株）)", "", n)
    n = re.sub(r"[\s　・/／\-‐ー（）()「」【】]", "", n)
    return n.lower()

def load_existing():
    names = set()
    path = os.path.join(BASE_DIR, "existing_names.txt")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line:
                names.add(norm(line))
                for part in re.split(r"[（）()]", line):
                    if part.strip():
                        names.add(norm(part))
    return names

PREFS = ["北海道","青森県","岩手県","宮城県","秋田県","山形県","福島県","茨城県","栃木県","群馬県",
         "埼玉県","千葉県","東京都","神奈川県","新潟県","富山県","石川県","福井県","山梨県","長野県",
         "岐阜県","静岡県","愛知県","三重県","滋賀県","京都府","大阪府","兵庫県","奈良県","和歌山県",
         "鳥取県","島根県","岡山県","広島県","山口県","徳島県","香川県","愛媛県","高知県","福岡県",
         "佐賀県","長崎県","熊本県","大分県","宮崎県","鹿児島県","沖縄県"]

def pref_of(addr):
    if not addr:
        return ""
    for p in PREFS:
        if addr.startswith(p) or p in addr[:8]:
            return p
    return ""

# ---------------- hikaku ----------------
def enum_hikaku():
    slugs = set()
    urls = [f"{HIKAKU}/search/all"] + [f"{HIKAKU}/business_{i}" for i in range(1, 62)]
    for u in urls:
        _check_deadline()
        try:
            html = rfetch(u, timeout=25)
            for s in re.findall(r'href="/([a-z0-9_-]+_fc)(?:/[^"]*)?"', html):
                slugs.add(s)
        except Exception as e:
            print(f"enum_hikaku {u}: {type(e).__name__}", flush=True)
        time.sleep(SLEEP)
    return sorted(slugs)

def parse_hikaku(slug, main_html, data_html):
    rec = {"source": "hikaku", "slug": slug, "brand": "", "company": "",
           "industry": "", "region": "", "hq": "", "url": "", "stores": None, "stores_memo": ""}
    m = re.search(r'class="base_info_name01">([^<]+)<', main_html)
    if m: rec["brand"] = m.group(1).strip()
    m = re.search(r'class="business">([^<]+)<', main_html)
    if m: rec["industry"] = m.group(1).strip()
    text = clean_text(main_html)
    for pat in [r"加盟店舗数\s*(\d[\d,]*)", r"総店舗数\s*(\d[\d,]*)", r"店舗数\s*(\d[\d,]*)\s*店舗"]:
        m = re.search(pat, text)
        if m:
            rec["stores"] = int(m.group(1).replace(",", ""))
            rec["stores_memo"] = m.group(0).strip()
            break
    if data_html:
        dt = clean_text(data_html)
        m = re.search(r"会社名\s*(.+?)\s+事業内容", dt)
        if m: rec["company"] = m.group(1).strip()
        m = re.search(r"本社\s*(.+?)\s+設立", dt)
        if m:
            rec["hq"] = m.group(1).strip()
            rec["region"] = pref_of(rec["hq"])
        m = re.search(r"FC本部URL\s*(https?://[^\s]+)", dt)
        if m: rec["url"] = m.group(1).strip().rstrip("）)")
        if not rec["company"]:
            # 簡易レイアウト: ブランド名 X 会社名 Y 代表者名 ... 住所 Z
            m = re.search(r"会社名\s*(.+?)\s+代表者名", dt)
            if m: rec["company"] = m.group(1).strip()
            m = re.search(r"住所\s*(\S+?[都道府県]\S+?)(?:\s|※)", dt)
            if m:
                rec["hq"] = m.group(1).strip()
                rec["region"] = pref_of(rec["hq"])
    if not rec["company"]:
        m = re.search(r"<span>\s*会社名\s*</span>([^<]+)<", main_html)
        if m: rec["company"] = m.group(1).strip()
    return rec

# ---- レート制限付き並列fetch（全体でリクエスト間隔>=0.55秒を保証） ----
import threading
from concurrent.futures import ThreadPoolExecutor
_rate_lock = threading.Lock()
_last_req = [0.0]
def rfetch(url, timeout=25):
    _check_deadline()
    with _rate_lock:
        wait = _last_req[0] + 0.55 - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_req[0] = time.time()
    try:
        html = fetch(url, timeout=timeout)
        NET_STREAK[0] = 0
        return html
    except Exception as e:
        FAILURES[0] += 1
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            from common import is_net_error
            if is_net_error(e):
                NET_STREAK[0] += 1
                if NET_STREAK[0] >= 10:
                    raise NetDown(str(e))
        except NetDown:
            raise
        except Exception:
            pass
        raise

def _hikaku_one(slug):
    try:
        main_html = rfetch(f"{HIKAKU}/{slug}")
    except (TimeUp, NetDown):
        raise
    except Exception:
        return None
    # 未掲載（掲載開始前）ブランドは会社名スパンも店舗数も無いため /data を省略
    active = ("会社名" in main_html and "franchise_header" in main_html) or "加盟店舗数" in main_html
    data_html = ""
    if active:
        try:
            data_html = rfetch(f"{HIKAKU}/{slug}/data")
        except (TimeUp, NetDown):
            raise
        except Exception:
            data_html = ""
    return parse_hikaku(slug, main_html, data_html)

def harvest_hikaku(slugs):
    path = os.path.join(BASE_DIR, "harvest_hikaku_raw.json")
    done = {}
    if os.path.exists(path):
        done = {r["slug"]: r for r in json.load(open(path, encoding="utf-8"))}
    out = list(done.values())
    todo = [s for s in slugs if s not in done]
    print(f"hikaku: total={len(slugs)} done={len(done)} todo={len(todo)}", flush=True)
    cnt = [0]
    def job(slug):
        rec = _hikaku_one(slug)
        if rec is not None:
            out.append(rec)
        cnt[0] += 1
        if cnt[0] % 20 == 0 or cnt[0] == len(todo):
            _atomic_json(path, list(out))
            print(f"[{cnt[0]}/{len(todo)}] saved ({len(out)} records)", flush=True)
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(job, todo))
    _atomic_json(path, out)
    return out

# ---------------- mado ----------------
def enum_mado():
    ids = set()
    for cat in range(1, 12):
        page = 1
        while page <= 30:
            u = f"{MADO}/business_category/{cat}" + (f"?page={page}" if page > 1 else "")
            _check_deadline()
            try:
                html = rfetch(u, timeout=25)
            except (TimeUp, NetDown):
                raise
            except Exception as e:
                print(f"enum_mado cat{cat} p{page}: {type(e).__name__}", flush=True)
                break
            found = set(re.findall(r'href="/detail/(\d+)(?:/[^"]*)?"', html))
            new = found - ids
            ids |= found
            if not new:
                break
            page += 1
            time.sleep(SLEEP)
        time.sleep(SLEEP)
    return sorted(ids, key=int)

def extract_company(ct):
    """テキスト前半にある最初の『株式会社/有限会社/合同会社』を中心に社名を復元する。"""
    zone = ct[:1500]
    m = re.search(r"株式会社|有限会社|合同会社", zone)
    if not m:
        i = ct.find("会社概要")
        zone2 = ct[i:i + 400] if i >= 0 else ""
        m2 = re.search(r"株式会社|有限会社|合同会社", zone2)
        if not m2:
            return ""
        base = i
        m = m2
    else:
        base = 0
    s = base + m.start()
    left = ct[max(0, s - 30):s]
    left = re.split(r"[（(｜\s/]", left)[-1] if left else ""
    right = re.match(r"[^（(｜]{0,30}", ct[base + m.end():])
    right = right.group(0).strip() if right else ""
    parts = right.split(" ")
    rj = parts[0]
    if len(parts) > 1 and re.fullmatch(r"[A-Za-z0-9＆&.'-]+", parts[1]):
        rj = parts[0] + " " + parts[1]
    return (left + m.group(0) + rj).strip()

def parse_mado(did, detail_html, comp_html):
    import html as _html
    rec = {"source": "mado", "id": did, "brand": "", "company": "",
           "industry": "", "region": "", "hq": "", "url": "", "stores": None, "stores_memo": ""}
    m = re.search(r"<title>([^<|]+)", detail_html)
    if m: rec["brand"] = _html.unescape(m.group(1)).replace("®", "").strip()
    text = clean_text(detail_html)
    for pat in [r"加盟店舗数\s*(\d[\d,]*)", r"総店舗数\s*(\d[\d,]*)"]:
        m = re.search(pat, text)
        if m:
            rec["stores"] = int(m.group(1).replace(",", ""))
            rec["stores_memo"] = m.group(0).strip()
            break
    if comp_html:
        ct = clean_text(comp_html)
        # 会社名: ページ前半（ヘッダ部）にある最初の法人名表記から前後を復元
        rec["company"] = extract_company(ct)
        # URL欄
        m = re.search(r"URL\s*(https?://[^\s]+)", ct)
        if m: rec["url"] = m.group(1).strip().rstrip("）)")
        # 住所・地域: 会社概要〜設立の範囲から都道府県を拾う
        seg = ""
        i = ct.find("会社概要")
        if i >= 0:
            seg = ct[i:i+300]
        m = re.search(r"〒\d{3}-\d{4}\s*([^\s）)]+)", seg)
        if m:
            rec["hq"] = m.group(1).strip()
        rec["region"] = pref_of(rec["hq"])
        if not rec["region"] and seg:
            best, bestpos = "", 10 ** 9
            for p in PREFS:
                pos = seg.find(p)
                if pos >= 0 and pos < bestpos:
                    best, bestpos = p, pos
            rec["region"] = best
    return rec

def _mado_one(did):
    try:
        detail_html = rfetch(f"{MADO}/detail/{did}")
    except (TimeUp, NetDown):
        raise
    except Exception:
        return None
    # 掲載終了IDはトップへリダイレクトされるため、タイトルで判定して除外
    if "フランチャイズの窓口｜" in detail_html[:2000] or "<title>フランチャイズの窓口" in detail_html[:2000]:
        return None
    try:
        comp_html = rfetch(f"{MADO}/detail/{did}/company_information")
    except (TimeUp, NetDown):
        raise
    except Exception:
        comp_html = ""
    return parse_mado(did, detail_html, comp_html)

def harvest_mado(ids):
    path = os.path.join(BASE_DIR, "harvest_mado_raw.json")
    done = {}
    if os.path.exists(path):
        done = {r["id"]: r for r in json.load(open(path, encoding="utf-8"))}
    out = list(done.values())
    todo = [i for i in ids if i not in done]
    print(f"mado: total={len(ids)} done={len(done)} todo={len(todo)}", flush=True)
    cnt = [0]
    def job(did):
        rec = _mado_one(did)
        if rec is not None:
            out.append(rec)
        cnt[0] += 1
        if cnt[0] % 20 == 0 or cnt[0] == len(todo):
            _atomic_json(path, list(out))
            print(f"[{cnt[0]}/{len(todo)}] saved ({len(out)} records)", flush=True)
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(job, todo))
    _atomic_json(path, out)
    return out

# ---------------- JFA（日本フランチャイズチェーン協会）正会員 ----------------
def fix_corporate(name):
    n = name.strip()
    n = re.sub(r"^[（(]株[）)]", "株式会社", n)
    n = re.sub(r"[（(]株[）)]$", "株式会社", n)
    n = re.sub(r"[（(]有[）)]$", "有限会社", n)
    n = re.sub(r"^[（(]有[）)]", "有限会社", n)
    return n

def harvest_jfa():
    path = os.path.join(BASE_DIR, "harvest_jfa_raw.json")
    html = rfetch("https://www.jfa-fc.or.jp/particle/38.html", timeout=30)
    records = []
    # 行ごとに企業リンクと右欄（チェーン名・営業内容）を抽出
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        m = re.search(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', tr, re.S)
        if not m:
            continue
        url, raw_name = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if "jfa-fc.or.jp" in url or not raw_name:
            continue
        # 業態: リンク以外のセルテキスト（チェーン名＋営業内容）
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        industry = ""
        for c in cells:
            ct = re.sub(r"<[^>]+>", " ", c)
            ct = re.sub(r"\s+", " ", ct).strip()
            if raw_name not in ct and ct:
                # 英文社名らしき行を除去
                parts = [p for p in re.split(r"\s{2,}|(?<=[ァ-ヶ])\s+(?=[A-Z])", ct) if p.strip()]
                industry = ct
                break
        records.append({"source": "jfa", "brand": "", "company": fix_corporate(raw_name),
                        "industry": industry, "region": "", "hq": "", "url": url,
                        "stores": None, "stores_memo": ""})
    _atomic_json(path, records)
    print(f"jfa: {len(records)} records", flush=True)
    return records

# ---------------- merge ----------------
def merge():
    existing = load_existing()
    hpath = os.path.join(BASE_DIR, "harvest_hikaku_raw.json")
    mpath = os.path.join(BASE_DIR, "harvest_mado_raw.json")
    hikaku = json.load(open(hpath, encoding="utf-8")) if os.path.exists(hpath) else []
    mado = json.load(open(mpath, encoding="utf-8")) if os.path.exists(mpath) else []
    jpath = os.path.join(BASE_DIR, "harvest_jfa_raw.json")
    jfa = json.load(open(jpath, encoding="utf-8")) if os.path.exists(jpath) else []

    stats = {"hikaku_total": len(hikaku), "mado_total": len(mado),
             "no_url": 0, "over50": 0, "existing_dup": 0, "self_dup": 0,
             "mado_matched": 0, "mado_unmatched_dropped": 0, "kept": 0}
    url_by_name = {}
    for r in hikaku + jfa:
        if r.get("url"):
            for key in (norm(r.get("company")), norm(r.get("brand"))):
                if key:
                    url_by_name.setdefault(key, r["url"])

    rows, seen_company, seen_url = [], set(), set()
    def try_add(rec, source):
        company = rec.get("company") or rec.get("brand") or ""
        url = rec.get("url") or ""
        if not url:
            url = url_by_name.get(norm(company)) or url_by_name.get(norm(rec.get("brand"))) or ""
            if url and source == "mado":
                stats["mado_matched"] += 1
            elif url:
                stats["rescued_by_map"] = stats.get("rescued_by_map", 0) + 1
        if not url:
            stats["no_url"] += 1
            if source == "mado":
                stats["mado_unmatched_dropped"] += 1
            return
        stores = rec.get("stores")
        if stores is not None and stores >= 50:
            stats["over50"] += 1
            return
        if norm(company) in existing or norm(rec.get("brand")) in existing:
            stats["existing_dup"] += 1
            return
        domain = re.sub(r"^https?://", "", url).rstrip("/")
        if norm(company) in seen_company or domain in seen_url:
            stats["self_dup"] += 1
            return
        seen_company.add(norm(company)); seen_url.add(domain)
        memo = rec.get("stores_memo") or ""
        if stores is not None and not memo:
            memo = f"{stores}店舗"
        rows.append({"会社名": company, "業態": rec.get("industry", ""),
                     "地域": rec.get("region", ""), "店舗数メモ": memo,
                     "公式サイトURL": url, "_src": source})
        stats["kept"] += 1

    for r in hikaku:
        try_add(r, "hikaku")
    for r in mado:
        try_add(r, "mado")
    for r in jfa:
        try_add(r, "jfa")
    stats["jfa_total"] = len(jfa)

    out_path = os.path.join(BASE_DIR, "seeds_f_fcportal2.csv")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import atomic_write_csv
    atomic_write_csv(out_path, ["会社名", "業態", "地域", "店舗数メモ", "公式サイトURL"],
                     [{k: r[k] for k in ["会社名", "業態", "地域", "店舗数メモ", "公式サイトURL"]}
                      for r in rows])
    stats["by_source"] = {}
    for r in rows:
        stats["by_source"][r["_src"]] = stats["by_source"].get(r["_src"], 0) + 1
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    return rows, stats

def main(argv=None):
    global DEADLINE
    argv = list(sys.argv[1:] if argv is None else argv)
    phase = "all"
    for a in argv:
        if a.startswith("--max-seconds="):
            DEADLINE = time.time() + int(a.split("=", 1)[1])
        elif not a.startswith("--"):
            phase = a
    try:
        if phase in ("all", "hikaku"):
            slugs = enum_hikaku()
            print(f"hikaku slugs: {len(slugs)}", flush=True)
            if not slugs:
                FAILURES[0] += 1
            harvest_hikaku(slugs)
        if phase in ("all", "mado"):
            ids = enum_mado()
            print(f"mado ids: {len(ids)}", flush=True)
            if not ids:
                FAILURES[0] += 1
            harvest_mado(ids)
        if phase in ("all", "jfa"):
            harvest_jfa()
        if phase in ("all", "merge"):
            merge()
    except NetDown:
        print("!!! 接続エラー連続。ネット断として中断（続きは次回） !!!", flush=True)
        return 3
    except TimeUp:
        print("!!! 時間上限で中断。未完了として終了（続きは次回） !!!", flush=True)
        return 4
    if FAILURES[0]:
        print(f"!!! 取得失敗{FAILURES[0]}件。未完了として終了（失敗分は次回再試行） !!!", flush=True)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
