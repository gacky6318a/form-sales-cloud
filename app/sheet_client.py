# -*- coding: utf-8 -*-
"""シート追記クライアント（PC側共通モジュール）。
使い方: from sheet_client import SheetClient; c=SheetClient(); c.append('候補', [row,...]); c.flush()
設定: 同フォルダ sheet_config.json {"webhook_url": "...", "token": "..."}
失敗時は sheet_queue.jsonl に残し、次回flushで再送する（オフライン対応）。

読み取り（2026.12.18-5）: read_tab(tab) でタブ全行を取得する。
受け口は sheet_sync/Code.gs v4 の doGet?action=read が必要（旧版の
doGet はヘルスチェックしか返さないため、その場合は「rows が無い」
応答になり、呼び出し側は読み取り失敗として扱う）。
"""
import json, urllib.parse, urllib.request
from pathlib import Path

BASE = Path(__file__).parent
CONFIG = BASE / '..' / 'config' / 'sheet_config.json'
QUEUE = BASE / '..' / 'data' / 'sheet_queue.jsonl'

class SheetClient:
    def __init__(self, cfg=None, opener=None):
        # cfg / opener はテスト用差し替え。既定は従来どおり config ファイル。
        if cfg is not None:
            self.cfg = cfg
        else:
            self.cfg = json.loads(CONFIG.read_text(encoding='utf-8')) if CONFIG.exists() else {}
        self._opener = opener or urllib.request.urlopen
        self.pending = []  # (tab, row)

    def read_tab(self, tab, timeout=60):
        """タブの全行（ヘッダ含む）を [[str, ...], ...] で返す。

        失敗時は例外を投げる: 通信エラーは urllib の例外（URLError等）
        そのまま、応答不正（ok でない・rows が無い＝受け口未更新など）は
        RuntimeError。呼び出し側で is_net_error により振り分けること。
        """
        url_base = self.cfg.get('webhook_url')
        if not url_base:
            raise RuntimeError('webhook未設定のためシートを読めません')
        qs = urllib.parse.urlencode(
            {'action': 'read', 'tab': tab, 'token': self.cfg.get('token', '')})
        url = url_base + ('&' if '?' in url_base else '?') + qs
        req = urllib.request.Request(url, method='GET')
        with self._opener(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode('utf-8'))
        if not isinstance(result, dict) or not result.get('ok') \
                or 'rows' not in result:
            raise RuntimeError(
                f'シート読み取り応答が不正です（受け口の再デプロイ未実施の'
                f'可能性）: {str(result)[:200]}')
        return [[('' if c is None else str(c)) for c in row]
                for row in result['rows']]

    def append(self, tab, rows):
        for r in rows:
            self.pending.append((tab, [str(x) if x is not None else '' for x in r]))
        if len(self.pending) >= 200:
            self.flush()

    def flush(self):
        # キュー分を先に読み込む
        items = []
        if QUEUE.exists():
            for line in QUEUE.read_text(encoding='utf-8').splitlines():
                if line.strip():
                    items.append(json.loads(line))
        items += [{'tab': t, 'row': r} for t, r in self.pending]
        self.pending = []
        # キュー分と今回分が重なると同じ行が1回のPOSTに2回入り、
        # Apps Script側は既存行としか照合しないため重複行になる
        # （実測: 指示ボード同一キー重複）。完全一致行はここで除く。
        seen, uniq = set(), []
        for it in items:
            sig = (it['tab'], tuple(it['row']))
            if sig not in seen:
                seen.add(sig)
                uniq.append(it)
        items = uniq
        if not items:
            return True
        if not self.cfg.get('webhook_url'):
            self._save_queue(items)
            print('[sheet] webhook未設定のためローカルキューに保存:', len(items), '件')
            return False
        batches = {}
        for it in items:
            batches.setdefault(it['tab'], []).append(it['row'])
        payload = json.dumps({'token': self.cfg.get('token',''),
                              'batches': [{'tab': t, 'rows': rs} for t, rs in batches.items()]},
                             ensure_ascii=False).encode('utf-8')
        try:
            req = urllib.request.Request(self.cfg['webhook_url'], data=payload,
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read().decode('utf-8'))
            if result.get('ok'):
                if QUEUE.exists():
                    QUEUE.unlink()
                print('[sheet] 追記完了:', result.get('appended'))
                return True
            print('[sheet] 追記失敗:', result)
        except Exception as e:
            print('[sheet] 送信エラー（キューに保存）:', e)
        self._save_queue(items)
        return False

    def _save_queue(self, items):
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent))
        from common import atomic_write
        atomic_write(QUEUE,
                     lambda f: [f.write(json.dumps(it, ensure_ascii=False) + '\n')
                                for it in items],
                     encoding='utf-8')
