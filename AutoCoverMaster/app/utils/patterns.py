import re

# 番号正则：ABC-123, 200GANA-3069, ABC-123DEF
# 字母部分允许 0~4 位数字前缀（如 200GANA-3069）
FANHAO_PATTERN = re.compile(r'(\d{0,4}[A-Za-z]{2,5})-?(\d{2,5}[A-Za-z]?)')

# 文件名清理：需要保留的有意义后缀（全大写匹配）
KNOWN_TAGS = {
    '4K', '2K', '8K',
    'UHD', 'HDR', 'HDR10', 'DOLBYVISION',
    '2160P', '1080P', '720P', '480P',
    '3D', 'VR',
    'C', 'LE', 'SE', 'UNCENSORED', 'UNCUT', 'REMUX',
}

# 后缀分隔符正则（各种符号和空格）
TAG_SEPARATOR = re.compile(r'[-_.[\]()\s]+')

# 支持的视频扩展名
VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv'}

# jav8.pro 配置
JAV8_BASE_URL = 'https://jav8.pro'
JAV8_SEARCH_URL = f'{JAV8_BASE_URL}/search'
JAV8_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36'
    ),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
}
