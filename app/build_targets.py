# -*- coding: utf-8 -*-
"""送信対象をシートから組み立てる。選定記録を落とさない抽出。
送信リスト（会社名・フォームURL）にスクリーニング（業態・店舗数・公式URL）を
会社名で突き合わせ、年商推定根拠（業態別1店舗平均×店舗数）を付ける。
出力: data/targets_ready.csv。秘密情報は環境変数（GitHub Secrets）。"""
import csv, json, os
from pathlib import Path
from rebuild_pressed import read_tab

SALES_PER_STORE = {
    '飲食': (3000, 4), '美容・サロン': (1800, 6), 'フィットネス・健康': (6000, 2),
    '教育・スクール': (2400, 5), '医療・ヘルスケア': (3000, 4),
    '生活サービス・その他': (3000, 4), '小売・専門店': (8000, 2),
    'FCポータル': (3000, 2),
}

def to_dicts(rows):
    if not rows:
        return []
    head = rows[0]
    return [dict(zip(head, r + [""] * (len(head) - len(r)))) for r in rows[1:]]

def main():
    scr = {r["会社名"]: r for r in to_dicts(read_tab("スクリーニング"))}
    lst = to_dicts(read_tab("送信リスト"))
    out_rows = []
    for r in lst:
        name = r.get("会社名", "")
        s = scr.get(name, {})
        ind, stores = s.get("業態分類", ""), s.get("店舗数", "")
        basis = ""
        if ind in SALES_PER_STORE and str(stores).isdigit():
            per, _ = SALES_PER_STORE[ind]
            basis = f"{ind}1店舗平均{per}万円×{stores}店={per * int(stores)}万円"
        out_rows.append({
            "会社名": name, "業態分類": ind, "店舗数": stores,
            "年商推定根拠": basis, "公式URL": s.get("公式サイトURL", ""),
            "フォームURL": r.get("フォームURL", "") or s.get("フォームURL", ""),
            "セグメント": r.get("セグメント", ""),
            "件名": "",
            "本文": os.environ.get("COPY_B" if r.get("セグメント") == "B" else "COPY_A", ""),
        })
    out = Path(__file__).parent.parent / "data" / "targets_ready.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()) if out_rows else
                           ["会社名", "業態分類", "店舗数", "年商推定根拠",
                            "公式URL", "フォームURL", "セグメント"])
        w.writeheader(); w.writerows(out_rows)
    print(json.dumps({"送信対象": len(out_rows),
                      "スクリーニング一致": sum(1 for r in out_rows if r["業態分類"])},
                     ensure_ascii=False))

if __name__ == "__main__":
    main()
