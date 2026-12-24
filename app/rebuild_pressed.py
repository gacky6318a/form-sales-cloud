# -*- coding: utf-8 -*-
"""押下済み記録をシート送信ログから再構築する（二重送信防止）。
状態をリポジトリに持たず、Actions実行のたびにシートから作り直す。
秘密情報は環境変数 SHEET_WEBHOOK_URL / SHEET_TOKEN（GitHub Secrets）。"""
import csv, json, os, sys, urllib.parse, urllib.request
from pathlib import Path

PRESSED_STATES = ("送信実行", "送信未確認", "手動送信")

def read_tab(tab):
    base = os.environ.get("SHEET_WEBHOOK_URL", "")
    if not base:
        raise RuntimeError("SHEET_WEBHOOK_URL未設定")
    qs = urllib.parse.urlencode(
        {"action": "read", "tab": tab, "token": os.environ.get("SHEET_TOKEN", "")})
    url = base + ("&" if "?" in base else "?") + qs
    with urllib.request.urlopen(url, timeout=120) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not isinstance(result, dict) or not result.get("ok") or "rows" not in result:
        raise RuntimeError(f"シート読み取り応答が不正: {str(result)[:200]}")
    return [[("" if c is None else str(c)) for c in row] for row in result["rows"]]

def main():
    rows = read_tab("送信ログ")
    header = rows[0] if rows else []
    idx = {h: i for i, h in enumerate(header)}
    out = Path(__file__).parent.parent / "data" / "pressed_log.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    seen, kept = set(), 0
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["日時", "会社名", "フォームURL", "状態"])
        for r in rows[1:]:
            r = r + [""] * (len(header) - len(r))
            state = r[idx.get("状態", 3)] if "状態" in idx else ""
            name = r[idx.get("会社名", 1)] if "会社名" in idx else ""
            if not name or not any(s in state for s in PRESSED_STATES):
                continue
            if name in seen:
                continue
            seen.add(name); kept += 1
            w.writerow([r[idx.get("日時", 0)], name,
                        r[idx.get("フォームURL", 2)], state])
    print(json.dumps({"送信ログ行数": len(rows) - 1, "押下済み会社数": kept},
                     ensure_ascii=False))

if __name__ == "__main__":
    main()
