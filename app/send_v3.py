# -*- coding: utf-8 -*-
"""フォーム営業 v3 送信段（2026-12-25 新規作成、旧コード不使用）。

設計（docs/DESIGN.md）の実装。守ることは4つだけ。
1. ゲート通過分だけ送る（業態・店舗数・年商根拠・公式URL・フォームURL・未送信）
2. 1社処理するごとに台帳へ即記録し、記録に失敗したらそこで止まる
   （旧版は111社処理して記録が飛んだ。記録できない状態で送り続けない）
3. 送信者情報・本文・台帳接続は、ブラウザを開く前に全部検証する
   （旧版は秘密情報の不足で何度も途中で落ちた）
4. 1回の実行は最大50社。時間上限で止まっても記録済み分は失われない

使い方:
  python app/send.py --dry-run            # ゲート判定と件数だけ（ブラウザなし）
  python app/send.py --limit 10           # 実送信（台帳記録必須）
環境変数（実送信時）:
  SENDER_CONFIG_JSON / COPY_A / COPY_B / SHEET_WEBHOOK_URL / SHEET_TOKEN
ローカル検証時は --sender/--copy-a/--copy-b/--no-sheet で差し替える。
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
ALLOWED_INDUSTRIES = {
    '美容・サロン', 'フィットネス・健康', '教育・スクール',
    '医療・ヘルスケア', '生活サービス・その他', '小売・専門店',
}
PRESSED_STATUSES = ('送信実行', '送信未確認', '送信失敗')
# 業態別1店舗平均年商（万円）。既存の判定で使われていた値そのまま。
# 台帳の推定年商列は空のため、店舗数×この平均で年商見込みを出す。
INDUSTRY_AVG_MAN = {
    '美容・サロン': 1800, '医療・ヘルスケア': 3000, '教育・スクール': 2400,
    '生活サービス・その他': 3000, '小売・専門店': 8000,
    'フィットネス・健康': 6000, '飲食': 3000,
}
MAX_PER_RUN = 50


# ---------- ゲート ----------
def domain_of(url):
    try:
        return urllib.parse.urlparse(url or '').netloc.lower().removeprefix('www.')
    except ValueError:
        return ''


def revenue_man(basis):
    m = re.search(r'=([0-9,]+)万円', basis or '')
    return int(m.group(1).replace(',', '')) if m else None


PREFECTURE_NAMES = {
    '北海道', '青森', '岩手', '宮城', '秋田', '山形', '福島', '茨城', '栃木',
    '群馬', '埼玉', '千葉', '東京', '神奈川', '新潟', '富山', '石川', '福井',
    '山梨', '長野', '岐阜', '静岡', '愛知', '三重', '滋賀', '京都', '大阪',
    '兵庫', '奈良', '和歌山', '鳥取', '島根', '岡山', '広島', '山口', '徳島',
    '香川', '愛媛', '高知', '福岡', '佐賀', '長崎', '熊本', '大分', '宮崎',
    '鹿児島', '沖縄', '立川', '八王子', '宇都宮', '神戸', '川崎', '信州',
}


def gate(row, pressed_keys):
    """(通過か, 除外理由) を返す。理由は1つだけ（優先順）。"""
    name = (row.get('会社名') or '').strip()
    form_domain = domain_of(row.get('フォームURL'))
    official_domain = domain_of(row.get('公式URL'))
    if form_domain.endswith(('.lg.jp', '.go.jp', '.ac.jp')) or \
            official_domain.endswith(('.lg.jp', '.go.jp', '.ac.jp')) or \
            form_domain.startswith(('pref.', 'city.')) or \
            name.isdigit() or name in PREFECTURE_NAMES:
        return False, '対象外（自治体・非企業）'
    bad_domains = ('who.int', 'baidu.com', 'cambridge.org', 'amazon.',
                   'apple.com', 'kotobank.jp', 'benesse', 'dmm.com',
                   'atwiki.jp', 'fc-hikaku', 'fc-mado', 'recruit',
                   'athuman.com', 'diamond-rm', 'shigagin.com',
                   'sapientica.com', 'gekisaka.jp', 'hairnavi.net',
                   'web-tools.biz', 'b-merit.jp', 'maildealer.jp',
                   'tabilapin.com', 'electroluxprofessionalgroup.com',
                   'staygold-sg.com', 'lamb-pokemon.jp', 'snar.jp')
    if any(b in form_domain for b in bad_domains):
        return False, '対象外（無関係ドメイン）'
    if any(k in name for k in ('アルビレックス', 'ヴォルターズ', 'ゼファー',
                               'ファイヤーボンズ', 'ベルテックス',
                               'ネオフェニックス', 'シーホース')):
        return False, '対象外（スポーツチーム）'
    industry = (row.get('業態分類') or '').strip()
    if industry == '飲食':
        return False, '飲食（停止中）'
    if industry not in ALLOWED_INDUSTRIES:
        return False, '業態対象外・不明'
    stores = (row.get('店舗数') or '').strip()
    if not stores.isdigit():
        return False, '店舗数不明'
    if int(stores) >= 50:
        return False, '50店舗以上'
    rev = revenue_man(row.get('年商推定根拠'))
    if rev is None:
        return False, '年商根拠なし'
    if rev < 10000:
        return False, '年商1億円未満'
    if not (row.get('公式URL') or '').strip():
        return False, '公式URLなし'
    if not (row.get('フォームURL') or '').strip():
        return False, 'フォームURLなし'
    key = domain_of(row.get('公式URL')) or domain_of(row.get('フォームURL'))
    if key and key in pressed_keys:
        return False, '送信済み'
    if (row.get('会社名') or '').strip() in pressed_keys:
        return False, '送信済み'
    return True, ''


def load_targets(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def load_pressed_csv(path):
    keys = set()
    if not path or not Path(path).exists():
        return keys
    with open(path, encoding='utf-8-sig', newline='') as f:
        for r in csv.DictReader(f):
            if (r.get('会社名') or '').strip():
                keys.add(r['会社名'].strip())
            d = domain_of(r.get('フォームURL'))
            if d:
                keys.add(d)
    return keys


# ---------- 台帳（シート） ----------
class Ledger:
    """台帳スプレッドシートへの読み書き。失敗は例外（呼び出し側で止める）。"""

    def __init__(self, webhook_url, token):
        self.url = webhook_url
        self.token = token

    def read_tab(self, tab):
        qs = urllib.parse.urlencode(
            {'action': 'read', 'tab': tab, 'token': self.token})
        url = self.url + ('&' if '?' in self.url else '?') + qs
        with urllib.request.urlopen(url, timeout=120) as resp:
            result = json.loads(resp.read().decode('utf-8'))
        if not result.get('ok') or 'rows' not in result:
            raise RuntimeError(f'台帳の読み取り応答が不正: {str(result)[:200]}')
        return [['' if c is None else str(c) for c in row]
                for row in result['rows']]

    def pressed_keys(self):
        """押下済み（送信実行・未確認・失敗）の会社キー集合。永久に除外。
        ただし「ボタン未発見」「ページを開けない」は押していないので
        除外しない（2026-12-25初回実行で送信失敗として記録された分の救済）。"""
        keys = set()
        for row in self.read_tab('送信ログ')[1:]:
            detail = row[4] if len(row) > 4 else ''
            if 'ボタン未発見' in detail or 'ページを開けない' in detail:
                continue
            if len(row) >= 4 and row[3].strip() in PRESSED_STATUSES:
                if row[1].strip():
                    keys.add(row[1].strip())
                d = domain_of(row[2])
                if d:
                    keys.add(d)
        return keys

    def manual_keys(self):
        """人力・架電リストに既にある会社のキー集合（重複追加防止）。"""
        keys = set()
        for row in self.read_tab('人力・架電リスト')[1:]:
            if len(row) > 1 and row[1].strip():
                keys.add(row[1].strip())
            if len(row) > 5:
                d = domain_of(row[5])
                if d:
                    keys.add(d)
        return keys

    def record_manual(self, row, reason):
        """自動送信できなかった会社を人力・架電リストへ即追加する。
        列: ブランド名/会社名/ソースURL/ブランドURL/会社URL/フォームURL/
        電話/理由/進捗1/進捗2/進捗3/フォーム回答有無"""
        payload = json.dumps(
            {'token': self.token,
             'batches': [{'tab': '人力・架電リスト',
                          'rows': [['', row['会社名'], '',
                                    row.get('公式URL', ''), '',
                                    row['フォームURL'], '', reason,
                                    '', '', '', 'FALSE']]}]},
            ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            self.url, data=payload,
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode('utf-8'))
        if not result.get('ok'):
            raise RuntimeError(f'人力リスト追記が ok でない: {result}')

    def record(self, company, form_url, status, detail):
        """1社分を即記録する。3回試して駄目なら例外。"""
        when = datetime.now(JST).strftime('%Y-%m-%d %H:%M')
        key = 'log:' + hashlib.sha1(
            f'{company}|{when}|{status}|{detail}'.encode()).hexdigest()[:16]
        payload = json.dumps(
            {'token': self.token,
             'batches': [{'tab': '送信ログ',
                          'rows': [[when, company, form_url, status,
                                    detail, key, key]]}]},
            ensure_ascii=False).encode('utf-8')
        last = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    self.url, data=payload,
                    headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                if result.get('ok'):
                    return
                last = RuntimeError(f'台帳追記が ok でない: {result}')
            except Exception as e:  # 通信・応答とも再試行対象
                last = e
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(f'台帳記録に失敗（{company}）: {last}')


def targets_from_screening(rows):
    """台帳「スクリーニング」タブ → 送信対象行。同じ会社は最も情報が
    揃った行（同点なら新しい行）だけ残す。再処理行で件数を膨らませない。"""
    best = {}
    for row in rows[1:]:
        row = row + [''] * (13 - len(row))
        company = row[1].strip() or row[2].strip()
        if not company:
            continue
        rev = row[5].strip().replace(',', '')
        industry = row[3].strip()
        stores = row[4].strip()
        if rev.isdigit():
            basis = f'台帳推定={rev}万円'
        elif industry in INDUSTRY_AVG_MAN and stores.isdigit():
            avg = INDUSTRY_AVG_MAN[industry]
            basis = f'{industry}1店舗平均{avg}万円×{stores}店={avg * int(stores)}万円'
        else:
            basis = ''
        target = {
            '会社名': company, '業態分類': industry,
            '店舗数': stores,
            '年商推定根拠': basis,
            '公式URL': row[7].strip(), 'フォームURL': row[8].strip(),
            'セグメント': row[6].strip() or 'B',
        }
        key = domain_of(target['公式URL']) or domain_of(target['フォームURL']) \
            or company
        score = sum(bool(target[k]) for k in
                    ('業態分類', '店舗数', '年商推定根拠', '公式URL', 'フォームURL'))
        if key not in best or score >= best[key][0]:
            best[key] = (score, target)
    return [t for _, t in best.values()]


# ---------- 送信者情報の事前検証 ----------
REQUIRED_SENDER = [
    'sender_company', 'sender_company_kana', 'sender_name',
    'sender_name_kana', 'sender_name_sei', 'sender_name_mei',
    'sender_name_sei_kana', 'sender_name_mei_kana',
    'sender_email', 'sender_phone', 'sender_postal',
    'sender_prefecture', 'sender_address',
]


def validate_sender(sender, copy_a, copy_b):
    problems = []
    for k in REQUIRED_SENDER:
        if not str(sender.get(k) or '').strip():
            problems.append(f'{k} が空')
    email = str(sender.get('sender_email') or '')
    if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        problems.append('sender_email の形式が不正')
    phone = re.sub(r'\D', '', str(sender.get('sender_phone') or ''))
    if phone and not (10 <= len(phone) <= 11):
        problems.append('sender_phone の桁数が不正')
    for name, copy in (('COPY_A', copy_a), ('COPY_B', copy_b)):
        if len((copy or '').strip()) < 100:
            problems.append(f'{name} が空か短すぎる')
        if '◯' in (copy or '') or '{' in (copy or ''):
            problems.append(f'{name} に未置換の記号が残っている')
    return problems


def sender_values(sender, body):
    """フォーム欄の種類 → 入れる値。"""
    phone = re.sub(r'\D', '', str(sender.get('sender_phone') or ''))
    postal = re.sub(r'\D', '', str(sender.get('sender_postal') or ''))
    return {
        'company': sender.get('sender_company', ''),
        'company_kana': sender.get('sender_company_kana', ''),
        'name': sender.get('sender_name', ''),
        'name_sei': sender.get('sender_name_sei', ''),
        'name_mei': sender.get('sender_name_mei', ''),
        'kana': sender.get('sender_name_kana', ''),
        'kana_sei': sender.get('sender_name_sei_kana', ''),
        'kana_mei': sender.get('sender_name_mei_kana', ''),
        'email': sender.get('sender_email', ''),
        'phone': phone,
        'phone1': phone[:3], 'phone2': phone[3:7], 'phone3': phone[7:],
        'postal': postal, 'postal1': postal[:3], 'postal2': postal[3:],
        'prefecture': sender.get('sender_prefecture', ''),
        'address': sender.get('sender_address', ''),
        'department': sender.get('sender_department', ''),
        'title': sender.get('sender_title', ''),
        'employees': str(sender.get('sender_employees', '')),
        'industry': sender.get('sender_industry', ''),
        'age': str(sender.get('sender_age', '')),
        'gender': sender.get('sender_gender', ''),
        'subject': '',  # 件名なし運用（2026-12-15 ユーザー指示）
        'body': body,
    }


# ---------- フォーム欄の分類 ----------
# 順番が大事（確認用メール→メール、会社カナ→カナ、姓→氏名 の順に判定）
RULES = [
    ('email', r'メール|e-?mail|mail', None),
    ('company_kana', r'会社.*(ふりがな|フリガナ|カナ)|法人.*(ふりがな|フリガナ|カナ)', None),
    ('kana_sei', r'(ふりがな|フリガナ|カナ).*(姓|せい)|姓.*(ふりがな|フリガナ|カナ)', None),
    ('kana_mei', r'(ふりがな|フリガナ|カナ).*(名|めい)|名.*(ふりがな|フリガナ|カナ)', None),
    ('kana', r'ふりがな|フリガナ|カナ|kana', None),
    ('name_sei', r'(^|\s|[(（])姓(\s|$|[)）])|姓\s*[(（]', None),
    ('name_mei', r'(^|\s|[(（])名(\s|$|[)）])|名\s*[(（]', None),
    ('company', r'会社名|法人名|企業名|団体名|屋号|貴社名|御社名|company', None),
    ('department', r'部署|部門|所属', None),
    ('title', r'役職|肩書', None),
    ('name', r'お名前|氏名|担当者|ご担当|名前|name', None),
    ('postal', r'郵便|postal|zip', None),
    ('prefecture', r'都道府県|prefecture', None),
    ('address', r'住所|所在地|address', None),
    ('phone', r'電話|tel|phone', None),
    ('employees', r'従業員|社員数', None),
    ('industry', r'業種|業界', None),
    ('age', r'年齢|年代', r'年収|年商|勤続'),
    ('gender', r'性別', None),
    ('category', r'種別|区分|カテゴリ|用件|お問い合わせの種類', None),
    ('subject', r'件名|題名|subject', None),
    ('body', r'内容|本文|メッセージ|ご相談|お問い合わせ内容|詳細|message|inquiry', None),
]


def classify(field):
    text = ' '.join(str(field.get(k) or '') for k in
                    ('label', 'name', 'id', 'placeholder', 'aria')).lower()
    if field.get('tag') == 'textarea':
        return 'body'
    for kind, pat, deny in RULES:
        if re.search(pat, text, re.I) and not (deny and re.search(deny, text)):
            return kind
    return None


COLLECT_JS = r"""
() => {
  const labelOf = (e) => {
    let t = '';
    if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
    if (!t) { const w = e.closest('label'); if (w) t = w.innerText; }
    if (!t) {
      const row = e.closest('tr,li,dl,div');
      if (row) { const h = row.querySelector('th,dt,label'); if (h && !h.contains(e)) t = h.innerText; }
    }
    return (t || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  };
  const els = [...document.querySelectorAll('input,textarea,select')];
  return els.map((e, i) => {
    e.setAttribute('data-v3-idx', String(i));
    const r = e.getBoundingClientRect();
    return {
      idx: i, tag: e.tagName.toLowerCase(),
      type: (e.getAttribute('type') || '').toLowerCase(),
      name: e.getAttribute('name') || '', id: e.id || '',
      placeholder: e.getAttribute('placeholder') || '',
      aria: e.getAttribute('aria-label') || '',
      label: labelOf(e),
      required: !!(e.required || e.getAttribute('aria-required') === 'true'),
      visible: r.width > 0 && r.height > 0 &&
               getComputedStyle(e).visibility !== 'hidden',
      value: e.value || '',
      options: e.tagName === 'SELECT'
        ? [...e.options].map(o => ({value: o.value, text: o.text.trim()})) : [],
    };
  });
}
"""

SUCCESS_PAT = re.compile(r'送信完了|送信しました|受け付けました|受付完了|ありがとうございました|お問い合わせ完了')
ERROR_PAT = re.compile(r'入力してください|入力が必須|必須項目|正しく入力|形式が正しく|エラーがあります')
NO_SALES_PAT = re.compile(r'営業.*(お断り|ご遠慮|目的.*禁止)|勧誘.*お断り|セールス.*お断り')
CAPTCHA_PAT = re.compile(r'recaptcha|hcaptcha|turnstile', re.I)


def pick_option(options, kind, values):
    texts = [(o['value'], o['text']) for o in options if o['value']]
    if not texts:
        return None
    want = str(values.get(kind) or '')
    for v, t in texts:
        if want and (want == t or want in t or t in want):
            return v
    for pat in (r'その他', r'一般|相談|問い合わせ|お問い合わせ'):
        for v, t in texts:
            if re.search(pat, t):
                return v
    return texts[0][0]


def fill_form(page, values):
    """入力して、未入力の必須欄ラベル一覧を返す。"""
    fields = page.evaluate(COLLECT_JS)
    # 電話・郵便の分割欄（同じ種類が複数）を検出
    kinds = [classify(f) for f in fields]
    counts = Counter(k for k in kinds if k)
    seen = Counter()
    unfilled = []
    for f, kind in zip(fields, kinds):
        if not f['visible'] or f['type'] in ('hidden', 'submit', 'button',
                                            'image', 'file', 'reset'):
            continue
        loc = page.locator(f'[data-v3-idx="{f["idx"]}"]')
        label = f['label'] or f['name'] or f'欄{f["idx"]}'
        try:
            if f['type'] == 'checkbox':
                if re.search(r'同意|承諾|個人情報|プライバシー|規約|確認しました',
                             label) or f['required']:
                    loc.check(timeout=3000)
                continue
            if f['type'] == 'radio':
                continue  # グループ単位で後処理
            if kind is None:
                if f['required']:
                    unfilled.append(label)
                continue
            key = kind
            if kind in ('phone', 'postal') and counts[kind] >= 2:
                seen[kind] += 1
                key = f'{kind}{seen[kind]}'
            value = str(values.get(key) or '')
            if f['tag'] == 'select':
                opt = pick_option(f['options'], kind, values)
                if opt is None:
                    if f['required']:
                        unfilled.append(label)
                else:
                    loc.select_option(value=opt, timeout=3000)
                continue
            if not value:
                if f['required'] and kind != 'subject':
                    unfilled.append(label)
                continue
            loc.fill(value, timeout=3000)
        except Exception:
            if f['required']:
                unfilled.append(label)
    # ラジオグループ: 必須グループで未選択なら、性別・年代は値一致、
    # それ以外は「その他/相談」優先で1つ選ぶ
    groups = {}
    for f in fields:
        if f['type'] == 'radio' and f['visible']:
            groups.setdefault(f['name'] or f['label'], []).append(f)
    for name, group in groups.items():
        if not any(g['required'] for g in group):
            continue
        chosen = None
        for g in group:
            lab = g['label']
            if values.get('gender') and values['gender'] in lab:
                chosen = g
            if values.get('age') and re.search(
                    rf"{int(values['age']) // 10 * 10}\s*代", lab):
                chosen = g
        if chosen is None:
            chosen = next((g for g in group
                           if re.search(r'その他|相談|一般', g['label'])),
                          group[0])
        try:
            page.locator(f'[data-v3-idx="{chosen["idx"]}"]').check(timeout=3000)
        except Exception:
            unfilled.append(name or '選択欄')
    # 入力結果を読み戻して必須欄の空きを最終確認（分類ミスをここで拾う）
    after = page.evaluate(COLLECT_JS)
    for f in after:
        if (f['visible'] and f['required'] and f['type'] not in
                ('checkbox', 'radio', 'hidden', 'submit', 'button')
                and not str(f['value']).strip()):
            lab = f['label'] or f['name'] or f'欄{f["idx"]}'
            if lab not in unfilled and classify(f) != 'subject':
                unfilled.append(lab)
    return unfilled


def find_submit(page):
    buttons = page.locator(
        'input[type="submit"], button[type="submit"], button, '
        'input[type="button"], input[type="image"], a, [role="button"], '
        'div[onclick], span[onclick]')
    best, best_score = None, -1
    for i in range(min(buttons.count(), 60)):
        b = buttons.nth(i)
        try:
            if not b.is_visible():
                continue
            text = (b.inner_text(timeout=500) or
                    b.get_attribute('value') or
                    b.get_attribute('alt') or '').strip()
        except Exception:
            continue
        if len(text) > 30:
            continue
        score = -1
        if re.fullmatch(r'送信(する)?', text):
            score = 100
        elif '送信' in text and '確認' not in text:
            score = 80
        elif re.search(r'確認画面|入力内容を確認|内容を確認|確認する|次へ|進む', text):
            score = 50
        elif re.search(r'申し込|問い合わせる|相談する|エントリー|資料請求', text):
            score = 40
        if score > best_score:
            best, best_score = b, score
    return best if best_score >= 0 else None


def launch_browser(pw):
    """Chromiumを起動する。手元にキャッシュ済みブラウザがあればそれを使い、
    無ければ Playwright 既定（GitHub Actions では install 済み）を使う。"""
    exe = os.environ.get('CHROMIUM_PATH', '')
    if not exe:
        import glob
        hits = sorted(glob.glob(os.path.expanduser(
            '~/.cache/ms-playwright/chromium_headless_shell-*/'
            'chrome-headless-shell-linux64/chrome-headless-shell')))
        exe = hits[-1] if hits else ''
    kwargs = {'headless': True}
    if exe:
        kwargs['executable_path'] = exe
    return pw.chromium.launch(**kwargs)


def send_one(page, row, values):
    """1社送る。(状態, 詳細) を返す。状態は台帳の正規名。"""
    url = row['フォームURL'].strip()
    try:
        page.goto(url, wait_until='domcontentloaded', timeout=30000)
        page.wait_for_timeout(800)
    except Exception as e:
        return '未送信', f'ページを開けない: {type(e).__name__}'
    # reCAPTCHAは「見えるチェック欄」がある場合だけ手動キュー。
    # v3（不可視）のスクリプトが入っているだけでは止めない。
    captcha_visible = page.evaluate(r"""
      () => [...document.querySelectorAll(
        '.g-recaptcha, iframe[src*="recaptcha"], .h-captcha, .cf-turnstile')]
        .some(e => { const r = e.getBoundingClientRect();
                     return r.width > 50 && r.height > 30; })
    """)
    if captcha_visible:
        return '手動キュー（reCAPTCHA）', 'reCAPTCHA検出'
    text = page.inner_text('body')[:4000]
    if NO_SALES_PAT.search(text):
        return '対象外（営業お断り）', '営業お断りの表記あり'
    unfilled = fill_form(page, values)
    if unfilled:
        return '入力不完全', '必須欄未入力: ' + '、'.join(unfilled[:5])
    button = find_submit(page)
    if button is None:
        # ボタンが見つからなくても、入力欄のあるフォームがあれば
        # ブラウザ標準の送信（検証付き）を試す
        submitted = page.evaluate(r"""
          () => {
            const forms = [...document.querySelectorAll('form')]
              .filter(f => f.querySelector('textarea, input[type="email"]'));
            if (!forms.length) return false;
            forms[0].requestSubmit();
            return true;
          }
        """)
        if not submitted:
            return '未送信', '送信ボタン未発見'
        page.wait_for_timeout(2500)
    else:
        try:
            button.click(timeout=5000)
            page.wait_for_timeout(2500)
        except Exception as e:
            return '送信未確認', f'押下時エラー: {type(e).__name__}'
    # 確認画面なら、もう一度送信ボタンを押す
    text = page.inner_text('body')[:4000]
    if not SUCCESS_PAT.search(text) and not ERROR_PAT.search(text):
        button2 = find_submit(page)
        if button2 is not None:
            try:
                button2.click(timeout=5000)
                page.wait_for_timeout(2500)
                text = page.inner_text('body')[:4000]
            except Exception:
                pass
    if SUCCESS_PAT.search(text):
        return '送信実行', '完了画面を確認'
    if ERROR_PAT.search(text):
        return '検証NG', 'サイト側の入力エラー表示'
    return '送信未確認', '完了画面を確認できず'


# ---------- 本体 ----------
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--targets', default='sheet',
                    help='sheet=台帳スクリーニングタブ、またはCSVパス')
    ap.add_argument('--pressed-csv', default='')
    ap.add_argument('--limit', type=int, default=MAX_PER_RUN)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--sender', default='')       # ローカル検証用JSON
    ap.add_argument('--copy-a', default='')
    ap.add_argument('--copy-b', default='')
    ap.add_argument('--no-sheet', action='store_true')  # 疑似フォーム検証用
    ap.add_argument('--allow-outside-window', action='store_true',
                    help='平日9〜17時JSTの外でも送る（ユーザーの明示指示時）')
    ap.add_argument('--results', default='data/results.jsonl')
    args = ap.parse_args(argv)

    pressed = load_pressed_csv(args.pressed_csv)
    # 同じジョブ内での繰り返し実行（50社×複数回）で、入力不完全等だった
    # 会社を再試行しないよう、今回の結果ファイルにある会社は除外する
    results_file = Path(args.results)
    if results_file.exists():
        for line in results_file.read_text(encoding='utf-8').splitlines():
            try:
                pressed.add(json.loads(line)['会社名'])
            except (ValueError, KeyError):
                continue

    ledger = None
    manual_keys = set()
    if not args.no_sheet:
        webhook = os.environ.get('SHEET_WEBHOOK_URL', '')
        token = os.environ.get('SHEET_TOKEN', '')
        if not webhook or not token:
            print('!!! SHEET_WEBHOOK_URL / SHEET_TOKEN が未設定。'
                  '記録できない状態では送らないため終了します。')
            return 2
        ledger = Ledger(webhook, token)
        try:
            pressed |= ledger.pressed_keys()
        except Exception as e:
            print(f'!!! 台帳を読めないため終了します（二重送信防止）: {e}')
            return 2
        try:
            manual_keys = ledger.manual_keys()
        except Exception as e:
            # 台帳の受け口が人力タブを知らない間はここで失敗する。
            # 送信は止めず、人力反映は sync_manual.py 側で行う。
            print(f'人力リストを読めません（反映は後段で行います）: {e}')

    if args.targets == 'sheet':
        if ledger is None:
            print('!!! --targets sheet には台帳接続が必要です。')
            return 2
        try:
            rows = targets_from_screening(ledger.read_tab('スクリーニング'))
        except Exception as e:
            print(f'!!! 台帳の対象リストを読めないため終了します: {e}')
            return 2
    else:
        rows = load_targets(args.targets)

    passed, reasons = [], Counter()
    for row in rows:
        ok, reason = gate(row, pressed)
        if ok:
            passed.append(row)
        else:
            reasons[reason] += 1
    # 店舗数が多い会社から送る（優先順位の既存決定）
    passed.sort(key=lambda r: -int(r['店舗数']))
    print(f'対象 {len(rows)}社 / ゲート通過 {len(passed)}社')
    for reason, n in reasons.most_common():
        print(f'  除外 {reason}: {n}社')
    if args.dry_run:
        print('通過分の先頭10社:')
        for r in passed[:10]:
            print(f"  {r['会社名']}（{r['業態分類']}・{r['店舗数']}店・"
                  f"セグメント{r['セグメント']}）")
        return 0

    # ここから実送信。事前検証を全部通してからブラウザを開く
    now = datetime.now(JST)
    local_only = all('localhost' in r['フォームURL'] or
                     '127.0.0.1' in r['フォームURL'] for r in passed[:1])
    if (not local_only and not args.allow_outside_window
            and (now.weekday() >= 5 or not (9 <= now.hour < 17))):
        print(f'!!! 送信時間帯（平日9〜17時JST）の外です（現在{now:%a %H:%M}）。')
        return 2
    if args.sender:
        sender = json.loads(Path(args.sender).read_text(encoding='utf-8'))
    else:
        raw = os.environ.get('SENDER_CONFIG_JSON', '')
        if not raw:
            print('!!! SENDER_CONFIG_JSON が未設定のため終了します。')
            return 2
        sender = json.loads(raw)
    copy_a = (Path(args.copy_a).read_text(encoding='utf-8') if args.copy_a
              else os.environ.get('COPY_A', ''))
    copy_b = (Path(args.copy_b).read_text(encoding='utf-8') if args.copy_b
              else os.environ.get('COPY_B', ''))
    problems = validate_sender(sender, copy_a, copy_b)
    if problems:
        print('!!! 送信者情報・本文の事前検証でNG:')
        for p in problems:
            print(f'  - {p}')
        return 2

    limit = max(0, min(args.limit, MAX_PER_RUN))
    batch = passed[:limit]
    print(f'今回送るのは {len(batch)}社（上限{MAX_PER_RUN}社）')
    results_path = Path(args.results)
    results_path.parent.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright
    counts = Counter()
    with sync_playwright() as pw:
        browser = launch_browser(pw)
        page = browser.new_page()
        for row in batch:
            body = copy_a if (row.get('セグメント') or 'B').strip() == 'A' else copy_b
            status, detail = send_one(page, row, sender_values(sender, body))
            counts[status] += 1
            record = {'日時': datetime.now(JST).isoformat(timespec='seconds'),
                      '会社名': row['会社名'], 'フォームURL': row['フォームURL'],
                      '状態': status, '詳細': detail}
            with open(results_path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(record, ensure_ascii=False) + '\n')
                f.flush()
                os.fsync(f.fileno())
            print(f"{row['会社名']}: {status}（{detail}）")
            if ledger is not None:
                try:
                    ledger.record(row['会社名'], row['フォームURL'],
                                  status, detail)
                except Exception as e:
                    print(f'!!! {e}')
                    print('!!! 記録できないため、ここで止めます。'
                          '未記録はこの1社だけです。')
                    browser.close()
                    return 3
                # 自動送信できなかった会社は人力・架電リストへ即連動
                # （reCAPTCHA・入力不完全・検証NG・未送信。押下済みと
                # 営業お断りは入れない）
                if status in ('手動キュー（reCAPTCHA）', '入力不完全',
                              '検証NG', '未送信'):
                    key = domain_of(row['フォームURL'])
                    if row['会社名'] not in manual_keys and key not in manual_keys:
                        try:
                            ledger.record_manual(
                                row, f'{status}（{detail}）')
                            manual_keys.add(row['会社名'])
                            if key:
                                manual_keys.add(key)
                            print(f"  → 人力・架電リストへ追加: {row['会社名']}")
                        except Exception as e:
                            print(f'  !!! 人力リスト追加に失敗: {e}')
        browser.close()
    print('結果:', dict(counts))
    return 0


if __name__ == '__main__':
    sys.exit(main())
