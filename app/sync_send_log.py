"""送信結果を台帳へ即時記録する。logs/send_logs/send_log_latest.csv を
シート「送信ログ」タブへ追記。秘密情報は環境変数。"""
import csv, json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from sheet_client import SheetClient

def main():
    log = Path(__file__).parent.parent / "logs" / "send_logs" / "send_log_latest.csv"
    if not log.exists():
        print(json.dumps({"記録": 0, "理由": "ログなし"}, ensure_ascii=False)); return
    rows = list(csv.reader(open(log, encoding="utf-8-sig")))
    if len(rows) < 2:
        print(json.dumps({"記録": 0}, ensure_ascii=False)); return
    cfg = {"webhook_url": os.environ.get("SHEET_WEBHOOK_URL", ""),
           "token": os.environ.get("SHEET_TOKEN", "")}
    client = SheetClient(cfg)
    client.append("送信ログ", rows[1:])
    client.flush()
    print(json.dumps({"記録": len(rows) - 1}, ensure_ascii=False))

if __name__ == "__main__":
    main()
