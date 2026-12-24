# -*- coding: utf-8 -*-
"""収穫プログラム v3.1（ユーザーのPCで実行）2026-12-15

全ソースからチェーン名＋店舗数を収穫し、業態別1店舗平均年商×店舗数で
年商1億円超えを推定フィルタする。10店舗以上=B、10店舗未満=A。
検索エンジンには依存しない（URLはポータル個別ページの公式リンクから）。

出力: harvest_result.csv（対象候補）/ harvest_unknown.csv（店舗数不明・要確認）
- 進捗を常時表示。ソースごとに最初の取得で0件なら警告してそのソースを止める（fail-fast）。
- 途中再開可（既存出力の出典＋名前でスキップ）。送信・入力は一切しない。
- ソースのON/OFFは下の SOURCES の enabled で切替（規約リスク回避用）。
"""
import argparse, csv, html, json, os, re, ssl, subprocess, sys, time
import urllib.error, urllib.request, urllib.parse

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
OUT = os.path.join(HERE, 'harvest_result.csv')
OUT_UNKNOWN = os.path.join(HERE, 'harvest_unknown.csv')
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'}
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
TAG_RE = re.compile(r'<[^>]+>')
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
ROW_RE = re.compile(r'<tr[^>]*>(.*?)</tr>', re.I | re.S)
CELL_RE = re.compile(r'<t[dh][^>]*>(.*?)</t[dh]>', re.I | re.S)
STORE_RE = re.compile(r'(\d{1,4})\s*(店舗|店|教室|校|院|施設)')

# 業態別1店舗平均年商（万円）と年商1億超え店舗数下限（SUPPLY_PIPELINE_DESIGN.md）
SALES_PER_STORE = {
    '飲食': (3000, 4), '美容・サロン': (1800, 6), 'フィットネス・健康': (6000, 2),
    '教育・スクール': (2400, 5), '医療・ヘルスケア': (3000, 4),
    '生活サービス・その他': (3000, 4), '小売・専門店': (8000, 2),
    'FCポータル': (3000, 2),  # 加盟募集掲載自体が意向シグナル、2店舗から候補
}
MAX_STORES = 49

WIKI = 'https://ja.wikipedia.org/wiki/'
# kind: chain_links / discover（ジャンル自動発見）/ wiki_table / wiki_list /
#       member_table / ranking_table / pref_chain（せんたくナビ県別集計）
SOURCES = [
    dict(name='食べログ飲食チェーン', kind='chain_links', industry='飲食', enabled=False, tier=3,  # 2026-12-17停止（歩留まり4.4%）
         url='https://tabelog.com/grouplst/', pages=96, page_fmt='{base}{p}/', detail=False,
         detail_pat=r'/grouplst/G\d+/?$'),
    dict(name='ホットペッパーグルメ全ジャンル', kind='discover', industry='飲食', enabled=False, tier=3,  # 飲食枠はぐるなびのみ  # 2026-12-24 飲食停止（ユーザー指示）
         url='https://www.hotpepper.jp/gstr00001/', link_pat=r'/gstr00001/(G\d+)/',
         genre_fmt='https://www.hotpepper.jp/gstr00001/{g}/', pages='auto',
         page_fmt='{base}bgn{p}/', detail=True,
         detail_pat=r'hotpepper\.jp/(?!gstr00001/)[a-z]{2,4}\d{5,}'),
    dict(name='ぐるなびブランド全ジャンル', kind='discover', industry='飲食', enabled=False, tier=1,  # 2026-12-24 飲食停止（ユーザー指示）
         url='https://r.gnavi.co.jp/brand/category/izakaya/', detail_pat=r'/brand/[a-z0-9]+/?$',
         link_pat=r'/brand/category/([a-z]+)/',
         genre_fmt='https://r.gnavi.co.jp/brand/category/{g}/', pages=1, detail=True),
    dict(name='ホットペッパービューティー', kind='chain_links', industry='美容・サロン', enabled=True, tier=2,
         url='https://beauty.hotpepper.jp/top_chain/', pages='auto', tokyo=True,
         page_fmt='{base}PN{p}/', detail=True, detail_pat=r'/bsln\d+/?$'),  # 取得方法変更: 個別ページから店舗数+公式URL
    dict(name='楽天ビューティー', kind='chain_links', industry='美容・サロン', enabled=True, tier=3,
         url='https://beauty.rakuten.co.jp/chainshop/', pages=1, detail=False),
    dict(name='ネイル・まつエク店舗数ランキング', kind='ranking_table', industry='美容・サロン', tier=1,
         enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3136', pages=1),
    dict(name='Wikipediaフィットネスクラブ一覧', kind='wiki_list', industry='フィットネス・健康', tier=1,
         enabled=True, url=WIKI + urllib.parse.quote('日本のフィットネスクラブ一覧'), pages=1),
    # フィットネス出典新設（2026-12-16）: FIA正会員98社。会員一覧ページの
    # 正確なURLは未確認のためトップから会社名リンクを拾う。0件ならfail-fastで
    # この出典だけ止まり、他業界は止まらない。実機でURL確認が必要。
    dict(name='日本フィットネス産業協会（FIA）会員', kind='member_table',
         industry='フィットネス・健康', tier=2, enabled=True,
         url='https://www.fia.or.jp/', pages=1),
    dict(name='整骨院グループ一覧', kind='ranking_table', industry='医療・ヘルスケア', tier=1,
         enabled=True, url='https://iryo-careernavi.com/useful/44/', pages=1),
    dict(name='学習塾協会名簿', kind='member_table', industry='教育・スクール', enabled=True, tier=3,  # 名簿型は薄く
         url='https://jja.or.jp/member-list/regular-members/', pages=1),
    dict(name='学習塾ナビブランド一覧', kind='chain_links', industry='教育・スクール', enabled=True, tier=1,
         url='https://juku.shisetsu-zukan.com/brand/', pages=1, detail=True),
    dict(name='Wikipedia学習塾・予備校一覧', kind='wiki_list', industry='教育・スクール', tier=3,
         enabled=True, url=WIKI + urllib.parse.quote('学習塾・予備校の一覧'), pages=1),
    dict(name='リタウン買取', kind='chain_links', industry='生活サービス・その他', enabled=True, tier=2,
         url='https://retown.net/shops/chains', pages=1, detail=True),
    dict(name='せんたくナビクリーニング', kind='pref_chain', industry='生活サービス・その他', tier=1,
         enabled=True, url='https://sentaku-navi.com/search?pref={p}', pages=47),
    dict(name='リノベーション協議会会員一覧', kind='chain_links', industry='生活サービス・その他', tier=3,
         enabled=True, url='https://www.renovation.or.jp/app/member_list', pages=1, detail=False),
    dict(name='JERCOリフォーム会員', kind='member_table', industry='生活サービス・その他', tier=3,
         enabled=True, url='https://www.jerco.or.jp/about/structure/', pages=1),
    dict(name='Wikipediaスーパー', kind='wiki_table', industry='小売・専門店', enabled=True, tier=2,
         url=WIKI + urllib.parse.quote('日本のスーパーマーケット一覧'), pages=1),
    dict(name='Wikipediaホームセンター', kind='wiki_list', industry='小売・専門店', enabled=True, tier=3,
         url=WIKI + urllib.parse.quote('ホームセンター'), pages=1),
    dict(name='JACDSドラッグストア', kind='chain_links', industry='小売・専門店', enabled=True, tier=3,
         url='https://jacds.gr.jp/member-hp/', pages=1, detail=False),
    # --- 2026-12-17 リスト供給拡大 ---
    # 比較ネット店舗数ランキングTOP50記事群（業種横断、店舗数+法人+公式HP表）
    dict(name='比較ネットラーメン店舗数ランキング', kind='ranking_table', industry='飲食', tier=1, enabled=False, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3126', pages=1),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='比較ネット居酒屋店舗数ランキング', kind='ranking_table', industry='飲食', tier=1, enabled=False, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3132', pages=1),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='比較ネットハンバーガー店舗数ランキング', kind='ranking_table', industry='飲食', tier=1, enabled=False, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3140', pages=1),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='比較ネットフィットネス店舗数ランキング', kind='ranking_table', industry='フィットネス・健康', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3133', pages=1),
    dict(name='比較ネットエステ店舗数ランキング', kind='ranking_table', industry='美容・サロン', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3142', pages=1),
    dict(name='比較ネット塾店舗数ランキング', kind='ranking_table', industry='教育・スクール', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3128', pages=1),
    dict(name='比較ネット中古車店舗数ランキング', kind='ranking_table', industry='生活サービス・その他', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3139', pages=1),
    dict(name='比較ネットコンビニ店舗数ランキング', kind='ranking_table', industry='小売・専門店', tier=2, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3144', pages=1),
    # --- 2026-12-19 ソース強化（検索スニペットで表形式を確認済み・未検証） ---
    # 比較.netランキング記事の未登録分（同形式: ブランド/店舗数/FC募集/法人/公式HP）
    dict(name='比較ネットカフェ店舗数ランキング', kind='ranking_table', industry='飲食', tier=1, enabled=False, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3127', pages=1),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='比較ネット弁当店舗数ランキング', kind='ranking_table', industry='飲食', tier=1, enabled=False, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3137', pages=1),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='比較ネット買取店舗数ランキング', kind='ranking_table', industry='生活サービス・その他', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3129', pages=1),
    dict(name='比較ネットコインランドリー店舗数ランキング', kind='ranking_table', industry='生活サービス・その他', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3143', pages=1),
    # フランチャイズデータバンクの業態別FC比較記事（表: ブランド/店舗数。
    # 運営法人・公式URLは載らないため後段で補完。店舗数は最初から付く）
    dict(name='データバンクコインランドリー比較', kind='ranking_table', industry='生活サービス・その他', tier=2, enabled=True, url='https://fc-databank.com/blog/coin-laundry-franchise-ranking-2026.html', pages=1),
    dict(name='データバンク美容FC比較', kind='ranking_table', industry='美容・サロン', tier=2, enabled=True, url='https://fc-databank.com/blog/beauty-fc-ranking-2026.html', pages=1),
    dict(name='データバンク塾・教育FC比較', kind='ranking_table', industry='教育・スクール', tier=2, enabled=True, url='https://fc-databank.com/blog/juku-education-fc-ranking-2026.html', pages=1),
    # Ran-King のジム店舗数ランキング（表: ブランド/運営会社/店舗数。
    # 大手が多く対象帯は下位のみだが、フィットネス出典が薄いため試験採用）
    dict(name='RanKingジム店舗数ランキング', kind='ranking_table', industry='フィットネス・健康', tier=2, enabled=True, url='https://ran-king.jp/gym-stores-ranking/', pages=1),
    # ロケーションズDB全国集計（47都道府県ページの県別店舗数を合算。
    # 店舗数+業態は付くが公式URL・会社名は付かない。詳細は parse_locationsdb）
    dict(name='ロケーションズDB全国集計', kind='locationsdb', industry='FCポータル', tier=2, enabled=True,
         url='https://locationsdb.com/ja/prefectures/{p}', pages=47),
    # ランキング記事の自動発見（同型記事の量産を拾う。ID近傍走査はPC側）
    dict(name='比較ネットランキング記事発見', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True,
         url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3136', pages=1),
    # FCポータル未取得分
    dict(name='アントレFC一覧', kind='chain_links', industry='FCポータル', tier=1, enabled=True,
         url='https://entrenet.jp/kw/%E3%83%95%E3%83%A9%E3%83%B3%E3%83%81%E3%83%A3%E3%82%A4%E3%82%BA%20%E5%8A%A0%E7%9B%9F%20%E5%8B%9F%E9%9B%86/', pages='auto', page_fmt='{base}?page={p}', detail=True, detail_pat=r'entrenet\.jp/(?!kw/)[a-z0-9_/-]+'),
    dict(name='フランチャイズWEBリポート一覧', kind='chain_links', industry='FCポータル', tier=1, enabled=True,
         url='https://web-repo.jp/', pages='auto', page_fmt='{base}page/{p}/', detail=True, detail_pat=r'web-repo\.jp/[a-z0-9_/-]+'),
    dict(name='フランチャイズ加盟募集.net一覧', kind='chain_links', industry='FCポータル', tier=1, enabled=True,
         url='https://fc-kamei.net/', pages='auto', page_fmt='{base}?page={p}', detail=True, detail_pat=r'/brand/\d+/?$'),
    dict(name='フランチャイズデータバンク一覧', kind='chain_links', industry='FCポータル', tier=1, enabled=True,
         url='https://fc-databank.com/', pages='auto', page_fmt='{base}?page={p}', detail=True, detail_pat=r'/fc/[a-z0-9-]+\.html$'),
    # PR TIMES拡張（カード93: 会社名・公式URL・店舗数が揃いやすい）
    dict(name='PRTIMES加盟募集', kind='prtimes', industry='FCポータル', tier=1, enabled=True,
         url='https://prtimes.jp/main/html/searchrlp/key/%E5%8A%A0%E7%9B%9F%E5%BA%97%E5%8B%9F%E9%9B%86', pages=5, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES新規出店', kind='prtimes', industry='FCポータル', tier=2, enabled=True,
         url='https://prtimes.jp/main/html/searchrlp/key/%E6%96%B0%E8%A6%8F%E5%87%BA%E5%BA%97', pages=5, page_fmt='{base}/page/{p}'),
    # --- 2026-12-17-2 抽出拡大 ---
    # 比較ネットランキング自動発見を複数起点に（全業種）
    dict(name='比較ネットランキング発見2', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3126', pages=1),
    dict(name='比較ネットランキング発見3', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3133', pages=1),
    dict(name='比較ネットランキング発見4', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3139', pages=1),
    # 発見の起点を追加（業態の違う記事から相互リンクを辿り未登録記事を拾う）
    dict(name='比較ネットランキング発見5', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3127', pages=1),
    dict(name='比較ネットランキング発見6', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3142', pages=1),
    dict(name='比較ネットランキング発見7', kind='ranking_discover', industry='FCポータル', tier=1, enabled=True, url='https://www.fc-hikaku.net/dokuritsu_kaigyo/3129', pages=1),
    # 東京・首都圏・関西 小規模逆集計（美容以外へ拡大、東京2店舗以上）
    dict(name='ホットペッパーグルメ東京逆集計', kind='chain_links', industry='飲食', tier=1, enabled=False, tokyo=True, url='https://www.hotpepper.jp/SA11/', pages='auto', page_fmt='{base}bgn{p}/', detail=True, detail_pat=r'hotpepper\.jp/(?!SA11/)[a-z]{2,4}\d{5,}'),  # 2026-12-24 飲食停止（ユーザー指示）
    dict(name='エキテン東京フィットネス逆集計', kind='chain_links', industry='フィットネス・健康', tier=2, enabled=True, tokyo=True, url='https://www.ekiten.jp/cat_sports/tokyo/', pages='auto', page_fmt='{base}page{p}/', detail=False),
    dict(name='エキテン東京医療逆集計', kind='chain_links', industry='医療・ヘルスケア', tier=2, enabled=True, tokyo=True, url='https://www.ekiten.jp/cat_medical/tokyo/', pages='auto', page_fmt='{base}page{p}/', detail=False),
    dict(name='エキテン東京生活逆集計', kind='chain_links', industry='生活サービス・その他', tier=2, enabled=True, tokyo=True, url='https://www.ekiten.jp/cat_life/tokyo/', pages='auto', page_fmt='{base}page{p}/', detail=False),
    dict(name='ホットペッパービューティー関西逆集計', kind='chain_links', industry='美容・サロン', tier=2, enabled=True, tokyo=True, url='https://beauty.hotpepper.jp/top_chain/', pages='auto', page_fmt='{base}PN{p}/', detail=True, detail_pat=r'/bsln\d+/?$'),
    # PR TIMES キーワード拡大
    dict(name='PRTIMESフランチャイズ', kind='prtimes', industry='FCポータル', tier=1, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E3%83%95%E3%83%A9%E3%83%B3%E3%83%81%E3%83%A3%E3%82%A4%E3%82%BA', pages=5, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES新ブランド', kind='prtimes', industry='FCポータル', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E6%96%B0%E3%83%96%E3%83%A9%E3%83%B3%E3%83%89%20%E5%87%BA%E5%BA%97', pages=5, page_fmt='{base}/page/{p}'),
    # PR TIMES 業態別（2026-12-19: 弱い業態に直接当てる。業態ラベル付きで
    # 収穫するため judge の業態別下限・業界均等枠が正しく効く）
    dict(name='PRTIMESジム出店', kind='prtimes', industry='フィットネス・健康', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E3%82%B8%E3%83%A0%20%E5%87%BA%E5%BA%97', pages=3, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMESサロンオープン', kind='prtimes', industry='美容・サロン', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E3%82%B5%E3%83%AD%E3%83%B3%20%E3%82%AA%E3%83%BC%E3%83%97%E3%83%B3', pages=3, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES塾開校', kind='prtimes', industry='教育・スクール', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E5%A1%BE%20%E9%96%8B%E6%A0%A1', pages=3, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES歯科開院', kind='prtimes', industry='医療・ヘルスケア', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E6%AD%AF%E7%A7%91%20%E9%96%8B%E9%99%A2', pages=3, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES調剤薬局出店', kind='prtimes', industry='医療・ヘルスケア', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E8%AA%BF%E5%89%A4%E8%96%AC%E5%B1%80%20%E5%87%BA%E5%BA%97', pages=3, page_fmt='{base}/page/{p}'),
    dict(name='PRTIMES買取オープン', kind='prtimes', industry='生活サービス・その他', tier=2, enabled=True, url='https://prtimes.jp/main/html/searchrlp/key/%E8%B2%B7%E5%8F%96%20%E3%82%AA%E3%83%BC%E3%83%97%E3%83%B3', pages=3, page_fmt='{base}/page/{p}'),
    # 求人シグナル（加盟開発・店舗開発=本部機能の求人、カード93）
    dict(name='求人加盟開発', kind='job_signal', industry='FCポータル', tier=1, enabled=True, url='https://jp.indeed.com/jobs?q=%E5%8A%A0%E7%9B%9F%E9%96%8B%E7%99%BA', pages=3, page_fmt='{base}&start={p}0'),
    dict(name='求人店舗開発', kind='job_signal', industry='FCポータル', tier=1, enabled=True, url='https://jp.indeed.com/jobs?q=%E5%BA%97%E8%88%97%E9%96%8B%E7%99%BA', pages=3, page_fmt='{base}&start={p}0'),
    dict(name='求人エリアマネージャー', kind='job_signal', industry='FCポータル', tier=1, enabled=True, url='https://jp.indeed.com/jobs?q=%E3%82%A8%E3%83%AA%E3%82%A2%E3%83%9E%E3%83%8D%E3%83%BC%E3%82%B8%E3%83%A3%E3%83%BC', pages=3, page_fmt='{base}&start={p}0'),
    # 逆引き収穫（導入事例・ブランド一覧）
    dict(name='逆引きFC本部一覧', kind='chain_links', industry='FCポータル', tier=2, enabled=True, url='https://www.fc-hikaku.net/', pages='auto', page_fmt='{base}?page={p}', detail=True, detail_pat=r'fc-hikaku\.net/(?!dokuritsu_kaigyo/)[a-z0-9_/-]+'),
]

SKIP_WORDS = ['ログイン','会員登録','お問い合わせ','プライバシー','利用規約','会社概要','トップ',
              'ホーム','次へ','前へ','もっと見る','一覧','検索','予約','クーポン','メニュー',
              'アクセス','採用','English','サイトマップ','エリア','ジャンル','ランキング',
              '都道府県','市区町村','すべて','もっと','閉じる','開く','有料サービス','登録状況',
              'について','保有','ポイント','行ったお店','保存した','口コミ','写真','クーポン情報',
              'ページトップ','次の','前の','件のチェーン','チェーン店があります','Vpoint']
PORTAL_HOSTS = ['tabelog.com','hotpepper.jp','gnavi.co.jp','rakuten.co.jp','retown.net',
                'wikipedia.org','jja.or.jp','jacds.gr.jp','google.','facebook','instagram',
                'twitter','x.com','youtube','line.me','fc-hikaku.net','fc-mado.com',
                'shisetsu-zukan.com','sentaku-navi.com','renovation.or.jp','jerco.or.jp',
                'iryo-careernavi.com', 'fia.or.jp', 'entrenet.jp', 'web-repo.jp',
                'fc-kamei.net', 'fc-databank.com', 'prtimes.jp', 'locationsdb.com',
                'ran-king.jp']

NET_STREAK = {'n': 0}
LAST_ERR = {'kind': None}

class NetDown(Exception):
    pass

def fetch(url):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=8, context=CTX) as r:
            raw = r.read(3_000_000)
            charset = r.headers.get_content_charset() or 'utf-8'
        NET_STREAK['n'] = 0
        text = None
        for enc in (charset, 'utf-8', 'shift_jis', 'euc_jp'):
            try:
                text = raw.decode(enc)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        if text is None:
            text = raw.decode('utf-8', 'ignore')
        # 先読みキャッシュへ書き込み（store_count/screen がwifi断中も使える）。
        # 収穫自体は常に実取得するので一覧ページの鮮度は落ちない。
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import page_cache as _pc
            _pc.put(url, text, 200, meta={'kind': '収穫'})
        except Exception:
            pass
        return text
    except urllib.error.HTTPError as e:
        NET_STREAK['n'] = 0  # サーバー応答あり。ネットは生きている
        LAST_ERR['kind'] = f'http{e.code}'
        print(f'  取得失敗 {url}: HTTP {e.code}', flush=True)
        return ''
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        LAST_ERR['kind'] = 'net'
        NET_STREAK['n'] += 1
        print(f'  接続エラー {url}: {e}（連続{NET_STREAK["n"]}）', flush=True)
        if NET_STREAK['n'] >= 10:
            raise NetDown(str(e))
        return ''
    except Exception as e:
        print(f'  取得失敗 {url}: {e}', flush=True)
        return ''

def clean(s):
    return re.sub(r'\s+', ' ', html.unescape(TAG_RE.sub(' ', s))).strip().strip('・|｜').strip()

def judge(industry, stores, tokyo=False):
    """(対象か, 推定年商万円, A/B) を返す。stores=None は不明。"""
    per, min_stores = SALES_PER_STORE.get(industry, (3000, 2))
    if tokyo:
        min_stores = min(min_stores, 2)  # 東京2店舗以上は首都圏・関西進出可能性で候補
    if stores is None:
        return None, None, ''
    est = per * stores
    seg = 'B' if stores >= 10 else 'A'
    ok = (stores >= min_stores and stores <= MAX_STORES and (est > 10000 or tokyo or industry=='FCポータル'))
    return ok, est, seg

def extract_detail(page_html):
    """個別ページから店舗数と公式HPリンク候補を取る。"""
    # カンマ区切り（2,030店舗）を潰さないと「030店舗」に部分一致する
    text = clean(page_html).replace(',', '').replace('，', '')
    stores = None
    m = re.search(r'(?:全|全国|合計)?\s*(\d{1,4})\s*(?:店舗|店|教室|校|院)', text)
    if m:
        stores = int(m.group(1))
    official = ''
    for href, label in LINK_RE.findall(page_html):
        if not href.startswith('http'):
            continue
        host = urllib.parse.urlparse(href).netloc.lower()
        if any(h in host for h in PORTAL_HOSTS):
            continue
        if any(w in clean(label) for w in ['公式', 'ホームページ', 'HP', 'ウェブサイト', 'サイト']):
            official = href
            break
    return stores, official

def parse_list(src, page, base_url):
    out, seen = [], set()
    if src['kind'] == 'prtimes':
        return parse_prtimes(page, base_url)
    if src['kind'] == 'job_signal':
        return parse_job_signal(page, base_url)
    if src['kind'] == 'ranking_discover':
        # 発見した記事URLを個別ページとして返し、後段で表解析する
        return [dict(company='', brand=u.rsplit('/',1)[-1], stores=None, url='',
                     detail_url=u) for u in discover_ranking_articles(page, base_url)]
    if src['kind'] == 'wiki_table':
        for tr in ROW_RE.findall(page):
            cells = [clean(c) for c in CELL_RE.findall(tr)]
            if len(cells) < 2: continue
            company, brand = cells[0], cells[1]
            if not company or company in ('企業名','会社名') or len(company) > 40: continue
            if brand in ('店舗名','屋号'): continue
            out.append(dict(company=company, brand=brand, stores=None, url='', detail_url=''))
        return out
    if src['kind'] == 'member_table':
        for tr in ROW_RE.findall(page):
            cells = [clean(c) for c in CELL_RE.findall(tr)]
            for c in cells:
                if re.search(r'(株式会社|有限会社|合同会社|学校法人)', c) and len(c) <= 40:
                    out.append(dict(company=c, brand='', stores=None, url='', detail_url=''))
                    break
        if not out:
            for href, label in LINK_RE.findall(page):
                name = clean(label)
                if re.search(r'(株式会社|有限会社|合同会社)', name) and len(name) <= 40 \
                        and name not in seen:
                    seen.add(name)
                    out.append(dict(company=name, brand='', stores=None, url='', detail_url=''))
        return out
    if src['kind'] == 'wiki_list':
        for li in LI_RE.findall(page):
            text = clean(li)
            if not text or len(text) > 80: continue
            m = re.match(r'^(.+?)[（(](?:運営[:：]?)?(.+?)[）)]\s*(.*)$', text)
            if m:
                brand, company, rest = m.group(1).strip(), m.group(2).strip(), m.group(3)
            else:
                brand, company, rest = text, '', text
            brand = re.split(r'[\s　\-－–—:：]', brand)[0].strip()
            if not brand or len(brand) < 2 or len(brand) > 40: continue
            if any(w in brand for w in SKIP_WORDS): continue
            if brand in seen: continue
            sm = STORE_RE.search(rest) or STORE_RE.search(text)
            stores = int(sm.group(1)) if sm else None
            seen.add(brand)
            out.append(dict(company=company, brand=brand, stores=stores, url='', detail_url=''))
        return out
    if src['kind'] == 'ranking_table':
        for tr in ROW_RE.findall(page):
            cells = [clean(c) for c in CELL_RE.findall(tr)]
            if len(cells) < 2: continue
            stores = None
            for i, c in enumerate(cells):
                if i == 0: continue
                # 「2,030店」のようなカンマ区切りを潰してから照合する
                # （潰さないと「030店」の部分一致で誤った店舗数になる）
                c2 = c.replace(',', '').replace('，', '')
                m = re.fullmatch(r'(?:約|全国に?|全)?\s*(\d{1,4})\s*(?:店舗|店|院|校|教室|拠点)?(?:以上)?', c2)
                if m:
                    stores = int(m.group(1)); break
                m = re.search(r'(\d{1,4})\s*(?:店舗|院|教室|拠点)', c2)
                if m:
                    stores = int(m.group(1)); break
            if stores is None: continue
            brand = cells[1] if len(cells) > 2 and re.fullmatch(r'\d+\s*位?', cells[0]) else cells[0]
            brand = re.split(r'[\s　]', brand)[0].strip()
            if not brand or len(brand) < 2 or len(brand) > 40: continue
            if brand in seen: continue
            company = ''
            for c in cells:
                cm = re.search(r'([^\s　]*(?:株式会社|有限会社|合同会社|医療法人)[^\s　]*)', c)
                if cm:
                    company = cm.group(1); break
            official = ''
            for c in cells:
                um = re.search(r'https?://[^\s　]+', c)
                if um and not any(h in um.group(0) for h in PORTAL_HOSTS):
                    official = um.group(0); break
            for href, label in LINK_RE.findall(tr):
                if href.startswith('http') and not any(
                        h in urllib.parse.urlparse(href).netloc.lower() for h in PORTAL_HOSTS):
                    official = href; break
            seen.add(brand)
            out.append(dict(company=company, brand=brand, stores=stores,
                            url=official, detail_url=''))
        return out
    for href, label in LINK_RE.findall(page):
        if src.get('detail_pat') and not re.search(src['detail_pat'], href):
            continue
        name = clean(label)
        if not name or len(name) < 2 or len(name) > 40: continue
        if any(w in name for w in SKIP_WORDS): continue
        if name in seen: continue
        m = STORE_RE.search(name)
        stores = int(m.group(1)) if m else None
        seen.add(name)
        detail_url = urllib.parse.urljoin(base_url, href) if href else ''
        out.append(dict(company='', brand=name, stores=stores, url='', detail_url=detail_url))
    return out

INDUSTRY_KEYWORDS = [
    ('フィットネス・健康', ['フィットネス','ジム','ヨガ','ピラティス']),
    ('美容・サロン', ['エステ','ネイル','まつエク','美容','サロン','脱毛']),
    ('教育・スクール', ['塾','スクール','教室','予備校']),
    ('医療・ヘルスケア', ['整骨','接骨','歯科','クリニック','鍼灸','薬局']),
    ('飲食', ['ラーメン','居酒屋','弁当','ハンバーガー','カフェ','焼肉','寿司','うどん','そば','カレー','飲食']),
    ('小売・専門店', ['コンビニ','スーパー','ドラッグ','小売']),
    ('生活サービス・その他', ['中古車','買取','クリーニング','リフォーム','便利屋','不動産']),
]
def infer_industry(text, default='FCポータル'):
    for ind, kws in INDUSTRY_KEYWORDS:
        if any(k in text for k in kws):
            return ind
    return default

def aggregate_brand_counts(names, min_stores=2, max_stores=49):
    """東京小規模逆集計: 店舗一覧のブランド名列を集計し2〜49店舗を抽出。"""
    from collections import Counter
    c = Counter(norm_name(n) for n in names if n)
    disp = {}
    for n in names:
        disp.setdefault(norm_name(n), n)
    return [(disp[k], v) for k, v in c.most_common() if min_stores <= v <= max_stores]

def parse_prtimes(page, base_url):
    out, seen = [], set()
    for href, label in LINK_RE.findall(page):
        if '/main/html/rd/p/' not in href:
            continue
        title = clean(label)
        if len(title) < 5 or href in seen:
            continue
        seen.add(href)
        m = STORE_RE.search(title)
        out.append(dict(company='', brand=title[:40], stores=int(m.group(1)) if m else None,
                        url='', detail_url=urllib.parse.urljoin(base_url, href)))
    return out

JOB_KEYWORDS = [('加盟開発',3),('FC事業',3),('フランチャイズ',3),('店舗開発',2),('エリアマネージャー',2),('新店舗',1),('本部',1)]
def job_score(text):
    return sum(v for k,v in JOB_KEYWORDS if k in text)
def parse_job_signal(page, base_url):
    out, seen = [], set()
    for href, label in LINK_RE.findall(page):
        title = clean(label)
        if job_score(title) < 2 or len(title) < 5: continue
        m = re.search(r'((?:株式会社|有限会社|合同会社)[^\s　]+|[^\s　]+(?:株式会社|有限会社|合同会社))', title)
        company = m.group(1) if m else ''
        key = company or title[:30]
        if key in seen: continue
        seen.add(key)
        out.append(dict(company=company, brand=title[:40], stores=None, url='', detail_url=urllib.parse.urljoin(base_url, href)))
    return out

def discover_ranking_articles(page, base_url):
    """比較ネット記事ページから同型ランキング記事リンクを発見。"""
    out = []
    for href, label in LINK_RE.findall(page):
        if 'ランキング' in clean(label) and '/dokuritsu_kaigyo/' in href:
            u = urllib.parse.urljoin(base_url, href)
            if u not in out:
                out.append(u)
    return out


LI_RE = re.compile(r'<li[^>]*>(.*?)</li>', re.I | re.S)

def norm_name(s):
    return re.sub(r'[\s　・\-ー()（）\[\]【】]', '', (s or '')).lower()

def parse_pref_chain(page):
    """せんたくナビの「主なチェーン 名前 N店 ...」集計テキストを分解。"""
    text = clean(page)
    m = re.search(r'主なチェーン(.+?)(?:数は|数（|※|$)', text)
    if not m:
        return []
    out = []
    for name, num in re.findall(r'([^\d\s　][^\d]*?)\s*(\d{1,4})\s*店', m.group(1)):
        name = name.strip(' ・|｜')
        if name and len(name) <= 30:
            out.append((name, int(num)))
    return out

# --- ロケーションズDB（2026-12-19 ソース強化） ---
# 都道府県ページに「順位 チェーン名 ジャンルラベル N店」の全チェーン
# ランキングが載る（東京1,137チェーン等）。県別店舗数を47都道府県で
# 合算すれば全国店舗数が復元できる「ブランド一覧＋店舗数」型。
# 公式URL・会社名は取れない（ぐるなびと同じ弱点。後段の店舗数確認・
# スクリーニングで補完する）。県の途中までの合算は過小評価になり
# 50店舗超チェーンを誤って通すため、emit は全県完了後に限る（main側）。
LOCATIONSDB_PREFS = ['hokkaido','aomori','iwate','miyagi','akita','yamagata',
                     'fukushima','ibaraki','tochigi','gunma','saitama','chiba',
                     'tokyo','kanagawa','niigata','toyama','ishikawa','fukui',
                     'yamanashi','nagano','gifu','shizuoka','aichi','mie',
                     'shiga','kyoto','osaka','hyogo','nara','wakayama',
                     'tottori','shimane','okayama','hiroshima','yamaguchi',
                     'tokushima','kagawa','ehime','kochi','fukuoka','saga',
                     'nagasaki','kumamoto','oita','miyazaki','kagoshima',
                     'okinawa']
# locationsdb のジャンルラベル → 対象7業態。載っていないラベル
# （駐車場・銀行・ATM・ガソリンスタンド・パチンコ・ホテル等）は対象外。
LOCATIONSDB_GENRE_INDUSTRY = {
    'ラーメン': '飲食', 'カレー': '飲食', 'とんかつ': '飲食',
    'うどん・そば': '飲食', '寿司': '飲食', 'カフェ': '飲食',
    'ファミレス': '飲食', 'ファストフード': '飲食', 'スイーツ': '飲食',
    '丼もの': '飲食', '弁当・惣菜': '飲食', '居酒屋': '飲食',
    'しゃぶしゃぶ・鍋': '飲食', 'ベーカリー': '飲食', '中華': '飲食',
    '焼肉': '飲食', '和食': '飲食', 'ステーキ・ハンバーグ': '飲食',
    'ピザ': '飲食', 'からあげ': '飲食',
    'ドラッグストア': '小売・専門店', '100均': '小売・専門店',
    'スーパー': '小売・専門店', 'コンビニ': '小売・専門店',
    'ホームセンター': '小売・専門店', '書店': '小売・専門店',
    '調剤薬局': '医療・ヘルスケア',
    'フィットネス': 'フィットネス・健康',
    'リサイクルショップ': '生活サービス・その他',
    '買取': '生活サービス・その他',
}
# 名前末尾のジャンルラベルを剥がす候補（長い順に照合）
_LOCATIONSDB_LABELS = sorted(
    list(LOCATIONSDB_GENRE_INDUSTRY) + [
        'シェアサイクル', 'カーシェア', '駐車場', 'ATM', '銀行',
        'ガソリンスタンド', 'EV充電', 'パチンコ', 'ビジネスホテル',
        '映画館', '薬局', 'ネットカフェ', 'カラオケ'],
    key=len, reverse=True)

def parse_locationsdb(page):
    """都道府県ページ → [(チェーン名, 業態, 県内店舗数)]。

    行テキストは「27 chocoZAP フィットネス 80店」「65 ファーマシィ薬局31」
    のような形。店舗数の手前までを名前＋ラベルとし、末尾の既知ラベルを
    剥がして業態を決める。対象業態に寄らない行は返さない。
    """
    out, seen = [], set()
    chunks = ROW_RE.findall(page or '') + LI_RE.findall(page or '')
    for ch in chunks:
        t = clean(ch)
        m = re.search(r'([\d,]{1,7})\s*店', t)
        if not m:
            # 「ファーマシィ薬局31」のように「店」が付かない行も拾う
            m = re.search(r'([\d,]{1,5})\s*$', t)
            if not m:
                continue
        count = int(m.group(1).replace(',', ''))
        head = t[:m.start()].strip()
        for _ in range(2):  # 先頭の順位（「30. 30 名称」の二重表記にも対応）
            head = re.sub(r'^\d{1,4}\s*[.．、]?\s*', '', head)
        if not head or len(head) > 40 or count <= 0:
            continue
        genre = ''
        for g in _LOCATIONSDB_LABELS:
            # ラベルは空白区切りの末尾トークンのときだけ剥がす。
            # 「エニタイムフィットネス」のようにブランド名自体が
            # ジャンル語で終わるものは名前として残す（業態は推定で拾う）
            if head.endswith(' ' + g) or head.endswith('　' + g):
                genre = g
                head = head[:-(len(g) + 1)].strip()
                break
        name = head.strip(' ・|｜')
        if not name or len(name) < 2 or len(name) > 30:
            continue
        if any(w in name for w in SKIP_WORDS):
            continue
        industry = LOCATIONSDB_GENRE_INDUSTRY.get(genre) \
            or infer_industry(t, '')
        if not industry:
            continue
        key = (industry, norm_name(name))
        if key in seen:
            continue
        seen.add(key)
        out.append((name, industry, count))
    return out

def locationsdb_merge(agg, pairs):
    """県ページの抽出結果を全国集計 dict に足し込む。

    キーは「業態|正規化名」、値は [表示名, 合計店舗数]。県をまたいだ
    同一チェーンの合算がこの出典の核。
    """
    for name, ind, num in pairs:
        k = f'{ind}|{norm_name(name)}'
        if k in agg:
            agg[k][1] += num
        else:
            agg[k] = [name, num]
    return agg

def locationsdb_targets(agg):
    """集計 dict → 業態別の [(名前, 全国店舗数)]（2〜49店舗のみ）。

    50店舗以上は50店舗除外、1店舗は年商基準に届かないため落とす。
    """
    by_ind = {}
    for k, (name, total) in agg.items():
        ind = k.split('|', 1)[0]
        if 2 <= total <= MAX_STORES:
            by_ind.setdefault(ind, []).append((name, total))
    return by_ind

def discover_genres(src):
    """起点ページからジャンル一覧URLを自動発見する。"""
    page = fetch(src['url'])
    if not page:
        return []
    genres = []
    for g in re.findall(src['link_pat'], page):
        if g not in genres:
            genres.append(g)
    return [src['genre_fmt'].format(g=g) for g in genres]

def page_urls(src, base):
    pages = src.get('pages', 1)
    yield base
    last = 30 if pages == 'auto' else pages
    for p in range(2, last + 1):
        yield src['page_fmt'].format(base=base, p=p)


STATE_PATH = os.path.join(HERE, 'harvest_state.json')
SOURCE_TTL_SEC = 7 * 24 * 3600  # 全走査完了したソースだけ7日間再取得しない
FAIL_COOLDOWN_SEC = 600         # 失敗ソースは10分後に再試行（7日止めない）
ROTATION_STRIDE = 8             # 収穫開始位置を周ごとにずらす幅（後段出典の飢餓防止）
DETAIL_CAP_PER_RUN = 1000        # 個別ページ取得の1回上限（並列取得のため拡大）
LAST_ERR = {'kind': None}       # 直近fetchの失敗種別: None / 'net' / 'httpNNN'


class TimeUp(Exception):
    pass


def load_state():
    try:
        return json.load(open(STATE_PATH, encoding='utf-8'))
    except Exception:
        return {}


def save_state(state):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from common import atomic_write_json
        atomic_write_json(STATE_PATH, state)
    except Exception:
        pass


def _fetch_tracked(url):
    LAST_ERR['kind'] = None
    page = fetch(url)
    return page, LAST_ERR['kind']


def ordered_sources(sources=None, deferred=None, include_weak=False):
    """出典の処理順。業界枠均等固定のため tier 昇順→業界ラウンドロビン。
    tier1=ランキング/ブランド型（店舗数付き）厚く、tier2=取得方法変更済み、
    tier3=名簿型・全0%出典（食べログ含む）は後回し。歩留まり5%未満の出典も
    tier3扱い。include_weak=False では tier3 を返さない（枠を食わせない）。"""
    sources = SOURCES if sources is None else sources
    deferred = deferred or set()
    def tier(src):
        return 3 if src['name'] in deferred else int(src.get('tier', 2))
    pool = [s for s in sources if s.get('enabled', True)
            and (include_weak or tier(s) < 3)]
    out = []
    for t in (1, 2, 3):
        by_ind = {}
        for src in pool:
            if tier(src) == t:
                by_ind.setdefault(src['industry'], []).append(src)
        while any(by_ind.values()):
            for ind in list(by_ind):
                if by_ind[ind]:
                    out.append(by_ind[ind].pop(0))
    return out


def rotate_sources(sources, offset):
    """開始位置を offset だけ回した出典順を返す（2026-12-22）。

    毎周先頭から回すと、時間上限（クラウド300秒）を先頭の出典が
    食い続けて後段の出典に到達しない。開始位置を周ごとにずらし、
    全出典に先頭の番を回す。順序そのもの（tier・業界均等）は保つ。
    """
    if not sources:
        return list(sources)
    k = int(offset) % len(sources)
    return list(sources[k:]) + list(sources[:k])


DISCOVERED_CSV = os.path.join(HERE, 'discovered_sources.csv')
DISCOVER_HARVEST_MIN_SCORE = 50  # source_discovery.HARVEST_MIN_SCORE と一致させる


def load_discovered_sources(path=None, base_sources=None):
    """出典探索（source_discovery.py）が見つけた未検証出典を取り込む。

    data/discovered_sources.csv のうち 状態=未検証 かつ スコア>=50（有望）
    だけを ranking_table 型として返す。出典名はCSVのものをそのまま使い、
    収穫結果の出典列→出典別歩留まり集計に乗せる（検証は歩留まりで測る。
    5%未満になれば pipeline.deferred_sources で自動後回し）。
    本採用ではなく未検証の取り込みであり、状態列を人が「採用/却下」に
    変えれば翌回から対象外になる。既存出典と名前・URLが重なるものは除く。
    """
    path = path or DISCOVERED_CSV
    base_sources = SOURCES if base_sources is None else base_sources
    names = {s['name'] for s in base_sources}
    urls = {normalize_url_key(s.get('url', '')) for s in base_sources if s.get('url')}
    out = []
    try:
        rows = list(csv.DictReader(open(path, encoding='utf-8-sig')))
    except OSError:
        return out
    for r in rows:
        if (r.get('状態') or '').strip() != '未検証':
            continue
        try:
            score = int(r.get('スコア') or 0)
        except ValueError:
            continue
        url = (r.get('URL') or '').strip()
        name = (r.get('出典名') or '').strip()
        industry = (r.get('業態') or '').strip()
        if score < DISCOVER_HARVEST_MIN_SCORE or not url.startswith('http') \
                or not name or industry not in SALES_PER_STORE \
                or name in names or normalize_url_key(url) in urls:
            continue
        names.add(name)
        urls.add(normalize_url_key(url))
        out.append(dict(name=name, kind='ranking_table', industry=industry,
                        tier=2, enabled=True, url=url, pages=1,
                        discovered=True))
    return out


def normalize_url_key(url):
    p = urllib.parse.urlparse((url or '').strip())
    return f'{p.scheme.lower()}://{p.netloc.lower()}{p.path.rstrip("/")}'


class QuotaUp(Exception):
    pass


# 業界均等枠: 候補供給目標 日3,000件 ÷ 7業界 ≒ 429件/業界/日
INDUSTRY_QUOTA_PER_RUN = 429


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--max-seconds', type=int, default=300,
                    help='1回あたりの時間上限（流れ作業用。0=無制限）')
    ap.add_argument('--full', action='store_true', help='完了済みソースも再取得する')
    ap.add_argument('--include-weak', action='store_true',
                    help='tier3（名簿型・食べログ等）も処理する。既定は後回し')
    ap.add_argument('--industry-quota', type=int, default=INDUSTRY_QUOTA_PER_RUN,
                    help='1業界あたり1回の収穫上限（業界均等枠。0=無制限）')
    args = ap.parse_args()
    if os.environ.get('FORM_SALES_OFFLINE') == '1':
        # 新規収穫はネット必須段。wifi断中は待機し、解析段はキャッシュで継続
        print('オフライン指定のため収穫待機（コード3）。解析段はキャッシュで継続', flush=True)
        sys.exit(3)
    deadline = time.time() + args.max_seconds if args.max_seconds > 0 else None
    state = load_state()
    done = set()
    for path in (OUT, OUT_UNKNOWN):
        if os.path.exists(path):
            for r in csv.DictReader(open(path, encoding='utf-8-sig')):
                done.add((r.get('出典', ''), r.get('会社名', ''), r.get('ブランド名', '')))
    fields = ['会社名', 'ブランド名', '業態分類', '店舗数', '推定年商万円', 'セグメントA/B',
              '公式サイトURL', '判定', '備考', '出典', '個別ページURL']
    fh = open(OUT, 'a', newline='', encoding='utf-8-sig')
    fh_u = open(OUT_UNKNOWN, 'a', newline='', encoding='utf-8-sig')
    w, w_u = csv.DictWriter(fh, fieldnames=fields), csv.DictWriter(fh_u, fieldnames=fields)
    if os.path.getsize(OUT) == 0:
        w.writeheader()
    if os.path.getsize(OUT_UNKNOWN) == 0:
        w_u.writeheader()
    total = {'ok': 0, 'unknown': 0, 'skip': 0}
    from collections import Counter as _Counter
    industry_counts = _Counter()
    seen_brand = set()
    detail_count = [0]
    detail_cache = {}  # 個別ページの並列プリフェッチ結果

    def time_left():
        return deadline is None or time.time() < deadline

    def emit(src, r):
        key = (src['name'], r['company'], r['brand'])
        if key in done:
            return 0
        bkey = (src['industry'], norm_name(r['brand'] or r['company']))
        if bkey in seen_brand:
            return 0
        if args.industry_quota > 0 and \
                industry_counts[src['industry']] >= args.industry_quota:
            raise QuotaUp(src['industry'])  # 業界枠到達。この出典は次回続きから
        stores, official = r['stores'], r['url']
        if src.get('detail') and r['detail_url'] and (stores is None or not official):
            # 個別ページ取得にも上限を付ける。切れ目判定だけにしない
            if not time_left() or detail_count[0] >= DETAIL_CAP_PER_RUN:
                raise TimeUp()
            detail_count[0] += 1
            dpage = detail_cache.pop(r['detail_url'], None)
            if dpage is None:
                dpage = fetch(r['detail_url'])
            if dpage:
                stores, official = extract_detail(dpage)
        done.add(key)
        seen_brand.add(bkey)
        ok, est, seg = judge(src['industry'], stores, tokyo=bool(src.get('tokyo')))
        rec = {'会社名': r['company'], 'ブランド名': r['brand'],
               '業態分類': src['industry'], '店舗数': stores if stores is not None else '',
               '推定年商万円': est if est else '', 'セグメントA/B': seg,
               '公式サイトURL': official, '出典': src['name'], '判定': '', '備考': '',
               '個別ページURL': r.get('detail_url', '')}
        industry_counts[src['industry']] += 1
        if ok is None:
            rec['判定'] = '要店舗数確認'
            rec['備考'] = '公式HP・SNS・Googleマップ等で店舗数を数えてから対象化'
            w_u.writerow(rec)
            total['unknown'] += 1
        elif ok:
            rec['判定'] = '対象候補'
            w.writerow(rec)
            total['ok'] += 1
        else:
            total['skip'] += 1
            return 0
        return 1

    def mark_fail(name, st):
        st.pop('done_at', None)
        st['fail_until'] = time.time() + FAIL_COOLDOWN_SEC
        state[name] = st
        save_state(state)

    def mark_done(name, st):
        st['done_at'] = time.time()
        st.pop('fail_until', None)
        st.pop('pos', None)
        st.pop('bases', None)
        st.pop('pref_next', None)
        st.pop('pref_agg', None)
        state[name] = st
        save_state(state)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from pipeline import deferred_sources as _deferred
        _deferred_names = _deferred(HERE)
    except Exception:
        _deferred_names = set()
    _discovered = load_discovered_sources()
    if _discovered:
        print(f'出典探索の未検証出典を{len(_discovered)}件取り込みます'
              '（出典別歩留まりで検証）: '
              + ' / '.join(s['name'] for s in _discovered), flush=True)
    _sources = ordered_sources(sources=list(SOURCES) + _discovered,
                               deferred=_deferred_names,
                               include_weak=args.include_weak)
    print('収穫出典の順序（tier1ランキング型→tier2→tier3後回し、業界均等）: '
          + ' / '.join(s['name'] for s in _sources), flush=True)
    # ローテーション: 開始位置を周ごとにずらして後段出典の飢餓を防ぐ
    if _sources:
        _rot = int(state.get('_rotation', 0) or 0)
        _sources = rotate_sources(_sources, _rot)
        state['_rotation'] = _rot + ROTATION_STRIDE
        save_state(state)
        print(f'収穫ローテーション開始位置: {_rot % len(_sources)}/{len(_sources)}'
              f'（先頭: {_sources[0]["name"]}）', flush=True)
    if not args.include_weak:
        print('tier3（食べログ・名簿型・全0%出典）は後回し（--include-weakで処理）',
              flush=True)
    try:
        for src in _sources:
            st = dict(state.get(src['name'], {}))
            if (not args.full and st.get('done_at')
                    and time.time() - st['done_at'] < SOURCE_TTL_SEC):
                continue
            if not args.full and st.get('fail_until', 0) > time.time():
                print(f"  {src['name']} は失敗クールダウン中。飛ばします。", flush=True)
                continue
            if not time_left():
                print('時間上限のためこの周はここまで。残りソースは次の周で続きから。', flush=True)
                break
            print(f"== {src['name']}（{src['industry']}）==", flush=True)
            src_rows = 0
            if src['kind'] == 'locationsdb':
                # 47都道府県を回って県別店舗数を合算し、全県そろってから
                # 業態別に emit する。途中合算は過小評価で50店舗超を
                # 誤って通すため、未完了の間は emit しない（状態に残す）。
                agg = dict(st.get('pref_agg') or {})
                start_p = int(st.get('pref_next') or 0)
                completed, failed = True, False
                for pi in range(start_p, len(LOCATIONSDB_PREFS)):
                    if not time_left():
                        st.update(pref_next=pi, pref_agg=agg)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                        break
                    page, err = _fetch_tracked(src['url'].format(p=LOCATIONSDB_PREFS[pi]))
                    if err:
                        st.update(pref_next=pi, pref_agg=agg)
                        state[src['name']] = st
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    pairs = parse_locationsdb(page) if page else []
                    if pi == 0 and start_p == 0 and not pairs and not agg:
                        print(f'  !!! {src["name"]} 最初の県で0件。このソースを止めます !!!', flush=True)
                        st.update(pref_next=pi, pref_agg=agg)
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    locationsdb_merge(agg, pairs)
                    print(f'  [県{pi + 1}/47] 集計中（現在{len(agg)}チェーン）', flush=True)
                    if time_left():
                        time.sleep(0.05)
                if completed and not failed:
                    by_ind = locationsdb_targets(agg)
                    try:
                        for ind, items in sorted(by_ind.items()):
                            sub = dict(src, industry=ind)
                            for name, total in sorted(items, key=lambda x: -x[1]):
                                src_rows += emit(sub, dict(company='', brand=name,
                                                           stores=total, url='',
                                                           detail_url=''))
                    except (TimeUp, QuotaUp):
                        # 集計は完了済み。emit の続きは次回（pref_next=47で
                        # 取得を飛ばして emit から再開する）
                        st.update(pref_next=len(LOCATIONSDB_PREFS), pref_agg=agg)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                    fh.flush(); fh_u.flush()
                    print(f'  {src["name"]} 終了: {src_rows}件', flush=True)
                    if completed:
                        if agg:
                            mark_done(src['name'], st)
                        else:
                            mark_fail(src['name'], st)
                continue
            if src['kind'] == 'pref_chain':
                agg = dict(st.get('pref_agg') or {})
                start_p = int(st.get('pref_next') or 1)
                completed, failed = True, False
                for p in range(start_p, 48):
                    if not time_left():
                        st.update(pref_next=p, pref_agg=agg)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                        break
                    page, err = _fetch_tracked(src['url'].format(p=p))
                    if err:
                        st.update(pref_next=p, pref_agg=agg)
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    pairs = parse_pref_chain(page) if page else []
                    if p == 1 and not pairs and not agg:
                        print(f'  !!! {src["name"]} 最初のページで0件。このソースを止めます !!!', flush=True)
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    for name, num in pairs:
                        agg[name] = agg.get(name, 0) + num
                    print(f'  [県{p}/47] チェーン集計中（現在{len(agg)}チェーン）', flush=True)
                    if time_left():
                        time.sleep(0.05)
                if completed and not failed:
                    try:
                        for name, num in sorted(agg.items(), key=lambda x: -x[1]):
                            src_rows += emit(src, dict(company='', brand=name, stores=num,
                                                       url='', detail_url=''))
                    except (TimeUp, QuotaUp):
                        st.update(pref_next=48, pref_agg=agg)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                    fh.flush(); fh_u.flush()
                    print(f'  {src["name"]} 終了: {src_rows}件', flush=True)
                    if completed:
                        if agg:
                            mark_done(src['name'], st)
                        else:
                            mark_fail(src['name'], st)
                continue
            # discover / chain_links 等
            if src['kind'] == 'discover':
                bases = st.get('bases') or discover_genres(src)
                if not bases:
                    print(f'  !!! {src["name"]} ジャンルを発見できませんでした !!!', flush=True)
                    mark_fail(src['name'], st)
                    continue
                st['bases'] = bases
                print(f'  ジャンル{len(bases)}件', flush=True)
            else:
                bases = [src['url']]
            pos = st.get('pos') or [0, 0]
            start_bi, start_pi = int(pos[0]), int(pos[1])
            rows_seen = int(st.get('rows_seen') or 0)
            completed, failed = True, False
            for bi in range(start_bi, len(bases)):
                if not completed or failed:
                    break
                base = bases[bi]
                urls = list(page_urls(src, base))
                empty_streak = 0
                # ページ取得を並列プリフェッチ（逐次だと1ソースが周を占有する）
                _from = start_pi if bi == start_bi else 0
                _page_cache = {}
                if len(urls) - _from > 1 and time_left():
                    from concurrent.futures import ThreadPoolExecutor as _TPE
                    with _TPE(max_workers=8) as _ex:
                        for _u, _p in zip(urls[_from:], _ex.map(fetch, urls[_from:])):
                            _page_cache[_u] = _p
                for pi in range(start_pi if bi == start_bi else 0, len(urls)):
                    url = urls[pi]
                    if not time_left():
                        st.update(pos=[bi, pi], rows_seen=rows_seen)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                        break
                    if url in _page_cache:
                        page, err = _page_cache.pop(url), None
                    else:
                        page, err = _fetch_tracked(url)
                    if err:
                        # 失敗ページで止め、再開位置を残す。done_atは書かない
                        st.update(pos=[bi, pi], rows_seen=rows_seen)
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    rows = parse_list(src, page, url) if page else []
                    if bi == 0 and pi == 0 and not rows and rows_seen == 0:
                        print(f'  !!! {src["name"]} 最初のページで0件。取得失敗か構造変化の可能性 !!!', flush=True)
                        st.update(pos=[0, 0], rows_seen=0)
                        mark_fail(src['name'], st)
                        failed = True
                        completed = False
                        break
                    rows_seen += len(rows)
                    if src.get('detail'):
                        _durls = [r['detail_url'] for r in rows
                                  if r.get('detail_url') and (r['stores'] is None or not r.get('url'))
                                  and r['detail_url'] not in detail_cache]
                        if _durls and time_left():
                            from concurrent.futures import ThreadPoolExecutor as _TPE2
                            with _TPE2(max_workers=8) as _ex2:
                                for _u, _p in zip(_durls, _ex2.map(fetch, _durls)):
                                    detail_cache[_u] = _p
                    try:
                        if src['kind'] == 'ranking_discover':
                            added = 0
                            for r in rows:
                                if not time_left():
                                    raise TimeUp()
                                apage = fetch(r['detail_url'])
                                if not apage:
                                    continue
                                ind = infer_industry(clean(apage)[:2000], src['industry'])
                                sub = dict(src, industry=ind, kind='ranking_table',
                                           name=src['name'] + ':' + r['brand'])
                                for rr in parse_list(sub, apage, r['detail_url']):
                                    rr['detail_url'] = r['detail_url']
                                    added += emit(sub, rr)
                        elif src['kind'] == 'prtimes':
                            added = 0
                            for r in rows:
                                if not time_left():
                                    raise TimeUp()
                                dpage = fetch(r['detail_url'])
                                if dpage:
                                    st2, off = extract_detail(dpage)
                                    if r['stores'] is None:
                                        r['stores'] = st2
                                    r['url'] = off
                                    cm = re.search(r'([\w\-\u3000-\u9fff]*(?:株式会社|有限会社|合同会社)[\w\-\u3000-\u9fff]*)', clean(dpage))
                                    if cm:
                                        r['company'] = cm.group(1)[:40]
                                added += emit(src, r)
                        else:
                            added = sum(emit(src, r) for r in rows)
                    except (TimeUp, QuotaUp):
                        fh.flush(); fh_u.flush()
                        st.update(pos=[bi, pi], rows_seen=rows_seen)
                        state[src['name']] = st
                        save_state(state)
                        completed = False
                        print(f"  {src['name']} は業界枠/時間上限のため次回続きから",
                              flush=True)
                        break
                    fh.flush(); fh_u.flush()
                    src_rows += added
                    print(f'  {url} -> 追加{added}件（累計 対象{total["ok"]} / 要確認{total["unknown"]} / 除外{total["skip"]}）', flush=True)
                    st.update(pos=[bi, pi + 1], rows_seen=rows_seen)
                    state[src['name']] = st
                    save_state(state)
                    # 打ち切りは「ページ自体が空」のときだけ。追加0件（既収穫分）では
                    # 切らない。再開時に4ページ目以降へ到達するため
                    if not rows:
                        empty_streak += 1
                        limit = 2 if src.get('pages') == 'auto' else 3
                        if empty_streak >= limit and src.get('pages') != 1:
                            break
                    else:
                        empty_streak = 0
                    if time_left():
                        time.sleep(0.05)
            print(f'  {src["name"]} 終了: {src_rows}件', flush=True)
            if completed and not failed:
                if rows_seen > 0:
                    st.pop('rows_seen', None)
                    mark_done(src['name'], st)
                else:
                    mark_fail(src['name'], st)
    except NetDown:
        fh.flush(); fh_u.flush(); fh.close(); fh_u.close()
        save_state(state)
        print('!!! 接続エラーが10件連続。ネット断とみなして中断します'
              '（収穫済み分と再開位置は保存済み、次回続きから） !!!', flush=True)
        sys.exit(3)
    fh.close(); fh_u.close()
    print(f'ポータル・名簿収穫 完了。対象候補{total["ok"]}件 / 要店舗数確認{total["unknown"]}件 / 除外{total["skip"]}件。', flush=True)
    fc = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'harvest_fc.py')
    fc_st = dict(state.get('FCポータル', {}))
    if os.path.exists(fc) and (args.full or not fc_st.get('done_at')
                               or time.time() - fc_st['done_at'] >= SOURCE_TTL_SEC):
        if fc_st.get('fail_until', 0) > time.time() and not args.full:
            print('FCポータルは失敗クールダウン中。飛ばします。', flush=True)
        elif not time_left():
            print('時間上限のためFCポータル収穫は次の周へ。', flush=True)
        else:
            print('== FCポータル収穫（窓口・比較ネット・JFA）==', flush=True)
            remain = max(60, int(deadline - time.time())) if deadline else 3600
            try:
                sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                from common import kill_process_tree
                proc = subprocess.Popen(
                    [sys.executable, '-u', fc, 'all', f'--max-seconds={remain}'], stdin=subprocess.DEVNULL,
                    cwd=HERE,
                    start_new_session=not sys.platform.startswith('win'))
                try:
                    rc = proc.wait(timeout=remain + 30)
                except subprocess.TimeoutExpired:
                    print('  FCポータル収穫が時間上限で中断（ツリーごと終了）。次の周で続きから。', flush=True)
                    kill_process_tree(proc)
                    rc = 124
                if rc == 0:
                    mark_done('FCポータル', fc_st)
                else:
                    # 上限超過・失敗でもexit0扱いにしない。done_atは書かず短く再試行
                    print(f'  FCポータル収穫は未完了 (code={rc})。次の周で続きから。', flush=True)
                    mark_fail('FCポータル', fc_st)
            except Exception as e:
                print(f'  FCポータル収穫でエラー: {e}（上の収穫結果は保存済み）', flush=True)
                mark_fail('FCポータル', fc_st)
    print('完了。harvest_result.csv / harvest_unknown.csv / seeds_f_fcportal2.csv をClaudeに送ってください。')


if __name__ == '__main__':
    main()
