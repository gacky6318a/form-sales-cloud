# screener_v3: v2 + フェルミ推定（業種別1店舗売上×店舗数→年商層） + FC募集兆候の検出 + B向け自動判定
import re
import importlib.util
spec = importlib.util.spec_from_file_location("s2", str(__import__("pathlib").Path(__file__).parent / "screener_v2.py"))
s2 = importlib.util.module_from_spec(spec); spec.loader.exec_module(s2)

# 業種別 1店舗あたり年商（百万円）: (中央, 低, 高)
FERMI = {
    "ラーメン": (30, 20, 45), "焼肉": (60, 40, 90), "居酒屋": (45, 30, 70),
    "うどん・そば": (35, 25, 50), "ベーカリー": (35, 25, 55), "カフェ": (30, 20, 45),
    "美容室": (18, 12, 28), "理容室": (15, 10, 22), "カット専門": (15, 10, 22),
    "整体・整骨": (15, 10, 22), "リラクゼーション": (12, 8, 18),
    "パーソナルジム": (12, 8, 20), "フィットネス・ヨガ": (25, 15, 40),
    "学習塾": (25, 15, 40), "スクール": (40, 25, 60), "写真スタジオ": (100, 70, 140),
    "温浴施設": (250, 180, 350), "介護・福祉": (50, 35, 75), "買取": (60, 40, 100),
    "飲食その他": (40, 25, 60), "サービスその他": (25, 15, 40),
}
FC_LINK_PAT = re.compile(r"フランチャイズ|加盟店募集|加盟募集|franchise|/fc[./]|/fc$|kamei", re.I)
STORE_PATTERNS = [
    re.compile(r"(?:全国|全|国内|直営)\s*(\d{1,4})\s*(店舗|店|院|校|施設|教室|サロン)"),
    re.compile(r"(\d{1,4})\s*(店舗|店|院|校|施設|教室|サロン)を展開"),
    re.compile(r"(\d{1,4})(店舗|店|院|校|施設|教室|サロン)展開"),
]

def tier_of(man_hyaku):
    if man_hyaku < 100: return "対象外(1億未満)"
    if man_hyaku < 300: return "1-3億(¥25,000)"
    if man_hyaku < 500: return "3-5億(¥30,000)"
    if man_hyaku < 1000: return "5-10億(¥35,000)"
    return "10億以上(¥48,000)"

def analyze3(name, url, industry):
    r = s2.analyze(name, url)
    # FC兆候: トップページのリンクを走査
    fc = ""
    try:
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
    r["FC兆候"] = fc
    # 店舗数（明記型を優先）
    n = None
    src = r.get("店舗数抽出", "")
    m = re.search(r"(?:全国|全|国内)\s*(\d{1,4})", src)
    if m: n = int(m.group(1))
    r["店舗数_明記"] = n if n is not None else ""
    # フェルミ推定
    mid, low, high = FERMI.get(industry, FERMI["サービスその他"])
    r["業種"] = industry
    if n:
        est_mid, est_high = n * mid, n * high
        r["年商フェルミ推定"] = f"約{est_mid/100:.1f}億円(上限目安{est_high/100:.1f}億)"
        r["推定単価層"] = tier_of(est_mid)
        r["_est_high"] = est_high
    else:
        r["年商フェルミ推定"] = "店舗数不明のため未推定"
        r["推定単価層"] = ""
        r["_est_high"] = None
    # B向け自動判定
    if r["営業お断り検出"]:
        j = "対象外(営業お断り)"
    elif fc == "兆候あり" and n is not None and 3 <= n <= 49 and r["フォーム有無"] == "あり":
        j = "有望(FC実施済み・拡大悩み確認対象)"
    elif n is not None and n >= 50:
        j = "対象外(50店以上)"
    elif n is not None and n < 3:
        j = "対象外(3店未満)"
    elif r["_est_high"] is not None and r["_est_high"] < 100:
        j = "対象外濃厚(年商1億未満の見込み)"
    elif n is not None and 3 <= n <= 29 and r["フォーム有無"] == "あり":
        j = "有望(Bコア)"
    elif n is not None and 30 <= n <= 49:
        j = "慎重枠(30-49店)"
    else:
        j = "要確認"
    r["自動判定"] = j
    del r["_est_high"]
    return r
