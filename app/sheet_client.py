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

# flush の分割送信（2026-12-22）: キュー全体を1回のPOSTにすると、
# 滞留が膨らんだ時に送信不能サイズになって永久に詰まる
# （実測: 66,508,344文字で2日間書き込み停止）。件数とバイト数の
# 両方で区切り、成功した分は二度送らない。
CHUNK_ITEMS = 200            # 1回のPOSTに入れる最大行数
CHUNK_BYTES = 512 * 1024     # 1回のPOSTの最大バイト数
EPHEMERAL_TAB = '指示ボード'  # ハートビート等の状態行。滞留時は新しい分だけ残す
EPHEMERAL_KEEP = 200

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

    def _load_queue(self):
        """キューを読み込む。壊れた行は飛ばす（1行の毒で全停止しない）。"""
        items, bad = [], 0
        if QUEUE.exists():
            for line in QUEUE.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                try:
                    it = json.loads(line)
                    if not isinstance(it, dict) or 'tab' not in it \
                            or 'row' not in it:
                        raise ValueError('形式不正')
                    items.append(it)
                except Exception:
                    bad += 1
        if bad:
            print(f'[sheet] キューの壊れた行{bad}件を飛ばしました')
        # 状態行（ハートビート等）は滞留しても新しい分だけ残す。
        # 記録系タブ（候補・送信ログ等）は決して落とさない。
        eph = [i for i, it in enumerate(items) if it['tab'] == EPHEMERAL_TAB]
        if len(eph) > EPHEMERAL_KEEP:
            drop = set(eph[:-EPHEMERAL_KEEP])
            items = [it for i, it in enumerate(items) if i not in drop]
            print(f'[sheet] {EPHEMERAL_TAB}の滞留{len(drop)}件を間引きました')
        return items

    def _chunks(self, items):
        """items を件数・バイト数上限で分割する。"""
        chunk, size = [], 0
        for it in items:
            n = len(json.dumps(it, ensure_ascii=False).encode('utf-8'))
            if chunk and (len(chunk) >= CHUNK_ITEMS
                          or size + n > CHUNK_BYTES):
                yield chunk
                chunk, size = [], 0
            chunk.append(it)
            size += n
        if chunk:
            yield chunk

    def _post(self, items):
        batches = {}
        for it in items:
            batches.setdefault(it['tab'], []).append(it['row'])
        payload = json.dumps(
            {'token': self.cfg.get('token', ''),
             'batches': [{'tab': t, 'rows': rs}
                         for t, rs in batches.items()]},
            ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            self.cfg['webhook_url'], data=payload,
            headers={'Content-Type': 'application/json'})
        with self._opener(req, timeout=60) as resp:
            return json.loads(resp.read().decode('utf-8'))

    def flush(self):
        items = self._load_queue()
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
        sent = 0
        for chunk in self._chunks(items):
            try:
                result = self._post(chunk)
            except Exception as e:
                print('[sheet] 送信エラー（残りをキューに保存）:', e)
                self._save_queue(items[sent:])
                return False
            if not result.get('ok'):
                print('[sheet] 追記失敗（残りをキューに保存）:', result)
                self._save_queue(items[sent:])
                return False
            sent += len(chunk)
            print('[sheet] 追記完了:', result.get('appended'),
                  f'（{sent}/{len(items)}件）')
        if QUEUE.exists():
            QUEUE.unlink()
        return True

    def _save_queue(self, items):
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent))
        from common import atomic_write
        atomic_write(QUEUE,
                     lambda f: [f.write(json.dumps(it, ensure_ascii=False) + '\n')
                                for it in items],
                     encoding='utf-8')
