"""下载引擎

只负责"把链接变成文件"：
  - aria2c：BT 磁力 / HTTP 直链（推荐，支持多连接）
  - yt-dlp：HTTP 流媒体兜底

番号的搜索与择优在 app/core/jav8.py
"""
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile

import requests

logger = logging.getLogger('AutoCoverMaster')

# 视为"视频"的扩展名（BT 下载后用来定位主文件）
VIDEO_EXTS = {
    '.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv',
    '.ts', '.m2ts', '.mts', '.m4v', '.webm', '.rmvb', '.iso',
}

_aria2c_path = None

# 进度行：[#2089b0 1.2GiB/8.4GiB(14%) CN:12 DL:5.6MiB ETA:20m]
_PROGRESS_RE = re.compile(r'\[#[^\[\]]*\]')
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

# 结构化解析：下载量/总量/百分比/连接数/做种数/速度
_PROGRESS_PARSE = re.compile(
    r'\[#(?P<gid>[0-9a-f]+)\s+'
    r'(?P<done>[\d.]+\s*[KMGT]?i?B)/(?P<total>[\d.]+\s*[KMGT]?i?B)'
    r'(?:\((?P<pct>\d+)%\))?'
    r'(?:\s+CN:(?P<peers>\d+))?'
    r'(?:\s+SD:(?P<seeds>\d+))?'
    r'(?:\s+DL:(?P<speed>[\d.]+\s*[KMGT]?i?B))?',
    re.I,
)

_UNIT_BYTES = {
    'B': 1, 'KIB': 1024, 'MIB': 1024 ** 2, 'GIB': 1024 ** 3, 'TIB': 1024 ** 4,
    'KB': 1000, 'MB': 1000 ** 2, 'GB': 1000 ** 3, 'TB': 1000 ** 4,
}

# 拉不到在线 tracker 列表时的兜底
EXTRA_TRACKERS_FALLBACK = [
    'udp://tracker.opentrackr.org:1337/announce',
    'udp://open.tracker.cl:1337/announce',
    'udp://open.demonii.com:1337/announce',
    'udp://tracker.torrent.eu.org:451/announce',
    'udp://exodus.desync.com:6969/announce',
    'udp://tracker.openbittorrent.com:6969/announce',
    'udp://opentracker.i2p.rocks:6969/announce',
    'udp://tracker1.bt.moack.co.kr:80/announce',
    'udp://bt1.archive.org:6969/announce',
]
_TRACKERS_URL = ('https://raw.githubusercontent.com/ngosang/trackerslist/'
                 'master/trackers_best.txt')
_trackers_cache = None


def _parse_bytes(text):
    """'1.2GiB' / '800MB' / '0B' → 字节数"""
    if not text:
        return 0
    m = re.match(r'([\d.]+)\s*([KMGT]?i?B)', text.strip(), re.I)
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _UNIT_BYTES.get(m.group(2).upper(), 1))
    except (ValueError, KeyError):
        return 0


def parse_progress_line(line):
    """解析 aria2c 进度行，返回 dict 或 None"""
    m = _PROGRESS_PARSE.search(line or '')
    if not m:
        return None
    done = _parse_bytes(m.group('done'))
    total = _parse_bytes(m.group('total'))
    pct = m.group('pct')
    return {
        'done': done,
        'total': total,
        'percent': int(pct) if pct else (int(done / total * 100) if total else 0),
        'peers': int(m.group('peers') or 0),
        'seeds': int(m.group('seeds') or 0),
        'speed': _parse_bytes(m.group('speed')),
        'has_meta': total > 0,      # 种子元数据拿到没
        'raw': _ANSI_RE.sub('', m.group(0)).strip(),
    }


def get_trackers():
    """获取公共 tracker 列表（在线更新，失败用缓存/内置）"""
    global _trackers_cache
    if _trackers_cache:
        return _trackers_cache

    cache_file = os.path.join(_get_app_dir(), 'aria2_bin', 'trackers.txt')

    try:
        resp = requests.get(_TRACKERS_URL, timeout=10)
        if resp.ok:
            items = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
            if items:
                _trackers_cache = items
                try:
                    os.makedirs(os.path.dirname(cache_file), exist_ok=True)
                    with open(cache_file, 'w', encoding='utf-8') as f:
                        f.write('\n'.join(items))
                except OSError:
                    pass
                logger.info(f'已更新 tracker 列表（{len(items)} 条）')
                return _trackers_cache
    except Exception as e:
        logger.debug(f'在线获取 tracker 失败: {e}')

    try:
        if os.path.isfile(cache_file):
            with open(cache_file, encoding='utf-8') as f:
                items = [ln.strip() for ln in f if ln.strip()]
            if items:
                _trackers_cache = items
                return _trackers_cache
    except OSError:
        pass

    _trackers_cache = EXTRA_TRACKERS_FALLBACK
    return _trackers_cache


# 正在运行的 aria2c 进程：owner(任务id) -> set(proc)，用于按任务取消
_active_procs = {}
_active_lock = threading.Lock()


def cancel_all(owner=None):
    """终止下载进程

    owner=None 时终止全部（桌面版）；否则只终止该任务的进程。
    """
    with _active_lock:
        if owner is None:
            procs = [p for group in _active_procs.values() for p in group]
        else:
            procs = list(_active_procs.get(owner, ()))
    for proc in procs:
        try:
            proc.terminate()
        except Exception:
            pass
    if procs:
        logger.info(f'已请求终止 {len(procs)} 个下载进程（owner={owner}）')


def _register_proc(proc, owner):
    with _active_lock:
        _active_procs.setdefault(owner, set()).add(proc)


def _unregister_proc(proc, owner):
    with _active_lock:
        group = _active_procs.get(owner)
        if group is not None:
            group.discard(proc)
            if not group:
                _active_procs.pop(owner, None)


def _get_app_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ensure_aria2c(log_emit=None):
    """检查 aria2c 是否可用，必要时自动下载（返回可执行文件路径）"""
    global _aria2c_path
    if _aria2c_path and os.path.isfile(_aria2c_path):
        return _aria2c_path

    found = shutil.which('aria2c')
    if found:
        _aria2c_path = found
        return found

    # 非 Windows：自动下载的是 win zip，没意义 —— 提示用系统包管理器
    if sys.platform != 'win32':
        if log_emit:
            log_emit('未找到 aria2c，请先安装：sudo apt install aria2')
        logger.warning('aria2c 不存在（Linux），请手动安装 aria2')
        return None

    app_dir = _get_app_dir()
    local_path = os.path.join(app_dir, 'aria2_bin', 'aria2c.exe')
    if os.path.isfile(local_path):
        _aria2c_path = local_path
        return local_path

    # 打包进 exe 的情况（PyInstaller 解压到 _MEIPASS）
    meipass = getattr(sys, '_MEIPASS', '')
    if meipass:
        bundled = os.path.join(meipass, 'aria2_bin', 'aria2c.exe')
        if os.path.isfile(bundled):
            _aria2c_path = bundled
            return bundled

    if log_emit:
        log_emit('首次使用，正在下载 aria2c（约 5MB）...')

    url = ('https://github.com/aria2/aria2/releases/download/'
           'release-1.37.0/aria2-1.37.0-win-64bit-build1.zip')
    target_dir = os.path.join(app_dir, 'aria2_bin')
    os.makedirs(target_dir, exist_ok=True)

    try:
        resp = requests.get(url, timeout=120, stream=True)
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            for name in zf.namelist():
                if name.endswith('aria2c.exe'):
                    with zf.open(name) as src, open(local_path, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                    _aria2c_path = local_path
                    if log_emit:
                        log_emit('aria2c 就绪')
                    return local_path
    except Exception as e:
        logger.warning(f'下载 aria2c 失败: {e}')

    if log_emit:
        log_emit('aria2c 自动下载失败，请手动安装 aria2 后重试')
    return None


def find_largest_video(save_dir, since=0.0):
    """递归查找 save_dir 下最大的视频文件（mtime >= since）"""
    best = None
    for root, _dirs, files in os.walk(save_dir):
        for name in files:
            if os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if since and st.st_mtime < since:
                continue
            if best is None or st.st_size > best[1]:
                best = (path, st.st_size)
    return best[0] if best else None


def _reader_thread(proc, log_emit, tail, on_progress=None,
                   log_interval=30.0, tick=1.0):
    """读取线程：把 aria2c 进度解析成结构化数据并回调，顺便留日志

    注意：stdout 只能有一个读者 —— 进度和错误日志都在这里处理。
    """
    last_log = 0.0
    last_tick = 0.0
    try:
        for line in iter(proc.stdout.readline, ''):
            if not line:
                break

            # aria2c 进度行：[#xxxx 1.2GiB/8.4GiB(14%) CN:12 SD:3 DL:5.6MiB]
            found = _PROGRESS_RE.findall(line)
            if found:
                info = parse_progress_line(found[-1])
                if info is None:
                    continue
                now = time.monotonic()

                # 结构化进度：每秒最多回调一次（驱动界面）
                if on_progress is not None and now - last_tick >= tick:
                    last_tick = now
                    try:
                        on_progress(info)
                    except Exception:
                        pass

                # 文本日志：低频，避免刷屏
                if log_emit is not None and now - last_log >= log_interval:
                    last_log = now
                    log_emit(f'  {_describe_progress(info)}')
                continue

            clean = _ANSI_RE.sub('', line).strip()
            # 过滤掉 aria2c 的样板废话，只留真正有用的错误信息
            if clean and not _is_noise(clean):
                tail.append(clean)
                del tail[:-5]   # 只保留最近 5 行
    except Exception:
        pass


_NOISE_PATTERNS = (
    'if there are any errors',
    'see the log file',
    "see '-l' option",
    'status legend',
    'download results',
    'exception caught',
    'errorcode=',
    '====',
)


def _is_noise(line):
    """判断是不是 aria2c 的无信息量输出"""
    low = line.lower()
    return any(p in low for p in _NOISE_PATTERNS)


def _fmt_speed(bps):
    if not bps:
        return '0B/s'
    for unit, size in (('MiB/s', 1024 ** 2), ('KiB/s', 1024)):
        if bps >= size:
            return f'{bps / size:.1f}{unit}'
    return f'{bps}B/s'


def _describe_progress(info):
    """把进度 dict 变成一句人话"""
    if not info['has_meta']:
        return (f'获取种子信息中… 连接 {info["peers"]} 个节点，'
                f'做种 {info["seeds"]}，速度 {_fmt_speed(info["speed"])}')
    return (f'{info["done"] / 1024 ** 3:.2f}GB / {info["total"] / 1024 ** 3:.2f}GB '
            f'({info["percent"]}%) · {_fmt_speed(info["speed"])} · '
            f'节点 {info["peers"]} · 做种 {info["seeds"]}')


def download_magnet(link, save_dir, aria2c_path, fanhao=None, log_emit=None,
                    owner=None, on_progress=None, stall_timeout=600):
    """用 aria2c 下载磁力链接，返回下载到的视频路径（失败返回 None）"""""
    os.makedirs(save_dir, exist_ok=True)

    cmd = [
        aria2c_path,
        '--dir', save_dir,
        '--max-connection-per-server=16',
        '--split=16',
        '--min-split-size=1M',
        '--continue=true',
        '--file-allocation=none',
        '--seed-time=0',              # 下完不做种
        '--bt-max-peers=100',
        '--bt-save-metadata=false',
        '--enable-dht=true',
        '--bt-enable-lpd=true',
        '--console-log-level=notice',
        '--summary-interval=0',
        '--bt-prioritize-piece=head',      # 先拿头部，能提前看
        '--bt-request-peer-speed-limit=5M',
        f'--bt-tracker={",".join(get_trackers())}',
    ]
    # 长时间 0 速度自动放弃（找出「没有做种」的死种，而不是傻等）
    if stall_timeout and stall_timeout > 0:
        cmd.append(f'--bt-stop-timeout={int(stall_timeout)}')
    cmd.append(link)

    started = time.time() - 1
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding='utf-8',
            errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (FileNotFoundError, OSError) as e:
        logger.error(f'aria2c 启动失败: {e}')
        if log_emit:
            log_emit(f'aria2c 启动失败: {e}')
        return None

    # 注意：_register_proc / _unregister_proc 内部已持有 _active_lock，
    # 外面不要再包一层（Lock 不可重入，会自死锁）
    _register_proc(proc, owner)

    tail = []
    last_progress = [None]

    def _wrap_progress(info):
        last_progress[0] = info
        if on_progress is not None:
            on_progress(info)

    reader = threading.Thread(
        target=_reader_thread, args=(proc, log_emit, tail, _wrap_progress),
        daemon=True)
    reader.start()

    try:
        proc.wait()
    finally:
        _unregister_proc(proc, owner)
        reader.join(timeout=5)

    video = find_largest_video(save_dir, since=started)
    if video and proc.returncode == 0:
        logger.info(f'aria2c 下载完成: {video}')
        return video

    err = tail[-1] if tail else f'退出码 {proc.returncode}'
    logger.error(f'aria2c 下载失败: {err}')

    hint = ''
    if last_progress[0] is not None:
        p = last_progress[0]
        if not p['has_meta']:
            hint = '（连种子元数据都没拿到：这个磁力可能已失效/DHT 找不到源）'
        elif p['seeds'] == 0 and p['done'] == 0:
            hint = '（0 个做种：资源已冷，建议换其他版本或稍后再试）'
        elif p['done'] == 0:
            hint = '（迟迟没有数据：可能没有做种或 tracker 不通）'

    if log_emit:
        log_emit(f'aria2c 失败: {err[:160]}{hint}')
    return None


def download_via_ytdlp(url, save_dir, fanhao=None, log_emit=None):
    """HTTP 链接用 yt-dlp 兜底下载"""
    try:
        import yt_dlp
    except ImportError:
        if log_emit:
            log_emit('yt-dlp 未安装，无法下载该链接')
        return None

    os.makedirs(save_dir, exist_ok=True)
    outtmpl = os.path.join(save_dir, f'{fanhao}.%(ext)s' if fanhao else '%(title)s.%(ext)s')

    ydl_opts = {
        'format': 'bestvideo+bestaudio/best',
        'outtmpl': outtmpl,
        'quiet': True,
        'no_warnings': True,
        'noprogress': True,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info:
                path = ydl.prepare_filename(info)
                if os.path.isfile(path):
                    return path
    except Exception as e:
        logger.error(f'yt-dlp 下载失败: {e}')

    return find_largest_video(save_dir)


ENGINES = ('auto', 'libtorrent', 'aria2c')


def libtorrent_available():
    try:
        import libtorrent  # noqa: F401
        return True
    except ImportError:
        return False


def download(link, save_dir, aria2c_path, fanhao=None, log_emit=None,
             owner=None, on_progress=None, stall_timeout=600, engine='auto'):
    """统一下载入口

    engine:
      auto       —— 有 libtorrent 就用它，失败自动回退 aria2c（默认）
      libtorrent —— 强制用 libtorrent（BT 更快）
      aria2c     —— 强制用 aria2c
    """
    if not link.startswith('magnet:'):
        return download_via_ytdlp(link, save_dir, fanhao, log_emit)

    use_lt = engine in ('auto', 'libtorrent') and libtorrent_available()

    if use_lt:
        from app.core import torrent_lt
        if log_emit:
            log_emit('使用 libtorrent 引擎')
        path = torrent_lt.download_torrent(
            link, save_dir, fanhao=fanhao, log_emit=log_emit,
            owner=owner, on_progress=on_progress, stall_timeout=stall_timeout)
        if path:
            return path
        # 已被取消 → 不再回退，避免"取消后又偷偷开始"
        if engine == 'libtorrent' or torrent_lt.is_cancelled(owner):
            return None
        if log_emit:
            log_emit('libtorrent 未拿到数据，回退 aria2c 再试一次')

    return download_magnet(
        link, save_dir, aria2c_path, fanhao, log_emit,
        owner=owner, on_progress=on_progress, stall_timeout=stall_timeout)


def cancel_download(owner):
    """按任务取消下载（同时通知两个引擎）"""
    cancel_all(owner)
    try:
        from app.core import torrent_lt
        torrent_lt.cancel_owner(owner)
    except Exception:
        pass
