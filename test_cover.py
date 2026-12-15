"""快速测试 URE097 MKV 封面植入"""
import os, sys, subprocess, tempfile, shutil

sys.path.insert(0, r'c:\Users\1\Desktop\av\AutoCoverMaster')
from app.core.scraper import fetch_cover

fanhao = 'URE-097'
video = r'c:\Users\1\Desktop\av\URE097.[4K].mkv'

if not os.path.isfile(video):
    print('ERROR: video not found')
    sys.exit(1)

ffmpeg = shutil.which('ffmpeg') or r'c:\Users\1\Desktop\av\AutoCoverMaster\app\ffmpeg_bin\ffmpeg.exe'
ffprobe = shutil.which('ffprobe')

size_gb = os.path.getsize(video) / 1024**3
print(f'size: {size_gb:.1f}GB')

out_path = video + '.test_cover.mkv'

# 检查上次测试是否已生成输出文件
if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1000000:
    # 需要重新生成
    print('generating new output...')
    with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
        print('downloading cover...')
        cover = fetch_cover(fanhao, tmpdir)
        if not cover or not os.path.isfile(cover):
            print('ERROR: cover download failed')
            sys.exit(1)
        print(f'cover: {cover} ({os.path.getsize(cover)} bytes)')

        cmd = [
            ffmpeg,
            '-i', video,
            '-attach', cover,
            '-metadata:s:t', 'mimetype=image/jpeg',
            '-map', '0',
            '-c', 'copy',
            '-y',
            out_path,
        ]
        print('running ffmpeg (attach)...')
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)

        if proc.returncode != 0:
            print(f'FFMPEG FAILED: {proc.stderr.strip()[-200:]}')
            sys.exit(1)
        print(f'ffmpeg OK')
else:
    print(f'using existing output: {os.path.getsize(out_path) / 1024**3:.1f}GB')

# 检查流信息
if ffprobe:
    r = subprocess.run([ffprobe, '-v', 'quiet', '-show_entries', 'stream=index,codec_name,disposition', out_path],
                      capture_output=True, text=True, timeout=30)
    attach_found = 'attached_pic' in r.stdout
    print(f'attached_pic in output: {attach_found}')
    for line in r.stdout.split('\n'):
        line = line.strip()
        if line and ('index=' in line or 'codec_name=' in line or 'disposition:' in line):
            print(f'  {line}')

# 替换原文件
print('replacing original file...')
os.replace(out_path, video)
print('DONE')

print('test complete. check the file.' if not ffprobe else '')
