"""清理 URE097 中堆积的 4 个冗余封面流 + 植入干净封面"""
import os, sys, subprocess, tempfile, shutil

sys.path.insert(0, r'c:\Users\1\Desktop\av\AutoCoverMaster')
from app.core.scraper import fetch_cover

fanhao = 'URE-097'
video = r'c:\Users\1\Desktop\av\URE097.[4K].mkv'

size_gb = os.path.getsize(video) / 1024**3
print(f'File: {video}')
print(f'Size: {size_gb:.1f}GB')

ffmpeg = r'c:\Users\1\Desktop\av\AutoCoverMaster\app\ffmpeg_bin\ffmpeg.exe'

# 下载封面
with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
    print('Downloading cover...')
    cover = fetch_cover(fanhao, tmpdir)
    if not cover:
        print('ERROR: cover download failed')
        sys.exit(1)

    cover_size = os.path.getsize(cover)
    print(f'Cover: {cover} ({cover_size} bytes)')

    out_path = video + '.clean.mkv'

    # 一步完成：丢弃旧封面流(0:2-0:5) + 添加新封面
    # 只保留 0:v:0(主视频) + 0:a(音频)
    # 用 -attach 作为 MKV 附件（Matroska 标准方式）
    cmd = [
        ffmpeg,
        '-i', video,
        '-i', cover,
        '-map', '0:v:0',   # 只保留第一个视频流（3840x2160 主视频）
        '-map', '0:a',     # 音频
        '-map', '0:s?',    # 字幕(如果有)
        '-map', '1:v:0',   # 新封面
        '-c', 'copy',
        '-disposition:v:1', 'attached_pic',  # 标记封面
        '-metadata:s:v:1', 'title=Cover',
        '-y',
        out_path,
    ]

    print('Processing: remove 4 old covers + add 1 clean cover...')
    print(f'This will copy {size_gb:.1f}GB, may take a few minutes...')

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)

    if proc.returncode != 0:
        print(f'FFMPEG FAILED: {proc.stderr.strip()[-300:]}')
        sys.exit(1)

    print('FFmpeg OK')

    # 验证：检查新文件的流
    verify = subprocess.run(
        [ffmpeg, '-hide_banner', '-i', out_path],
        capture_output=True, text=True, timeout=30,
    )
    print('\n--- NEW FILE STREAMS ---')
    output = verify.stdout + verify.stderr
    for line in output.split('\n'):
        if 'Stream' in line:
            print(f'  {line.strip()}')

    # 统计视频流数量
    stream_count = output.count('Stream #')
    print(f'\nTotal streams: {stream_count}')
    if stream_count > 3:
        print('WARNING: More streams than expected!')
    else:
        print('Looks clean. Replacing original file...')
        os.replace(out_path, video)
        print('DONE - File updated successfully')

print('\n请检查封面是否正常显示')
