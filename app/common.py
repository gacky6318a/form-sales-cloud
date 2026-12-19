# -*- coding: utf-8 -*-
"""全段共通の基盤: 正規化・アトミック書込・押下記録・プロセスツリー終了。

二重送信防止の根拠は data/pressed_log.csv（追記専用）。
送信ボタン押下の瞬間に1行追記+flush+fsyncし、screen/send_stage/sender の
全段がこれと sent_names.txt / sent_domains.txt / 過去送信ログを除外根拠にする。
send_log_latest.csv は表示用で、除外根拠にはしない（上書きで消えるため）。
"""
import csv
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.parse
from datetime import datetime
from pathlib import Path

SENT_STATUSES = ('送信実行', '送信未確認', '手動送信（完了確認）', '手動送信（未確認）',
                 '送信失敗（エラー表示）')  # エラー表示でも押下済み。再送は二重送信リスク
PRESSED_FIELDS = ['日時', '会社名', '正規化会社名', 'フォームURL', 'ドメイン', '状態']
# 自動送信では送れないと確定した状態。再試行しても同じ結果になるため、
# 送信可能リストから外して人力リスト（manual_queue.csv）行きにする。
# 毎周同じ会社を処理し続ける再試行ループの防止が目的。
UNSENDABLE_STATUSES = ('手動キュー', '検証NG（送信中止）', '入力不完全',
                       '送信ボタン未発見')
ATTEMPT_FIELDS = ['日時', '会社名', '正規化会社名', 'フォームURL', '状態', '詳細']
MANUAL_FIELDS = ['日時', '会社名', 'フォームURL', '送信できなかった理由', '詳細']

_CORP_RE = re.compile(
    r'(株式会社|有限会社|合同会社|合資会社|合名会社|一般社団法人|一般財団法人|'
    r'公益社団法人|公益財団法人|特定非営利活動法人|医療法人社団|医療法人|学校法人|'
    r'社会福祉法人|宗教法人|\(株\)|（株）|\(有\)|（有）|㈱|㈲)', re.I)
_PUNCT_RE = re.compile(r'[\s　・\-_~〜!！?？.,。、:：;；/／\\|｜()（）\[\]【】「」『』"\'’“”&＆+＋*＊#＃@＠]')


def norm_company(name):
    """会社名の表記ゆれ吸収: NFKC・法人格除去・空白/記号除去・小文字化。
    「株式会社ABC」「ABC（株）」「ＡＢＣ 株式会社」は同じキーになる。"""
    s = unicodedata.normalize('NFKC', name or '')
    s = _CORP_RE.sub('', s)
    s = _PUNCT_RE.sub('', s)
    return s.lower()


def normalize_domain(value):
    """www有無・ポート・末尾ドット・大文字を吸収してドメイン比較する。"""
    v = (value or '').strip().lower()
    if '://' in v:
        v = urllib.parse.urlparse(v).netloc.lower()
    v = v.split('/')[0].split(':')[0].rstrip('.')
    if v.startswith('www.'):
        v = v[4:]
    return v


# 外部フォームサービス: ここにフォームがある会社は多数あるため、
# ドメイン重複排除・送信済みドメイン除外の対象にしない（会社名で判定する）。
EXTERNAL_FORM_HOSTS = (
    'form.run', 'forms.gle', 'docs.google.com', 'typeform.com', 'formzu.com',
    'tayori.com', 'form-mailer.jp', 'ssl.form-mailer.jp', 'kintone.com',
    'cybozu.com', 'salesforce.com', 'force.com', 'hubspot.com', 'hsforms.com',
    'pardot.com', 'marketo.com', 'zoho.com', 'zohopublic.com', 'wix.com',
    'wixsite.com', 'jimdo.com', 'jimdosite.com', 'thebase.in', 'stores.jp',
    'shopify.com', 'myshopify.com', 'wordpress.com', 'formkeep.com',
    'formspree.io', 'getform.io', 'formbold.com', 'jotform.com',
    'surveymonkey.com', 'qualtrics.com', 'microsoft.com', 'office.com',
    'line.me', 'liff.line.me', 'reserva.be', 'coubic.com', 'airrsv.net',
    'epark.jp', 'hotpepper.jp', 'tabelog.com', 'gnavi.co.jp', 'rakuten.co.jp',
)


def is_external_form_domain(domain):
    d = normalize_domain(domain)
    return any(d == h or d.endswith('.' + h) for h in EXTERNAL_FORM_HOSTS)


def atomic_write(path, write_fn, mode='w', encoding='utf-8-sig', newline=''):
    """tmpに書いてから os.replace。途中で落ちても元のファイルが壊れない。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f'.tmp{os.getpid()}')
    with open(tmp, mode, encoding=encoding, newline=newline) as f:
        write_fn(f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_csv(path, fieldnames, rows):
    def _w(f):
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
    atomic_write(path, _w, newline='')


def atomic_write_json(path, obj):
    atomic_write(path, lambda f: json.dump(obj, f, ensure_ascii=False, indent=1),
                 encoding='utf-8')


def append_pressed(pressed_path, company, form_url, status, when=None):
    """押下瞬間に追記専用ログへ1行。flush+fsyncまでやる。"""
    pressed_path = Path(pressed_path)
    pressed_path.parent.mkdir(parents=True, exist_ok=True)
    new = not pressed_path.exists() or pressed_path.stat().st_size == 0
    when = when or datetime.now()
    with open(pressed_path, 'a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=PRESSED_FIELDS)
        if new:
            w.writeheader()
        w.writerow({'日時': when.strftime('%Y-%m-%d %H:%M:%S'),
                    '会社名': company, '正規化会社名': norm_company(company),
                    'フォームURL': form_url,
                    'ドメイン': normalize_domain(form_url), '状態': status})
        f.flush()
        os.fsync(f.fileno())


def append_attempt(data_dir, company, form_url, status, detail='', when=None):
    """送信試行の結果を追記専用ログへ1行。段が途中でkillされても
    「送れないと確定した会社」が次周に復活しないための記録。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / 'send_attempts.csv'
    new = not path.exists() or path.stat().st_size == 0
    when = when or datetime.now()
    with open(path, 'a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=ATTEMPT_FIELDS)
        if new:
            w.writeheader()
        w.writerow({'日時': when.strftime('%Y-%m-%d %H:%M:%S'),
                    '会社名': company, '正規化会社名': norm_company(company),
                    'フォームURL': form_url, '状態': status,
                    '詳細': (detail or '')[:200]})
        f.flush()
        os.fsync(f.fileno())
    if status in UNSENDABLE_STATUSES:
        record_manual_queue(data_dir, company, form_url, status, detail, when)


def record_manual_queue(data_dir, company, form_url, status, detail='', when=None):
    """人力送信用リスト data/manual_queue.csv へ重複なく追記する。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / 'manual_queue.csv'
    key = norm_company(company)
    if path.exists():
        try:
            with open(path, encoding='utf-8-sig', newline='') as f:
                for r in csv.DictReader(f):
                    if norm_company(r.get('会社名') or '') == key:
                        return False
        except OSError:
            pass
    new = not path.exists() or path.stat().st_size == 0
    when = when or datetime.now()
    with open(path, 'a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=MANUAL_FIELDS)
        if new:
            w.writeheader()
        w.writerow({'日時': when.strftime('%Y-%m-%d %H:%M:%S'),
                    '会社名': company, 'フォームURL': form_url,
                    '送信できなかった理由': status,
                    '詳細': (detail or '')[:200]})
        f.flush()
        os.fsync(f.fileno())
    return True


def _parse_day(text, fallback=None):
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d %H:%M:%S', '%Y/%m/%d'):
        try:
            return datetime.strptime((text or '').strip(), fmt).date()
        except ValueError:
            continue
    return fallback


def load_exclusions(data_dir, log_dir=None):
    """除外根拠を全部集める。

    戻り値 dict:
      names: 正規化会社名の集合（sent_names + pressed + 過去送信ログ押下分）
      domains: 正規化ドメインの集合（外部フォームサービスは除く）
      pressed_dates: 正規化会社名 -> 最後に押した日付
      pressed_today: 今日押した件数（行数）
      unsendable: 正規化会社名 -> 状態（自動送信では送れないと確定。
        エラーは2回以上で確定。押下済みが優先し、その場合は含めない）
    """
    data_dir = Path(data_dir)
    names, domains, pressed_dates = set(), set(), {}
    unsendable, error_counts = {}, {}
    pressed_today = [0]
    today = datetime.now().date()

    def note_pressed(name, url, day):
        key = norm_company(name)
        if key:
            names.add(key)
            if day and (key not in pressed_dates or day > pressed_dates[key]):
                pressed_dates[key] = day
            if day == today:
                pressed_today[0] += 1
        d = normalize_domain(url)
        if d and not is_external_form_domain(d):
            domains.add(d)

    p = data_dir / 'sent_names.txt'
    if p.exists():
        for line in p.read_text(encoding='utf-8', errors='ignore').splitlines():
            if line.strip():
                names.add(norm_company(line))
    p = data_dir / 'sent_domains.txt'
    if p.exists():
        for line in p.read_text(encoding='utf-8', errors='ignore').splitlines():
            d = normalize_domain(line)
            if d and not is_external_form_domain(d):
                domains.add(d)
    pressed_paths = [data_dir / 'pressed_log.csv']
    if log_dir:
        pressed_paths.append(Path(log_dir) / 'pressed_log.csv')
    for pp in pressed_paths:
        if not pp.exists():
            continue
        try:
            with open(pp, encoding='utf-8-sig', newline='') as f:
                for r in csv.DictReader(f):
                    note_pressed(r.get('会社名') or '', r.get('フォームURL') or '',
                                 _parse_day(r.get('日時')))
        except OSError:
            continue
    def note_attempt(name, status):
        key = norm_company(name)
        if not key:
            return
        if status in UNSENDABLE_STATUSES:
            unsendable[key] = status
        elif status == 'エラー':
            error_counts[key] = error_counts.get(key, 0) + 1
            if error_counts[key] >= 2:
                unsendable[key] = 'エラー（2回以上）'
    # 試行記録（追記専用）。段killでも残る
    ap = data_dir / 'send_attempts.csv'
    if ap.exists():
        try:
            with open(ap, encoding='utf-8-sig', newline='') as f:
                for r in csv.DictReader(f):
                    note_attempt(r.get('会社名') or '', r.get('状態') or '')
        except OSError:
            pass
    if log_dir and Path(log_dir).exists():
        for lp in sorted(Path(log_dir).glob('*.csv')):
            if lp.name.startswith('qa_log') or lp.name == 'pressed_log.csv':
                continue
            day = None
            for part in lp.stem.split('_'):
                if len(part) == 8 and part.isdigit():
                    day = _parse_day(f'{part[:4]}-{part[4:6]}-{part[6:]}')
                    break
            if day is None:
                try:
                    day = datetime.fromtimestamp(lp.stat().st_mtime).date()
                except OSError:
                    day = None
            try:
                with open(lp, encoding='utf-8-sig', newline='') as f:
                    for r in csv.DictReader(f):
                        if (r.get('状態') or '') in SENT_STATUSES:
                            note_pressed(r.get('会社名') or '',
                                         r.get('フォームURL') or '', day)
                        elif lp.name != 'send_log_latest.csv':
                            # latestは最新ログの複製。二重計上しない
                            note_attempt(r.get('会社名') or '',
                                         r.get('状態') or '')
            except OSError:
                continue
    # 押下済みが優先（送れた会社を人力行きにしない）
    for key in list(unsendable):
        if key in names:
            del unsendable[key]
    return {'names': names, 'domains': domains,
            'pressed_dates': pressed_dates, 'pressed_today': pressed_today[0],
            'unsendable': unsendable}


def is_net_error(exc):
    """接続エラー（wifi断等）か。HTTPエラー応答はサーバーが生きているので含めない。"""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    return isinstance(exc, (urllib.error.URLError, TimeoutError,
                            ConnectionError, OSError))


def kill_process_tree(proc):
    """子プロセスをツリーごと終了する（sender孤児化→二重送信の防止）。"""
    if proc is None or proc.poll() is not None:
        return
    if sys.platform.startswith('win'):
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                           capture_output=True, timeout=30)
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), 9)
        except Exception:
            pass
    try:
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
