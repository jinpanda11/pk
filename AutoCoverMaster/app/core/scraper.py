import os
import logging

import requests
from bs4 import BeautifulSoup

from app.utils.patterns import JAV8_BASE_URL, JAV8_SEARCH_URL, JAV8_HEADERS

logger = logging.getLogger('AutoCoverMaster')

# 会话复用，减少连接开销
_session = requests.Session()
_session.headers.update(JAV8_HEADERS)
# 防盗链：下载封面时模拟从 jav8.pro 访问
_session.headers.update({'Referer': f'{JAV8_BASE_URL}/'})


def _search_video(fanhao):
    """
    搜索番号，返回 (视频详情页URL, 搜索结果封面URL)
    找不到返回 None
    """
    try:
        resp = _session.get(
            JAV8_SEARCH_URL,
            params={'type': 'id', 'q': fanhao},
            timeout=15,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f'搜索 {fanhao} 失败: {e}')
        return None, None

    soup = BeautifulSoup(resp.text, 'html.parser')
    link = soup.select_one('a.work')
    if link is None:
        logger.warning(f'搜索 {fanhao} 未找到结果')
        return None, None

    # 详情页 URL
    href = link.get('href')
    video_url = None
    if href:
        video_url = href if href.startswith('http') else f'{JAV8_BASE_URL}{href}'

    # 搜索结果页的封面图（兜底用）
    cover_url = None
    img = link.find('img')
    if img:
        cover_url = img.get('src') or img.get('data-src')

    logger.info(f'搜索 {fanhao} → {video_url}')
    return video_url, cover_url


def _parse_cover_url(soup):
    """从详情页解析封面大图 URL"""
    # 策略1：寻找页面主封面图 (work/l/ 大图)
    for img in soup.find_all('img'):
        src = img.get('src', '')
        if '/work/l/' in src:
            return src

    # 策略2：screenshot 大图列表第一张
    for img in soup.find_all('img'):
        src = img.get('src', '')
        if '/image/l/' in src:
            return src

    # 策略3：任意带 work 的实图（排除 base64 占位图）
    for img in soup.find_all('img'):
        src = img.get('src', '')
        if 'work' in src.lower() and not src.startswith('data:'):
            return src

    return None


def _get_detail_page(video_url):
    """访问视频详情页，返回封面图片 URL"""
    try:
        resp = _session.get(video_url, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f'访问详情页失败 {video_url}: {e}')
        return None

    soup = BeautifulSoup(resp.text, 'html.parser')
    cover_url = _parse_cover_url(soup)

    if cover_url:
        logger.info(f'详情页封面: {cover_url}')
    else:
        logger.debug(f'详情页未找到封面图片: {video_url}')

    return cover_url


def _convert_webp_to_jpeg(raw_bytes, save_path):
    """将 WebP 格式图片转为 JPEG，存入 save_path（去除扩展名 .jpg）"""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(raw_bytes)).convert('RGB')
        out_path = os.path.splitext(save_path)[0] + '.jpg'
        img.save(out_path, 'JPEG', quality=95)
        logger.info(f'WebP 已转为 JPEG: {out_path}')
        return out_path
    except ImportError:
        logger.warning('Pillow 未安装，无法转换 WebP，尝试用 FFmpeg')
        import subprocess
        tmp_webp = save_path + '.webp'
        with open(tmp_webp, 'wb') as f:
            f.write(raw_bytes)
        out_path = os.path.splitext(save_path)[0] + '.jpg'
        proc = subprocess.run(
            ['ffmpeg', '-i', tmp_webp, out_path, '-y'],
            capture_output=True, timeout=30,
        )
        os.remove(tmp_webp)
        if proc.returncode == 0:
            logger.info(f'FFmpeg WebP->JPEG: {out_path}')
            return out_path
        logger.error(f'WebP 转换失败: {proc.stderr.decode(errors="replace")}')
        return None
    except Exception as e:
        logger.error(f'WebP 转换失败: {e}')
        return None


def _download_cover(cover_url, save_path):
    """下载封面图片到本地，WebP 格式自动转为 JPEG"""
    try:
        resp = _session.get(cover_url, timeout=30)
        resp.raise_for_status()
        raw = resp.content

        # 检测 WebP：文件头为 RIFF....WEBP
        is_webp = raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'

        if is_webp:
            logger.info(f'检测到 WebP 格式，正在转换...')
            out_path = _convert_webp_to_jpeg(raw, save_path)
            return out_path

        with open(save_path, 'wb') as f:
            f.write(raw)
        logger.info(f'封面已下载: {save_path} ({len(raw)} bytes)')
        return save_path
    except requests.RequestException as e:
        logger.error(f'下载封面失败 {cover_url}: {e}')
        return False


def fetch_cover(fanhao, save_dir):
    """
    完整流程：搜索 → 详情页大图 / 搜索结果兜底图 → 下载
    返回封面图片路径，失败返回 None
    """
    os.makedirs(save_dir, exist_ok=True)
    save_path = os.path.join(save_dir, f'{fanhao}.jpg')

    # 如果封面已存在，直接返回
    if os.path.isfile(save_path):
        logger.info(f'封面已存在，跳过下载: {save_path}')
        return save_path

    # 步骤1: 搜索，获取视频链接 + 搜索结果封面
    video_url, search_cover = _search_video(fanhao)
    if not video_url:
        logger.error(f'未找到 {fanhao} 的相关信息')
        return None

    # 步骤2: 优先尝试详情页大图
    cover_url = _get_detail_page(video_url)
    if not cover_url:
        # 兜底：用搜索结果的封面
        if search_cover:
            logger.info(f'详情页无大图，改用搜索结果封面: {search_cover}')
            cover_url = search_cover
        else:
            logger.error(f'无法获取 {fanhao} 的封面 URL')
            return None

    # 步骤3: 下载封面
    if _download_cover(cover_url, save_path):
        return save_path
    return None
