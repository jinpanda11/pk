"""PikPak 云盘 CLI 封装

用官方 pikpak CLI（app/pikpak_bin/pikpak.exe）把磁力提交成云端离线下载任务，
下载在 PikPak 服务器侧完成，本地不占带宽和磁盘。

只依赖 `-F json` 输出，不碰内部 API，稳定可靠。

实测命令：
    pikpak auth status -F json
    pikpak task add <magnet> -F json
    pikpak task get <taskID> -F json
    pikpak ls <folderID> -F json -l 100
    pikpak rm <fileID>...
"""
import json
import logging
import os
import subprocess
import sys
import threading

logger = logging.getLogger('AutoCoverMaster')

# CLI 必须串行调用：多个 pikpak.exe 进程同时刷新 OAuth token 会互相作废凭证，
# 表现为 401 UNAUTHENTICATED，CLI 随后会删掉 .credentials.json。
_cli_lock = threading.Lock()


class AuthError(RuntimeError):
    """PikPak 登录失效（需要重新登录）"""


def _looks_like_auth_error(text):
    t = (text or '').lower()
    return any(k in t for k in (
        'unauthenticated', 'please re-login', 're-login',
        'not logged in', '"status": 401', 'status":401',
    ))

BIN_NAME = 'pikpak.exe' if sys.platform == 'win32' else 'pikpak'

# 认为是"视频本体"的扩展名
VIDEO_EXTS = {
    '.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv', '.ts', '.m2ts',
    '.mts', '.m4v', '.webm', '.rmvb', '.rm', '.iso', '.mpg', '.mpeg',
}


# ═══════════════════════════════════════════
#  可执行文件定位
# ═══════════════════════════════════════════

def _app_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_bin():
    """返回 pikpak 可执行路径（找不到返回 None）"""
    # 1) 打包目录
    meipass = getattr(sys, '_MEIPASS', '')
    if meipass:
        p = os.path.join(meipass, 'pikpak_bin', BIN_NAME)
        if os.path.isfile(p):
            return p
    # 2) exe / 项目同目录
    p = os.path.join(_app_dir(), 'pikpak_bin', BIN_NAME)
    if os.path.isfile(p):
        return p
    # 3) 系统 PATH
    import shutil
    return shutil.which('pikpak')


def available():
    return get_bin() is not None


# ═══════════════════════════════════════════
#  基础调用
# ═══════════════════════════════════════════

def run(args, timeout=60, parse_json=True):
    """执行 pikpak 命令，返回 (ok, data_or_output)

    parse_json=True 时尝试把 stdout 解析成 JSON，失败则返回原始文本。
    """
    exe = get_bin()
    if not exe:
        return False, 'pikpak CLI 不存在'

    cmd = [exe] + list(args)

    # 串行执行：避免并发进程抢着刷新 token
    with _cli_lock:
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=timeout,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except subprocess.TimeoutExpired:
            return False, f'命令超时（{timeout}s）'
        except OSError as e:
            return False, f'无法执行 pikpak: {e}'

    out = (proc.stdout or '').strip()
    err = (proc.stderr or '').strip()

    if proc.returncode != 0 or _looks_like_auth_error(out) or _looks_like_auth_error(err):
        if _looks_like_auth_error(out) or _looks_like_auth_error(err):
            raise AuthError('PikPak 登录已失效，请重新登录')
        return False, err or out or f'退出码 {proc.returncode}'

    if not parse_json:
        return True, out

    if not out:
        return True, None

    try:
        return True, json.loads(out)
    except ValueError:
        return True, out


# ═══════════════════════════════════════════
#  账号
# ═══════════════════════════════════════════

def auth_status():
    """返回账号信息 dict；未登录/失败返回 None"""
    ok, data = run(['auth', 'status', '-F', 'json'], timeout=40)
    if not ok or not isinstance(data, dict):
        return None
    if not data.get('logged_in'):
        return None
    return data


def build_activate_url(info):
    """把 CLI 返回的 verification_uri 补成"可直接点开"的完整链接

    CLI 的 -F json 只给 verification_uri（不含 user_code），
    而激活页缺少 user_code 会报"缺少 Client ID"。
    """
    if not isinstance(info, dict):
        return None
    uri = info.get('verification_uri') or info.get('verification_url') or ''
    if not uri:
        return None
    if 'user_code=' in uri:
        return uri
    code = info.get('user_code')
    if not code:
        return uri
    sep = '&' if '?' in uri else '?'
    return f'{uri}{sep}user_code={code}'


def start_login(method='device', timeout=60):
    """发起登录，返回含完整激活链接的信息 dict"""
    ok, data = run(['auth', 'login', '-F', 'json', '--no-launch-browser',
                    '-m', method], timeout=timeout)
    if not ok:
        raise AuthError(f'发起登录失败: {data}')
    if not isinstance(data, dict):
        raise AuthError(f'无法解析登录返回: {str(data)[:200]}')
    data['activate_url'] = build_activate_url(data)
    return data


def poll_login(device_code, timeout=40):
    """轮询一次设备码状态，返回原始 dict"""
    ok, data = run(['auth', 'login', '--continue', device_code, '-F', 'json'],
                   timeout=timeout)
    if not ok:
        return {'status': 'error', 'message': str(data)[:200]}
    return data if isinstance(data, dict) else {'status': 'unknown'}


def is_vip(status=None):
    status = status or auth_status()
    if not status:
        return False
    vip = status.get('vip') or {}
    return vip.get('status') == 'ok'


# ═══════════════════════════════════════════
#  文件夹（云端落地位置）
# ═══════════════════════════════════════════

DEFAULT_PARENT_NAME = 'av'      # 默认投到根目录的 av 文件夹
_folder_cache = {}              # name -> folder_id


def find_folder_id(name, parent_id=''):
    """在指定目录下按名字找子文件夹，返回 id（找不到返回 None）"""
    key = f'{parent_id}/{name}'
    if key in _folder_cache:
        return _folder_cache[key]

    items = _list_dir(parent_id) if parent_id else _list_dir('')
    for f in items:
        if f.get('kind') == 'folder' and f.get('name') == name:
            _folder_cache[key] = f['id']
            return f['id']

    # 名字精确匹配不到时，再尝试忽略大小写
    low = name.lower()
    for f in items:
        if f.get('kind') == 'folder' and (f.get('name') or '').lower() == low:
            _folder_cache[key] = f['id']
            return f['id']
    return None


def ensure_folder(name, parent_id='', log_emit=None):
    """确保目录存在（不存在就建），返回 folder_id；失败返回 None"""
    fid = find_folder_id(name, parent_id)
    if fid:
        return fid

    args = ['mkdir', name]
    if parent_id:
        args += ['-p', parent_id]
    ok, data = run(args, timeout=60, parse_json=False)
    if not ok:
        if log_emit:
            log_emit(f'创建云端文件夹 {name} 失败: {str(data)[:150]}')
        return None

    _folder_cache.pop(f'{parent_id}/{name}', None)
    fid = find_folder_id(name, parent_id)
    if fid and log_emit:
        log_emit(f'已在云端创建文件夹: {name}')
    return fid


def resolve_parent(name_or_id, log_emit=None):
    """把"文件夹名或ID"解析成 folder_id

    - 空值 → 根目录（返回 ''）
    - 看起来像 ID（长度>20 且无空格）→ 直接用
    - 否则当作根目录下的文件夹名，找不到则创建
    """
    val = (name_or_id or '').strip()
    if not val:
        return ''
    if len(val) > 20 and ' ' not in val and '/' not in val:
        return val
    return ensure_folder(val, '', log_emit=log_emit)


# ═══════════════════════════════════════════
#  任务
# ═══════════════════════════════════════════

def _norm_status(raw):
    """把 'Complete (PHASE_TYPE_COMPLETE)' 归一化"""
    s = (raw or '').strip()
    low = s.lower()
    if low.startswith('complete') or 'phase_type_complete' in low:
        return 'complete'
    if low.startswith('error') or 'phase_type_error' in low:
        return 'error'
    if low.startswith('pause') or 'phase_type_paused' in low:
        return 'paused'
    if low.startswith('pending') or low.startswith('waiting'):
        return 'pending'
    return 'running'


def add_task(magnet, parent_id=None, timeout=90):
    """提交磁力/链接，返回 (task_id, file_name)；失败返回 (None, 错误)"""
    args = ['task', 'add', magnet, '-F', 'json']
    if parent_id:
        args = ['task', 'add', magnet, '-p', parent_id, '-F', 'json']

    ok, data = run(args, timeout=timeout)
    if not ok:
        return None, data
    if isinstance(data, dict):
        return data.get('task_id'), data.get('file_name') or ''
    return None, f'无法解析返回: {str(data)[:200]}'


def get_task(task_id, timeout=40):
    """查任务详情，返回 dict（含 status/progress/file_id）或 None"""
    ok, data = run(['task', 'get', task_id, '-F', 'json'], timeout=timeout)
    if not ok or not isinstance(data, dict):
        return None
    data['state'] = _norm_status(data.get('status'))
    return data


_tasks_cache = {}          # limit -> (时间戳, 任务列表)
_TASKS_TTL = 60


def list_tasks(limit=20, timeout=40, use_cache=False):
    """列出云端任务（use_cache=True 时 60 秒内复用，用于查重）"""
    import time as _t
    if use_cache:
        hit = _tasks_cache.get(limit)
        if hit and _t.time() - hit[0] < _TASKS_TTL:
            return hit[1]

    ok, data = run(['task', 'ls', '-F', 'json', '-l', str(limit)], timeout=timeout)
    tasks = (data.get('tasks') or []) if (ok and isinstance(data, dict)) else []
    if use_cache:
        _tasks_cache[limit] = (_t.time(), tasks)
    return tasks


def invalidate_tasks():
    _tasks_cache.clear()


def find_active_tasks(fanhao):
    """找出该番号"正在云端下载/排队"的任务（避免重复提交）"""
    active = []
    for t in list_tasks(limit=200, use_cache=True):
        status = (t.get('status') or '').lower()
        if not status.startswith(('running', 'pending', 'waiting', 'pause')):
            continue
        if matches_fanhao(t.get('name') or '', fanhao):
            active.append(t)
    return active


def remove_task(task_id, delete_files=False):
    """删除任务（可选连文件一起删）"""
    args = ['task', 'rm', task_id]
    if delete_files:
        args.insert(2, '--delete-files')
    ok, _ = run(args, timeout=60)
    return ok


# ═══════════════════════════════════════════
#  文件
# ═══════════════════════════════════════════

_dir_cache = {}          # folder_id -> (时间戳, 条目列表)
_DIR_TTL = 600           # 秒（10 分钟，一个任务内复用）


def _list_dir(parent_id, timeout=45, use_cache=False):
    """列目录（自动翻页）

    use_cache=True 时 30 秒内复用结果 —— 查重时大量调用，避免反复请求。
    """
    import time as _t
    if use_cache:
        hit = _dir_cache.get(parent_id)
        if hit and _t.time() - hit[0] < _DIR_TTL:
            return hit[1]
    items = _list_dir_uncached(parent_id, timeout)
    if use_cache:
        _dir_cache[parent_id] = (_t.time(), items)
    return items


def _list_dir_uncached(parent_id, timeout=45):
    """列目录（自动翻页），返回文件 dict 列表"""
    items = []
    token = None
    for _ in range(20):                     # 最多 20 页
        args = ['ls', parent_id, '-F', 'json', '-l', '100']
        if token:
            args += ['-t', token]
        ok, data = run(args, timeout=timeout)
        if not ok or not isinstance(data, dict):
            break
        items.extend(data.get('files') or [])
        token = data.get('next_page_token')
        if not token:
            break
    return items


def get_file(file_id, timeout=40):
    ok, data = run(['get', file_id, '-F', 'json'], timeout=timeout)
    if not ok or not isinstance(data, dict):
        return None
    return data


def is_video(name):
    return os.path.splitext(name or '')[1].lower() in VIDEO_EXTS


_SIZE_UNITS = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4}


def parse_size_bytes(text):
    """'6.37 GB' / '35.31 MB' → 字节数；解析失败返回 0"""
    import re as _re
    m = _re.match(r'\s*([\d.]+)\s*([KMGT]?B)', str(text or ''), _re.I)
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _SIZE_UNITS.get(m.group(2).upper(), 1))
    except (ValueError, KeyError):
        return 0


# 小于最大视频这个比例的视频视为广告/预告（正片分段的 CD1/CD2 体积接近，不会被误删）
MIN_SIZE_RATIO = 0.2

# 广告文件名特征（用于识别"混在目录里"的推广视频）
AD_NAME_PATTERNS = (
    '台妹', '直播', '下注', '体育', '娱乐城', '棋牌', '彩票', '波场',
    '扫码', '客服', '微信', '加群', '电报', '飞机', '约炮', '外围',
    '老师', '苍老师', '推荐', '免费下载', '永久域名', '最新地址', '备用网址',
    '情色', '成人APP', '成人app', '游戏大全', '二维码',
)

# 广告文件名里的域名/短链特征
_AD_DOMAIN_RE = None


def looks_like_ad(name):
    """按文件名判断是不是推广广告视频"""
    import re as _re
    raw = (name or '')
    low = raw.lower()
    # 广告名常带空格干扰（"苍 老 师"），压掉空白再比一次
    squeezed = _re.sub(r'\s+', '', low)

    for k in AD_NAME_PATTERNS:
        kl = k.lower()
        if kl in low or kl in squeezed:
            return True

    # 出现 .com/.cc/.me 之类域名 + 番号格式缺失 → 广告
    if _re.search(r'(?:[a-z0-9-]+\.)+(?:com|cc|me|net|xyz|top|vip|fun|co|tv|app|cn)', low):
        # 但正常番号里不会有域名；有域名基本就是广告，除非同时能提取出番号
        from app.core.scanner import extract_fanhao
        if not extract_fanhao(name):
            return True

    return False


def split_main_videos(items, min_ratio=MIN_SIZE_RATIO):
    """把视频按体积分成 (正片, 疑似广告片)

    种子里常混入几十 MB 的推广 mp4，体积远小于正片，靠比例就能干净剔除。
    """
    videos = [f for f in items
              if f.get('kind') != 'folder' and is_video(f.get('name'))]
    if not videos:
        return [], []

    sized = [(parse_size_bytes(f.get('size')), f) for f in videos]
    biggest = max(size for size, _ in sized)
    if biggest <= 0:
        return videos, []

    keep, drop = [], []
    for size, f in sized:
        name = f.get('name') or ''
        # 名字明显是广告 → 直接判垃圾
        if looks_like_ad(name) and size < biggest * 0.5:
            drop.append(f)
            continue
        if size >= biggest * min_ratio or size == 0:
            keep.append(f)
        else:
            drop.append(f)
    return keep, drop


def classify_files(items):
    """把目录条目分成 (正片视频, 垃圾, 子文件夹)

    垃圾 = 非视频文件 + 体积远小于正片的推广视频
    """
    videos, junk, folders = [], [], []
    for f in items:
        if f.get('kind') == 'folder':
            folders.append(f)
        elif not is_video(f.get('name')):
            junk.append(f)

    main, ads = split_main_videos([f for f in items if f.get('kind') != 'folder'])
    videos.extend(main)
    junk.extend(ads)
    return videos, junk, folders


def clean_junk(folder_id, log_emit=None, max_rounds=5):
    """递归清掉目录里的非视频文件（进回收站，可恢复）

    返回 (删除数, 保留的视频列表)
    """
    deleted = 0
    kept_videos = []

    for _ in range(max_rounds):
        items = _list_dir(folder_id)
        if not items:
            break

        videos, junk, folders = classify_files(items)
        kept_videos.extend(videos)

        # 只有"确实存在视频"时才敢删垃圾，避免把整个目录清空
        has_video = bool(videos) or bool(kept_videos)

        removed_this_round = 0
        if junk and has_video:
            ids = [f['id'] for f in junk]
            ok, msg = run(['rm', *ids], timeout=60)
            if ok:
                removed_this_round = len(ids)
                deleted += removed_this_round
                if log_emit:
                    names = ', '.join(f['name'][:28] for f in junk[:3])
                    log_emit(f'已删除 {len(ids)} 个非视频文件: {names}')
            elif log_emit:
                log_emit(f'删除垃圾失败: {msg}')

        # 递归进子文件夹
        for sub in folders:
            sub_deleted, sub_videos = clean_junk(
                sub['id'], log_emit=log_emit, max_rounds=max_rounds)
            deleted += sub_deleted
            kept_videos.extend(sub_videos)

        if not removed_this_round:
            break

    return deleted, kept_videos


def get_kind(file_id, timeout=40):
    """返回 'folder' / 'file' / None"""
    data = get_file(file_id, timeout=timeout)
    if not data:
        return None
    return data.get('type') or data.get('kind')


def move_to(items_ids, target_folder_id, timeout=90):
    """把若干条目移动到目标文件夹"""
    if not items_ids:
        return True
    args = ['mv', *items_ids, target_folder_id]
    ok, msg = run(args, timeout=timeout, parse_json=False)
    return ok


def flatten_into(file_id, target_parent_id, log_emit=None, max_depth=4):
    """把一个"任务落地文件夹"里的视频文件搬到目标目录，然后删掉空文件夹

    PikPak 建任务时总会按种子名建一个子文件夹，这里把它拍平：
        av/waaa-249/xxx.mp4   →   av/xxx.mp4

    返回 (移动数量, 视频文件名列表)
    """
    kind = get_kind(file_id)
    if kind == 'file':
        # 已经是裸文件，且任务指定的 parent 就是 av，无需处理
        data = get_file(file_id) or {}
        name = data.get('name') or ''
        return 0, ([{'name': name, 'id': file_id}] if is_video(name) else [])
    if kind != 'folder':
        return 0, []

    moved = 0
    videos = []
    emptied = []

    def _walk(folder_id, depth):
        nonlocal moved
        items = _list_dir(folder_id)
        for f in items:
            if f.get('kind') == 'folder':
                if depth < max_depth:
                    _walk(f['id'], depth + 1)
                # 递归完再看是否空了，稍后统一删
                continue

            if is_video(f.get('name')):
                if move_to([f['id']], target_parent_id):
                    moved += 1
                    videos.append(f)
                    if log_emit:
                        log_emit(f"移动到落地区: {f['name'][:60]}")
                elif log_emit:
                    log_emit(f"移动失败: {f['name'][:60]}")
        return items

    _walk(file_id, 0)

    # 自底向上删掉空文件夹（包括最开始那个任务文件夹）
    def _cleanup(folder_id, depth):
        items = _list_dir(folder_id)
        for f in items:
            if f.get('kind') == 'folder' and depth < max_depth:
                _cleanup(f['id'], depth + 1)
        left = _list_dir(folder_id)
        if not left:
            run(['rm', folder_id], timeout=60, parse_json=False)
            emptied.append(folder_id)

    _cleanup(file_id, 0)

    if emptied and log_emit:
        log_emit(f'已删除 {len(emptied)} 个空文件夹')

    return moved, videos


def rename(entry_id, new_name, timeout=60):
    """重命名云端文件/文件夹"""
    if not new_name:
        return False
    ok, msg = run(['rename', entry_id, new_name], timeout=timeout, parse_json=False)
    if not ok:
        logger.warning(f'重命名失败 {entry_id} -> {new_name}: {msg}')
    return ok


_names_cache = {}        # parent_id -> (时间戳, set(小写文件名))
_NAMES_TTL = 600


def _name_set(parent_id, timeout=45):
    """目录内的文件名集合（缓存 10 分钟，重命名时增量更新）"""
    import time as _t

    hit = _names_cache.get(parent_id)
    if hit and _t.time() - hit[0] < _NAMES_TTL:
        return hit[1]

    names = set()
    try:
        for f in _list_dir(parent_id, timeout=timeout, use_cache=True):
            names.add((f.get('name') or '').lower())
    except Exception:
        pass
    _names_cache[parent_id] = (_t.time(), names)
    return names


def unique_name(parent_id, desired, timeout=45):
    """避免重名：目录已有同名文件时自动加 -2 / -3 后缀"""
    import os as _os

    stem, ext = _os.path.splitext(desired)
    existing = _name_set(parent_id, timeout)
    if desired.lower() not in existing:
        return desired

    for i in range(2, 100):
        candidate = f'{stem}-{i}{ext}'
        if candidate.lower() not in existing:
            return candidate
    return desired


def _remember_name(parent_id, new_name):
    """重命名成功后增量更新缓存，避免下次重扫目录"""
    hit = _names_cache.get(parent_id)
    if hit:
        hit[1].add((new_name or '').lower())


def normalize_name(file_id, fanhao, parent_id, log_emit=None, timeout=60):
    """把云端文件改名成"番号 + 有意义后缀"

    例：169bbs.com@WAAA-546_[4K].mkv  →  WAAA-546-4K.mkv

    返回最终文件名（失败返回 None）
    """
    from app.core.scanner import clean_filename

    data = get_file(file_id, timeout=timeout)
    if not data:
        return None
    old = data.get('name') or ''
    if not old or data.get('type') == 'folder':
        return None

    desired = clean_filename(old, fanhao)
    if not desired or desired == old:
        if log_emit and desired == old:
            log_emit(f'文件名已是规范格式，跳过: {old[:50]}')
        return old if desired == old else None

    desired = unique_name(parent_id, desired, timeout=timeout)
    if rename(file_id, desired, timeout=timeout):
        _remember_name(parent_id, desired)
        register_file(parent_id, desired)
        if log_emit:
            log_emit(f'重命名: {old[:52]} → {desired}')
        return desired
    return None


# ═══════════════════════════════════════════
#  重复检测（同一番号已存在就跳过）
# ═══════════════════════════════════════════

def _norm_code(text):
    import re as _re
    return _re.sub(r'[^A-Z0-9]', '', (text or '').upper())


# 番号后面可能跟随的"有意义标签"，匹配时允许出现
_TRAILING_TAGS = {
    'C', 'UC', 'U', 'CH', 'LE', 'SE', 'LTX', 'AI', 'VR',
    '4K', '8K', '2K', 'HD', 'FHD', 'UHD', 'UNCENSORED', 'UNCUT',
    'REMUX', '60FPS', 'HDR',
}


def matches_fanhao(name, target):
    """判断文件名是否属于目标番号

    WAAA-236-C-2.mp4   → 是（尾部只是标签 C）
    WAAA-2360.mp4      → 否（不同番号）
    """
    from app.core.scanner import extract_fanhao

    if not name or not target:
        return False

    got = _norm_code(extract_fanhao(name) or '')
    want = _norm_code(target)
    if not got or not want:
        return False

    if got == want:
        return True

    if got.startswith(want) and got[len(want):] in _TRAILING_TAGS:
        return True
    if want.startswith(got) and want[len(got):] in _TRAILING_TAGS:
        return True

    return False


# parent_id -> (时间戳, {番号: 条目})，一次扫描供整批任务复用
_index_cache = {}
_INDEX_TTL = 600


def _build_index(parent_id, timeout=45):
    """扫描目录一次，建立 番号 → 条目 的索引（扁平扫描，不递归）"""
    import time as _t

    hit = _index_cache.get(parent_id)
    if hit and _t.time() - hit[0] < _INDEX_TTL:
        return hit[1]

    index = {}
    for f in _list_dir(parent_id, timeout=timeout, use_cache=True):
        if f.get('kind') == 'folder':
            continue
        name = f.get('name') or ''
        if not is_video(name):
            continue
        from app.core.scanner import extract_fanhao
        code = extract_fanhao(name)
        if code:
            index.setdefault(_norm_code(code), []).append(f)

    _index_cache[parent_id] = (_t.time(), index)
    return index


def invalidate_index(parent_id=None):
    """标记查重索引需要刷新（保留目录/名字缓存，靠 register_file 增量维护）"""
    if parent_id is None:
        _index_cache.clear()
    else:
        _index_cache.pop(parent_id, None)


def register_file(parent_id, name, entry=None):
    """把新落地的文件登记进缓存，避免下次重扫整个目录"""
    if not name:
        return
    low = (name or '').lower()

    # 名字集合
    hit = _names_cache.get(parent_id)
    if hit:
        hit[1].add(low)

    # 番号索引
    idx_hit = _index_cache.get(parent_id)
    if idx_hit:
        from app.core.scanner import extract_fanhao
        code = extract_fanhao(name)
        if code:
            entry = entry or {'id': '', 'kind': 'file', 'name': name, 'size': '-'}
            if 'name' not in entry:
                entry['name'] = name
            idx_hit[1].setdefault(_norm_code(code), []).append(entry)


def find_existing_videos(parent_id, fanhao, max_depth=0):
    """在云端目录里找该番号已有的视频

    用内存索引，一次任务只扫一遍目录（440 项约 20s，之后每次 <1ms）。
    """
    try:
        index = _build_index(parent_id)
    except AuthError:
        raise
    except Exception as e:
        logger.debug(f'重复检测出错: {e}')
        return []

    want = _norm_code(fanhao)
    hits = list(index.get(want, []))

    # 允许尾部标签差异（如索引里是 WAAA236C，要找 WAAA236）
    if not hits:
        for code, entries in index.items():
            if code.startswith(want) and code[len(want):] in _TRAILING_TAGS:
                hits.extend(entries)
            elif want.startswith(code) and want[len(code):] in _TRAILING_TAGS:
                hits.extend(entries)
    return hits


def _find_videos_deep(folder_id, max_depth=2):
    """递归查找目录下的视频文件（用于判断文件夹是否有价值）"""
    found = []

    def _walk(fid, depth):
        for f in _list_dir(fid):
            if f.get('kind') == 'folder':
                if depth < max_depth:
                    _walk(f['id'], depth + 1)
                continue
            if is_video(f.get('name')):
                found.append(f)

    try:
        _walk(folder_id, 0)
    except AuthError:
        raise
    except Exception:
        pass
    return found


def tidy_task_folder(folder_id, target_parent_id, log_emit=None):
    """单个"任务落地文件夹"整理：一次列目录 → 删垃圾 → 搬视频 → 删文件夹 → 重命名

    尽量少的 CLI 调用（每次调用约 3-13 秒，这是主要成本）：
      1. ls          列出文件夹内容
      2. rm          批量删垃圾
      3. mv          批量搬视频
      4. rm x N      删子文件夹 / 本文件夹
      5. rename x M  重命名
    返回 (moved, renamed, deleted)
    """
    from app.core.scanner import clean_filename, extract_fanhao

    deleted = renamed = 0
    videos_out = []

    def _collect(fid, depth=0, acc=None):
        """一次性收集目录下所有文件和子文件夹"""
        acc = acc if acc is not None else {'files': [], 'dirs': []}
        if depth > 3:
            return acc
        for f in _list_dir(fid):
            if f.get('kind') == 'folder':
                acc['dirs'].append(f)
                _collect(f['id'], depth + 1, acc)
            else:
                acc['files'].append(f)
        return acc

    tree = _collect(folder_id)
    files, dirs = tree['files'], tree['dirs']

    if acc_videos := [f for f in files if is_video(f.get('name'))]:
        main, ads = split_main_videos(files)
    else:
        main, ads = [], []

    # 1) 批量删垃圾（非视频 + 体积异常小的推广视频）—— 一次调用
    junk = [f for f in files if not is_video(f.get('name'))] + ads
    if junk and main:
        ids = [f['id'] for f in junk]
        ok, msg = run(['rm', *ids], timeout=120)
        if ok:
            deleted = len(ids)
            if log_emit:
                log_emit(f"清理非视频/广告 {len(ids)} 个: "
                         f"{', '.join(f['name'][:22] for f in junk[:3])}")
        elif log_emit:
            logger.warning(f'批量删除失败: {msg}')

    # 2) 批量搬视频到目标目录 —— 一次调用
    if main:
        if move_to([f['id'] for f in main], target_parent_id, timeout=120):
            videos_out = main
        elif log_emit:
            log_emit('搬移视频失败')

    # 3) 删掉（现在应是空的）子文件夹 —— 一次批量调用
    to_drop = [d['id'] for d in dirs] + [folder_id]
    if to_drop:
        run(['rm', *to_drop], timeout=120)

    # 4) 重命名（未改名的也要登记，保持查重索引准确）
    for v in videos_out:
        old = v.get('name') or ''
        fanhao = extract_fanhao(old)
        if not fanhao:
            continue
        desired = clean_filename(old, fanhao)
        if not desired or desired == old:
            register_file(target_parent_id, old, {'id': v['id'], 'kind': 'file',
                                                  'name': old, 'size': v.get('size', '-')})
            continue
        desired = unique_name(target_parent_id, desired)
        if rename(v['id'], desired):
            _remember_name(target_parent_id, desired)
            register_file(target_parent_id, desired,
                          {'id': v['id'], 'kind': 'file', 'name': desired,
                           'size': v.get('size', '-')})
            renamed += 1
            if log_emit:
                log_emit(f'重命名: {old[:46]} → {desired}')
        else:
            register_file(target_parent_id, old, {'id': v['id'], 'kind': 'file',
                                                  'name': old, 'size': v.get('size', '-')})

    return len(videos_out), renamed, deleted


def organize_folder(parent_id, log_emit=None, dry_run=False, only_folder_ids=None):
    """整理云端目录：把子文件夹拍平 + 清广告 + 按番号重命名

    返回 {'flattened': n, 'cleaned': n, 'renamed': n, 'videos': [...]}
    """
    from app.core.scanner import extract_fanhao

    stat = {'flattened': 0, 'cleaned': 0, 'renamed': 0, 'emptied': 0, 'videos': []}
    _dir_cache.clear()
    _names_cache.clear()          # 整理用的是实时数据，别吃缓存
    items = _list_dir(parent_id)
    videos = [f for f in items if f.get('kind') != 'folder' and is_video(f.get('name'))]
    folders = [f for f in items if f.get('kind') == 'folder']

    # 只整理本次新增的文件夹（批量任务时避免每次重扫全目录）
    if only_folder_ids is not None:
        allowed = set(only_folder_ids)
        folders = [f for f in folders if f['id'] in allowed]

    # 1) 子文件夹逐个拍平
    for folder in folders:
        name = folder.get('name') or ''
        if dry_run:
            sub = _list_dir(folder['id'])
            sub_v, sub_junk, _sub_f = classify_files(sub)
            stat['videos'].extend(sub_v)
            stat['flattened'] += len(sub_v)
            stat['cleaned'] += len(sub_junk)
            if log_emit:
                log_emit(f"[预览] {name}: 视频 {len(sub_v)} 个，垃圾 {len(sub_junk)} 个")
            continue

        try:
            # 先看这个文件夹里到底有没有视频（递归 2 层）
            has_video = bool(_find_videos_deep(folder['id'], max_depth=2))

            if not has_video:
                # 全是广告/垃圾 → 整个文件夹连同内容一起删
                run(['rm', folder['id']], timeout=90, parse_json=False)
                stat['emptied'] = stat.get('emptied', 0) + 1
                if log_emit:
                    log_emit(f'删除广告文件夹: {name}')
                continue

            deleted, flat = clean_junk(folder['id'], log_emit=log_emit)
            stat['cleaned'] += deleted
            moved, flat2 = flatten_into(folder['id'], parent_id, log_emit=log_emit)
            stat['flattened'] += moved
            stat['videos'].extend(flat2 or flat)
        except AuthError:
            raise
        except Exception as e:
            if log_emit:
                log_emit(f"整理 {name} 失败: {e}")

    # 1.5) 清掉根目录里的广告视频（按文件名特征，不依赖体积对比）
    if not dry_run:
        items2 = _list_dir(parent_id)
        ads = [f for f in items2
               if f.get('kind') != 'folder' and is_video(f.get('name'))
               and looks_like_ad(f.get('name'))]
        if ads:
            ok, _msg = run(['rm', *[f['id'] for f in ads]], timeout=120)
            if ok:
                stat['cleaned'] += len(ads)
                if log_emit:
                    log_emit(f"清理根目录广告 {len(ads)} 个: "
                             f"{', '.join(f['name'][:22] for f in ads[:3])}")

    # 2) 批量重命名（只改本次搬上来的）
    if not dry_run:
        from app.core.scanner import clean_filename, extract_fanhao
        want_names = {v.get('name') for v in stat['videos'] if v.get('name')}
        files = [f for f in _list_dir(parent_id)
                 if f.get('kind') != 'folder' and is_video(f.get('name'))
                 and (not want_names or f.get('name') in want_names)]
        for f in files:
            old = f.get('name') or ''
            fanhao = extract_fanhao(old)
            if not fanhao:
                continue
            desired = clean_filename(old, fanhao)
            if not desired or desired == old:
                continue
            desired = unique_name(parent_id, desired)
            if rename(f['id'], desired):
                _remember_name(parent_id, desired)
                stat['renamed'] += 1
                if log_emit:
                    log_emit(f'重命名: {old[:48]} → {desired}')

    return stat


def poll_until_done(task_id, on_progress=None, timeout=1200, interval=6.0,
                    stall_timeout=300):
    """轮询云端任务直到结束

    stall_timeout: 进度多久不变就判定"云端卡死"（秒，0=不限）
    timeout      : 单个候选最多等多久（秒）

    返回 (state, task_dict)
      state: 'complete' / 'error' / 'stalled' / 'timeout' / 'cancelled'
    """
    import time as _t

    start = _t.time()
    last = None
    last_progress = None
    last_change = start

    while _t.time() - start < timeout:
        task = get_task(task_id)
        if task is None:
            return 'error', last

        last = task
        now = _t.time()
        state = task.get('state')
        progress = task.get('progress')

        if on_progress is not None:
            try:
                on_progress(task)
            except Exception:
                pass

        if state in ('complete', 'error'):
            return state, last

        # 进度变了就重置计时
        if progress != last_progress:
            last_progress = progress
            last_change = now
        elif stall_timeout and now - last_change > stall_timeout:
            logger.info(f'云端任务 {task_id} 卡在 {progress}，判定停滞')
            return 'stalled', last

        _t.sleep(interval)

    return 'timeout', last
