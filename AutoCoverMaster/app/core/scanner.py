import os
import re
import logging

from app.utils.patterns import FANHAO_PATTERN, VIDEO_EXTENSIONS, KNOWN_TAGS, TAG_SEPARATOR

logger = logging.getLogger('AutoCoverMaster')

# 常见番号前缀，带横杠的匹配优先（false positive 的字母组合通常不带横杠）
_NOISE_DELIMITERS = re.compile(r'[@._\s\[\],;:\'"]+')


def scan_videos(folder_path):
    """扫描目录下所有视频文件，返回 [(filepath, fanhao), ...]"""
    results = []
    if not os.path.isdir(folder_path):
        logger.error(f'目录不存在: {folder_path}')
        return results

    for filename in os.listdir(folder_path):
        filepath = os.path.join(folder_path, filename)
        if not os.path.isfile(filepath):
            continue

        ext = os.path.splitext(filename)[1].lower()
        if ext not in VIDEO_EXTENSIONS:
            continue

        fanhao = extract_fanhao(filename)
        if fanhao:
            results.append((filepath, fanhao))
            logger.info(f'识别到番号 [{fanhao}] → {filename}')
        else:
            logger.warning(f'未识别到番号: {filename}')

    logger.info(f'扫描完成，共找到 {len(results)} 个匹配文件')
    return results


def extract_fanhao(filename):
    """从文件名中提取番号，返回标准化的大写形式，如 'ABC-123'

    策略：
    1. 用常见分隔符把文件名切碎（@ . _ - 空格 方括号等）
    2. 每个碎段尝试匹配番号模式
    3. 综合打分选最优：横杠 > 数字位数 > 完整匹配
    4. 这种分词+打分方式天然过滤掉 URL 片段、标签等噪音

    例如 @蜂鳥@FENGNIAO151.VIP-JUL-670_2K
    → 切分后: FENGNIAO151 / JUL-670
    → JUL-670 有横杠得分最高 → 正确识别
    """
    upper = filename.upper()
    segments = [s for s in _NOISE_DELIMITERS.split(upper) if s]

    best_match = None
    best_score = -1

    for seg in segments:
        for m in FANHAO_PATTERN.finditer(seg):
            group1, group2 = m.group(1), m.group(2)

            # 计算得分
            score = len(group2) * 10          # 数字位数：越多越好
            if '-' in m.group():               # 有横杠：强烈信号
                score += 50
            if m.group() == seg:               # 完整匹配整个碎段
                score += 30
            # 排除纯字母段误匹配（如 NIAO151 中的 NIAO 是字母串的尾巴）
            first_digit_pos = None
            for i, ch in enumerate(m.group()):
                if ch.isdigit():
                    first_digit_pos = i
                    break
            if first_digit_pos is not None and first_digit_pos >= 1:
                score += 20  # 字母在前数字在后，更像真番号

            if score > best_score:
                best_score = score
                best_match = m

    if best_match:
        return f'{best_match.group(1)}-{best_match.group(2)}'

    # 降级：在整段文件名上用旧逻辑兜底
    matches = list(FANHAO_PATTERN.finditer(upper))
    if matches:
        best = max(matches, key=lambda m: len(m.group(2)))
        return f'{best.group(1)}-{best.group(2)}'

    return None


def clean_filename(filename, fanhao):
    """清理文件名，只保留番号 + 有意义后缀（4K, C 等）

    例:
        200GANA-3069 Seriously easy-going first shoot.mp4  → 200GANA-3069.mp4
        JUQ-214-C.mp4                                      → JUQ-214-C.mp4
        URE-097.[4K].mp4                                   → URE-097-4K.mp4
        @蜂鳥@FENGNIAO151.VIP-JUL-670_2K.mp4               → JUL-670-2K.mp4
    """
    name, ext = os.path.splitext(filename)
    fanhao_upper = fanhao.upper()
    name_upper = name.upper()

    # 在文件名中定位番号（优先带横杠，再试无横杠）
    has_dash = name_upper.find(fanhao_upper) >= 0
    if has_dash:
        idx = name_upper.find(fanhao_upper)
        fanhao_len = len(fanhao_upper)
    else:
        fanhao_nodash = fanhao_upper.replace('-', '')
        idx = name_upper.find(fanhao_nodash)
        fanhao_len = len(fanhao_nodash)

    if idx == -1:
        return fanhao + ext  # 兜底

    # 提取番号后面的内容
    after = name[idx + fanhao_len:]

    # 从后缀中提取已知标签
    tags = _extract_tags(after)

    if tags:
        return f'{fanhao}-{"-".join(tags)}{ext}'
    return f'{fanhao}{ext}'


def _extract_tags(suffix):
    """从番号后面的内容中提取已知有意义标签"""
    tokens = TAG_SEPARATOR.split(suffix)
    found = []
    for token in tokens:
        token = token.strip()
        if not token:
            continue
        upper = token.upper()
        if upper in KNOWN_TAGS:
            found.append(upper)
        elif re.match(r'^S\d{1,2}$', upper):
            found.append(upper)
    return found
