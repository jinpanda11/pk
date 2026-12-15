"""jav8.pro 数据源

流程：番号 → 搜索作品 → 进入详情页 → 提取磁力链接 → 按优先级评分择优

详情页结构（2024 版）：
    <div class="magnets">
      <div class="magnet">
        <div class="magnet-title">
          <span class="magnet-size tag is-dark">8.49GB</span>
          <a href="magnet:?xt=urn:btih:...&dn=URE-097-LTX" id="magnet-xxxx">URE-097-LTX</a>
        </div>
        ...
"""
import logging
import re
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

from app.utils.patterns import JAV8_BASE_URL, JAV8_SEARCH_URL, JAV8_HEADERS
from app.core.scanner import extract_fanhao

logger = logging.getLogger('AutoCoverMaster')

# ── 会话复用 ──
_session = requests.Session()
_session.headers.update(JAV8_HEADERS)
_session.headers.update({'Referer': f'{JAV8_BASE_URL}/'})

# ── 分辨率关键词（分数越高越优先） ──
RES_PATTERNS = [
    (90, re.compile(r'4K|2160P|2160', re.I)),
    (70, re.compile(r'2K|1440P|1440', re.I)),
    (50, re.compile(r'1080P|FULL\s*HD|FHD', re.I)),
    (30, re.compile(r'720P|HD', re.I)),
]

# 无码关键词
UNCENSORED_KEYWORDS = re.compile(
    r'\b(UC|UNCENSORED|UNCUT|DECENSORED|無修正|無碼)\b',
    re.I,
)
# 单独的 U 后缀（U 后接非字母或结尾）
U_SUFFIX = re.compile(r'(?<![A-Za-z0-9])U(?=$|[^A-Za-z])', re.I)

_SIZE_UNITS = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4}
_SIZE_RE = re.compile(r'([\d.]+)\s*(TB|GB|MB|KB|B)', re.I)
_BTIH_RE = re.compile(r'btih:([0-9a-z]{32,40})', re.I)


# ═══════════════════════════════════════════
#  评分系统
# ═══════════════════════════════════════════

def parse_video_info(text):
    """从标题/磁力名中提取分辨率和有码/无码信息

    返回: {'resolution': int(分值), 'uncensored': bool, 'resolution_label': str}
    """
    info = {'resolution': 0, 'uncensored': False, 'resolution_label': '未知'}
    if not text:
        return info

    upper = text.upper()

    for score, pattern in RES_PATTERNS:
        m = pattern.search(upper)
        if m:
            info['resolution'] = score
            info['resolution_label'] = m.group(0).upper()
            break

    if UNCENSORED_KEYWORDS.search(upper) or U_SUFFIX.search(upper):
        info['uncensored'] = True

    return info


def score_video(info):
    """按用户优先级评分

    4K 无码 600 / 4K 有码 500 / 2K 有码 400 / 2K 无码 300
    1080P 有码 200 / 1080P 无码 100 / 720P 有码 80 / 720P 无码 50
    """
    res, uc = info['resolution'], info['uncensored']

    if res >= 90:
        return 600 if uc else 500
    if res >= 70:
        return 300 if uc else 400
    if res >= 50:
        return 100 if uc else 200
    if res >= 30:
        return 50 if uc else 80
    return 10


def parse_size(text):
    """'8.49GB' → 字节数；无法解析返回 0"""
    m = _SIZE_RE.search(text or '')
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _SIZE_UNITS[m.group(2).upper()])
    except (ValueError, KeyError):
        return 0


# 名字里没写分辨率时，按体积推断（阈值 GB, 分级, 标签）
SIZE_RES_STEPS = [
    (20, 90, '≈4K'),
    (8, 70, '≈2K'),
    (3, 50, '≈1080P'),
    (1, 30, '≈720P'),
]


def infer_resolution_from_size(size_bytes):
    """按文件体积推断分辨率，返回 (分级, 标签)；无法判断返回 (0, '未知')"""
    if size_bytes <= 0:
        return 0, '未知'
    gb = size_bytes / 1024 ** 3
    for threshold, score, label in SIZE_RES_STEPS:
        if gb >= threshold:
            return score, label
    return 0, '未知'


def _norm_fanhao(fanhao):
    """归一化番号用于比较（去掉横杠/空格，转大写）"""
    return re.sub(r'[^A-Z0-9]', '', (fanhao or '').upper())


# ═══════════════════════════════════════════
#  搜索
# ═══════════════════════════════════════════

def search_works(fanhao, timeout=15):
    """在 jav8.pro 搜索番号，返回 [{'title', 'url', 'cover_url'}, ...]"""
    try:
        resp = _session.get(
            JAV8_SEARCH_URL,
            params={'type': 'id', 'q': fanhao},
            timeout=timeout,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f'[{fanhao}] 搜索失败: {e}')
        return []

    soup = BeautifulSoup(resp.text, 'html.parser')
    works = []
    seen = set()

    for link in soup.select('a.work'):
        href = link.get('href')
        if not href or href in seen:
            continue
        seen.add(href)

        url = href if href.startswith('http') else f'{JAV8_BASE_URL}{href}'

        img = link.find('img')
        title = ''
        if img:
            title = img.get('alt') or img.get('title') or ''
        if not title:
            title = link.get_text(' ', strip=True)

        works.append({
            'title': title,
            'url': url,
            'cover_url': (img.get('src') or img.get('data-src')) if img else None,
        })

    logger.info(f'[{fanhao}] 搜索结果 {len(works)} 条')
    return works


def pick_work(fanhao, works):
    """从搜索结果中挑出番号匹配的作品（不匹配则取第一条）"""
    if not works:
        return None

    target = _norm_fanhao(fanhao)
    for work in works:
        found = extract_fanhao(work['title'])
        if found and _norm_fanhao(found) == target:
            return work

    return works[0]


# ═══════════════════════════════════════════
#  磁力链接提取
# ═══════════════════════════════════════════

def extract_magnets(detail_url, timeout=20):
    """从作品详情页提取所有磁力链接

    返回: [{'link', 'name', 'size_text', 'size_bytes'}, ...]
    """
    try:
        resp = _session.get(detail_url, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f'访问详情页失败 {detail_url}: {e}')
        return []

    soup = BeautifulSoup(resp.text, 'html.parser')
    magnets = []
    seen = set()

    for a in soup.find_all('a', href=re.compile(r'^magnet:', re.I)):
        link = a['href'].strip()

        # 按 infohash 去重
        m = _BTIH_RE.search(link)
        key = m.group(1).lower() if m else link
        if key in seen:
            continue
        seen.add(key)

        name = a.get_text(' ', strip=True) or unquote(
            (re.search(r'[?&]dn=([^&]*)', link) or [None, ''])[1]
        )

        # 体积：优先取同级 span.magnet-size
        size_text = ''
        block = a.find_parent('div', class_='magnet') or a.parent
        if block is not None:
            size_tag = block.find(class_='magnet-size')
            if size_tag is not None:
                size_text = size_tag.get_text(strip=True)

        # 兜底：magnet 的 xl 参数（字节）
        if not size_text:
            xl = re.search(r'[?&]xl=(\d+)', link)
            if xl:
                size_text = f'{int(xl.group(1)) / 1024 ** 3:.2f}GB'

        magnets.append({
            'link': link,
            'infohash': (m.group(1).lower() if m else ''),
            'name': name or '未知',
            'size_text': size_text or '未知',
            'size_bytes': parse_size(size_text),
        })

    logger.info(f'详情页提取到 {len(magnets)} 个磁力链接')
    return magnets


def rank_magnets(fanhao, magnets, prefer_uncensored=False,
                 infer_resolution=True):
    """给磁力链接打分排序

    infer_resolution=False 时完全按原软件规则：
    只看名字里的 4K/2K/1080P/720P 标记，不按体积猜测。
    """
    target = _norm_fanhao(fanhao)

    scored = []
    for mag in magnets:
        info = parse_video_info(mag['name'])

        # 名字里没标分辨率 → 通过体积推断（可关闭）
        if infer_resolution and info['resolution'] == 0:
            res_score, res_label = infer_resolution_from_size(mag['size_bytes'])
            if res_score:
                info['resolution'] = res_score
                info['resolution_label'] = res_label

        scored.append({
            **mag,
            'score': score_video(info),
            'resolution': info['resolution_label'],
            'uncensored': info['uncensored'],
        })

    # 优先保留番号匹配的（若全都匹配不上则保留全部）
    matched = [s for s in scored if target and target in _norm_fanhao(s['name'])]
    pool = matched or scored

    if prefer_uncensored:
        # 用户更在意无码：无码优先，其次分辨率，最后体积
        pool.sort(key=lambda s: (s['uncensored'], s['score'], s['size_bytes']),
                  reverse=True)
    else:
        pool.sort(key=lambda s: (s['score'], s['uncensored'], s['size_bytes']),
                  reverse=True)

    return pool


# ═══════════════════════════════════════════
#  完整流程
# ═══════════════════════════════════════════

def resolve(fanhao, prefer_uncensored=False, infer_resolution=True,
            max_works=1):
    """番号 → 最优磁力链接

    返回: {
        'fanhao', 'title', 'download_link', 'score', 'resolution',
        'uncensored', 'size_text', 'page_url', 'all_candidates': [...]
    }
    """
    result = {
        'fanhao': fanhao,
        'title': '',
        'download_link': '',
        'score': 0,
        'resolution': '未知',
        'uncensored': False,
        'size_text': '',
        'page_url': '',
        'all_candidates': [],
        'candidates': [],      # 带 link 的候选，下载失败时按序重试
        'error': '',
    }

    works = search_works(fanhao)
    if not works:
        result['error'] = '搜索无结果'
        return result

    # 番号匹配的排前面，其余作为补充来源
    best_work = pick_work(fanhao, works)
    work_list = [best_work] + [w for w in works if w is not best_work]
    work_list = work_list[:max(1, max_works)]

    result['page_url'] = best_work['url']

    # 从多个作品收集磁力，按 infohash 去重 → 候选池更大
    magnets = []
    seen_hash = set()
    for w in work_list:
        for m in extract_magnets(w['url']):
            key = m.get('infohash') or m['link']
            if key in seen_hash:
                continue
            seen_hash.add(key)
            magnets.append(m)

    if not magnets:
        result['error'] = '详情页无磁力链接'
        return result

    ranked = rank_magnets(fanhao, magnets, prefer_uncensored, infer_resolution)
    result['all_candidates'] = [
        {
            'name': c['name'][:80],
            'size': c['size_text'],
            'score': c['score'],
            'resolution': c['resolution'],
            'uncensored': c['uncensored'],
        }
        for c in ranked
    ]

    # 供下载重试的候选列表（按优先级排序，含链接）
    result['candidates'] = [
        {
            'link': c['link'],
            'infohash': c.get('infohash', ''),
            'name': c['name'],
            'size_text': c['size_text'],
            'size_bytes': c['size_bytes'],
            'score': c['score'],
            'resolution': c['resolution'],
            'uncensored': c['uncensored'],
        }
        for c in ranked
    ]

    best = ranked[0]
    result.update({
        'title': best['name'],
        'download_link': best['link'],
        'score': best['score'],
        'resolution': best['resolution'],
        'uncensored': best['uncensored'],
        'size_text': best['size_text'],
    })

    uc_label = '无码' if best['uncensored'] else '有码'
    logger.info(
        f'[{fanhao}] 选中 {best["name"]} | '
        f'{best["resolution"]} {uc_label} | {best["size_text"]} | '
        f'评分={best["score"]}'
    )
    return result
