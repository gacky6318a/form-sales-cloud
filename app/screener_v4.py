# screener_v4: v3 + フォーム選択の優先順位（①対策）
# 総合問い合わせを最優先し、採用・予約・申込・体験などの消費者/求人フォームは原則選ばない。
# フォーム種別（general / fc / other / bad）を記録し、badしか無い場合はその旨を明示する。
import re
import importlib.util
from urllib.parse import urljoin

spec = importlib.util.spec_from_file_location("s2", str(__import__("pathlib").Path(__file__).parent / "screener_v2.py"))
s2 = importlib.util.module_from_spec(spec); spec.loader.exec_module(s2)
spec3 = importlib.util.spec_from_file_location("s3", str(__import__("pathlib").Path(__file__).parent / "screener_v3.py"))
s3 = importlib.util.module_from_spec(spec3); spec3.loader.exec_module(s3)

BAD_PAT = re.compile(r"recruit|saiyo|career|/job|entry|yoyaku|reserve|booking|trial|lesson|"
                     r"採用|求人|応募|予約|来店|体験|レッスン|見学|注文|カウンセリング予約", re.I)
FC_PAT = re.compile(r"franchise|/fc[./]|/fc$|加盟|フランチャイズ", re.I)
GENERAL_PAT = re.compile(r"contact|toiawase|otoiawase|inquiry|お問い合わせ|お問合せ|総合|企業|法人向け", re.I)
MATERIAL_PAT = re.compile(r"資料請求|パンフレット", re.I)

def classify_form_url(url, text=""):
    s = f"{url} {text}"
    if BAD_PAT.search(s):
        return "bad"
    if FC_PAT.search(s):
        return "fc"
    if GENERAL_PAT.search(s):
        return "general"
    if MATERIAL_PAT.search(s):
        return "other"
    return "other"

STANDARD_PATHS = ["/contact/", "/contact", "/inquiry/", "/inquiry",
                  "/toiawase/", "/otoiawase/", "/contact-us/", "/form/",
                  "/mailform/", "/contact.html", "/inquiry.html"]
COMPANY_PAT = re.compile(r"company|about|profile|corporate|会社概要|会社案内|企業情報|運営会社", re.I)

def _norm_url(u):
    return u.rstrip('/').lower()

def find_company_pages(top_html, base_url):
    """会社概要等のリンク（フッター含む全リンクから）。最大2件。"""
    p = s2.LinkParser()
    try: p.feed(top_html)
    except Exception: pass
    out, seen = [], set()
    for href, text in p.links:
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urljoin(base_url, href)
        if _norm_url(full) in seen or _norm_url(full) == _norm_url(base_url):
            continue
        if COMPANY_PAT.search(href) or COMPANY_PAT.search(text):
            seen.add(_norm_url(full)); out.append(full)
    return out[:2]

def find_form_pages_v4(top_html, base_url, include_standard=True):
    p = s2.LinkParser()
    try:
        p.feed(top_html)
    except Exception:
        pass
    scored = []
    seen = set()
    for href, text in p.links:
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urljoin(base_url, href)
        if full in seen:
            continue
        h = href.lower()
        if not (any(k in h for k in s2.CONTACT_HINTS) or any(t in text for t in s2.CONTACT_TEXT)
                or FC_PAT.search(full) or BAD_PAT.search(full)):
            continue
        seen.add(full)
        kind = classify_form_url(full, text)
        rank = {"general": 0, "fc": 1, "other": 2, "bad": 3}[kind]
        scored.append((rank, full, kind))
    scored.sort(key=lambda x: x[0])
    pages = [(u, k) for _, u, k in scored[:6]]
    if include_standard:
        # トップにリンクが無くても定番パスを試す（ルート相対と現在ディレクトリ相対）
        have = {_norm_url(u) for u, _ in pages}
        # リンク候補がある場合は定番パスを試さない（1社あたり最大8回の無駄fetchを削除）。
        # 候補ゼロのときだけ定番パス上位6件を1形式だけ試す
        for path in ([] if pages else STANDARD_PATHS[:6]):
            for cand in (urljoin(base_url, path),):
                if _norm_url(cand) not in have and _norm_url(cand) != _norm_url(base_url):
                    have.add(_norm_url(cand))
                    pages.append((cand, classify_form_url(cand)))
    return pages

def analyze4(name, site, known_form=None):
    row = {"会社名": name, "公式サイト": site, "フォーム有無": "", "reCAPTCHA": "",
           "営業お断り検出": "", "店舗数抽出": "", "使用フォームURL": "", "フォーム種別": "", "エラー": ""}
    try:
        top = s2.fetch(site)
    except Exception as e:
        row["エラー"] = f"top取得失敗: {type(e).__name__}"
        try:
            from common import is_net_error
            row["_net_error"] = is_net_error(e)
        except Exception:
            row["_net_error"] = False
        return row
    for pat in s2.STORE_PATTERNS:
        m = re.search(pat, re.sub(r"<[^>]+>", " ", top))
        if m:
            row["店舗数抽出"] = m.group(0)
            break
    row["_top_html"] = top  # analyze5で再取得しないため（7）
    if known_form:
        pages = [(known_form, classify_form_url(known_form))]
    else:
        pages = find_form_pages_v4(top, site)
    result = _try_form_pages(row, pages)
    if result is not None:
        return result
    if not known_form:
        # 会社概要・フッター経由: 会社ページ内の問い合わせリンクを辿る
        for cpage in find_company_pages(top, site):
            try:
                chtml = s2.fetch(cpage)
            except Exception:
                continue
            result = _try_form_pages(row, find_form_pages_v4(chtml, cpage, include_standard=False))
            if result is not None:
                return result
    _apply_fallback(row)
    if not row["フォーム有無"]:
        row["フォーム有無"] = "候補リンクなし"
    return row

def _try_form_pages(row, pages):
    """フォームが見つかれば row を返し、無ければ None（fallbackは row に記録）。"""
    fallback = None
    for url, kind in pages:
        try:
            html = s2.fetch(url)
        except Exception:
            continue
        if "<form" not in html.lower():
            if not row["フォーム有無"]:
                # form要素が無いページは使用フォームURLにしない（誤って送信可能に数えない）
                row["フォーム有無"] = "ページはあるがform要素なし"
                row["フォーム種別"] = kind
            continue
        text = re.sub(r"<[^>]+>", " ", html)
        if kind == "bad":
            # bad種別は即採用せず、後続の候補を優先。無ければ最後の手段として記録
            if fallback is None:
                fallback = (url, kind, html, text)
            continue
        row["フォーム有無"] = "あり"
        row["使用フォームURL"] = url
        row["フォーム種別"] = kind
        _fill_meta(row, html, text)
        row.pop("_fallback", None)
        return row
    if fallback and not row.get("_fallback"):
        row["_fallback"] = fallback
    return None

def _apply_fallback(row):
    fb = row.pop("_fallback", None)
    if fb and row["フォーム有無"] != "あり":
        url, kind, html, text = fb
        row["フォーム有無"] = "あり(不適合種別のみ)"
        row["使用フォームURL"] = url
        row["フォーム種別"] = kind
        _fill_meta(row, html, text)
    else:
        row.pop("_fallback", None)
    return row

def _fill_meta(row, html, text):
    if re.search(r"私はロボットではありません|recaptcha/api2|g-recaptcha[\s\S]{0,200}data-size", html, re.I):
        row["reCAPTCHA"] = "v2(止まる可能性)"
    elif re.search(r"recaptcha|hcaptcha|g-recaptcha", html, re.I):
        row["reCAPTCHA"] = "v3等(止まらない見込み)"
    for pat in s2.NG_PATTERNS:
        if re.search(pat, text):
            row["営業お断り検出"] = "検出"
            break

FC_LINK_PAT = s3.FC_LINK_PAT

def _parse_stores(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.search(r"(\d{1,4})", str(v).replace(",", ""))
    return int(m.group(1)) if m else None

def analyze5(name, url, industry, candidate_stores=None):
    """v3の判定（FC兆候・フェルミ・自動判定）に v4 のフォーム選択を組み合わせる。
    candidate_stores: 候補CSV側の店舗数。サイト抽出が無ければ判定に使う（8）。"""
    r = analyze4(name, url)
    fc = ""
    try:
        html = r.pop("_top_html", None)
        if html is None:
            html = s2.fetch(url)
        links = re.findall(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html, re.S | re.I)
        for href, txt in links:
            t = re.sub(r"<[^>]+>", "", txt)
            if FC_LINK_PAT.search(href) or FC_LINK_PAT.search(t):
                fc = "兆候あり"; break
        else:
            fc = "なし"
    except Exception:
        fc = "不明"
    r.pop("_top_html", None); r.pop("_fallback", None)
    r["FC兆候"] = fc
    n = None
    src = r.get("店舗数抽出", "")
    m = re.search(r"(?:全国|全|国内)\s*(\d{1,4})", src)
    if m: n = int(m.group(1))
    if n is None:
        # 店舗一覧の住所数も店舗数の近似として使う
        m2 = re.search(r"住所数=(\d{1,4})", src)
        if m2: n = int(m2.group(1))
    cand_n = _parse_stores(candidate_stores)
    r["店舗数_候補CSV"] = cand_n if cand_n is not None else ""
    if n is None and cand_n is not None:
        n = cand_n
        r["店舗数_出所"] = "候補CSV"
    elif n is not None:
        r["店舗数_出所"] = "公式サイト"
    r["店舗数_明記"] = n if n is not None else ""
    mid, low, high = s3.FERMI.get(industry, s3.FERMI["サービスその他"])
    r["業種"] = industry
    est_high = None
    if n:
        est_mid, est_high = n * mid, n * high
        r["年商フェルミ推定"] = f"約{est_mid/100:.1f}億円(上限目安{est_high/100:.1f}億)"
        r["推定単価層"] = s3.tier_of(est_mid)
    else:
        r["年商フェルミ推定"] = "店舗数不明のため未推定"
        r["推定単価層"] = ""
    form_ok = r["フォーム有無"] == "あり"
    if r["営業お断り検出"]:
        j = "対象外(営業お断り)"
    elif n is not None and n >= 50:
        j = "対象外(50店以上)"
    elif n is not None and n < 3:
        j = "対象外(3店未満)"
    elif est_high is not None and est_high < 100:
        j = "対象外濃厚(年商1億未満の見込み)"
    elif form_ok and r.get("フォーム種別") == "bad":
        j = "要確認(フォーム種別注意)"
    elif fc == "兆候あり" and n is not None and 3 <= n <= 49 and form_ok:
        j = "有望(FC実施済み・拡大悩み確認対象)"
    elif n is not None and 3 <= n <= 29 and form_ok:
        j = "有望(Bコア)"
    elif n is not None and 30 <= n <= 49:
        j = "慎重枠(30-49店)"
    else:
        j = "要確認"
    r["自動判定"] = j
    return r
