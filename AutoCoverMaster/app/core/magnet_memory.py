"""失效磁力记忆

记录"云端下载失败过"的 infohash，下次处理同一番号时自动跳过，
改试其它候选磁力，避免每次都撞同一个死种。

存成 JSON 文件，跨进程/重启保留。
"""
import json
import logging
import os
import sys
import threading
import time

logger = logging.getLogger('AutoCoverMaster')

_FILE_NAME = 'bad_magnets.json'
_lock = threading.Lock()
_cache = None


def _app_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _path():
    data_dir = os.path.join(_app_dir(), 'data')
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, _FILE_NAME)


def _load():
    global _cache
    if _cache is not None:
        return _cache
    try:
        path = _path()
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                _cache = data
                return _cache
    except (OSError, ValueError) as e:
        logger.warning(f'读取失效磁力记录失败: {e}')
    _cache = {}
    return _cache


def _save(data):
    try:
        path = _path()
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f'写入失效磁力记录失败: {e}')


def is_bad(infohash):
    """这个 infohash 是否已被标记失效"""
    if not infohash:
        return False
    with _lock:
        return infohash.lower() in _load()


def mark_bad(infohash, fanhao='', reason='', name=''):
    """标记一个磁力失效（失败次数 +1）"""
    if not infohash:
        return
    key = infohash.lower()
    with _lock:
        data = _load()
        item = data.get(key) or {'count': 0}
        item['count'] = int(item.get('count', 0)) + 1
        item['fanhao'] = fanhao or item.get('fanhao', '')
        item['reason'] = (reason or '')[:120]
        item['name'] = (name or '')[:120]
        item['updated'] = time.strftime('%Y-%m-%d %H:%M:%S')
        data[key] = item
        _save(data)


def filter_candidates(candidates):
    """过滤掉已知失效的候选，返回 (可用候选, 被跳过数量)"""
    if not candidates:
        return [], 0

    with _lock:
        data = _load()

    kept, skipped = [], 0
    for c in candidates:
        h = (c.get('infohash') or '').lower()
        if h and h in data:
            skipped += 1
            continue
        kept.append(c)
    return kept, skipped


def stats():
    """统计信息"""
    with _lock:
        data = _load()
    return {'total': len(data)}


def clear():
    """清空记录（调试用，也可在网页上触发重试全部）"""
    with _lock:
        global _cache
        _cache = {}
        _save({})
