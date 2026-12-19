#!/usr/bin/env python3
"""プログラム一次スクリーニング v1（LLM不使用）
候補企業を一次判定する。
判定項目: フォーム有無 / reCAPTCHA / 営業お断り文言 / 店舗数の自動抽出
"""
import csv, re, sys, time, urllib.request, urllib.error
from html.parser import HTMLParser

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

import http.client
def fetch(url, timeout=8):
    # 先読みキャッシュ優先（wifi断中も解析継続）。キャッシュなし+オフラインは例外
    try:
        import os as _os, sys as _sys
        _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
        import page_cache as _pc
        text, _st = _pc.fetch_cached(url, timeout=timeout, raise_http=True)
        return text
    except ImportError:
        pass  # キャッシュ層が無い環境だけ従来取得へ。接続/HTTPエラーはそのまま上げる
    last = None
    for _ in range(2):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                enc = r.headers.get_content_charset() or "utf-8"
                raw = r.read(1_200_000)
            break
        except urllib.error.HTTPError:
            raise  # 404等は再試行しても同じ。待ち時間を捨てる
        except http.client.IncompleteRead as e:
            raw = e.partial or b""
            enc = "utf-8"
            break
        except Exception as e:
            last = e
            continue
    else:
        raise last
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")

class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text = ""
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = ""
    def handle_data(self, data):
        if self._href is not None:
            self._text += data
    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, self._text.strip()))
            self._href = None

CONTACT_HINTS = ["contact", "inquiry", "form", "toiawase", "otoiawase", "mail"]
CONTACT_TEXT = ["問い合わせ", "お問合せ", "コンタクト"]

def find_form_pages(top_html, base_url):
    p = LinkParser()
    try:
        p.feed(top_html)
    except Exception:
        pass
    cands = []
    from urllib.parse import urljoin
    for href, text in p.links:
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urljoin(base_url, href)
        h = href.lower()
        if any(k in h for k in CONTACT_HINTS) or any(t in text for t in CONTACT_TEXT):
            cands.append(full)
    # 重複除去・最大3件
    seen, out = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c); out.append(c)
    return out[:5]

NG_PATTERNS = [
    r"(営業|勧誘|セールス|売り込み).{0,20}(お断り|禁止|ご遠慮|お控え|一切お断り)",
    r"(お断り|ご遠慮).{0,10}(営業|勧誘|セールス)",
    r"(商談|取引|営業目的).{0,30}(回答|お答え).{0,10}(しかね|できかね|いたしません|致しません|応じ)",
    r"(営業|勧誘)目的.{0,20}(お断り|禁止|ご遠慮|利用)",
    r"(営業|勧誘).{0,15}(お受けしていません|お受けできません|受け付けておりません|受け付けません)",
]
STORE_PATTERNS = [
    r"全\s*(\d{1,3})\s*(店舗|店|校|院|施設|拠点)",
    r"全国\s*(\d{1,3})\s*(店舗|店|校|院|施設|拠点)",
    r"(\d{1,3})\s*(店舗|校|院|施設)を(展開|運営|出店)",
    r"国内\s*(\d{1,3})\s*(店舗|店|校|院)",
]

def analyze(name, site, known_form=None):
    row = {"会社名": name, "公式サイト": site, "フォーム有無": "", "reCAPTCHA": "",
           "営業お断り検出": "", "店舗数抽出": "", "使用フォームURL": "", "エラー": ""}
    try:
        top = fetch(site)
    except Exception as e:
        row["エラー"] = f"top取得失敗: {type(e).__name__}"
        try:
            from common import is_net_error
            row["_net_error"] = is_net_error(e)
        except Exception:
            row["_net_error"] = False
        return row
    for pat in STORE_PATTERNS:
        m = re.search(pat, re.sub(r"<[^>]+>", " ", top))
        if m:
            row["店舗数抽出"] = m.group(0)
            break
    # 店舗一覧ページを探して住所数を数える（店舗数の近似）
    try:
        lp = LinkParser(); lp.feed(top)
        from urllib.parse import urljoin as _uj
        for href, text in lp.links:
            if href and any(k in text for k in ["店舗一覧", "店舗情報", "店舗案内", "ショップリスト"]) or (href and any(k in href.lower() for k in ["shoplist", "store-list", "tenpo"])):
                shop_html = fetch(_uj(site, href))
                cnt = len(re.findall(r"〒\s?\d{3}-\d{4}", shop_html))
                if cnt:
                    row["店舗数抽出"] = (row["店舗数抽出"] + " " if row["店舗数抽出"] else "") + f"店舗一覧の住所数={cnt}"
                break
    except Exception:
        pass
    pages = [known_form] if known_form else find_form_pages(top, site)
    if not pages:
        row["フォーム有無"] = "候補リンクなし"
        return row
    for url in pages:
        try:
            html = fetch(url)
        except Exception:
            continue
        text = re.sub(r"<[^>]+>", " ", html)
        if "<form" in html.lower():
            row["フォーム有無"] = "あり"
            row["使用フォームURL"] = url
            if re.search(r"私はロボットではありません|recaptcha/api2|g-recaptcha[\s\S]{0,200}data-size", html, re.I):
                row["reCAPTCHA"] = "v2(止まる可能性)"
            elif re.search(r"recaptcha|hcaptcha|g-recaptcha", html, re.I):
                row["reCAPTCHA"] = "v3等(止まらない見込み)"
            for pat in NG_PATTERNS:
                if re.search(pat, text):
                    row["営業お断り検出"] = "検出"
                    break
            return row
        if not row["フォーム有無"]:
            row["フォーム有無"] = "ページはあるがform要素なし"
            row["使用フォームURL"] = url
    return row

TARGETS = [
    # (会社名, 公式サイト, 既知フォームURL) A
    ("株式会社M'sアイブロウ", "https://ms-eyebrow.co.jp/", "https://ms-eyebrow.co.jp/franchise/"),
    ("株式会社bakuten", "https://bakuten-personal.com/", "https://bakuten-personal.com/contact/"),
    ("株式会社ひととこむ", "https://www.ratgym.jp/", "https://www.ratgym.jp/for-media/"),
    ("合同会社オキシト", "https://kirei-select.com", "https://kirei-select.com/franchise.html"),
    ("株式会社ポラリス", "https://polaris-academia.co.jp/", "https://polaris-academia.co.jp/fcform/"),
    # B
    ("株式会社ピーターパン", "https://peaterpan.com/", None),
    ("株式会社河童ラーメン本舗", "https://kappa-ramen-hompo.com/", None),
    ("有限会社なりたけ", "https://naritake.co.jp/", "https://naritake.co.jp/contact/"),
    ("株式会社アークミリア（PURE CUT）", "https://purecut.co.jp/", "https://purecut.co.jp/contact/"),
    ("株式会社和光", "https://www.taro-hana.com/", "https://www.taro-hana.com/contact/"),
    ("株式会社Sign（オレンジグループ）", "https://sign-orangegroup.com/", "https://sign-orangegroup.com/contact/"),
    ("株式会社誠", "https://www.ma-ko-to.jp/", "https://www.ma-ko-to.jp/contact02/"),
    ("ビオスグループ株式会社", "https://bios-inc.jp/", "https://bios-inc.jp/contact/"),
    ("TSCホリスティック株式会社", "https://www.ami-ida.com/", "https://www.ami-ida.com/contact/"),
    ("株式会社フィットアカデミー", "https://fitac.jp/", "https://fitac.jp/contact/"),
    ("ノアインドアステージ株式会社", "https://noahis.com/", "https://noahis.com/inquiry"),
    ("有限会社ほおずき", "https://chiaki-hozuki.co.jp/", "https://chiaki-hozuki.co.jp/contact"),
    ("株式会社スパサンフジ", "https://www.spasanfuji.co.jp/", "https://www.yurakirari.com/contact.php"),
    ("株式会社浅野屋", "https://b-asanoya.com/", None),
    ("株式会社らかんスタジオ", "https://www.laquan.com/", "https://www.laquan.com/faq/inquiry.html"),
]

if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "screener_v1_result.csv"
    rows = []
    t0 = time.time()
    for name, site, form in TARGETS:
        r = analyze(name, site, form)
        rows.append(r)
        print(f"{name}: form={r['フォーム有無']} captcha={r['reCAPTCHA']} ng={r['営業お断り検出']} stores={r['店舗数抽出']} err={r['エラー']}", flush=True)
        time.sleep(1)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    print(f"完了: {len(rows)}社 / 所要 {time.time()-t0:.0f}秒 -> {out}")
