# -*- coding: utf-8 -*-
"""メール確認プログラム（読み取り専用）
送信元メールアドレスの受信箱を読み、送信先企業からの自動返信・返信・停止希望を抽出して
mail_check_result.csv に書き出す。メールボックスは一切変更しない。
2回目以降は前回の続き（新しいメールだけ）を確認する。
"""
import imaplib, email, csv, json, os, re, sys
from email.header import decode_header
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "..", "config", "mail_config.json")
STATE_PATH = os.path.join(BASE, "..", "data", "mail_state.json")
OUT_PATH = os.path.join(BASE, "..", "data", "mail_check_result.csv")
WINDOW = 2000  # 初回は新しい順に直近この件数だけを確認する（日付検索は移行済みボックスで効かないため）

AUTO_SUBJECT = re.compile(r"お問い?合わせありがとう|お問い?合わせを受け付け|お問合せありがとう|受付完了|受け付けました|自動返信|送信完了|ご連絡ありがとう")
STOP_SUBJECT = re.compile(r"配信停止|送信停止|営業お断り|迷惑|クレーム|二度と|送らないで|受信拒否")

def dec(v):
    if not v: return ""
    out = ""
    try:
        parts = decode_header(v)
    except Exception:
        return str(v)
    for b, enc in parts:
        if isinstance(b, bytes):
            done = False
            for cand in (enc, "utf-8", "iso-2022-jp", "shift_jis"):
                if not cand: continue
                try:
                    out += b.decode(cand); done = True; break
                except Exception:
                    continue
            if not done:
                out += b.decode("utf-8", "replace")
        else:
            out += b
    return re.sub(r"\s+", " ", out).strip()

LEGAL = ["株式会社", "有限会社", "合同会社", "医療法人社団", "医療法人",
          "一般社団法人", "一般財団法人", "社団法人", "財団法人", "特定非営利活動法人", "NPO法人"]

def stem_of(name):
    """法人格と括弧書きを外した名前（差出人名は法人格なしで来ることが多いため）"""
    s = re.split(r"[（(]", name)[0].strip()
    for lg in LEGAL:
        if s.startswith(lg): s = s[len(lg):]
        if s.endswith(lg): s = s[:-len(lg)]
    return s.strip()

def load_targets():
    """同じフォルダと send_logs/ のCSVから、会社名とフォームURLのドメインを集める"""
    names, domains = {}, {}
    cands = []
    for fn in os.listdir(BASE):
        if fn.lower().endswith(".csv") and fn != os.path.basename(OUT_PATH):
            cands.append(os.path.join(BASE, fn))
    logs = os.path.join(BASE, "send_logs")
    if os.path.isdir(logs):
        for fn in os.listdir(logs):
            if fn.lower().endswith(".csv"):
                cands.append(os.path.join(logs, fn))
    for path in cands:
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    name = (row.get("会社名") or "").strip()
                    url = (row.get("フォームURL") or "").strip()
                    if not name: continue
                    names[name] = True
                    if url:
                        d = urlparse(url).netloc.lower().replace("www.", "")
                        if d: domains[d] = name
        except Exception:
            pass
    stems = {}
    for nm in names:
        st = stem_of(nm)
        if len(st) >= 3: stems[st] = nm
    return names, domains, stems

def main():
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    if not cfg.get("password"):
        print("mail_config.json の \"password\" に、ウェブメールと同じパスワードを入れて保存してから実行してください。")
        return
    names, domains, stems = load_targets()
    stems_sorted = sorted(stems.items(), key=lambda kv: -len(kv[0]))
    print(f"送信先リスト: 会社名 {len(names)}件 / ドメイン {len(domains)}件を読み込み")
    M = imaplib.IMAP4_SSL(cfg.get("host", "sv13107.xserver.jp"), int(cfg.get("port", 993)), timeout=30)
    M.login(cfg["username"], cfg["password"])
    print("ログインOK")
    M.select("INBOX", readonly=True)
    state = {}
    if os.path.exists(STATE_PATH):
        try: state = json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception: state = {}
    typ, data = M.status("INBOX", "(UIDVALIDITY)")
    uidv = data[0].decode() if data and data[0] else ""
    last_uid = int(state.get("last_uid", 0)) if state.get("uidvalidity") == uidv else 0
    typ, data = M.uid("SEARCH", None, "ALL")
    all_uids = sorted(int(x) for x in (data[0].split() if data and data[0] else []))
    if last_uid:
        uids = [u for u in all_uids if u > last_uid]
        print(f"前回の続きから確認（新しいメール {len(uids)}件）")
    else:
        uids = all_uids[-2000:]
        print(f"初回確認（新しい順に直近{len(uids)}件を確認）")
    rows, n_auto, n_reply, n_stop = [], 0, 0, 0
    max_uid = last_uid
    for _n, u in enumerate(uids, 1):
        if _n % 200 == 0:
            print(f"  ...{_n}/{len(uids)}件を確認中", flush=True)
        max_uid = max(max_uid, u)
        typ, d = M.uid("FETCH", str(u), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        if not d or not d[0]: continue
        msg = email.message_from_bytes(d[0][1])
        frm, sub, date = dec(msg.get("From")), dec(msg.get("Subject")), dec(msg.get("Date"))
        m = re.search(r"@([A-Za-z0-9.\-]+)", frm)
        dom = m.group(1).lower().replace("www.", "") if m else ""
        company = domains.get(dom, "")
        if not company and dom:
            for d, nm in domains.items():
                if dom.endswith("." + d): company = nm; break
        if not company:
            for nm in names:
                if nm and (nm in frm or nm in sub):
                    company = nm; break
        if not company:
            for st, nm in stems_sorted:
                if st in frm or st in sub:
                    company = nm; break
        if STOP_SUBJECT.search(sub):
            judge = "要対応（停止・クレーム疑い）"; n_stop += 1
        elif AUTO_SUBJECT.search(sub) and (company or "お問い" in sub or "受付" in sub):
            judge = "自動返信（到達の証拠）"; n_auto += 1
        elif company:
            judge = "先方からの返信"; n_reply += 1
        else:
            continue  # 送信と無関係なメールは数だけ数えて中身は記録しない
        rows.append({"日時": date, "発信者": frm, "件名": sub, "判定": judge, "会社名": company})
    M.logout()
    new_file = not os.path.exists(OUT_PATH)
    with open(OUT_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["日時", "発信者", "件名", "判定", "会社名"])
        if new_file: w.writeheader()
        w.writerows(rows)
    import sys as _sys, os as _os
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from common import atomic_write_json
    atomic_write_json(STATE_PATH, {"uidvalidity": uidv, "last_uid": max_uid})
    print(f"結果: 自動返信 {n_auto}件 / 先方からの返信 {n_reply}件 / 要対応 {n_stop}件")
    print(f"{OUT_PATH} に書き出しました。このファイルをClaudeに送ってください。")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("エラー:", type(e).__name__, str(e)[:200])
    import os, sys
    if os.environ.get("FORM_SALES_INTERACTIVE") == "1" and sys.stdin.isatty() and os.environ.get("FORM_SALES_UNATTENDED") != "1":
        input("Enterキーで閉じます")
