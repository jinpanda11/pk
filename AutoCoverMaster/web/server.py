"""AutoCoverMaster 网页版后端（FastAPI）

启动：
    python -m web.server                 # 默认 127.0.0.1:8000
    python -m web.server --host 0.0.0.0 --port 8000   # 局域网可访问
"""
import argparse
import json
import logging
import os
import re
import sys
import webbrowser
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# 让 `python -m web.server` 也能导入 app 包
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core import cover, jobs, jav8, magnet_memory, pikpak  # noqa: E402
from app.core.download import VIDEO_EXTS, ensure_aria2c   # noqa: E402
from app.core.scanner import extract_fanhao, scan_videos  # noqa: E402
from app.utils.logger import setup_logger                 # noqa: E402

logger = logging.getLogger('AutoCoverMaster')

STATIC_DIR = Path(__file__).resolve().parent / 'static'
SETTINGS_FILE = Path(__file__).resolve().parent / 'settings.json'

DEFAULT_DOWNLOAD_DIR = str(Path.home() / 'Downloads' / 'AV')

app = FastAPI(title='AutoCoverMaster', docs_url='/api/docs', redoc_url=None)

# ── API 鉴权（VPS 部署用）───────────────────────
# 设置 ACM_TOKEN 环境变量或 --token 参数后，所有 /api/* 请求必须携带：
#   Authorization: Bearer <token>   或   X-API-Token: <token>
API_TOKEN = os.environ.get('ACM_TOKEN', '')


@app.middleware('http')
async def _check_api_token(request, call_next):
    if not API_TOKEN:
        return await call_next(request)
    path = request.url.path
    # 放行：健康检查、文档、静态页面；其余 /api/* 都要验 token
    if not path.startswith('/api/') or path in ('/api/ping', '/api/docs'):
        return await call_next(request)
    token = request.headers.get('x-api-token', '')
    auth = request.headers.get('authorization', '')
    if auth.lower().startswith('bearer '):
        token = auth[7:].strip()
    if token != API_TOKEN:
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    return await call_next(request)


# ═══════════════════════════════════════════
#  设置持久化
# ═══════════════════════════════════════════

def load_settings():
    if SETTINGS_FILE.is_file():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            logger.warning('settings.json 读取失败，使用默认值')
    return {
        'download_dir': DEFAULT_DOWNLOAD_DIR,
        'cover_dir': '',
        'pikpak_dir': 'av',
        'prefs': {},
    }


def save_settings(data):
    merged = {**load_settings(), **data}
    try:
        SETTINGS_FILE.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError as e:
        logger.error(f'保存设置失败: {e}')
    return merged


# ═══════════════════════════════════════════
#  请求模型
# ═══════════════════════════════════════════

class CoverRequest(BaseModel):
    folder: str
    max_workers: int = Field(3, ge=1, le=8)
    convert_mkv: bool = True
    auto_rename: bool = False
    skip_existing: bool = True
    only_names: list[str] | None = None


class DownloadRequest(BaseModel):
    fanhaos: list[str]
    download_dir: str
    max_workers: int = Field(2, ge=1, le=6)
    auto_cover: bool = True
    prefer_uncensored: bool = False
    infer_resolution: bool = True     # 无分辨率标记时按体积推断
    stall_minutes: int = Field(5, ge=0, le=180)   # 0 速度超过 N 分钟就放弃
    engine: str = 'auto'              # auto | libtorrent | aria2c | pikpak
    pikpak_dir: str | None = None     # PikPak 落地文件夹（默认 av）
    skip_existing: bool = True        # 已有同番号则跳过
    append_to: str | None = None      # 指定则追加到该运行中的任务


class ResolveRequest(BaseModel):
    fanhao: str
    prefer_uncensored: bool = False
    infer_resolution: bool = True


class SettingsRequest(BaseModel):
    download_dir: str | None = None
    cover_dir: str | None = None
    pikpak_dir: str | None = None
    prefs: dict | None = None          # 界面选项（并发、复选框等）


class MkdirRequest(BaseModel):
    parent: str
    name: str


# ═══════════════════════════════════════════
#  PikPak 状态缓存（调 CLI 要 4 秒，缓存 30 秒）
# ═══════════════════════════════════════════

_pk_cache = {'at': 0.0, 'data': None}


def _cached_pikpak_status(ttl=30):
    import time as _t
    now = _t.time()
    if _pk_cache['data'] is not None and now - _pk_cache['at'] < ttl:
        return _pk_cache['data']
    data = None
    if pikpak.available():
        try:
            data = pikpak.auth_status()
        except Exception:
            data = None
    _pk_cache.update({'at': now, 'data': data})
    return data


def _invalidate_pikpak_cache():
    _pk_cache.update({'at': 0.0, 'data': None})


# ═══════════════════════════════════════════
#  系统 / 目录浏览
# ═══════════════════════════════════════════

@app.get('/api/ping')
def ping():
    """超轻量探活：启动器用它判断服务是否已运行（不碰 CLI，毫秒级）"""
    return {'app': 'AutoCoverMaster', 'ok': True}


@app.get('/api/system')
def system_info():
    from app.core.download import libtorrent_available
    pk_status = _cached_pikpak_status()
    return {
        'ffmpeg': cover.get_ffmpeg_path(),
        'libtorrent': libtorrent_available(),
        'pikpak': {
            'cli': pikpak.available(),
            'logged_in': bool(pk_status),
            'name': (pk_status or {}).get('name'),
            'vip': pikpak.is_vip(pk_status) if pk_status else False,
            'vip_type': ((pk_status or {}).get('vip') or {}).get('type'),
            'expire': ((pk_status or {}).get('vip') or {}).get('expire_time', '')[:10],
            'storage_used': ((pk_status or {}).get('storage') or {}).get('used'),
            'storage_total': ((pk_status or {}).get('storage') or {}).get('total'),
        },
        'platform': sys.platform,
        'settings': load_settings(),
        'jobs': jobs.manager.list(),
    }


@app.post('/api/mkdir')
def make_dir(req: MkdirRequest):
    """在指定目录下新建子文件夹"""
    name = (req.name or '').strip().strip('\\/')
    if not name or name in ('.', '..') or any(c in name for c in '\\/:*?"<>|'):
        raise HTTPException(400, '文件夹名不合法')

    parent = Path(req.parent).expanduser() if req.parent else Path.home()
    if not parent.is_dir():
        raise HTTPException(404, f'父目录不存在: {parent}')

    target = parent / name
    try:
        target.mkdir(exist_ok=False)
    except FileExistsError:
        raise HTTPException(409, '同名文件夹已存在')
    except OSError as e:
        raise HTTPException(500, f'创建失败: {e}')

    return {'path': str(target)}


@app.get('/api/browse')
def browse(path: str = ''):
    """列出目录（Windows 下 path 为空时返回盘符列表）"""
    if not path:
        if sys.platform == 'win32':
            drives = []
            for letter in 'CDEFGHIJKLMNOPQRSTUVWXYZAB':
                root = f'{letter}:\\'
                if os.path.exists(root):
                    drives.append({'name': root, 'path': root})
            return {'path': '', 'parent': None,
                    'dirs': drives, 'files': [], 'fanhaos': [],
                    'download_dir': load_settings().get('download_dir')}
        path = str(Path.home())

    target = Path(path).expanduser()
    if not target.is_dir():
        raise HTTPException(404, f'目录不存在: {path}')

    dirs, files = [], []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith('.'):
                continue
            try:
                if entry.is_dir():
                    dirs.append({'name': entry.name, 'path': str(entry)})
                elif entry.suffix.lower() in VIDEO_EXTS:
                    files.append({
                        'name': entry.name,
                        'path': str(entry),
                        'size_gb': round(entry.stat().st_size / 1024 ** 3, 2),
                        'fanhao': extract_fanhao(entry.name) or '',
                    })
                    files[-1]['fanhao'] = files[-1]['fanhao'] or ''
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(403, f'无权限访问: {path}')

    parent = str(target.parent) if target.parent != target else None
    return {
        'path': str(target),
        'parent': parent,
        'dirs': dirs,
        'files': files,
        'video_count': len(files),
    }


@app.post('/api/scan')
def scan_folder(payload: dict):
    folder = (payload or {}).get('folder', '').strip()
    if not folder or not os.path.isdir(folder):
        raise HTTPException(400, '目录不存在')
    videos = scan_videos(folder)
    return {
        'count': len(videos),
        'videos': [
            {
                'name': os.path.basename(path),
                'fanhao': fanhao,
                'size_gb': round(os.path.getsize(path) / 1024 ** 3, 2),
            }
            for path, fanhao in videos
        ],
    }


# ═══════════════════════════════════════════
#  封面处理
# ═══════════════════════════════════════════

@app.post('/api/cover')
def start_cover(req: CoverRequest):
    if not os.path.isdir(req.folder):
        raise HTTPException(400, f'目录不存在: {req.folder}')

    # 同一目录不允许重复跑（会互相覆盖同一个文件）
    norm = os.path.normcase(os.path.abspath(req.folder))
    running = jobs.manager.find_running(
        'cover',
        lambda j: os.path.normcase(os.path.abspath(j.folder)) == norm,
    )
    if running is not None:
        raise HTTPException(
            409, f'该目录已有封面任务在进行中（{running.id}），请等它结束或取消')

    save_settings({'cover_dir': req.folder})

    job = jobs.CoverJob(
        folder=req.folder,
        max_workers=req.max_workers,
        convert_mkv=req.convert_mkv,
        auto_rename=req.auto_rename,
        skip_existing=req.skip_existing,
        only_names=req.only_names,
    )
    jobs.manager.submit(job)
    return {'job_id': job.id}


# ═══════════════════════════════════════════
#  下载
# ═══════════════════════════════════════════

@app.post('/api/resolve')
def resolve_fanhao(req: ResolveRequest):
    """预览：只搜索不下载，返回最优磁力与所有候选"""
    result = jav8.resolve(
        req.fanhao, req.prefer_uncensored, req.infer_resolution)
    return result


@app.post('/api/download')
def start_download(req: DownloadRequest):
    fanhaos = [f.strip() for f in req.fanhaos if f and f.strip()]
    if not fanhaos:
        raise HTTPException(400, '番号列表为空')
    if not req.download_dir.strip():
        raise HTTPException(400, '请指定下载目录')

    # 追加到已有任务
    if req.append_to:
        target = jobs.manager.get(req.append_to)
        if target is None:
            raise HTTPException(404, '目标任务不存在')
        if target.kind != 'download':
            raise HTTPException(400, '目标任务不是下载任务')
        if target.finished:
            raise HTTPException(409, '目标任务已结束，请新建任务')
        added = target.append(fanhaos)
        return {'job_id': target.id, 'appended': added, 'created': False}

    # 记住用户指定的下载目录（下次打开自动带出）
    save_settings({'download_dir': req.download_dir.strip()})

    job = jobs.DownloadJob(
        fanhaos=fanhaos,
        download_dir=req.download_dir.strip(),
        max_workers=req.max_workers,
        auto_cover=req.auto_cover,
        prefer_uncensored=req.prefer_uncensored,
        infer_resolution=req.infer_resolution,
        stall_timeout=req.stall_minutes * 60,
        engine=req.engine,
        pikpak_dir=req.pikpak_dir or (load_settings().get('pikpak_dir') or 'av'),
        skip_existing=req.skip_existing,
    )
    jobs.manager.submit(job)
    return {'job_id': job.id, 'appended': fanhaos, 'created': True}


# ═══════════════════════════════════════════
#  任务
# ═══════════════════════════════════════════

@app.get('/api/jobs')
def list_jobs():
    return {'jobs': jobs.manager.list()}


@app.get('/api/jobs/running')
def running_jobs():
    """当前运行中的任务（前端据此决定是"新建"还是"追加"）"""
    return {
        'download': [j.id for j in _all() if j.kind == 'download' and not j.finished],
        'cover': [j.id for j in _all() if j.kind == 'cover' and not j.finished],
    }


def _all():
    with jobs.manager._lock:
        return [jobs.manager._jobs[i] for i in jobs.manager._order
                if i in jobs.manager._jobs]


@app.get('/api/jobs/{job_id}')
def get_job(job_id: str, log_from: int = 0):
    job = jobs.manager.get(job_id)
    if job is None:
        raise HTTPException(404, '任务不存在')
    return job.snapshot(log_from)


@app.post('/api/jobs/{job_id}/cancel')
def cancel_job(job_id: str):
    job = jobs.manager.get(job_id)
    if job is None:
        raise HTTPException(404, '任务不存在')
    job.cancel()
    return {'ok': True}


# ═══════════════════════════════════════════
#  PikPak 账号
# ═══════════════════════════════════════════

@app.get('/api/pikpak/status')
def pikpak_status():
    if not pikpak.available():
        return {'cli': False, 'logged_in': False, 'hint': 'pikpak CLI 未安装'}
    _invalidate_pikpak_cache()
    st = pikpak.auth_status()
    if not st:
        return {'cli': True, 'logged_in': False}
    vip = st.get('vip') or {}
    storage = st.get('storage') or {}
    return {
        'cli': True,
        'logged_in': True,
        'name': st.get('name'),
        'email': st.get('email'),
        'vip': vip.get('type'),
        'vip_ok': vip.get('status') == 'ok',
        'expire': vip.get('expire_time', ''),
        'storage_used': storage.get('used'),
        'storage_total': storage.get('total'),
    }


class PikpakLoginRequest(BaseModel):
    method: str = 'device'          # device | browser
    continue_token: str | None = None


@app.post('/api/pikpak/login')
def pikpak_login(req: PikpakLoginRequest):
    """发起登录；返回设备码 + 可直接点开的完整激活链接"""
    try:
        data = pikpak.start_login(req.method)
    except pikpak.AuthError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f'发起登录失败: {e}')

    # 只回传必要字段（device_code 用于轮询）
    return {
        'flow': data.get('flow', 'device'),
        'device_code': data.get('device_code'),
        'user_code': data.get('user_code'),
        'verification_uri': data.get('verification_uri'),
        'activate_url': data.get('activate_url'),
        'expires_in': data.get('expires_in', 300),
        'interval': data.get('interval', 2),
    }


@app.post('/api/pikpak/login/poll')
def pikpak_login_poll(req: PikpakLoginRequest):
    """轮询一次设备码状态"""
    if not req.continue_token:
        raise HTTPException(400, '缺少 device_code')
    data = pikpak.poll_login(req.continue_token)
    _invalidate_pikpak_cache()
    return data


@app.post('/api/pikpak/organize')
def pikpak_organize(payload: dict | None = None):
    """整理云端落地目录：拍平子文件夹 + 清广告 + 删空/广告文件夹

    payload: {"dir": "av", "dry_run": false}
    """
    payload = payload or {}
    name = (payload.get('dir') or load_settings().get('pikpak_dir') or 'av').strip()
    dry = bool(payload.get('dry_run'))

    if not pikpak.available():
        raise HTTPException(400, 'pikpak CLI 未安装')

    parent = pikpak.resolve_parent(name, log_emit=None)
    if parent is None:
        raise HTTPException(404, f'云端文件夹不存在: {name}')

    logs = []
    try:
        stat = pikpak.organize_folder(parent, log_emit=logs.append, dry_run=dry)
    except pikpak.AuthError as e:
        raise HTTPException(401, str(e))
    except Exception as e:
        raise HTTPException(500, f'整理失败: {e}')

    return {'dir': name, 'dry_run': dry, 'stat': stat, 'logs': logs}


@app.get('/api/magnet-memory')
def magnet_memory_stats():
    """失效磁力记录统计"""
    return magnet_memory.stats()


@app.post('/api/magnet-memory/clear')
def magnet_memory_clear():
    """清空失效磁力记录（下次会把所有候选都重试一遍）"""
    magnet_memory.clear()
    return {'ok': True}


@app.post('/api/pikpak/logout')
def pikpak_logout():
    ok, msg = pikpak.run(['auth', 'logout'], timeout=30)
    _invalidate_pikpak_cache()
    if not ok:
        raise HTTPException(400, str(msg)[:200])
    return {'ok': True}


# ═══════════════════════════════════════════
#  设置
# ═══════════════════════════════════════════

@app.get('/api/settings')
def get_settings():
    return load_settings()


@app.post('/api/settings')
def set_settings(req: SettingsRequest):
    data = {}
    if req.download_dir is not None:
        data['download_dir'] = req.download_dir
    if req.cover_dir is not None:
        data['cover_dir'] = req.cover_dir
    if req.pikpak_dir is not None:
        data['pikpak_dir'] = req.pikpak_dir
        pikpak._folder_cache.clear()
    if req.prefs is not None:
        data['prefs'] = {**(load_settings().get('prefs') or {}), **req.prefs}
    return save_settings(data)


# ═══════════════════════════════════════════
#  静态前端
# ═══════════════════════════════════════════

if STATIC_DIR.is_dir():
    app.mount('/static', StaticFiles(directory=str(STATIC_DIR)), name='static')


@app.get('/')
def index():
    index_file = STATIC_DIR / 'index.html'
    if not index_file.is_file():
        return JSONResponse({'error': '前端文件缺失'}, status_code=500)
    return FileResponse(str(index_file))


# ═══════════════════════════════════════════
#  启动
# ═══════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description='AutoCoverMaster 网页版')
    parser.add_argument('--host', default='127.0.0.1',
                        help='监听地址（局域网访问用 0.0.0.0）')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--no-browser', action='store_true',
                        help='启动后不自动打开浏览器')
    parser.add_argument('--token', default='',
                        help='API 访问令牌（也可用环境变量 ACM_TOKEN）；'
                             '公网暴露时务必设置')
    args = parser.parse_args()

    global API_TOKEN
    if args.token:
        API_TOKEN = args.token

    setup_logger()
    logger.info(f'AutoCoverMaster Web 启动: http://{args.host}:{args.port}')
    if API_TOKEN:
        logger.info('API 鉴权已启用（需要携带 token）')
    elif args.host in ('0.0.0.0', '::'):
        logger.warning('⚠️ 正在监听公网地址但未设置 token，建议 --token 或 ACM_TOKEN')

    # 预热 aria2c（后台，不阻塞启动）
    import threading
    threading.Thread(
        target=lambda: ensure_aria2c(lambda m: logger.info(m)),
        daemon=True,
    ).start()

    if not args.no_browser:
        threading.Timer(
            1.2, lambda: webbrowser.open(f'http://127.0.0.1:{args.port}')
        ).start()

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level='info')


if __name__ == '__main__':
    main()
