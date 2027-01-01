#!/usr/bin/env python3
"""collect v3: 新規収集元から候補を集め、公式サイトとフォームを特定して
台帳（候補／スクリーニング）へ記録する。GitHub Actionsで定期実行する。

- 飲食は集めない（停止中）。指定業態のみ。
- 出典ごとに取得・解析・新規・特定成功の件数を必ず出す。
- 公式サイト特定は会社名またはブランド名が本文に一致する場合だけ採用。
- 特定結果は成功・失敗ともスクリーニングへ記録し、次回繰り返さない。
- 台帳記録に失敗したらそこで止まる。
"""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

JST = timezone(timedelta(hours=9))
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/126.0 Safari/537.36')
ALLOWED = {'美容・サロン', '医療・ヘルスケア', '教育・スクール',
           '生活サービス・その他', '小売・専門店', 'フィットネス・健康'}
SECTION_INDUSTRY = [
    ('外食', None),
    ('小売', '小売・専門店'),
    ('買取', '生活サービス・その他'),
    ('教育', '教育・スクール'),
    ('介護・福祉・医療', '医療・ヘルスケア'),
    ('美容・健康・フィットネス', '美容・サロン'),
    ('住まい・暮らし', '生活サービス・その他'),
    ('無人店舗', '生活サービス・その他'),
]
FITNESS_WORDS = ('ジム', 'フィットネス', 'ヨガ', 'ピラティス', 'ボクシング',
                 'キック', 'サーキット', 'パーソナル', 'スポーツ', 'ゴルフ',
                 'スイミング', 'テニス', 'ダンス', 'ストレッチ')
EXCLUDE_DOMAINS = (
    'google.', 'bing.com', 'yahoo.co.jp', 'yimg.jp', 'wikipedia.org', 'facebook.com',
    'instagram.com', 'x.com', 'twitter.com', 'youtube.com', 'tiktok.com',
    'fc-hikaku.net', 'entre-salon.jp', 'bizresearch.net', 'fc-research.com',
    'franchise-compass.jp', 'tabelog.com', 'hotpepper.jp', 'gnavi.co.jp',
    'rakuten.co.jp', 'amazon.co.jp', 'indeed.com', 'en-japan.com',
    'mynavi.jp', 'rikunabi.com', 'townwork.net', 'baitoru.com',
    'hatena.ne.jp', 'note.com', 'ameblo.jp', 'line.me', 'goo.ne.jp',
    'ekiten.jp', 'itp.ne.jp', 'mapion.co.jp', 'navitime.co.jp',
    'jalan.net', 'rurubu.jp', 'tripadvisor', 'yelp.', 'foursquare.com',
    'prtimes.jp', 'atpress.ne.jp', 'value-press.com', 'dreamnews.jp',
    'mojeek.com', 'brave.com', 'duckduckgo.com',
)


def fetch(url, timeout=30):
    req = urllib.request.Request(
        url, headers={'User-Agent': UA, 'Accept-Language': 'ja'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(3_000_000)
        charset = resp.headers.get_content_charset() or 'utf-8'
    return raw.decode(charset, errors='replace')


def strip_tags(fragment):
    text = re.sub(r'<script.*?</script>|<style.*?</style>', ' ',
                  fragment, flags=re.S | re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    return re.sub(r'\s+', ' ', html.unescape(text)).strip()


def domain_of(url):
    try:
        return urllib.parse.urlparse(
            url or '').netloc.lower().removeprefix('www.')
    except ValueError:
        return ''


def norm_name(name):
    n = name or ''
    for w in ('株式会社', '有限会社', '合同会社', '一般社団法人', '医療法人',
              '学校法人', '社会福祉法人', '(株)', '（株）'):
        n = n.replace(w, '')
    n = re.sub(r'[\s　・･\-ー（）()【】\[\]]', '', n)
    return n.lower()


class BizresearchParser(HTMLParser):
    """h2の業種見出しと、その下の表（ブランド/運営会社/…/店舗数）を拾う。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.section = ''
        self.in_h2 = False
        self.in_cell = False
        self.cell = ''
        self.row = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        if tag == 'h2':
            self.in_h2 = True
            self.cell = ''
        elif tag == 'tr':
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.in_cell = True
            self.cell = ''

    def handle_endtag(self, tag):
        if tag == 'h2' and self.in_h2:
            self.section = self.cell.strip()
            self.in_h2 = False
        elif tag in ('td', 'th') and self.in_cell:
            self.row.append(re.sub(r'\s+', ' ', self.cell).strip())
            self.in_cell = False
        elif tag == 'tr' and self.row is not None:
            if len(self.row) >= 7 and self.row[0] != 'ブランド名':
                self.rows.append((self.section, self.row))
            self.row = None

    def handle_data(self, data):
        if self.in_h2 or self.in_cell:
            self.cell += data


def industry_for(section, brand):
    for key, industry in SECTION_INDUSTRY:
        if key in section:
            if industry == '美容・サロン' and any(
                    w in brand for w in FITNESS_WORDS):
                return 'フィットネス・健康'
            return industry
    return None


def parse_bizresearch(page_html):
    parser = BizresearchParser()
    parser.feed(page_html)
    out = []
    for section, row in parser.rows:
        brand = re.sub(r'▶.*$', '', row[0]).strip()
        company = row[1].strip()
        if company in ('－', '-', ''):
            company = ''
        m = re.match(r'([\d,]+)', row[6].strip())
        stores = m.group(1).replace(',', '') if m else ''
        industry = industry_for(section, brand)
        if not brand or industry is None:
            continue
        out.append({'会社名': company, 'ブランド名': brand,
                    '業態分類': industry, '店舗数': stores,
                    'セグメント': 'A', '出典': 'ビズリサーチFC一覧'})
    return out


# ---------- 協会・業界団体の会員名簿 ----------
class TableParser(HTMLParser):
    """表の行を (セル文字列, セル内リンク) で拾う汎用パーサ。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.links = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.cell = ''
            self.links = []
        elif tag == 'a' and self.cell is not None:
            href = dict(attrs).get('href', '')
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append((re.sub(r'\s+', ' ', self.cell).strip(),
                             self.links))
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data


def parse_table(page_html):
    parser = TableParser()
    parser.feed(page_html)
    return parser.rows


RESTAURANT_WORDS = ('飲食', 'レストラン', 'ラーメン', 'カレー', '寿司',
                    '焼肉', '居酒屋', 'カフェ', '喫茶', 'ベーカリー',
                    'ファストフード', '定食', 'うどん', 'そば', '弁当',
                    'ハンバーガー', 'ピザ', 'スイーツ', '洋菓子', '和菓子')
INDUSTRY_KEYWORDS = [
    ('フィットネス・健康', ('フィットネス', 'ジム', 'スポーツクラブ',
                            'ヨガ', 'ピラティス', 'スイミング')),
    ('教育・スクール', ('学習塾', '教育', 'スクール', '教室', '保育',
                        '幼児', '学童', '英会話')),
    ('美容・サロン', ('美容', '理容', 'エステ', 'ネイル', 'まつ毛',
                      '脱毛', 'サロン')),
    ('医療・ヘルスケア', ('医療', '介護', '福祉', '整骨', '整体',
                          'リラクゼーション', 'デイサービス')),
    ('小売・専門店', ('小売', '専門店', 'コンビニエンス', 'ドラッグ',
                      'スーパー', 'ホームセンター', '書店', '販売')),
    ('生活サービス・その他', ('クリーニング', 'リフォーム', '塗装',
                              '買取', 'リユース', 'レンタカー',
                              '自動車', '不動産', '家事', '清掃',
                              '修理', 'サービス')),
]


def classify_business(text):
    if any(w in text for w in RESTAURANT_WORDS):
        return None
    for industry, words in INDUSTRY_KEYWORDS:
        if any(w in text for w in words):
            return industry
    return None


def parse_jfa(page_html):
    """日本フランチャイズチェーン協会 会員（公式URL付き）。全区分を解析しゲートで絞る。"""
    out = []
    for row in parse_table(page_html):
        if len(row) < 2:
            continue
        company_cell, links = row[0]
        chain_cell = row[1][0]
        company = re.split(r'\s{2,}|(?<=[）\)])\s', company_cell)[0].strip()
        company = re.sub(r'^[（(]株[）)]', '株式会社', company)
        company = re.sub(r'[（(]株[）)]$', '株式会社', company)
        if not company or company in ('企業名',) or '協会' in company:
            continue
        # 英文社名が続く場合は日本語部分だけ残す
        company = re.split(r'\s+(?=[A-Z][A-Za-z])', company)[0].strip()
        industry = classify_business(chain_cell)
        if industry is None:
            continue
        brand = chain_cell.split(' ')[0].strip()
        official = ''
        for link in links:
            if link.startswith('http') and 'jfa-fc.or.jp' not in link:
                official = link
                break
        out.append({'会社名': company, 'ブランド名': brand,
                    '業態分類': industry, '店舗数': '',
                    'セグメント': 'A', '出典': '日本フランチャイズチェーン協会',
                    '公式URL': official})
    return out


def parse_jja(page_html):
    """全国学習塾協会 正会員名簿（会員番号/会社名/住所/電話）。"""
    out = []
    for row in parse_table(page_html):
        if len(row) < 2:
            continue
        if not re.fullmatch(r'\d{6,}', row[0][0].strip()):
            continue
        company = row[1][0].strip()
        if not company:
            continue
        out.append({'会社名': company, 'ブランド名': company,
                    '業態分類': '教育・スクール', '店舗数': '',
                    'セグメント': 'B', '出典': '全国学習塾協会',
                    '公式URL': ''})
    return out


def parse_ajesthe(page_html):
    """日本エステティック協会 法人会員（学校法人は除く）。"""
    out = []
    seen = set()
    for row in parse_table(page_html):
        if not row:
            continue
        company = row[0][0].strip()
        if not company or company in seen:
            continue
        if '学校法人' in company or '住所' in company or '電話' in company:
            continue
        if not re.search(r'(株式会社|有限会社|合同会社)', company):
            continue
        seen.add(company)
        out.append({'会社名': company, 'ブランド名': company,
                    '業態分類': '美容・サロン', '店舗数': '',
                    'セグメント': 'B', '出典': '日本エステティック協会',
                    '公式URL': ''})
    return out


def parse_jacds(page_html):
    """日本チェーンドラッグストア協会 正会員（HPリンク付き）。"""
    out, seen = [], set()
    for href, text in re.findall(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>',
                                 page_html, flags=re.S | re.I):
        company = strip_tags(text)
        if not company or company in seen or len(company) > 40:
            continue
        if 'jacds.gr.jp' in href:
            continue
        if not re.search(r'(株式会社|有限会社|合同会社|ホールディングス|（株）|\(株\))', company):
            continue
        seen.add(company)
        out.append({'会社名': company, 'ブランド名': company,
                    '業態分類': '小売・専門店', '店舗数': '',
                    'セグメント': 'B', '出典': '日本チェーンドラッグストア協会',
                    '公式URL': href})
    return out


COMPANY_RE = re.compile(r'(株式会社|有限会社|合同会社|（株）|\(株\)|ホールディングス)')


def make_generic_parser(source_name, industry, segment='B'):
    """協会名簿ページ汎用解析: 会社名らしい文字列＋外部リンク（公式URL）を拾う。
    収集元は無限に増やす前提で、出典ごとに解析件数を必ず出す。"""
    def parse(page_html):
        out = {}
        for href, text in re.findall(
                r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                page_html, flags=re.S | re.I):
            t = strip_tags(text)
            if COMPANY_RE.search(t) and len(t) <= 40:
                official = href if href.startswith('http') else ''
                if official and domain_of(official) in EXCLUDE_DOMAINS:
                    official = ''
                out.setdefault(t, official)
        for row in parse_table(page_html):
            for cell, links in row:
                t = cell.strip()
                if COMPANY_RE.search(t) and len(t) <= 40 and '住所' not in t:
                    official = ''
                    for link in links:
                        if link.startswith('http'):
                            official = link
                    out.setdefault(t, official)
        for item in re.findall(r'<li[^>]*>(.*?)</li>', page_html,
                               flags=re.S | re.I):
            t = strip_tags(item).split('（')[0].strip()
            if COMPANY_RE.search(t) and len(t) <= 40:
                out.setdefault(t, '')
        return [{'会社名': name, 'ブランド名': name, '業態分類': industry,
                 '店舗数': '', 'セグメント': segment, '出典': source_name,
                 '公式URL': official}
                for name, official in out.items()]
    return parse


def parse_swimming(page_html):
    """日本スイミングクラブ協会 登録クラブ一覧（クラブ名/住所/電話）。"""
    out, seen = [], set()
    for row in parse_table(page_html):
        if len(row) < 3:
            continue
        club = row[0][0].strip()
        if not club or club in seen or club in ('クラブ名',) or len(club) > 40:
            continue
        if not re.search(r'\d{2,4}-\d{2,4}-\d{3,4}', row[3][0] if len(row) > 3 else ''):
            continue
        seen.add(club)
        out.append({'会社名': club, 'ブランド名': club,
                    '業態分類': 'フィットネス・健康', '店舗数': '',
                    'セグメント': 'B', '出典': '日本スイミングクラブ協会',
                    '公式URL': ''})
    return out


REVENUE_QUERIES = [
    ('美容・サロン', '"従業員数" "店舗" 会社概要 サロン 株式会社'),
    ('美容・サロン', '"従業員数" "店舗" 会社概要 エステ 株式会社'),
    ('フィットネス・健康', '"従業員数" "店舗" 会社概要 フィットネス 株式会社'),
    ('教育・スクール', '"従業員数" "教室" 会社概要 学習塾 株式会社'),
    ('教育・スクール', '"従業員数" "教室" 会社概要 英会話 株式会社'),
    ('医療・ヘルスケア', '"従業員数" "拠点" 会社概要 介護 株式会社'),
    ('生活サービス・その他', '"従業員数" "店舗" 会社概要 クリーニング 株式会社'),
    ('生活サービス・その他', '"従業員数" "店舗" 会社概要 買取 株式会社'),
    ('小売・専門店', '"従業員数" "店舗" 会社概要 専門店 株式会社'),
]


def extract_revenue_oku(text):
    """売上高◯億円 / ◯百万円 を億円単位で返す。"""
    best = 0
    for m in re.finditer(r'売上高?\s*[:：]?\s*約?([\d,]+(?:\.\d+)?)\s*億円',
                         text or ''):
        best = max(best, float(m.group(1).replace(',', '')))
    for m in re.finditer(r'売上高?\s*[:：]?\s*約?([\d,]+)\s*百万円',
                         text or ''):
        best = max(best, int(m.group(1).replace(',', '')) / 100)
    return best


def parse_revenue_first(_page_html):
    """年商入口: 売上高1億円以上と店舗展開が見える会社を検索で拾う。"""
    out = {}
    import datetime
    start = datetime.datetime.now().hour % len(REVENUE_QUERIES)
    queries = [REVENUE_QUERIES[(start + i) % len(REVENUE_QUERIES)]
               for i in range(3)]
    for industry, query in queries:
        try:
            urls = search_urls(query, limit=6)
        except Exception:
            continue
        for url in urls:
            try:
                page = fetch(url)
            except Exception:
                continue
            text = strip_tags(page)
            employees = [int(x.replace(',', '')) for x in re.findall(
                r'従業員数?\s*[:：]?\s*([\d,]+)\s*名', text)]
            if extract_revenue_oku(text) < 1 and not (
                    employees and max(employees) >= 30):
                continue
            stores = extract_store_count(text)
            if not stores or int(stores) >= 50 or int(stores) < 2:
                continue
            m = re.search(r'(株式会社[^\s　、。・]{1,20}|[^\s　、。・]{1,20}株式会社)',
                          text)
            if not m:
                continue
            name = m.group(1).strip()
            root = urllib.parse.urljoin(url, '/')
            out.setdefault(name, {
                '会社名': name, 'ブランド名': name, '業態分類': industry,
                '店舗数': stores, 'セグメント': 'B',
                '出典': '年商入口検索', '公式URL': root})
    return list(out.values())


DISCOVER_KEYWORDS = [
    ('美容・サロン', '美容 協会 会員一覧'),
    ('美容・サロン', 'エステ 協会 会員名簿'),
    ('フィットネス・健康', 'フィットネス 協会 会員一覧'),
    ('教育・スクール', '学習塾 協会 会員一覧'),
    ('教育・スクール', '英会話 協会 会員一覧'),
    ('医療・ヘルスケア', '介護 協会 会員一覧'),
    ('医療・ヘルスケア', '整骨 協会 会員一覧'),
    ('生活サービス・その他', 'クリーニング 協会 会員一覧'),
    ('生活サービス・その他', '家事代行 協会 会員一覧'),
    ('生活サービス・その他', '葬祭 協会 会員一覧'),
    ('小売・専門店', '小売 協会 会員一覧'),
    ('小売・専門店', '専門店 協会 会員名簿'),
    ('美容・サロン', 'ネイル 協会 会員一覧'),
    ('フィットネス・健康', 'ヨガ 協会 会員一覧'),
    ('教育・スクール', '音楽教室 協会 会員一覧'),
    ('医療・ヘルスケア', 'デイサービス 協会 会員一覧'),
    ('生活サービス・その他', 'リフォーム 協会 会員一覧'),
    ('生活サービス・その他', 'ペット 協会 会員一覧'),
    ('小売・専門店', 'ドラッグストア 協会 会員一覧'),
    ('教育・スクール', '保育 協会 会員一覧'),
]


def parse_discover_sources(_page_html):
    """収集元をエンドレスに増やす: 協会名簿ページを検索で発見し、
    その場で汎用解析して候補にする。キーワードは時間で回す。"""
    import datetime
    out = {}
    start = datetime.datetime.now().hour % len(DISCOVER_KEYWORDS)
    picks = [DISCOVER_KEYWORDS[(start + i) % len(DISCOVER_KEYWORDS)]
             for i in range(4)]
    for industry, keyword in picks:
        try:
            urls = search_urls(keyword, limit=6)
        except Exception:
            continue
        for url in urls:
            if domain_of(url) in EXCLUDE_DOMAINS:
                continue
            try:
                page = fetch(url)
            except Exception:
                continue
            parser = make_generic_parser(f'発見:{keyword}', industry)
            for cand in parser(page):
                out.setdefault(cand['会社名'], cand)
    return list(out.values())


DISCOVER_PATTERNS = [
    ('{kw} 協会 会員一覧', None),
    ('{kw} 協会 会員名簿', None),
    ('{kw} 連合会 会員一覧', None),
    ('{kw} チェーン 店舗数 ランキング', None),
    ('{kw} フランチャイズ 加盟募集', 'A'),
    ('{kw} FC加盟 本部 一覧', 'A'),
    ('"従業員数" "店舗" 会社概要 {kw} 株式会社', None),
    ('"売上高" "店舗" 会社概要 {kw} 株式会社', None),
    ('{kw} 展開 株式会社 会社概要 店舗', None),
]
DISCOVER_INDUSTRY_KEYWORDS = [
    ('美容・サロン', '美容室'), ('美容・サロン', 'エステ'),
    ('美容・サロン', 'ネイルサロン'), ('美容・サロン', 'まつげサロン'),
    ('フィットネス・健康', 'フィットネス'), ('フィットネス・健康', 'ヨガ'),
    ('フィットネス・健康', 'ピラティス'), ('フィットネス・健康', 'スイミング'),
    ('教育・スクール', '学習塾'), ('教育・スクール', '英会話'),
    ('教育・スクール', '音楽教室'), ('教育・スクール', 'そろばん'),
    ('教育・スクール', 'プログラミング教室'),
    ('医療・ヘルスケア', '介護'), ('医療・ヘルスケア', 'デイサービス'),
    ('医療・ヘルスケア', '整骨院'), ('医療・ヘルスケア', '歯科'),
    ('生活サービス・その他', 'クリーニング'),
    ('生活サービス・その他', '家事代行'), ('生活サービス・その他', '葬祭'),
    ('生活サービス・その他', 'リフォーム'),
    ('生活サービス・その他', '買取'), ('生活サービス・その他', 'コインランドリー'),
    ('小売・専門店', 'ドラッグストア'), ('小売・専門店', 'ホームセンター'),
    ('小売・専門店', 'ペットショップ'), ('小売・専門店', '酒販'),
]


def parse_discover_all(_page_html):
    """あらゆる収集パターン: 協会名簿・FC募集・店舗数ランキング・
    年商/従業員数入口を、業態キーワード×型で回して発見する。"""
    import datetime
    out = {}
    combos = [(ind, kw, pat, seg) for ind, kw in DISCOVER_INDUSTRY_KEYWORDS
              for pat, seg in DISCOVER_PATTERNS]
    start = (datetime.datetime.now().hour * 7
             + datetime.datetime.now().day) % len(combos)
    picks = [combos[(start + i * 13) % len(combos)] for i in range(6)]
    for industry, kw, pattern, segment in picks:
        keyword = pattern.format(kw=kw)
        try:
            urls = search_urls(keyword, limit=6)
        except Exception:
            continue
        for url in urls:
            if domain_of(url) in EXCLUDE_DOMAINS:
                continue
            try:
                page = fetch(url)
            except Exception:
                continue
            parser = make_generic_parser(
                f'発見:{keyword}', industry, segment or 'B')
            for cand in parser(page):
                out.setdefault(cand['会社名'], cand)
    return list(out.values())


SOURCES = [
    ('日本フランチャイズチェーン協会',
     'https://www.jfa-fc.or.jp/particle/38.html', parse_jfa),
    ('全国学習塾協会', 'https://jja.or.jp/member-list/regular-members/',
     parse_jja),
    ('日本エステティック協会', 'https://ajesthe.jp/about/corporate/',
     parse_ajesthe),
    ('日本チェーンドラッグストア協会', 'https://jacds.gr.jp/member-hp/',
     parse_jacds),
    ('シルバーサービス振興会',
     'https://www.espa.or.jp/member_introduction/member.html',
     make_generic_parser('シルバーサービス振興会', '医療・ヘルスケア')),
    ('日本リラクゼーション業協会', 'http://www.relaxation-net.jp/about/member',
     make_generic_parser('日本リラクゼーション業協会', '美容・サロン')),
    ('JBCA加盟サロン', 'https://www.jbca.jp/introduction/',
     make_generic_parser('JBCA加盟サロン', '美容・サロン')),
    ('全国家事代行サービス協会', 'https://kaji-japan.com/about.php',
     make_generic_parser('全国家事代行サービス協会', '生活サービス・その他')),
    ('全国直販流通協会', 'https://www.cyokuhankyo.ne.jp/member-new/',
     make_generic_parser('全国直販流通協会', '小売・専門店')),
    ('日本美容技術振興センター', 'https://jbtp.or.jp/distinations/member/',
     make_generic_parser('日本美容技術振興センター', '美容・サロン')),
    ('日本スイミングクラブ協会', 'https://www.sc-net.or.jp/swimmingclub/',
     parse_swimming),
    ('日本在宅介護協会', 'https://zaitaku-kyo.gr.jp/member-meibo/',
     make_generic_parser('日本在宅介護協会', '医療・ヘルスケア')),
    ('全国有料老人ホーム協会', 'https://www.yurokyo.or.jp/about/member_list',
     make_generic_parser('全国有料老人ホーム協会', '医療・ヘルスケア')),
    ('収集元発見', 'https://search.yahoo.co.jp/', parse_discover_all),
    ('収集元発見2', 'https://search.yahoo.co.jp/', parse_discover_sources),
    ('年商入口検索', 'https://search.yahoo.co.jp/', parse_revenue_first),
    ('ビズリサーチFC一覧', 'https://bizresearch.net/blog/article/120',
     parse_bizresearch),
]


def decode_redirect(url):
    """検索エンジンのリダイレクトリンクを実URLへ戻す。"""
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    except ValueError:
        return url
    if 'uddg' in qs:
        return qs['uddg'][0]
    u = qs.get('u', [''])[0]
    if u.startswith('a1'):
        import base64
        raw = u[2:]
        raw += '=' * (-len(raw) % 4)
        try:
            return base64.urlsafe_b64decode(raw).decode('utf-8', 'replace')
        except Exception:
            return url
    return url


def search_urls(query, limit=12):
    engines = [
        'https://search.yahoo.co.jp/search?' + urllib.parse.urlencode(
            {'p': query}),
        'https://www.mojeek.com/search?' + urllib.parse.urlencode(
            {'q': query}),
        'https://search.brave.com/search?' + urllib.parse.urlencode(
            {'q': query, 'source': 'web'}),
        'https://www.bing.com/search?' + urllib.parse.urlencode(
            {'q': query, 'setlang': 'ja'}),
        'https://html.duckduckgo.com/html/?' + urllib.parse.urlencode(
            {'q': query}),
    ]
    urls = []
    for engine_url in engines:
        try:
            page = fetch(engine_url)
        except Exception:
            continue
        for m in re.finditer(r'href="([^"]+)"', page):
            u = decode_redirect(html.unescape(m.group(1)))
            if not u.startswith('http'):
                continue
            d = domain_of(u)
            if not d or any(x in d for x in EXCLUDE_DOMAINS):
                continue
            if u not in urls:
                urls.append(u)
            if len(urls) >= limit:
                return urls
        if urls:
            break
    return urls


_BROWSER = None


def browser_search_urls(query, limit=8):
    """実ブラウザで検索する（HTTP検索はクラウドIPで弾かれるため）。"""
    global _BROWSER
    from playwright.sync_api import sync_playwright
    if _BROWSER is None:
        pw = sync_playwright().start()
        _BROWSER = pw.chromium.launch(headless=True)
    page = _BROWSER.new_page(user_agent=UA, locale='ja-JP')
    urls = []
    engines = [
        'https://www.bing.com/search?' + urllib.parse.urlencode(
            {'q': query, 'setlang': 'ja'}),
        'https://www.google.com/search?' + urllib.parse.urlencode(
            {'q': query, 'hl': 'ja', 'num': '10'}),
    ]
    try:
        for engine_url in engines:
            try:
                page.goto(engine_url, timeout=30000,
                          wait_until='domcontentloaded')
                page.wait_for_timeout(2500)
                hrefs = page.eval_on_selector_all(
                    'a[href]', 'els => els.map(e => e.href)')
            except Exception:
                continue
            for u in hrefs:
                u = decode_redirect(u)
                if not u.startswith('http'):
                    continue
                d = domain_of(u)
                if not d or any(x in d for x in EXCLUDE_DOMAINS):
                    continue
                if 'microsoft.com' in d:
                    continue
                if u not in urls:
                    urls.append(u)
                if len(urls) >= limit:
                    break
            if urls:
                break
    finally:
        page.close()
    return urls


def find_form_url(base_url, page_html):
    """同一ドメインの問い合わせ／加盟フォーム候補リンクを探す。"""
    base_domain = domain_of(base_url)
    scored = []
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                         page_html, re.S | re.I):
        href = html.unescape(m.group(1).strip())
        label = strip_tags(m.group(2))
        if href.startswith(('javascript:', 'mailto:', 'tel:', '#')):
            continue
        full = urllib.parse.urljoin(base_url, href)
        if domain_of(full) != base_domain and not any(
                d in domain_of(full) for d in
                ('form.run', 'forms.gle', 'docs.google.com', 'typeform.com',
                 'hubspot', 'form-mailer.jp', 'ssl.form-mailer.jp')):
            continue
        hay = (full + ' ' + label).lower()
        score = 0
        if any(w in hay for w in ('franchise', '加盟', 'fc募集', '/fc')):
            score += 3
        if any(w in hay for w in ('contact', 'inquiry', '問い合わせ',
                                  'お問い合わせ', '問合せ')):
            score += 2
        if 'form' in hay:
            score += 1
        if any(w in hay for w in ('recruit', '採用', '求人', 'entry')):
            score -= 3
        if score > 0:
            scored.append((score, full))
    scored.sort(key=lambda x: -x[0])
    seen, out = set(), []
    for _, u in scored:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:4]


def has_form(page_html):
    return bool(re.search(r'<form[\s>]', page_html, re.I)
                and re.search(r'<(input|textarea|select)[\s>]',
                              page_html, re.I))


def extract_store_count(text):
    best = None
    for m in re.finditer(r'(?:店舗数|教室数|施設数)\s*[:：]\s*(\d{1,4})',
                         text or ''):
        n = int(m.group(1))
        if 2 <= n <= 5000 and (best is None or n > best):
            best = n
    for m in re.finditer(
            r'(?:全国|国内|直営|加盟店|店舗数|教室数|グループ|全)?\s*[:：]?\s*'
            r'([\d,]{1,6})\s*(?:店舗|教室|校|拠点|施設|店)(?:展開|を展開|体制)?',
            text or ''):
        n = int(m.group(1).replace(',', ''))
        if 2 <= n <= 5000 and (best is None or n > best):
            best = n
    return str(best) if best else ''


def search_store_count(company, brand=''):
    """公式サイトで店舗数が取れない場合、検索結果の説明文から拾う。"""
    for query in (f'{company} 店舗数', f'{brand or company} 全国 店舗'):
        try:
            page = fetch('https://search.yahoo.co.jp/search?'
                         + urllib.parse.urlencode({'p': query}))
        except Exception:
            continue
        stores = extract_store_count(strip_tags(page))
        if stores:
            return stores
    return ''


def count_store_list(official):
    """店舗一覧ページのリンク数を数えて店舗数にする。"""
    for path in ('/shop/', '/shops/', '/store/', '/stores/', '/tenpo/',
                 '/branch/', '/office/', '/salon/', '/school/',
                 '/locations/', '/access/'):
        url = urllib.parse.urljoin(official, path)
        try:
            page = fetch(url)
        except Exception:
            continue
        names = set()
        for href, text in re.findall(
                r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page,
                flags=re.S | re.I):
            t = strip_tags(text)
            if re.search(r'(店|校|教室|院|園|拠点|サロン)$', t) and len(t) <= 30:
                names.add(t)
        if 2 <= len(names) < 50:
            return str(len(names))
    return ''


def identify(company, brand, known_official=''):
    """(公式URL, フォームURL, 店舗数補完, 理由) を返す。"""
    if known_official:
        try:
            page = fetch(known_official)
        except Exception:
            page = ''
        if page:
            stores = extract_store_count(strip_tags(page))
            if has_form(page):
                return known_official, known_official, stores, ''
            candidates = find_form_url(known_official, page)
            for path in ('/contact/', '/contact', '/contact.html',
                         '/inquiry/', '/inquiry', '/inquiry.html',
                         '/franchise/', '/franchise.html', '/fc/', '/fc.html',
                         '/form/', '/mailform/', '/otoiawase/', '/toiawase/',
                         '/owner/', '/partner/', '/company/', '/about/'):
                u = urllib.parse.urljoin(known_official, path)
                if u not in candidates:
                    candidates.append(u)
            tried = set()
            queue = list(candidates)
            while queue and len(tried) < 25:
                form_url = queue.pop(0)
                if form_url in tried:
                    continue
                tried.add(form_url)
                try:
                    form_page = fetch(form_url)
                except Exception:
                    continue
                if not stores:
                    stores = extract_store_count(strip_tags(form_page))
                if has_form(form_page):
                    return known_official, form_url, stores, ''
                # 会社概要等のページから2段目のリンクを辿る
                for nxt in find_form_url(form_url, form_page):
                    if nxt not in tried and nxt not in queue:
                        queue.append(nxt)
            return known_official, '', stores, 'フォーム未発見'
    core = company
    for w in ('株式会社', '有限会社', '合同会社', '（株）', '(株)'):
        core = core.replace(w, '')
    core = core.strip()
    queries = []
    for q in (f'{company} 公式サイト', f'{core} 会社概要',
              f'{brand} 公式サイト' if brand and brand != company else '',
              f'{brand} {core}' if brand and brand != company else '',
              f'{core} お問い合わせ'):
        if q.strip() and q not in queries:
            queries.append(q)
    tried = set()
    for query in queries:
        try:
            urls = search_urls(query)
            if not urls:
                urls = browser_search_urls(query)
        except Exception as e:
            return '', '', '', f'検索失敗:{type(e).__name__}'
        print(f'  検索[{query}] {len(urls)}件: '
              + ', '.join(domain_of(u) for u in urls[:5]))
        for url in urls:
            root = urllib.parse.urljoin(url, '/')
            if root in tried:
                continue
            tried.add(root)
            try:
                page = fetch(url)
            except Exception:
                continue
            text_n = norm_name(strip_tags(page))
            core_c, core_b = norm_name(company), norm_name(brand)
            if not ((core_c and len(core_c) >= 2 and core_c in text_n)
                    or (core_b and len(core_b) >= 3 and core_b in text_n)):
                continue
            stores = extract_store_count(strip_tags(page))
            for form_url in find_form_url(url, page):
                try:
                    form_page = fetch(form_url)
                except Exception:
                    continue
                if has_form(form_page):
                    return root, form_url, stores, ''
                time.sleep(0.5)
            return root, '', stores, 'フォーム未発見'
    return '', '', '', '公式サイト未特定'


class Ledger:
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
            raise RuntimeError(f'台帳読み取り応答が不正: {str(result)[:200]}')
        return [['' if c is None else str(c) for c in row]
                for row in result['rows']]

    def append(self, tab, rows):
        if not rows:
            return
        payload = json.dumps(
            {'token': self.token,
             'batches': [{'tab': tab, 'rows': rows}]},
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
            except Exception as e:
                last = e
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(f'台帳記録に失敗（{tab} {len(rows)}行）: {last}')


def known_keys(candidate_rows, screening_rows):
    keys = set()
    for rows in (candidate_rows, screening_rows):
        for row in rows[1:]:
            row = row + [''] * (13 - len(row))
            for name in (row[1], row[2]):
                if name.strip():
                    keys.add(norm_name(name))
    return keys


def identify_pool(screening_rows, limit, retry_failed=False):
    """既存スクリーニングの要確認（飲食以外・公式/フォーム不足）を
    古い順に拾う。collect-v3で試行済みの会社は繰り返さない。"""
    attempted = set()
    latest = {}
    for row in screening_rows[1:]:
        row = row + [''] * (13 - len(row))
        company = row[1].strip() or row[2].strip()
        if not company:
            continue
        if 'collect-v3' in row[11]:
            retryable = (('フォーム未発見' in row[11]
                          or '店舗数不明' in row[11]
                          or '公式URLなし' in row[11]
                          or '公式サイト未特定' in row[11])
                         and ('再試行2済' not in row[11] or '店舗数不明' in row[11])
                         and ('再試行済' not in row[11]
                              or '公式サイト未特定' in row[11]
                              or '店舗数不明' in row[11]))
            if not retryable:
                attempted.add(norm_name(company))
        latest[norm_name(company)] = row
    pool = []
    for key, row in latest.items():
        if key in attempted and not retry_failed:
            continue
        if row[3].strip() not in ALLOWED:
            continue
        if row[7].strip() and row[8].strip() and row[4].strip():
            continue
        if row[10].strip() not in ('要確認', ''):
            continue
        stores = row[4].strip()
        if stores.isdigit() and int(stores) >= 50:
            continue
        # スポーツリーグのクラブや数字だけの行はチェーンではない
        if domain_of(row[7]) in ('bleague.jp', 'jleague.jp', 'npb.jp',
                                 'vleague.jp', 'tenki.jp'):
            continue
        if re.fullmatch(r'[0-9０-９]+', row[1].strip()):
            continue
        pool.append(row)
    pool.sort(key=lambda r: r[0])
    return pool[:limit]


def candidate_row(cand, when):
    key = 'collect:' + hashlib.sha1(
        f"{cand['会社名']}|{cand['ブランド名']}|{cand['出典']}".encode()
    ).hexdigest()[:16]
    return [when, cand['会社名'], cand['ブランド名'], cand['業態分類'],
            cand['店舗数'], '', cand['セグメント'], cand.get('公式URL', ''), '',
            '対象候補' if cand['店舗数'] else '要店舗数確認',
            'collect-v3新規収集', cand['出典'], key]


def screening_row(company, brand, industry, stores, segment,
                  official, form, note, when):
    key = 'collect:' + hashlib.sha1(
        f'{company}|{brand}|{when}|{note}'.encode()).hexdigest()[:16]
    ready = bool(official and form and stores.isdigit()
                 and int(stores) < 50)
    return [when, company, brand, industry, stores, '', segment,
            official, form, '', '送信可能' if ready else '要確認',
            note, key]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--identify-limit', type=int, default=60)
    ap.add_argument('--retry-failed', action='store_true')
    ap.add_argument('--shard', default='0/1')
    args = ap.parse_args(argv)

    webhook = os.environ.get('SHEET_WEBHOOK_URL', '')
    token = os.environ.get('SHEET_TOKEN', '')
    if not webhook or not token:
        print('!!! SHEET_WEBHOOK_URL / SHEET_TOKEN が未設定。停止する。')
        return 2
    ledger = Ledger(webhook, token)
    when = datetime.now(JST).strftime('%Y-%m-%d %H:%M')

    cand_rows = ledger.read_tab('候補')
    scr_rows = ledger.read_tab('スクリーニング')
    known = known_keys(cand_rows, scr_rows)
    print(f'台帳: 候補{len(cand_rows) - 1}行 '
          f'スクリーニング{len(scr_rows) - 1}行 既知キー{len(known)}')

    new_candidates = []
    shard_i0 = int(args.shard.split('/')[0])
    for name, url, parser in (SOURCES if shard_i0 == 0 else []):
        try:
            parsed = parser(fetch(url))
        except Exception as e:
            print(f'出典 {name}: 取得失敗 {type(e).__name__}: {e}')
            continue
        fresh = [c for c in parsed
                 if norm_name(c['会社名'] or c['ブランド名']) not in known
                 and norm_name(c['ブランド名']) not in known]
        for c in fresh:
            known.add(norm_name(c['会社名'] or c['ブランド名']))
            known.add(norm_name(c['ブランド名']))
        new_candidates.extend(fresh)
        print(f'出典 {name}: 解析{len(parsed)}件 新規{len(fresh)}件')
    if new_candidates and not args.dry_run:
        ledger.append('候補', [candidate_row(c, when)
                               for c in new_candidates])
        print(f'候補タブへ{len(new_candidates)}行記録')

    targets = []
    for c in new_candidates:
        if c['店舗数'].isdigit() and int(c['店舗数']) >= 50:
            continue
        targets.append({'会社名': c['会社名'],
                        'ブランド名': c['ブランド名'],
                        '業態分類': c['業態分類'], '店舗数': c['店舗数'],
                        'セグメント': c['セグメント'],
                        '公式URL': c.get('公式URL', '')})
    pool = identify_pool(scr_rows,
                         max(0, args.identify_limit * 12 - len(targets)),
                         args.retry_failed)
    for row in pool:
        targets.append({'会社名': row[1].strip(),
                        'ブランド名': row[2].strip(),
                        '業態分類': row[3].strip(),
                        '店舗数': row[4].strip(),
                        'セグメント': row[6].strip() or 'B',
                        '公式URL': row[7].strip(),
                        '再試行': 'collect-v3' in row[11]})
    targets.sort(key=lambda t: 0 if t.get('公式URL') else 1)
    shard_i, shard_n = (int(x) for x in args.shard.split('/'))
    if shard_n > 1:
        import hashlib
        targets = [t for t in targets
                   if int(hashlib.md5(norm_name(t['会社名'] or t['ブランド名'])
                                      .encode()).hexdigest(), 16)
                   % shard_n == shard_i]
    targets = targets[:args.identify_limit]
    print(f'特定対象: {len(targets)}社')

    results = []
    stats = {'送信可能': 0, '公式のみ': 0, '未特定': 0}
    for i, t in enumerate(targets, 1):
        official, form, stores_found, reason = identify(
            t['会社名'], t['ブランド名'], t.get('公式URL', ''))
        stores = t['店舗数'] or stores_found
        if official and form and not stores:
            stores = search_store_count(t['会社名'], t['ブランド名'])
        if official and form and not stores:
            stores = count_store_list(official)
        if official and form and stores.isdigit() and int(stores) < 50:
            note = 'collect-v3特定成功'
            stats['送信可能'] += 1
        elif official:
            note = f'collect-v3特定一部:{reason or "店舗数不明"}'
            stats['公式のみ'] += 1
        else:
            note = f'collect-v3特定失敗:{reason}'
            stats['未特定'] += 1
        if t.get('再試行'):
            note += '（再試行2済）'
        results.append(screening_row(
            t['会社名'] or t['ブランド名'], t['ブランド名'],
            t['業態分類'], stores, t['セグメント'],
            official, form, note, when))
        print(f'[{i}/{len(targets)}] {t["会社名"] or t["ブランド名"]}: '
              f'{note} 店舗数={stores or "?"}')
        if not args.dry_run and len(results) >= 10:
            ledger.append('スクリーニング', results)
            results = []
        time.sleep(1)
    if results and not args.dry_run:
        ledger.append('スクリーニング', results)
    print(f'特定結果: 送信可能{stats["送信可能"]}社 '
          f'公式のみ{stats["公式のみ"]}社 未特定{stats["未特定"]}社'
          f'{"（dry-run: 記録なし）" if args.dry_run else ""}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
