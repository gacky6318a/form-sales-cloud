import csv, importlib.util, re, time
spec = importlib.util.spec_from_file_location("s3", str(__import__("pathlib").Path(__file__).parent / "screener_v3.py"))
s3 = importlib.util.module_from_spec(spec); spec.loader.exec_module(s3)
s3.FERMI.update({"歯科": (90, 60, 140), "美容クリニック": (150, 90, 250), "自由診療クリニック": (150, 90, 250),
                 "訪問看護": (40, 25, 60), "食品スーパー": (800, 500, 1200), "書店": (120, 70, 200),
                 "楽器店": (150, 90, 250), "アパレル": (60, 35, 100), "携帯電話ショップ": (100, 60, 160),
                 "メガネ": (50, 30, 80), "ペットショップ": (60, 35, 100), "結婚相談所": (15, 8, 25),
                 "レンタルスペース": (10, 5, 18), "宿泊施設": (150, 90, 250), "リフォーム": (80, 45, 140),
                 "不動産": (60, 35, 100), "自動車販売・整備": (200, 120, 350), "ハウスクリーニング": (12, 7, 20),
                 "資格・予備校": (60, 35, 100), "葬儀": (120, 80, 200)})
def map_ind(x):
    x = x or ""
    for k in ["歯科", "美容クリニック", "自由診療クリニック", "訪問看護", "食品スーパー", "書店", "楽器店",
              "アパレル", "携帯電話ショップ", "メガネ", "ペットショップ", "結婚相談所", "レンタルスペース",
              "宿泊施設", "リフォーム", "不動産", "自動車販売・整備", "ハウスクリーニング", "資格・予備校", "葬儀"]:
        if k in x: return k
    for k, v in {"写真": "写真スタジオ", "テニス": "スクール", "音楽": "スクール", "英会話": "スクール",
                 "語学": "スクール", "ダンス": "スクール", "プログラミング": "スクール", "幼児": "スクール",
                 "塾": "学習塾", "介護": "介護・福祉", "温浴": "温浴施設", "買取": "買取", "リユース": "買取"}.items():
        if k in x: return v
    return x
def tier_of(man):
    if man < 100: return "対象外(1億未満)"
    if man < 300: return "1-3億(¥25,000)"
    if man < 500: return "3-5億(¥30,000)"
    if man < 1000: return "5-10億(¥35,000)"
    return "10億以上(¥48,000)"
def memo_num(memo):
    m = re.search(r"(\d{1,3})\s*(店舗|店|院|校|施設|教室|サロン|拠点)", memo or "")
    return int(m.group(1)) if m else None

FILES = {"seeds_c_medical_life.csv": "B", "seeds_c_retail_edu.csv": "B", "seeds_c_fcportal.csv": "A"}
seeds = []
for fn, seg in FILES.items():
    with open(fn, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            row["_seg"] = seg; seeds.append(row)
print(f"種リスト合計: {len(seeds)}社", flush=True)
out = []
t0 = time.time()
for i, sd in enumerate(seeds, 1):
    name, url = sd["名前"], sd["URL"]
    ind = map_ind(sd.get("業種", ""))
    try:
        r = s3.analyze3(name, url, ind)
    except Exception as e:
        r = {"会社名": name, "公式サイト": url, "フォーム有無": "", "reCAPTCHA": "", "営業お断り検出": "",
             "店舗数抽出": "", "使用フォームURL": "", "エラー": str(type(e).__name__), "FC兆候": "", "店舗数_明記": "",
             "業種": ind, "年商フェルミ推定": "", "推定単価層": "", "自動判定": "要確認"}
    n = r["店舗数_明記"] if isinstance(r["店舗数_明記"], int) else None
    n_src = "公式サイト明記" if n else ""
    if n is None:
        n = memo_num(sd.get("店舗数メモ", "")); n_src = "種メモ" if n else ""
    high = None
    if n and not r["推定単価層"]:
        mid, low, hi = s3.FERMI.get(ind, s3.FERMI["サービスその他"])
        r["年商フェルミ推定"] = f"約{n*mid/100:.1f}億円(上限目安{n*hi/100:.1f}億)"
        r["推定単価層"] = tier_of(n * mid); high = n * hi
    elif n:
        mid, low, hi = s3.FERMI.get(ind, s3.FERMI["サービスその他"]); high = n * hi
    if r["営業お断り検出"]: j = "対象外(営業お断り)"
    elif n is not None and n >= 50: j = "対象外(50店以上)"
    elif n is not None and n < 3: j = "対象外(3店未満)"
    elif high is not None and high < 100: j = "対象外濃厚(年商1億未満の見込み)"
    elif n is not None and 3 <= n <= 29 and r["フォーム有無"] == "あり": j = "有望"
    elif n is not None and 30 <= n <= 49: j = "慎重枠(30-49店)"
    else: j = "要確認"
    r["自動判定"] = j
    r["店舗数_確定"] = f"{n}({n_src})" if n else "不明"
    r["セグメント"] = sd["_seg"]; r["本社エリア"] = sd.get("本社エリア", "")
    r["備考"] = sd.get("備考", ""); r["店舗数メモ"] = sd.get("店舗数メモ", "")
    out.append(r)
    print(f"[{i}/{len(seeds)}] {name}: {j} / 店舗{r['店舗数_確定']} / form={r['フォーム有無']} / {r['推定単価層']}", flush=True)
    time.sleep(0.5)
fields = ["会社名", "セグメント", "業種", "本社エリア", "店舗数_確定", "フォーム有無", "使用フォームURL", "reCAPTCHA",
          "営業お断り検出", "FC兆候", "年商フェルミ推定", "推定単価層", "自動判定", "備考", "公式サイト", "エラー"]
with open("batch4_result.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore"); w.writeheader(); w.writerows(out)
print(f"完了: {len(out)}社 / 所要 {time.time()-t0:.0f}秒", flush=True)
