"""封面处理核心逻辑（无 Qt 依赖）

桌面版（app/ui）和网页版（web/）共用这一份实现：
  - 定位 / 下载 FFmpeg
  - 检测视频是否已有封面
  - 下载封面并用 ffmpeg 零重编码植入（MKV 自动降级转 MP4）
"""
import io
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import zipfile

import requests

from app.core.scraper import fetch_cover
from app.utils.patterns import JAV8_HEADERS

logger = logging.getLogger('AutoCoverMaster')

FFMPEG_DIR_NAME = 'ffmpeg_bin'
FFMPEG_DOWNLOAD_URL = (
    'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
)
# Linux/macOS 静态构建（免安装，解压即用）
FFMPEG_LINUX_URL = (
    'https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz'
)

IS_WIN = sys.platform == 'win32'
_EXE = '.exe' if IS_WIN else ''


# ═══════════════════════════════════════════
#  路径 / FFmpeg
# ═══════════════════════════════════════════

def get_app_dir():
    """程序所在目录（兼容 PyInstaller 打包后的 exe）"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_temp_dir():
    """PyInstaller 打包后的临时数据目录（_MEIPASS）"""
    if getattr(sys, '_MEIPASS', None):
        return sys._MEIPASS
    return get_app_dir()


def get_ffmpeg_path():
    """检查 FFmpeg 是否可用，返回可执行路径或 None

    优先级：打包目录 → exe/项目同目录 → 系统 PATH
    """
    bundled = os.path.join(get_temp_dir(), FFMPEG_DIR_NAME, f'ffmpeg{_EXE}')
    if os.path.isfile(bundled):
        return bundled

    local_path = os.path.join(get_app_dir(), FFMPEG_DIR_NAME, f'ffmpeg{_EXE}')
    if os.path.isfile(local_path):
        return local_path

    return shutil.which('ffmpeg')


def _download_ffmpeg_linux(log_emit):
    """Linux/macOS：下载官方静态构建 tar.xz，提取 ffmpeg + ffprobe"""
    import tarfile
    target_dir = os.path.join(get_app_dir(), FFMPEG_DIR_NAME)
    os.makedirs(target_dir, exist_ok=True)

    log_emit('正在下载 FFmpeg（Linux 静态版，约 40MB，请稍候...）')
    logger.info(f'下载 FFmpeg: {FFMPEG_LINUX_URL}')
    try:
        resp = requests.get(FFMPEG_LINUX_URL, headers=JAV8_HEADERS,
                            timeout=180, stream=True)
        resp.raise_for_status()
        with tempfile.NamedTemporaryFile(suffix='.tar.xz', delete=False) as tmp:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    tmp.write(chunk)
            tmp_path = tmp.name

        log_emit('正在解压...')
        with tarfile.open(tmp_path) as tf:
            prefix = next((n.split('/')[0] for n in tf.getnames()
                           if '/bin/ffmpeg' in '/' + n), None)
            if not prefix:
                raise ValueError('压缩包结构异常，未找到 bin/ffmpeg')
            for member in tf.getmembers():
                name = member.name.split('/', 1)[-1]
                if name in ('bin/ffmpeg', 'bin/ffprobe') and member.isfile():
                    dest = os.path.join(target_dir, os.path.basename(name))
                    src = tf.extractfile(member)
                    with open(dest, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                    os.chmod(dest, 0o755)
        os.unlink(tmp_path)

        ffmpeg_path = os.path.join(target_dir, 'ffmpeg')
        if os.path.isfile(ffmpeg_path):
            logger.info(f'FFmpeg 已安装: {ffmpeg_path}')
            log_emit('FFmpeg 安装完成 ✅')
            return ffmpeg_path
    except Exception as e:
        logger.error(f'Linux FFmpeg 下载安装失败: {e}')
        log_emit(f'安装失败: {e}')
    return None


def download_and_extract_ffmpeg(log_emit):
    """下载并解压 FFmpeg 到本地目录，返回可执行文件路径"""
    if not IS_WIN:
        return _download_ffmpeg_linux(log_emit)

    target_dir = os.path.join(get_app_dir(), FFMPEG_DIR_NAME)
    os.makedirs(target_dir, exist_ok=True)

    log_emit('正在下载 FFmpeg（约 50MB，请稍候...）')
    logger.info(f'下载 FFmpeg: {FFMPEG_DOWNLOAD_URL}')

    try:
        resp = requests.get(
            FFMPEG_DOWNLOAD_URL, headers=JAV8_HEADERS, timeout=120, stream=True)
        resp.raise_for_status()

        total_size = int(resp.headers.get('content-length', 0))
        downloaded = 0
        buffer = io.BytesIO()

        for chunk in resp.iter_content(chunk_size=8192):
            if not chunk:
                continue
            buffer.write(chunk)
            downloaded += len(chunk)
            if total_size > 0 and downloaded % (8192 * 100) == 0:
                log_emit(f'下载中... {int(downloaded / total_size * 100)}%')

        log_emit('正在解压...')
        buffer.seek(0)

        with zipfile.ZipFile(buffer) as zf:
            target = next(
                (n for n in zf.namelist()
                 if n.endswith('ffmpeg.exe') and 'bin' in n), None)
            if not target:
                logger.error('ZIP 中未找到 ffmpeg.exe')
                return None
            with zf.open(target) as src, \
                    open(os.path.join(target_dir, 'ffmpeg.exe'), 'wb') as dst:
                shutil.copyfileobj(src, dst)

        ffmpeg_path = os.path.join(target_dir, 'ffmpeg.exe')
        if os.path.isfile(ffmpeg_path):
            logger.info(f'FFmpeg 已安装: {ffmpeg_path}')
            log_emit('FFmpeg 安装完成 ✅')
            return ffmpeg_path

    except requests.RequestException as e:
        logger.error(f'下载 FFmpeg 失败: {e}')
        log_emit(f'下载失败: {e}')
    except zipfile.BadZipFile:
        logger.error('FFmpeg ZIP 文件损坏')
        log_emit('解压失败: ZIP 文件损坏')
    except OSError as e:
        logger.error(f'写入 FFmpeg 失败: {e}')
        log_emit(f'写入失败: {e}')

    return None


def ensure_ffmpeg(log_emit=None):
    """确保 FFmpeg 可用（缺失时自动下载）"""
    path = get_ffmpeg_path()
    if path:
        logger.info(f'检测到 FFmpeg: {path}')
        return path

    if log_emit:
        log_emit('未找到 FFmpeg，正在自动下载...')
    path = download_and_extract_ffmpeg(log_emit or (lambda _m: None))
    if not path and log_emit:
        log_emit('FFmpeg 下载失败，请手动安装后重试')
    return path


# ═══════════════════════════════════════════
#  封面检测
# ═══════════════════════════════════════════

def has_attached_pic(filepath, ffmpeg_path):
    """检测视频是否已有内嵌封面

    返回: True=已有封面, False=无封面, None=检测失败
    """
    try:
        ffprobe_path = os.path.join(
            get_temp_dir(), FFMPEG_DIR_NAME, f'ffprobe{_EXE}')
        if not os.path.isfile(ffprobe_path):
            ffprobe_path = shutil.which('ffprobe')

        if ffprobe_path:
            result = subprocess.run(
                [ffprobe_path, '-v', 'quiet', '-show_streams',
                 '-select_streams', 'v:0', '-of', 'json', filepath],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15,
            )
            if result.returncode == 0:
                return 'attached_pic' in result.stdout
            return False

        # 兜底：ffmpeg -i 只读头（不解码整条流）
        result = subprocess.run(
            [ffmpeg_path, '-hide_banner', '-i', filepath],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=15, input='q',
        )
        output = result.stdout + result.stderr
        return 'attached pic' in output or 'attached_pic' in output

    except Exception:
        return None


def check_cover_present(filepath, ffmpeg_path):
    """快速检测文件是否已成功植入封面（只读头）"""
    try:
        proc = subprocess.run(
            [ffmpeg_path, '-hide_banner', '-i', filepath],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30,
        )
        output = proc.stdout + proc.stderr
        return 'attached pic' in output or 'attached_pic' in output
    except Exception:
        return False


# ═══════════════════════════════════════════
#  单文件处理
# ═══════════════════════════════════════════

def process_single(filepath, fanhao, temp_dir, ffmpeg_path, convert_mkv=False):
    """下载封面 → 植入视频 → 覆盖原文件

    MKV 在 convert_mkv=True 或原格式验证失败时，自动零重编码转 MP4。
    """
    result = {'filepath': filepath, 'fanhao': fanhao, 'success': False, 'error': ''}

    try:
        # 1. 下载封面
        cover_path = fetch_cover(fanhao, temp_dir)
        if not cover_path:
            result['error'] = f'[{fanhao}] 获取封面失败'
            logger.warning(result['error'])
            return result

        _, ext = os.path.splitext(filepath)
        is_mkv = ext.lower() == '.mkv'
        file_size_gb = os.path.getsize(filepath) / 1024 ** 3
        cmd_timeout = max(300, int(file_size_gb * 30) + 60)

        need_mp4_fallback = False

        if is_mkv and convert_mkv:
            need_mp4_fallback = True
        else:
            # 2. 在原格式上植入封面
            out_path = filepath + '.tmp_cover' + ext

            cmd = [
                ffmpeg_path,
                '-i', filepath,
                '-i', cover_path,
                '-map', '0:v:0',   # 只映射第一个视频流（避免旧封面堆积）
                '-map', '0:a?',   # 音频可选（部分素材无音轨）     # 音频
                '-map', '0:s?',    # 字幕（可选）
                '-map', '1:v:0',   # 新封面
                '-c', 'copy',
                '-disposition:v:1', 'attached_pic',
                '-y',
                out_path,
            ]

            logger.info(f'[{fanhao}] 正在植入封面（{file_size_gb:.1f}GB）...')
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8',
                errors='replace', timeout=cmd_timeout)

            if proc.returncode != 0:
                err_msg = proc.stderr.strip() or '未知错误'
                if os.path.isfile(out_path):
                    os.remove(out_path)
                result['error'] = f'[{fanhao}] FFmpeg 失败: {err_msg}'
                logger.error(result['error'])
                return result

            # 3. 验证封面是否真的植入成功
            if check_cover_present(out_path, ffmpeg_path):
                os.replace(out_path, filepath)
                result['success'] = True
                logger.info(f'[{fanhao}] 封面植入完成 ✅')
                return result

            logger.warning(f'[{fanhao}] 封面验证未通过，降级为 MP4 转换')
            if os.path.isfile(out_path):
                os.remove(out_path)
            if not is_mkv:
                result['error'] = f'[{fanhao}] 封面植入验证失败'
                logger.error(result['error'])
                return result
            need_mp4_fallback = True

        # 4. MKV → MP4 降级路径（零重编码，只换容器）
        if need_mp4_fallback and is_mkv:
            mp4_out = os.path.splitext(filepath)[0] + '.mp4'

            cmd = [
                ffmpeg_path,
                '-i', filepath,
                '-i', cover_path,
                '-map', '0:v:0',
                '-map', '0:a?',   # 音频可选（部分素材无音轨）
                '-map', '0:s?',
                '-map', '1:v:0',
                '-c', 'copy',
                '-disposition:v:1', 'attached_pic',
                '-movflags', '+faststart',
                '-y',
                mp4_out,
            ]

            logger.info(f'[{fanhao}] MKV → MP4 转换中（{file_size_gb:.1f}GB，零重编码）...')
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8',
                errors='replace', timeout=cmd_timeout)

            if proc.returncode != 0:
                err_msg = proc.stderr.strip() or '未知错误'
                if os.path.isfile(mp4_out):
                    os.remove(mp4_out)
                result['error'] = f'[{fanhao}] MKV→MP4 转换失败: {err_msg}'
                logger.error(result['error'])
                return result

            if check_cover_present(mp4_out, ffmpeg_path):
                os.remove(filepath)
                result['filepath'] = mp4_out
                result['success'] = True
                logger.info(f'[{fanhao}] MKV → MP4 + 封面完成 ✅')
            else:
                result['error'] = f'[{fanhao}] MP4 转换后封面仍验证失败'
                logger.error(result['error'])

    except subprocess.TimeoutExpired:
        result['error'] = f'[{fanhao}] FFmpeg 超时'
        logger.error(result['error'])
    except OSError as e:
        result['error'] = f'[{fanhao}] 文件操作失败: {e}'
        logger.error(result['error'])
    except Exception as e:
        result['error'] = f'[{fanhao}] 未知错误: {e}'
        logger.error(result['error'])
        logger.debug(traceback.format_exc())

    return result


# ── 兼容旧调用名（桌面版 download_worker 曾用下划线私有名） ──
_get_app_dir = get_app_dir
_get_temp_dir = get_temp_dir
_get_ffmpeg_path = get_ffmpeg_path
_has_attached_pic = has_attached_pic
_check_cover_present = check_cover_present
_process_single = process_single
