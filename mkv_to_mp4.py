"""URE097 MKV -> MP4 转换 + 植入封面（无重编码，零画质损失）"""
import os, sys, subprocess, tempfile, shutil

sys.path.insert(0, r'c:\Users\1\Desktop\av\AutoCoverMaster')
from app.core.scraper import fetch_cover

fanhao = 'URE-097'
mkv_path = r'c:\Users\1\Desktop\av\URE097.[4K].mkv'
mp4_path = r'c:\Users\1\Desktop\av\URE-097.[4K].mp4'

size_gb = os.path.getsize(mkv_path) / 1024**3
print(f'Source: {mkv_path} ({size_gb:.1f}GB)')
print(f'Target: {mp4_path}')

ffmpeg = r'c:\Users\1\Desktop\av\AutoCoverMaster\app\ffmpeg_bin\ffmpeg.exe'

with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
    print('Downloading cover...')
    cover = fetch_cover(fanhao, tmpdir)
    if not cover:
        print('ERROR: cover download failed')
        sys.exit(1)
    print(f'Cover: {cover} ({os.path.getsize(cover)} bytes)')

    # 一步完成：丢弃旧封面，只留主视频+音频，加新封面，输出MP4
    cmd = [
        ffmpeg,
        '-i', mkv_path,
        '-i', cover,
        '-map', '0:v:0',    # 主视频 (h264)
        '-map', '0:a',      # 音频 (AAC)
        '-map', '1:v:0',    # 封面
        '-c', 'copy',       # 流拷贝，不重编码
        '-disposition:v:1', 'attached_pic',
        '-movflags', '+faststart',  # MP4 优化：moov atom 前置
        '-y',
        mp4_path,
    ]

    print(f'Processing: MKV -> MP4 with cover ({size_gb:.1f}GB copy, no re-encode)...')
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)

    if proc.returncode != 0:
        print(f'FFMPEG FAILED: {proc.stderr.strip()[-300:]}')
        sys.exit(1)

    print('FFmpeg OK')

    # 验证新文件
    check = subprocess.run(
        [ffmpeg, '-hide_banner', '-i', mp4_path],
        capture_output=True, text=True, timeout=30,
    )
    output = check.stdout + check.stderr
    print('\n--- MP4 STREAMS ---')
    for line in output.split('\n'):
        if 'Stream' in line:
            print(f'  {line.strip()}')

    # 检查封面
    has_cover = 'attached_pic' in output or 'Attached' in output
    print(f'\nCover detected: {has_cover}')
    print(f'Output size: {os.path.getsize(mp4_path) / 1024**3:.1f}GB')

    if not has_cover:
        print('\nWARNING: Cover may not be embedded properly')
    else:
        print('\nSUCCESS: MKV -> MP4 with cover complete')

print('\n请检查 URE-097.[4K].mp4 封面是否正常。原MKV文件未删除，可对比测试。')
