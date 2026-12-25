# 送信プログラム PC版 v2.0: 企業フォームへの自動入力（Playwright、LLM不使用）
# v2.0変更点: メール欄検出の強化（placeholder/autocomplete併用）、電話・郵便番号の分割欄への桁配分、
# 確認用メール欄・ドメイン分割メール欄への対応、送信前検証の分割欄合算チェック、
# 手動アシストモード（--assist: CAPTCHAや未入力で一時停止し、ユーザーが直して引き継ぐ）
# v2.1変更点: iframe内フォーム対応（抽出・入力・検証・送信を全フレーム対象に）、遅延描画フォームの再抽出、
# 日本語name属性・placeholder・aria-labelでの分類、氏名ゲートの空白正規化＋分割氏名の部分一致許可。
# 既定はドライラン（入力＋スクリーンショットまで、送信ボタンは押さない）。
# 実送信は --submit フラグ必須。sender_config.json の必須項目が空なら実送信は拒否する。
# 高速化: 画像・フォント・メディア・解析タグを遮断し、項目情報は1回のJSで一括取得、入力はname属性セレクタで直接行う。
import csv, json, os, re, sys, time, random, threading, urllib.request
from pathlib import Path
from urllib.parse import urlparse
try:
    from playwright.sync_api import sync_playwright
except ImportError:  # テスト・静的確認用。実送信時に明示エラーにする
    sync_playwright = None
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (append_attempt, append_pressed, atomic_write_csv,
                    load_exclusions, norm_company)

COMPANY_LIMIT_SEC = 60  # 1社の処理上限（秒）。超えたらタブを閉じて次へ進む（固まり対策）

def _cdp_close_pages():
    # CDPのHTTP窓口から固まったタブを閉じる（固まった処理はタブを閉じると例外になって落ちる）。
    # 最後のタブを閉じるとChrome自体が終了してしまうので、先に空タブを1枚開けておく。
    try:
        _req = urllib.request.Request("http://localhost:9222/json/new?about:blank", method="PUT")
        urllib.request.urlopen(_req, timeout=5).read()
    except Exception: pass
    try:
        with urllib.request.urlopen("http://localhost:9222/json/list", timeout=5) as r:
            targets = json.loads(r.read().decode("utf-8", "replace"))
        for t in targets:
            if t.get("type") == "page" and "about:blank" not in (t.get("url") or ""):
                try: urllib.request.urlopen(f"http://localhost:9222/json/close/{t['id']}", timeout=5).read()
                except Exception: pass
    except Exception: pass

BASE = Path(__file__).parent
LOG_DIR = BASE / ".." / "logs" / "send_logs"; LOG_DIR.mkdir(parents=True, exist_ok=True)

SENT_STATUSES = ("送信実行", "送信未確認", "手動送信（完了確認）", "手動送信（未確認）",
                 "送信失敗（エラー表示）")
PRESSED_LOG = BASE / ".." / "data" / "pressed_log.csv"
def load_already_sent():
    """押下済み会社（正規化キー）の集合。根拠は追記専用pressed_log.csv +
    sent_names + 過去送信ログ。send_log_latest.csv上書きで消えない。"""
    try:
        return load_exclusions(BASE / ".." / "data", LOG_DIR)["names"]
    except Exception:
        return set()
SHOT_DIR = BASE / ".." / "logs" / "send_shots"; SHOT_DIR.mkdir(exist_ok=True)

NAME_RULES = [
    ("postal", [r"zip", r"postal", r"yuubin", r"postcode"]),
    ("subject", [r"subject", r"kenmei"]),
    ("department", [r"dept", r"department", r"busho", r"division"]),
    ("title", [r"position", r"yakushoku", r"job_?title"]),
    ("prefecture", [r"pref", r"todofuken"]),
    ("address", [r"address", r"jusho", r"location"]),
    ("industry", [r"industry", r"gyoshu", r"business_type", r"kigyo"]),
    ("employees", [r"employee", r"shain", r"ninnzu", r"staff"]),
    ("body", [r"message", r"body", r"comment", r"inquiry", r"toiawase", r"naiyou", r"detail", r"content"]),
    ("email", [r"e-?mail", r"mail"]),
    ("phone", [r"tel", r"phone", r"keitai", r"denwa"]),
    ("website", [r"website", r"home_?page", r"url"]),
    ("company", [r"company", r"corp", r"kaisha", r"houjin", r"organization", r"dantai"]),
    ("name", [r"name", r"shimei", r"onamae", r"namae", r"(?:^|[^a-z])sei(?:$|[^a-z])", r"(?:^|[^a-z])mei(?:$|[^a-z])"]),
]
LABEL_RULES = [
    ("postal", [r"郵便番号", r"郵便"]),
    ("department", [r"部署"]),
    ("title", [r"役職", r"肩書"]),
    ("prefecture", [r"都道府県"]),
    ("address", [r"住所", r"所在地"]),
    ("industry", [r"業種", r"事業内容"]),
    ("employees", [r"従業員数", r"社員数", r"従業員"]),
    ("company", [r"会社名", r"法人名", r"御社名", r"貴社名", r"企業名", r"団体名", r"組織名", r"屋号"]),
    ("subject", [r"件名", r"タイトル", r"用件", r"題名", r"表題"]),
    ("website", [r"ホームページ", r"ウェブサイト", r"サイトURL", r"URL"]),
    ("name", [r"お名前", r"氏名", r"担当者", r"ご担当", r"名前", r"代表者", r"姓名", r"姓"]),
    ("email", [r"メール", r"e-mail", r"email", r"Ｅメール"]),
    ("phone", [r"電話", r"携帯"]),
    ("body", [r"お問い合わせ内容", r"ご相談内容", r"内容", r"メッセージ", r"本文", r"詳細"]),
]
KANA_PAT = re.compile(r"kana|furigana|フリガナ|ふりがな|かな|カナ", re.I)
SCROLL_JS = """() => new Promise(res => {
  let y = 0; const h = document.body ? document.body.scrollHeight : 0;
  const step = () => { y += 800; window.scrollTo(0, y);
    if (y < h && y < 16000) setTimeout(step, 100);
    else { window.scrollTo(0, 0); res(true); } };
  step();
})"""
BLOCK_TYPES = {"image", "media", "font"}
BLOCK_HOSTS = ("google-analytics", "googletagmanager", "facebook.net", "doubleclick", "hotjar", "clarity.ms", "youtube", "instagram", "twitter.com", "tiktok")

EXTRACT_JS = r"""
() => {
  const out = [];
  const labelOf = (e) => {
    let t = '';
    if (e.id) { const l = document.querySelector(`label[for="${e.id}"]`); if (l) t = l.innerText; }
    if (!t) { const c = e.closest('label,p,tr,li,dt,dd,div'); if (c) t = c.innerText.slice(0, 60); }
    return (t || '').replace(/\\s+/g, ' ');
  };
  document.querySelectorAll('input, textarea, select').forEach((e, i) => {
    out.push({i, tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || 'text').toLowerCase(),
      name: e.getAttribute('name') || '', id: e.id || '', ph: e.getAttribute('placeholder') || '',
      al: e.getAttribute('aria-label') || '', ti: e.getAttribute('title') || '',
      label: labelOf(e), maxLength: e.maxLength || -1, required: !!(e.required || e.getAttribute('aria-required') === 'true'),
      autocomplete: e.getAttribute('autocomplete') || '', vis: !!(e.getClientRects && e.getClientRects().length),
      options: e.tagName === 'SELECT' ? [...e.options].map(o => o.text) : []});
  });
  return out;
}
"""

AUDIT_JS = r"""
() => {
  const out = [];
  const labelOf = (e) => {
    let t = '';
    if (e.id) { const l = document.querySelector(`label[for="${e.id}"]`); if (l) t = l.innerText; }
    if (!t) { const c = e.closest('label,p,tr,li,dt,dd,div'); if (c) t = c.innerText.slice(0, 60); }
    return (t || '').replace(/\\s+/g, ' ');
  };
  document.querySelectorAll('input, textarea').forEach((e) => {
    const type = (e.getAttribute('type') || 'text').toLowerCase();
    if (type === 'hidden' || type === 'submit' || type === 'button') return;
    if ((type === 'radio' || type === 'checkbox') && !e.checked) return;
    if (!(e.getClientRects && e.getClientRects().length)) return;
    out.push({tag: e.tagName.toLowerCase(), type, name: e.getAttribute('name') || '', id: e.id || '',
      ph: e.getAttribute('placeholder') || '', al: e.getAttribute('aria-label') || '', ti: e.getAttribute('title') || '',
      label: labelOf(e), value: e.value || '',
      required: !!(e.required || e.getAttribute('aria-required') === 'true')});
  });
  return out;
}
"""

def classify_text(text, rules):
    for key, pats in rules:
        for p in pats:
            if re.search(p, text, re.I): return key
    return None

QA_JS = r"""
() => {
  const out = [];
  const labelOf = (e) => {
    let t = '';
    if (e.id) { const l = document.querySelector(`label[for="${e.id}"]`); if (l) t = l.innerText; }
    if (!t) { const c = e.closest('label,p,tr,li,dt,dd,div'); if (c) t = c.innerText.slice(0, 60); }
    return (t || '').replace(/\s+/g, ' ').trim();
  };
  document.querySelectorAll('input, textarea, select').forEach((e) => {
    const type = (e.getAttribute('type') || (e.tagName === 'SELECT' ? 'select' : 'text')).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'file'].includes(type)) return;
    if (!(e.getClientRects && e.getClientRects().length)) return;
    if ((type === 'radio' || type === 'checkbox') && !e.checked) return;
    let label = labelOf(e), v = '';
    if (e.tagName === 'SELECT') v = e.selectedIndex >= 0 ? e.options[e.selectedIndex].text : '';
    else if (type === 'radio' || type === 'checkbox') { v = '選択: ' + (label || e.value || ''); label = e.getAttribute('name') || label; }
    else v = e.value || '';
    out.push({label, type, value: v});
  });
  return out;
}
"""

def _interactive():
    """キー入力待ちをしてよいのは対話モード明示時のみ（無人経路では絶対に待たない）。"""
    return os.environ.get("FORM_SALES_INTERACTIVE") == "1" and sys.stdin.isatty()


_HONEYPOT_RE = re.compile(
    r"空のまま|入力しないで|入力不要|honeypot|leave\s+(this|it)\s+blank|"
    r"do\s+not\s+fill|don'?t\s+fill", re.I)

def is_honeypot_field(f):
    """罠欄（ハニーポット）判定。ラベル・name・id・placeholder等に
    「空のままにしてください」系の明示がある欄は絶対に入力しない。"""
    text = " ".join(str(f.get(k) or "") for k in
                    ("label", "name", "id", "ph", "al", "ti"))
    return bool(_HONEYPOT_RE.search(text))

def second_fill_needed(f, filled_fields, plan):
    """必須欄二巡目補完の対象か。一巡目で入力済みの欄と、分割欄
    （電話・郵便・メールを桁配分した plan 対象）は上書きしない。
    上書きすると分割した値が全文で潰れて検証NGになるため。"""
    if f["type"] in ("hidden", "submit", "button", "search",
                     "checkbox", "radio") or f["tag"] == "select":
        return False
    if is_honeypot_field(f):
        return False
    fk = (f.get("frame", 0), f["i"])
    if fk in filled_fields or fk in plan:
        return False
    return bool(f.get("required") or "必須" in f["label"])

def required_fill_value(label, values, subject="", body=""):
    """必須欄の二巡目補完値。ラベルから安全に決まるものだけ返す（推測で埋めない）。
    入力不完全22.9%・検証NG11.4%対策: 件名必須・会社名・氏名・連絡先・本文。"""
    lab = label or ""
    if re.search(r"フリガナ|ふりがな|よみがな|カナ|かな", lab):
        if re.search(r"会社|法人|貴社|御社|企業|団体|屋号", lab):
            return values.get("company_kana", "")
        return values.get("kana", "")
    if re.search(r"件名|タイトル|用件|題名|表題", lab):
        return subject or "お問い合わせ"
    if re.search(r"お問い合わせ内容|ご相談内容|メッセージ|本文|詳細|内容", lab):
        return body or ""
    if re.search(r"会社名|法人名|御社名|貴社名|企業名|団体名|屋号", lab):
        return values.get("company", "")
    if re.search(r"お名前|氏名|担当者|ご担当|代表者|姓名", lab):
        return values.get("name", "")
    if re.search(r"メール|e-?mail", lab, re.I):
        return values.get("email", "")
    if re.search(r"電話|携帯", lab):
        return values.get("phone", "")
    if re.search(r"郵便", lab):
        return values.get("postal", "")
    if re.search(r"都道府県", lab):
        return values.get("prefecture", "")
    if re.search(r"住所|所在地", lab):
        return values.get("address", "")
    if re.search(r"部署", lab):
        return values.get("department", "")
    if re.search(r"役職|肩書", lab):
        return values.get("title", "")
    if re.search(r"ホームページ|ウェブサイト|サイトURL", lab):
        return values.get("website", "")
    if re.search(r"年齢|年代", lab) and not re.search(r"年収|年商|勤続", lab):
        return values.get("age", "")
    if re.search(r"性別", lab):
        return values.get("gender", "")
    if re.search(r"業種|事業内容", lab):
        return values.get("industry", "")
    if re.search(r"従業員|社員数", lab):
        return values.get("employees", "")
    return ""


def run(target_csv, submit=False, limit=0, assist=False, cdp=False, no_skip=False, unattended=False):
    if sync_playwright is None:
        print("!!! playwright が未導入です。install_autostart.bat を管理者実行してください !!!")
        return 1
    if assist and _interactive(): submit = True  # 無人経路ではassistでも待たない
    cfg = json.loads((BASE / ".." / "config" / "sender_config.json").read_text(encoding="utf-8"))
    if submit:
        missing = [k for k in ("sender_email", "sender_phone", "google_form_url") if not cfg.get(k)]
        if missing:
            print(f"実送信を拒否: sender_config.json の {missing} が未設定です"); return
    values = {"company": cfg["sender_company"], "name": cfg["sender_name"],
              "email": cfg["sender_email"], "phone": cfg["sender_phone"],
              "kana": cfg.get("sender_name_kana") or cfg["sender_name"],
              "company_kana": cfg.get("sender_company_kana") or cfg["sender_company"],
              "name_sei": cfg.get("sender_name_sei", ""), "name_mei": cfg.get("sender_name_mei", ""),
              "kana_sei": cfg.get("sender_name_sei_kana", ""), "kana_mei": cfg.get("sender_name_mei_kana", ""),
              "department": cfg.get("sender_department", ""), "title": cfg.get("sender_title", ""),
              "postal": cfg.get("sender_postal", ""), "prefecture": cfg.get("sender_prefecture", ""),
              "address": cfg.get("sender_address", ""), "industry": cfg.get("sender_industry", ""),
              "employees": cfg.get("sender_employees", ""), "website": cfg.get("website", ""),
              "age": cfg.get("sender_age") or "35", "gender": cfg.get("sender_gender") or "男性"}
    if not values["name_sei"]:
        _p = re.split(r"\s+", (values["name"] or "").strip())
        if len(_p) >= 2: values["name_sei"], values["name_mei"] = _p[0], _p[-1]
        else: values["name_sei"] = values["name_mei"] = values["name"]
    if not values["kana_sei"]:
        _p = re.split(r"\s+", (values["kana"] or "").strip())
        if len(_p) >= 2: values["kana_sei"], values["kana_mei"] = _p[0], _p[-1]
        else: values["kana_sei"] = values["kana_mei"] = values["kana"]
    if submit and unattended:
        # 無人モード: YES入力の代替は config/send_config.json の明示フラグ。
        # フラグが立っていない限り送信しない（有効化はユーザーの最終確認後）。
        _enabled = False
        try:
            _enabled = bool(json.loads((BASE / ".." / "config" / "send_config.json")
                                       .read_text(encoding="utf-8")).get("enabled"))
        except Exception:
            _enabled = False
        if not _enabled:
            print("実送信を拒否: 無人モードですが config/send_config.json の "
                  "\"enabled\" が true ではありません"); return
        print("無人モード: send_config.json の enabled=true を確認しました")
    elif submit:
        # キー入力待ちは対話モード明示時のみ。無人経路では待たずに拒否する
        if os.environ.get("FORM_SALES_INTERACTIVE") == "1" and sys.stdin.isatty():
            ans = input("本送信モードです。送信ボタンまで押します。開始するには YES と入力してください: ")
            if ans.strip() != "YES":
                print("中止しました"); return
        else:
            print("実送信を拒否: 対話確認ができない環境です"
                  "（無人送信は --unattended + send_config.json enabled）")
            return
    with open(target_csv, encoding="utf-8-sig") as _f:
        _reader = csv.DictReader(_f)
        _cols = _reader.fieldnames or []
        rows = list(_reader)
    _need = ["会社名", "フォームURL", "件名", "本文"]
    _missing = [c for c in _need if c not in _cols]
    if _missing:
        print(f"エラー: {target_csv} に必要な列がありません（不足: {', '.join(_missing)}）")
        print(f"  このファイルの列: {', '.join(_cols)}")
        print("  スクリーニング用のシードファイル（公式サイトURLの列があるもの）を targets.csv にしていませんか？")
        print("  送信リストは 会社名,フォームURL,件名,本文 の列があるファイルです。")
        return
    if limit: rows = rows[:limit]
    results = []
    qa_path = LOG_DIR / f"qa_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    with open(qa_path, "w", newline="", encoding="utf-8-sig") as _qf:
        csv.writer(_qf).writerow(["会社名", "質問（項目）", "回答（入力値）", "種別"])
    with sync_playwright() as pw:
        launch_kw = {"headless": True}
        proxy_url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if proxy_url:
            u = urlparse(proxy_url)
            launch_kw["proxy"] = {"server": f"{u.scheme}://{u.hostname}:{u.port}",
                                  "username": u.username or "", "password": u.password or ""}
        browser = None
        if cdp:
            # 送信専用Chromeを自分で起動してから接続する（start_chrome.bat は不要）
            import subprocess, urllib.request
            _exe = os.environ.get("SENDER_CHROME_EXE", "")
            if not _exe:
                for _cand in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                              os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")):
                    if os.path.exists(_cand): _exe = _cand; break
            if not _exe:
                raise RuntimeError("Chromeが見つかりませんでした")
            _profile = os.environ.get("SENDER_CHROME_PROFILE") or os.path.expandvars(r"%USERPROFILE%\chrome-sender")
            def _port_open():
                try:
                    urllib.request.urlopen("http://localhost:9222/json/version", timeout=2)
                    return True
                except Exception:
                    return False
            def _launch_chrome():
                import shlex
                _args = [_exe, "--remote-debugging-port=9222", f"--user-data-dir={_profile}"] + shlex.split(os.environ.get("SENDER_CHROME_ARGS", "")) + ["about:blank"]
                subprocess.Popen(_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(30):
                    if _port_open(): break
                    time.sleep(1)
            def _reconnect():
                nonlocal browser, ctx, page
                if not _port_open():
                    _launch_chrome()
                if not _port_open():
                    raise RuntimeError("送信専用Chromeの接続ポートが開きませんでした。開いている送信専用Chrome（chrome-sender）を一度閉じてから、もう一度実行してください")
                browser = pw.chromium.connect_over_cdp("http://localhost:9222")
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                ctx.set_default_timeout(12000)
                page = ctx.new_page()
            try:
                _reconnect()
            except RuntimeError:
                raise
            except Exception as e:
                raise RuntimeError("Chromeに接続できませんでした: " + str(e)[:150])
            _cdp_ready = True
        else:
            _cdp_ready = False
        if not _cdp_ready:
            errs = []
            attempts = [{"channel": "chrome"}, {"channel": "msedge"}]
            for cand in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                         r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                         r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                         r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
                if os.path.exists(cand):
                    attempts.append({"executable_path": cand})
            attempts.append({})
            for extra in attempts:
                try:
                    browser = pw.chromium.launch(**{**launch_kw, **extra, "headless": os.environ.get("FORM_SALES_HEADLESS") == "1"})
                    break
                except Exception as e:
                    errs.append(str(extra) + ": " + str(e)[:150])
            if browser is None:
                raise RuntimeError("ブラウザ起動失敗: " + " | ".join(errs))
            ctx = browser.new_context(ignore_https_errors=True)
            ctx.set_default_timeout(12000)
        def _route(route):
            req = route.request
            u = req.url.lower()
            if "recaptcha" in u or "gstatic" in u or "hcaptcha" in u:
                route.continue_()
            elif req.resource_type in BLOCK_TYPES or any(h in req.url for h in BLOCK_HOSTS):
                route.abort()
            else:
                route.continue_()
        if not assist:
            # CDP（無人送信の本番経路）でも画像・フォント・解析タグを遮断する。
            # 以前は cdp 時に遮断が無効で、ページ読み込みが律速になっていた。
            ctx.route("**/*", _route)
        if not _cdp_ready:
            page = ctx.new_page()
        def beep():
            try:
                import winsound
                winsound.Beep(880, 250); winsound.Beep(880, 250)
            except Exception:
                print("\a", flush=True)
        already_sent = set() if no_skip else load_already_sent()
        if already_sent: print(f"過去ログから送信済み {len(already_sent)}社を検出（二重送信防止で自動スキップします）")
        _queue = list(enumerate(rows, 1))
        _retried = set()
        _qi = 0
        while _qi < len(_queue):
            i, row = _queue[_qi]; _qi += 1
            _is_retry = i in _retried
            name, url = row["会社名"], row["フォームURL"]
            body = row["本文"].replace("{GoogleフォームURL}", cfg["google_form_url"] or "{GoogleフォームURL}")
            body_short = (row.get("本文（短縮）") or "").strip()
            subject = row.get("件名") or ""  # 件名なし運用（必須欄で空欄不可の会社はサイト側エラーとして未送信記録）
            values["subject"] = subject
            if norm_company(name) in already_sent:
                results.append({"会社名": name, "フォームURL": url, "状態": "スキップ（送信済み）", "詳細": "過去ログで送信ボタン押下済みのため二重送信防止", "業態分類": row.get("業態分類", ""), "出典": row.get("出典", "")})
                atomic_write_csv(LOG_DIR / "send_log_latest.csv",
                                 ["会社名", "フォームURL", "状態", "詳細", "業態分類", "出典"], results)
                print(f"[{i}/{len(rows)}] {name}: スキップ（送信済み）")
                continue
            status, detail = "", ""
            t_start = time.time()
            _wd_stop = None; _wd_fired = [False]
            if cdp and not assist:
                _wd_stop = threading.Event()
                def _watchdog(_ev=_wd_stop, _fired=_wd_fired, _nm=name):
                    if not _ev.wait(COMPANY_LIMIT_SEC):
                        _fired[0] = True
                        print(f"\n[見張り] {_nm} の処理が {COMPANY_LIMIT_SEC} 秒を超えたため、タブを閉じて次へ進みます", flush=True)
                        _cdp_close_pages()
                threading.Thread(target=_watchdog, daemon=True).start()
            try:
                if cdp:
                    try:
                        if page.is_closed(): page = ctx.new_page()
                    except Exception:
                        try: page = ctx.new_page()
                        except Exception:
                            try: _reconnect()
                            except Exception: pass
                try:
                    page.goto(url, timeout=15000, wait_until="commit")
                except Exception:
                    page.goto(url, timeout=15000, wait_until="commit")
                try: page.wait_for_selector("form, textarea, input", timeout=8000)
                except Exception: pass
                try: page.wait_for_load_state("networkidle", timeout=700)
                except Exception: pass
                try:
                    _cookie_clicked = page.evaluate("""() => {
                      const all = [...document.querySelectorAll('div,section,aside')];
                      for (const el of all) {
                        const t = el.innerText || '';
                        if (t.length < 800 && /[Cc]ookie|クッキー/.test(t)) {
                          const b = [...el.querySelectorAll('button,a')].find(x => /同意|OK|閉じる|Accept/i.test(x.innerText || ''));
                          if (b) { b.click(); return true; }
                        }
                      }
                      return false;
                    }""")
                    if _cookie_clicked: page.wait_for_timeout(600)
                except Exception: pass
                # フォーム本体が別ページにあるタイプ対策: このページで項目が拾えなければ、
                # 問い合わせ系リンクを1回だけ辿ってから先へ進む（2026-12-10 入力済ゼロ30社の分析から）
                try:
                    _cnt = 0
                    for _fr in list(page.frames):
                        try: _ff = _fr.evaluate(EXTRACT_JS)
                        except Exception: _ff = []
                        _cnt += len([f for f in _ff if f.get("vis", True) and f["type"] not in ("submit", "button", "hidden", "image")])
                    if _cnt < 3:
                        try:
                            page.evaluate(SCROLL_JS); page.wait_for_timeout(800)
                            _cnt = 0
                            for _fr in list(page.frames):
                                try: _ff = _fr.evaluate(EXTRACT_JS)
                                except Exception: _ff = []
                                _cnt += len([f for f in _ff if f.get("vis", True) and f["type"] not in ("submit", "button", "hidden", "image")])
                        except Exception: pass
                    if _cnt < 3:
                        try:
                            _tab = page.evaluate("""() => {
                              const els = [...document.querySelectorAll('button, a, [role="tab"]')];
                              const cand = els.filter(e => {
                                const t = (e.innerText || '').trim();
                                const h = e.getAttribute('href') || '';
                                return t.length <= 20 && /法人|企業|事業者|お問い合わせ|お問合せ/.test(t)
                                       && (h === '' || h.startsWith('#') || h.startsWith('javascript'));
                              });
                              if (cand.length) { cand[0].click(); return true; }
                              return false;
                            }""")
                            if _tab:
                                page.wait_for_timeout(1500)
                                _cnt = 0
                                for _fr in list(page.frames):
                                    try: _ff = _fr.evaluate(EXTRACT_JS)
                                    except Exception: _ff = []
                                    _cnt += len([f for f in _ff if f.get("vis", True) and f["type"] not in ("submit", "button", "hidden", "image")])
                        except Exception: pass
                    if _cnt < 3:
                        _links = page.evaluate("""() => [...document.querySelectorAll('a')].map(e => ({t: (e.innerText || '').trim().slice(0, 40), h: e.href || ''})).filter(x => x.h.startsWith('http'))""")
                        _best = None; _bsc = 2
                        for _l in _links:
                            try:
                                if urlparse(_l["h"]).netloc != urlparse(url).netloc: continue
                            except Exception: continue
                            if _l["h"].rstrip("/") == url.rstrip("/"): continue
                            _sc = 0
                            if re.search(r"お問い合わせ|お問合せ|問い合わせ", _l["t"]): _sc += 3
                            if re.search(r"フォーム|ご相談|資料請求|加盟", _l["t"]): _sc += 2
                            if re.search(r"form|inquiry|toiawase|contact", _l["h"], re.I): _sc += 1
                            if _sc > _bsc: _bsc, _best = _sc, _l["h"]
                        if _best:
                            page.goto(_best, timeout=15000, wait_until="commit")
                            try: page.wait_for_selector("form, textarea, input", timeout=10000)
                            except Exception: pass
                except Exception: pass
                # CAPTCHA判定: v2(チェックボックス型)だけを対象にする。v3(バッジのみ・
                # 見えない方式)は通常送信できるため対象外(2026-12-09 実地で誤判定が判明)
                cap = {"box": False, "badge": False, "txt": False}
                try:
                    cap = page.evaluate("""() => ({
                      box: !!document.querySelector('.g-recaptcha'),
                      badge: !!document.querySelector('.grecaptcha-badge'),
                      txt: ((document.body && document.body.innerText) || '').includes('私はロボットではありません')
                    })""")
                except Exception: pass
                for _fr in list(page.frames)[1:]:
                    try:
                        _c = _fr.evaluate("""() => ({
                          box: !!document.querySelector('.g-recaptcha'),
                          badge: !!document.querySelector('.grecaptcha-badge'),
                          txt: ((document.body && document.body.innerText) || '').includes('私はロボットではありません')
                        })""")
                        cap["box"] = cap.get("box") or _c.get("box"); cap["badge"] = cap.get("badge") or _c.get("badge"); cap["txt"] = cap.get("txt") or _c.get("txt")
                    except Exception: pass
                html = page.content()
                html_cap = bool(re.search(r"recaptcha/api2|g-recaptcha", html))
                captcha = bool(cap.get("box") or cap.get("txt")
                               or (html_cap and not cap.get("badge"))
                               or ("hcaptcha" in html.lower()))
                if captcha and not assist:
                    status, detail = "手動キュー", "reCAPTCHA v2検出"
                else:
                    def _extract_all():
                        _out = []
                        for _fi, _fr in enumerate(list(page.frames)):
                            try: _ff = _fr.evaluate(EXTRACT_JS)
                            except Exception: _ff = []
                            for _f in _ff:
                                _f["frame"] = _fi
                                if _f.get("vis", True): _out.append(_f)
                        return _out
                    fields = _extract_all()
                    filled = set()
                    existed = set()
                    _split_pair = [False]
                    def _pair_scan():
                        _hs = _hm = False
                        for _f in fields:
                            _nm2 = f"{_f['name']} {_f['id']} {_f.get('ph', '')} {_f.get('autocomplete', '')}".lower()
                            _lb2 = _f["label"]
                            if re.search(r"(?:^|[^a-z])sei(?:$|[^a-z])", _nm2) or re.search(r"family|last[_\-]?name", _nm2) or re.match(r"\s*(姓|セイ)([（(・\s:：]|$)", _lb2): _hs = True
                            if re.search(r"(?:^|[^a-z])mei(?:$|[^a-z])", _nm2) or re.search(r"given|first[_\-]?name", _nm2) or re.match(r"\s*(名|メイ)([（(・\s:：]|$)", _lb2): _hm = True
                        _split_pair[0] = _hs and _hm
                    _pair_scan()
                    # 遅延描画フォーム対策: 拾えている項目が弱ければ少し待って再抽出する
                    def _weak(_fs):
                        return len(_fs) < 4 or not any(_f["type"] == "email" or _f["tag"] == "textarea" or "メール" in (_f["label"] + _f["name"] + _f.get("ph", "")) for _f in _fs)
                    if _weak(fields):
                        try: page.wait_for_timeout(2500)
                        except Exception: pass
                        _f2 = _extract_all()
                        if len(_f2) >= len(fields):
                            fields = _f2; _pair_scan()
                    if _weak(fields):
                        try:
                            page.evaluate(SCROLL_JS); page.wait_for_timeout(1500)
                        except Exception: pass
                        _f3 = _extract_all()
                        if len(_f3) > len(fields):
                            fields = _f3; _pair_scan()
                    def classify_field(f):
                        nm = f"{f['name']} {f['id']} {f.get('ph', '')} {f.get('autocomplete', '')} {f.get('al', '')} {f.get('ti', '')}"
                        _lk0 = classify_text(f["label"], LABEL_RULES) or classify_text(nm, LABEL_RULES)
                        if _lk0 in ("phone", "email"): return _lk0
                        # 姓/名の分割欄（2026-12-09 ユーザー要望で追加）
                        _nml = nm.lower(); _lab = f["label"]
                        _sei_tok = re.search(r"(?:^|[^a-z])sei(?:$|[^a-z])", _nml) or re.search(r"family|last[_\-]?name", _nml)
                        _mei_tok = re.search(r"(?:^|[^a-z])mei(?:$|[^a-z])", _nml) or re.search(r"given|first[_\-]?name", _nml)
                        _sei_lab = bool(re.match(r"\s*(姓|セイ)([（(・\s:：]|$)", _lab)); _mei_lab = bool(re.match(r"\s*(名|メイ)([（(・\s:：]|$)", _lab))
                        _is_sei = bool(_sei_tok) or (_sei_lab and not _mei_lab and not _mei_tok)
                        _is_mei = bool(_mei_tok) or (_mei_lab and not _sei_lab and not _sei_tok)
                        if _is_sei != _is_mei and _split_pair[0]:
                            _kana_ctx = KANA_PAT.search(nm) or KANA_PAT.search(_lab) or "セイ" in _lab or "メイ" in _lab
                            if _is_sei: return "kana_sei" if _kana_ctx else "name_sei"
                            return "kana_mei" if _kana_ctx else "name_mei"
                        if KANA_PAT.search(nm) or KANA_PAT.search(f["label"]):
                            return "company_kana" if re.search(r"会社|法人|貴社|御社|当社|企業|団体|組織|屋号|company|corp", nm + f["label"], re.I) else "kana"
                        if re.search(r"性別", f["label"]): return "gender"
                        if re.search(r"年齢|年代", f["label"]) and not re.search(r"年収|年商|勤続", f["label"]): return "age"
                        key = classify_text(nm, NAME_RULES) or _lk0
                        if f["tag"] == "textarea" and key in (None, "name"): key = "body"
                        if not re.search(r"年齢|歳|人数|件数|金額|年収|予算|店舗数|数量|個数", f["label"]):
                            if f["type"] == "email": key = "email"
                            if f["type"] == "tel": key = "phone"
                        if f.get("autocomplete") == "email": key = "email"
                        if f.get("autocomplete") in ("tel", "tel-national", "tel-local"): key = "phone"
                        if key is None and "@" in (f.get("ph") or ""): key = "email"
                        return key
                    classified = []
                    for f in fields:
                        if f["type"] in ("hidden", "submit", "button", "search", "checkbox", "radio"): continue
                        if is_honeypot_field(f): continue
                        k = classify_field(f)
                        classified.append((f, k))
                        if k: existed.add(k)
                    # 分割欄（電話・郵便・メール）への値の配分計画
                    plan = {}
                    _fk = lambda f: (f.get("frame", 0), f["i"])
                    def distribute(digits, fs):
                        mls = [f["maxLength"] for f in fs]
                        if len(fs) >= 2 and all(2 <= m <= 7 for m in mls):
                            parts, pos = [], 0
                            for m in mls: parts.append(digits[pos:pos + m]); pos += m
                            if pos < len(digits): parts[-1] += digits[pos:]
                            return parts
                        if len(digits) == 7 and len(fs) == 2: return [digits[:3], digits[3:]]
                        n = len(fs); base = len(digits) // n; rem = len(digits) % n
                        parts, pos = [], 0
                        for j in range(n):
                            take = base + (1 if j < rem else 0)
                            parts.append(digits[pos:pos + take]); pos += take
                        return parts
                    for key_name, raw in (("phone", values.get("phone", "")), ("postal", values.get("postal", ""))):
                        grp = [f for f, k in classified if k == key_name and f["tag"] == "input"]
                        if len(grp) >= 2:
                            digs = re.sub(r"\D", "", raw)
                            for f, part in zip(grp, distribute(digs, grp)): plan[_fk(f)] = part
                    egrp = [f for f, k in classified if k == "email" and f["tag"] == "input"]
                    if len(egrp) >= 2:
                        ev_full = values.get("email", "")
                        def _is_dom(f): return re.search(r"ドメイン|domain|後半", f"{f['name']} {f['id']} {f['label']}", re.I)
                        def _is_conf(f): return re.search(r"確認|confirm|再度", f"{f['name']} {f['id']} {f['label']}", re.I)
                        if any(_is_dom(f) for f in egrp):
                            local, _, dom = ev_full.partition("@")
                            for f in egrp: plan[_fk(f)] = dom if _is_dom(f) else (ev_full if _is_conf(f) else local)
                    _frames_now = list(page.frames)
                    _handles_cache = {}
                    def handle_of(f):
                        _fi = f.get("frame", 0)
                        if _fi not in _handles_cache:
                            try: _handles_cache[_fi] = _frames_now[_fi].query_selector_all("input, textarea, select")
                            except Exception: _handles_cache[_fi] = []
                        _hs = _handles_cache[_fi]
                        return _hs[f["i"]] if f["i"] < len(_hs) else None
                    def safe_type_h(h, val):
                        if h is None: return False
                        try: h.click(timeout=3000)
                        except Exception: pass
                        try:
                            h.press_sequentially(val, delay=25, timeout=6000); return True
                        except Exception:
                            return safe_fill_h(h, val)
                    def safe_fill_h(h, val):
                        if h is None: return False
                        try:
                            h.fill(val, timeout=5000); return True
                        except Exception:
                            try:
                                h.evaluate("(e, v) => { e.focus(); e.value = v; e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); }", val)
                                return True
                            except Exception:
                                return False
                    def safe_check_h(h):
                        if h is None: return False
                        try:
                            h.check(force=True, timeout=5000); return True
                        except Exception:
                            try:
                                h.evaluate("e => { if (!e.checked) e.click(); }")
                                return True
                            except Exception:
                                return False
                    def _age_pick(options, age):
                        try: _a = int(re.sub(r"\D", "", str(age)))
                        except Exception: return None
                        _dec = str((_a // 10) * 10)
                        for o in options:
                            if re.search(_dec + r"\s*代", o): return o
                        for o in options:
                            _nums = [int(x) for x in re.findall(r"\d+", o)]
                            if len(_nums) >= 2 and _nums[0] <= _a <= _nums[1]: return o
                            if len(_nums) == 1:
                                if "以上" in o and _a >= _nums[0]: return o
                                if ("未満" in o or "以下" in o) and _a <= _nums[0]: return o
                                if o.strip() == str(_a): return o
                        return None
                    unfilled_required_selects = []
                    radio_groups = {}
                    _filled_fields = set()  # 一巡目で入力済みの欄（二巡目で上書き禁止）
                    for f in fields:
                        if f["type"] in ("hidden", "submit", "button", "search"): continue
                        if is_honeypot_field(f): continue  # 罠欄には絶対に入力しない
                        h = handle_of(f)
                        if f["type"] == "checkbox":
                            if (f.get("required") or "必須" in f["label"]
                                    or re.search(r"同意|承諾|個人情報|プライバシー|利用規約|規約に|確認しました|上記.*確認", f["label"])):
                                if safe_check_h(h):
                                    filled.add("consent"); _filled_fields.add(_fk(f))
                            continue
                        if f["type"] == "radio":
                            radio_groups.setdefault(f["name"], []).append(f); continue
                        key = classify_field(f)
                        if f["tag"] == "select":
                            pick = None
                            if key == "age" and values.get("age"):
                                pick = _age_pick(f["options"], values["age"])
                            elif key in values and values[key]:
                                pick = next((o for o in f["options"] if values[key].replace("名", "") in o or o in values[key]), None)
                            if pick is None and re.search(r"種別|区分|用件|カテゴリ|問い合わせ|相談", f["label"]):
                                pick = next((o for o in f["options"] if re.search(r"その他|一般|お問い合わせ|相談|法人|サービス|営業", o)), None)
                            if pick and h is not None:
                                try:
                                    h.select_option(label=pick, timeout=5000)
                                    filled.add("select"); _filled_fields.add(_fk(f))
                                except Exception: pass
                            if pick is None and "必須" in f["label"]:
                                unfilled_required_selects.append(f["label"][:20])
                            continue
                        if key == "body":
                            use = body
                            ml = f.get("maxLength", -1)
                            if body_short and ml and ml > 0 and len(body) > ml and len(body_short) <= ml:
                                use = body_short; filled.add("body_short")
                            if safe_fill_h(h, use):
                                filled.add("body"); _filled_fields.add(_fk(f))
                        elif key and (plan.get(f["i"]) or values.get(key)):
                            _val = plan.get(_fk(f)) or values[key]
                            if key in ("kana", "kana_sei", "kana_mei") and re.search(r"ふりがな|ひらがな", f["label"]):
                                _val = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in _val)
                            _okf = safe_type_h(h, _val) if _fk(f) in plan else safe_fill_h(h, _val)
                            if _okf:
                                filled.add(key); _filled_fields.add(_fk(f))
                    # 二巡目: 必須表示があるのに空欄の欄をラベル判定で補完する。
                    # 一巡目入力済み・分割欄（plan）は上書きしない（分割値を潰すため）
                    for f in fields:
                        if not second_fill_needed(f, _filled_fields, plan):
                            continue
                        _v = required_fill_value(f["label"], values, subject, body)
                        if _v and safe_fill_h(handle_of(f), _v):
                            _filled_fields.add(_fk(f))
                            _k2 = classify_field(f)
                            if _k2: filled.add(_k2)
                    # 必須select未選択は先頭の実選択肢を選ぶ（検証NG対策）。
                    # 一巡目で選択済みのselectは上書きしない（都道府県等を潰すため）
                    for f in fields:
                        if f["tag"] != "select" or _fk(f) in _filled_fields:
                            continue
                        if is_honeypot_field(f):
                            continue
                        if not (f.get("required") or "必須" in f["label"]):
                            continue
                        _opts = [o for o in f["options"]
                                 if o.strip() and not re.search(
                                     r"選択してください|選んでください|^[-―ー]+$|^$", o.strip())]
                        if _opts:
                            _pick = next((o for o in _opts if re.search(
                                r"その他|一般|お問い合わせ|相談|法人", o)), _opts[0])
                            _h = handle_of(f)
                            if _h is not None:
                                try:
                                    _h.select_option(label=_pick, timeout=5000)
                                    filled.add("select")
                                    unfilled_required_selects = [
                                        x for x in unfilled_required_selects
                                        if x != f["label"][:20]]
                                except Exception:
                                    pass
                    for rn, group in radio_groups.items():
                        def _score(g):
                            lb = g["label"]; s = 0
                            if re.search(r"FC|フランチャイズ|加盟|法人|提携", lb): s += 3
                            if re.search(r"話だけ|相談したい|相談", lb): s += 2
                            if re.search(r"その他", lb): s += 2
                            if re.search(r"問い合わせ", lb): s += 1
                            if re.search(r"体験|レッスン|見学|予約|申込|採用|求人", lb): s -= 3
                            return s
                        pick = None
                        if values.get("gender") and any(re.search(r"男性|女性|性別", g["label"]) for g in group):
                            pick = next((g for g in group if values["gender"] in g["label"] or g["label"].strip() in values["gender"]), None)
                        if pick is None and values.get("age") and any(re.search(r"\d+代", g["label"]) for g in group):
                            try: _dec = str((int(re.sub(r"\D", "", values["age"])) // 10) * 10)
                            except Exception: _dec = ""
                            if _dec: pick = next((g for g in group if re.search(_dec + r"\s*代", g["label"])), None)
                        if pick is None: pick = max(group, key=_score)
                        page.check(f"input[name='{rn}'][value='{pick.get('value', '')}']", force=True) if False else None
                        _fr0 = _frames_now[group[0].get("frame", 0)] if group else page
                        els = _fr0.query_selector_all(f"input[type=radio][name='{rn}']")
                        idx = group.index(pick)
                        if idx < len(els):
                            try: els[idx].check(force=True, timeout=5000); filled.add("radio")
                            except Exception:
                                try: els[idx].evaluate("e => e.click()"); filled.add("radio")
                                except Exception: pass
                    if "body" not in filled:
                        tas = [f for f in fields if f["tag"] == "textarea"]
                        if tas and safe_fill_h(handle_of(tas[0]), body): filled.add("body")
                    try:
                        _qa_rows = []
                        for _fr in list(page.frames):
                            try: _qa_rows += _fr.evaluate(QA_JS)
                            except Exception: pass
                        with open(qa_path, "a", newline="", encoding="utf-8-sig") as _qf:
                            _w = csv.writer(_qf)
                            for _q in _qa_rows:
                                _v = (_q.get("value") or "").replace("\r", " ").replace("\n", " ")
                                if len(_v) > 60: _v = _v[:60] + "…"
                                _w.writerow([name, _q.get("label", ""), _v, _q.get("type", "")])
                    except Exception:
                        pass
                    shot = SHOT_DIR / f"{i:03d}_{re.sub(r'[^0-9A-Za-zぁ-んァ-ヶ一-龥]', '_', name)[:20]}.png"
                    if unattended:
                        shot = None  # 速度優先。完了画像（_done）は撮る
                    try:
                        if shot is None: raise RuntimeError("skip")
                        form_el = page.query_selector("form")
                        try:
                            if form_el: form_el.screenshot(path=str(shot), timeout=3000)
                            else: raise RuntimeError("no form")
                        except Exception:
                            page.screenshot(path=str(shot))
                        else: page.screenshot(path=str(shot), timeout=8000)
                    except Exception:
                        shot = None
                    problems = []
                    cur = []
                    for _fr in list(page.frames):
                        try: cur.extend(_fr.evaluate(AUDIT_JS))
                        except Exception: pass
                    pv, ev = values.get("phone", ""), values.get("email", "")
                    _pvals, _evals = [], []
                    for f in cur:
                        v = (f.get("value") or "").strip()
                        if not v: continue
                        lab = f["label"]; nm = f"{f['name']} {f['id']} {f.get('ph', '')} {f.get('al', '')} {f.get('ti', '')}"
                        k = classify_text(nm, NAME_RULES) or classify_text(lab, LABEL_RULES) or classify_text(nm, LABEL_RULES)
                        _lkA = classify_text(lab, LABEL_RULES)
                        if _lkA in ("phone", "email") and k in ("phone", "email", None): k = _lkA
                        if f["type"] == "email": k = "email"
                        if f["type"] == "tel" and not re.search(r"年齢|歳|人数|金額|年収", lab): k = "phone"
                        # ラベルの強い語（メールアドレス/電話番号）はname属性の分類より優先
                        if re.search(r"メールアドレス|e-?mail", lab, re.I): k = "email"
                        elif re.search(r"電話番号|携帯電話|お電話", lab): k = "phone"
                        if k == "phone": _pvals.append(v)
                        if k == "email": _evals.append(v)
                    _split_phone_ok = len(_pvals) >= 2 and bool(re.fullmatch(r"0\d{9,10}", re.sub(r"\D", "", "".join(_pvals))))
                    _ev_local, _, _ev_dom = ev.partition("@")
                    _split_email_ok = len(_evals) >= 2 and (ev in _evals or (len(_evals) == 2 and _evals[0] + "@" + _evals[1] == ev))
                    for f in cur:
                        v = (f.get("value") or "").strip()
                        if not v: continue
                        lab = f["label"]; nm = f"{f['name']} {f['id']} {f.get('ph', '')} {f.get('al', '')} {f.get('ti', '')}"
                        k = classify_text(nm, NAME_RULES) or classify_text(lab, LABEL_RULES) or classify_text(nm, LABEL_RULES)
                        _lkB = classify_text(lab, LABEL_RULES)
                        if _lkB in ("phone", "email") and k in ("phone", "email", None): k = _lkB
                        if f["type"] == "email": k = "email"
                        if f["type"] == "tel" and not re.search(r"年齢|歳|人数|金額|年収", lab): k = "phone"
                        # ラベルの強い語（メールアドレス/電話番号）はname属性の分類より優先
                        if re.search(r"メールアドレス|e-?mail", lab, re.I): k = "email"
                        elif re.search(r"電話番号|携帯電話|お電話", lab): k = "phone"
                        if pv and v == pv and k != "phone":
                            problems.append(f"電話番号が「{lab[:20]}」欄に入っている")
                        if ev and v == ev and k != "email":
                            problems.append(f"メールが「{lab[:20]}」欄に入っている")
                        _lk2 = classify_text(lab, LABEL_RULES)
                        if _lk2 in ("phone", "email") and k in ("phone", "email") and _lk2 != k:
                            problems.append(f"「{lab[:20]}」欄のラベルと入力内容が食い違っている")
                        if k == "phone" and not _split_phone_ok and not re.fullmatch(r"0\d{8,10}", re.sub(r"\D", "", v)):
                            problems.append("電話欄の形式が電話番号らしくない")
                        if k == "email" and "@" not in v and not _split_email_ok and v not in (_ev_local, _ev_dom):
                            problems.append("メール欄に@がない")
                        if re.search(r"年齢|歳", lab) and f.get("type") not in ("radio", "checkbox") and not re.fullmatch(r"\d{1,3}", v):
                            problems.append("年齢欄の値が数字でない")
                    for _us in unfilled_required_selects:
                        problems.append(f"必須の選択肢「{_us}」が未選択")
                    # 全体整合ゲート: 分類(推測)を信じず、送信者プロフィールの値が
                    # 正しい形でフォーム全体に入っているかを最後に機械チェックする
                    _all_vals = [(f["label"], (f.get("value") or "").strip()) for f in cur]
                    def _norm(t): return re.sub(r"[\s　]+", "", (t or ""))
                    def _has_val(v): return bool(v) and any(_norm(x) == _norm(v) for _, x in _all_vals)
                    _body_norms = {_norm(body), _norm(body_short)}
                    def _has_part(v):
                        if not v: return False
                        _nv = _norm(v)
                        return any(len(_nx := _norm(x)) <= 30 and _nx not in _body_norms and _nv in _nx for _, x in _all_vals)
                    _nm, _kn = values.get("name", ""), values.get("kana", "")
                    _sei, _mei = values.get("name_sei", ""), values.get("name_mei", "")
                    _skn, _mkn = values.get("kana_sei", ""), values.get("kana_mei", "")
                    def _hira(t): return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in (t or ""))
                    _nameish = any(re.search(r"氏名|名前|担当者|name", _l, re.I) or (_sei and _sei in _v) or (_mei and _mei in _v) for _l, _v in _all_vals)
                    if _nm and _nameish and not _has_val(_nm) and not _has_part(_nm) and not (_sei and _mei and _has_part(_sei) and _has_part(_mei)):
                        problems.append("氏名がフルネームで入っていない（分割ミスの疑い）")
                    _kanaish = any(re.search(r"ふりがな|フリガナ|よみがな|kana", _l, re.I) or (_skn and _skn in _v) or (_mkn and _mkn in _v) for _l, _v in _all_vals)
                    if _kn and _kanaish and not (_has_val(_kn) or _has_val(_hira(_kn)) or _has_part(_kn) or _has_part(_hira(_kn))) and not ((_skn and _mkn and (_has_part(_skn) or _has_part(_hira(_skn))) and (_has_part(_mkn) or _has_part(_hira(_mkn))))):
                        problems.append("フリガナがフルで入っていない（分割ミスの疑い）")
                    _pdig = re.sub(r"\D", "", pv)
                    if len(_pdig) >= 10:
                        for _l2, _v2 in _all_vals:
                            if not _v2 or _v2 == pv: continue
                            _d2 = re.sub(r"\D", "", _v2)
                            if len(_d2) >= 6 and _d2 in _pdig and not re.search(r"電話|携帯|TEL|tel|電話番号", _l2):
                                problems.append(f"電話番号の一部が「{_l2[:16]}」欄に入っている")
                    manual_attrs = []
                    for f in cur:
                        # 任意の個人属性欄が空でも手動キューに落とさない（必須のみ）
                        if (not (f.get("value") or "").strip()
                                and (f.get("required") or "必須" in f["label"])
                                and re.search(r"年齢|性別|生年月日", f["label"])):
                            manual_attrs.append(f["label"][:16])
                    if filled & {"name_sei", "name_mei"}: filled.add("name")
                    if filled & {"kana_sei", "kana_mei"}: filled.add("kana")
                    need = {"company", "name", "email", "body"}
                    lack = {k for k in (need - filled) if k in existed or k == "email"}
                    secs = time.time() - t_start
                    DONE_PAT = r"送信完了|送信されました|送信いたしました|ありがとうございました|受け付けました|受付完了|お問い合わせを受け付け|Thank you"
                    ERR_PAT = r"入力内容に問題があります|入力に誤りがあります|必須項目が未入力|エラーが発生しました|送信できませんでした|再度お試しください|チェックを入れてください"
                    _pressed_recorded = [False]
                    def _record_pressed(status_label):
                        if _pressed_recorded[0] or not submit:
                            return
                        _pressed_recorded[0] = True
                        try:
                            append_pressed(PRESSED_LOG, name, url, status_label)
                        except Exception as _e:
                            print(f"!!! pressed_log追記失敗 {name}: {_e}", flush=True)
                        already_sent.add(norm_company(name))
                    def do_submit():
                        _secs = time.time() - t_start
                        _SEL = "input[type=submit], input[type=image], button[type=submit], button:has-text('送信'), button:has-text('確認'), button:has-text('投稿'), input[value*='送信'], input[value*='確認'], a.btn:has-text('送信'), a.button:has-text('送信')"
                        btn = page.query_selector(_SEL)
                        _scope = page
                        if not btn:
                            for _fr in list(page.frames)[1:]:
                                try: btn = _fr.query_selector(_SEL)
                                except Exception: btn = None
                                if btn: _scope = _fr; break
                        if not btn:
                            return "送信ボタン未発見", f"{_secs:.0f}秒"
                        def _robust_click(el):
                            try: el.scroll_into_view_if_needed(timeout=3000)
                            except Exception: pass
                            try: el.click(timeout=8000); return True
                            except Exception:
                                try: el.evaluate("e => e.click()"); return True
                                except Exception: return False
                        if not _robust_click(btn):
                            return "エラー", f"送信ボタンのクリックに失敗 / {_secs:.0f}秒"
                        _record_pressed("送信未確認")  # 押下瞬間に記録。後段で状態はログ側に残る
                        page.wait_for_timeout(1800)
                        btn2 = _scope.query_selector("button:has-text('送信する'), button:has-text('送信'), input[type=submit][value*='送信'], button[type=submit]")
                        if btn2:
                            try: _robust_click(btn2); page.wait_for_timeout(2000)
                            except Exception: pass
                        done_shot = SHOT_DIR / (f"{i:03d}_done.png")
                        _txt = ""
                        for _sc in [page] + list(page.frames)[1:]:
                            try: _txt += "\n" + _sc.inner_text("body")[:6000]
                            except Exception: pass
                        _tips = []
                        try:
                            _tips = page.evaluate("""() => {
                              const out = [];
                              for (const el of document.querySelectorAll('.wpcf7-not-valid-tip, .wpcf7-response-output, [class*="not-valid"], [class*="error-message"], .invalid-feedback, [role="alert"]')) {
                                const t = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                                if (t && t.length <= 90 && !out.includes(t)) out.push(t);
                                if (out.length >= 6) break;
                              }
                              return out;
                            }""") or []
                        except Exception:
                            _tips = []
                        _tip_txt = (" / 項目エラー: " + " ｜ ".join(_tips)) if _tips else ""
                        if not re.search(DONE_PAT, _txt):
                            # 完了確認できた場合は画像不要（full_page撮影の時間を節約）。
                            # 未確認・エラー時だけ証拠画像を撮る
                            try: page.screenshot(path=str(done_shot), timeout=8000, full_page=True)
                            except Exception: done_shot = None
                        else:
                            done_shot = None
                        if re.search(DONE_PAT, _txt):
                            return "送信実行", f"{_secs:.0f}秒 / 完了画面を確認 / 完了画像={done_shot.name if done_shot else 'なし'}"
                        if re.search(ERR_PAT, _txt):
                            return "送信失敗（エラー表示）", f"{_secs:.0f}秒 / 送信後にエラー表示を確認（未送信）{_tip_txt} / 完了画像={done_shot.name if done_shot else 'なし'}"
                        return "送信未確認", f"{_secs:.0f}秒 / 完了画面の文言を確認できず（要画像確認） / 完了画像={done_shot.name if done_shot else 'なし'}"
                    if assist:
                        blockers = []
                        if captcha: blockers.append("reCAPTCHA")
                        if problems: blockers.append(f"入力の問題: {problems}")
                        if lack: blockers.append(f"未入力: {sorted(lack)}")
                        if manual_attrs: blockers.append(f"個人属性の必須欄が空欄: {manual_attrs}")
                        if not blockers:
                            status, detail = do_submit()
                        elif blockers == ["reCAPTCHA"]:
                            if not _interactive():
                                status, detail = "手動キュー", "reCAPTCHA v2検出（無人経路のため待たずに分離）"
                            else:
                                beep()
                                print(f"\n【手動対応】{name}: ブラウザで「私はロボットではありません」をクリックしてください（画像選択が出たら解いてください）。終わったら Enter を押してください。", flush=True)
                                input()
                                status, detail = do_submit()
                        elif not _interactive():
                            status, detail = "手動キュー", f"入力の問題（無人経路のため待たずに分離）: {blockers}"
                        else:
                            beep()
                            print(f"\n【手動対応】{name}: 問題があります → {blockers}\nブラウザで直して、送信ボタンまで押してください。終わったら Enter を押してください。", flush=True)
                            input()
                            try:
                                _txt = page.inner_text("body")[:3000]
                            except Exception:
                                _txt = ""
                            secs = time.time() - t_start
                            _record_pressed("手動送信（未確認）")
                            if re.search(DONE_PAT, _txt):
                                status, detail = "手動送信（完了確認）", f"{secs:.0f}秒 / ユーザーが手動で送信 / 問題: {blockers}"
                            else:
                                status, detail = "手動送信（未確認）", f"{secs:.0f}秒 / ユーザーが手動で送信（完了文言は未確認） / 問題: {blockers}"
                    elif manual_attrs and submit:
                        status, detail = "手動キュー", f"個人属性の必須欄が空欄: {manual_attrs} / {secs:.0f}秒"
                    elif problems:
                        status, detail = "検証NG（送信中止）", f"問題: {problems} / {secs:.0f}秒"
                    elif lack:
                        status, detail = "入力不完全", f"未入力: {sorted(lack)} / 入力済: {sorted(filled)} / {secs:.0f}秒"
                    elif submit and filled and filled <= {"email", "body", "subject"}:
                        status, detail = "入力不完全", f"メール・本文のみ入力できたため送信中止（フォーム本体が見つからない可能性） / 入力済: {sorted(filled)} / {secs:.0f}秒"
                    elif submit:
                        status, detail = do_submit()
                    else:
                        status, detail = "ドライラン完了", f"入力済: {sorted(filled)} / {secs:.0f}秒 / shot={shot.name if shot else 'なし'}"
            except Exception as e:
                status, detail = "エラー", f"{type(e).__name__}: {str(e)[:100]}"
            if _wd_stop is not None:
                _wd_stop.set()
                if _wd_fired[0] and status == "エラー":
                    detail += f" / 制限時間（{COMPANY_LIMIT_SEC}秒）超過で中断"
            print(f"[{i}/{len(rows)}] {name}: {status} - {detail}", flush=True)
            if _is_retry:
                results[:] = [r for r in results if r["会社名"] != name]
                detail += " / 再試行済み"
            results.append({"会社名": name, "フォームURL": url, "状態": status, "詳細": detail, "業態分類": row.get("業態分類", ""), "出典": row.get("出典", "")})
            if submit and not assist and status != "ドライラン完了":
                # 試行結果をその場で追記記録。送れないと確定した会社は
                # 人力リスト行きになり、次周以降の送信対象から外れる
                try:
                    append_attempt(BASE / ".." / "data", name, url, status, detail)
                except Exception as _e:
                    print(f"!!! send_attempts追記失敗 {name}: {_e}", flush=True)
            try:
                atomic_write_csv(LOG_DIR / "send_log_latest.csv",
                                 ["会社名", "フォームURL", "状態", "詳細", "業態分類", "出典"], results)
            except Exception:
                pass
            if not _is_retry and not assist and status == "エラー" and re.search(r"ERR_BLOCKED_BY_CLIENT|ERR_CONNECTION|ERR_TIMED_OUT|ERR_NAME_NOT_RESOLVED|ERR_NETWORK|ERR_INTERNET|ERR_ABORTED", detail):
                _retried.add(i); _queue.append((i, row))
                print(f"  -> {name}: 一時的な通信エラーのため、最後にもう一度だけ再試行します", flush=True)
            time.sleep(random.uniform(0.1, 0.3))
        if cdp:
            try: page.close()
            except Exception: pass
        else:
            browser.close()
    out = LOG_DIR / f"send_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    atomic_write_csv(out, ["会社名", "フォームURL", "状態", "詳細", "業態分類", "出典"], results)
    print(f"ログ: {out}")

def _crash_guard(_fn, *_a, **_k):
    try:
        _fn(*_a, **_k)
    except Exception:
        import traceback
        try:
            with open("crash_log.txt", "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except Exception:
            pass
        traceback.print_exc()
        try:
            import os as _os
            if _os.environ.get("FORM_SALES_INTERACTIVE") == "1" and sys.stdin.isatty() and _os.environ.get("FORM_SALES_UNATTENDED") != "1":
                input("エラーで止まりました（Enterで閉じる）")
        except Exception: pass

if __name__ == "__main__":
    args = sys.argv[1:]
    submit = "--submit" in args
    assist = "--assist" in args
    cdp = "--cdp" in args
    no_skip = "--no-skip" in args
    unattended = "--unattended" in args
    limit = 0
    for a in args:
        if a.startswith("--limit="): limit = int(a.split("=")[1])
    target = next((a for a in args if a.endswith(".csv")), None)
    if not target: print("使い方: sender.py 対象CSV [--limit=N] [--submit] [--assist]"); sys.exit(1)
    _crash_guard(run, target, submit=submit, limit=limit, assist=assist, cdp=cdp, no_skip=no_skip, unattended=unattended)
