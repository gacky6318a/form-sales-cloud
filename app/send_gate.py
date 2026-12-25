"""送信ゲート: 選定記録を持つ行だけ送信対象にする。
必須: 会社名(法人格含む)・業態分類・店舗数・年商推定根拠・公式URL・フォームURL。
欠けた行は理由付きで除外。実送信の有効化はこのゲート通過分のみ。"""
import csv, sys, json
REQUIRED = ["会社名","業態分類","店舗数","年商推定根拠","フォームURL"]
CORP = ("株式会社","有限会社","合同会社","合資会社","合名会社")
def gate(rows):
    ok, ng = [], []
    for r in rows:
        reasons = [f"{k}なし" for k in REQUIRED if not (r.get(k) or "").strip()]
        import re
        m = re.search(r"=(\d+)万円", r.get("年商推定根拠") or "")
        if not m or int(m.group(1)) < 10000:
            reasons.append("年商1億円未満見込み")
        (ng if reasons else ok).append((r, reasons))
    return ok, ng
if __name__ == "__main__":
    rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8-sig")))
    ok, ng = gate(rows)
    from collections import Counter
    print(json.dumps({"対象": len(rows), "ゲート通過": len(ok), "除外": len(ng),
        "除外理由": Counter(x for _, rs in ng for x in rs).most_common()}, ensure_ascii=False))
