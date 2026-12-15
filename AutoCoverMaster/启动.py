#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AutoCoverMaster 一键启动

行为：
  - 服务已经在跑  → 直接打开网页，退出（不会重复启动）
  - 服务没在跑    → 启动服务，等它就绪后自动打开网页
  - 端口被别的程序占用 → 自动换一个空闲端口

用法：
    python 启动.py                  # 默认 127.0.0.1:8000
    python 启动.py --port 8010      # 指定端口
    python 启动.py --host 0.0.0.0   # 局域网其他设备也能访问
    python 启动.py --no-browser     # 不自动开浏览器
"""
import argparse
import json
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Windows 控制台默认 GBK，中文会乱码 —— 强制 UTF-8
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


# ── 端口探测 ──────────────────────────────────

def _http_get(url, timeout=2.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read(200_000).decode('utf-8', 'replace')


def probe(host, port, timeout=1.5):
    """判断端口状态

    返回：
      'free'  —— 没人监听
      'ours'  —— 我们的服务已经在跑
      'other' —— 被别的程序占用
    """
    conn_host = '127.0.0.1' if host in ('0.0.0.0', '') else host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            if s.connect_ex((conn_host, int(port))) != 0:
                return 'free'
    except OSError:
        return 'free'

    # 有人监听 → 看看是不是我们的服务（用毫秒级的 ping，别用慢接口）
    for path, marks in (('/api/ping', ('AutoCoverMaster',)),
                        ('/api/system', ('ffmpeg', 'libtorrent', 'pikpak'))):
        try:
            body = _http_get(f'http://{conn_host}:{port}{path}', timeout=2.5)
            data = json.loads(body)
            if not isinstance(data, dict):
                continue
            # 注意：要匹配「值」不是「键」（AutoCoverMaster 是 value）
            text = json.dumps(data, ensure_ascii=False)
            if any(m in text for m in marks):
                return 'ours'
        except Exception:
            continue
    return 'other'


def find_free_port(host, start, tries=20):
    for port in range(start, start + tries):
        if probe(host, port, timeout=0.4) == 'free':
            return port
    return None


# ── 打开浏览器 ────────────────────────────────

def open_browser(port):
    url = f'http://127.0.0.1:{port}'
    try:
        webbrowser.open(url)
        print(f'  浏览器已打开: {url}')
    except Exception as e:
        print(f'  自动打开浏览器失败（{e}），请手动访问: {url}')


def open_browser_when_ready(port, timeout=40):
    """后台等待服务就绪后再开浏览器"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if probe('127.0.0.1', port, timeout=0.6) == 'ours':
            time.sleep(0.3)
            open_browser(port)
            return
        time.sleep(0.4)
    print(f'  ⚠ 等待服务启动超时，请手动访问 http://127.0.0.1:{port}')


# ── 主流程 ────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='AutoCoverMaster 一键启动')
    parser.add_argument('--host', default='127.0.0.1',
                        help='监听地址（局域网访问用 0.0.0.0）')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--no-browser', action='store_true',
                        help='不自动打开浏览器')
    args = parser.parse_args()

    host, port = args.host, args.port
    conn_host = '127.0.0.1' if host in ('0.0.0.0', '') else host

    print('=' * 56, flush=True)
    print('  AutoCoverMaster 启动器', flush=True)
    print('=' * 56)

    # 1) 已经在运行 → 只开网页
    state = probe(host, port)
    if state == 'ours':
        print(f'✓ 服务已在运行（{conn_host}:{port}），直接打开网页', flush=True)
        if not args.no_browser:
            open_browser(port)
        else:
            print(f'  地址: http://{conn_host}:{port}')
        print('=' * 56)
        return 0

    # 2) 端口被别的程序占用 → 换个端口
    if state == 'other':
        print(f'⚠ 端口 {port} 被其他程序占用，换一个…', flush=True)
        free = find_free_port(host, port + 1)
        if free is None:
            print(f'✗ 找不到可用端口（{port + 1}~{port + 20}），请手动指定 --port')
            return 1
        port = free
        print(f'  改用端口 {port}')

    # 3) 启动服务
    print(f'→ 正在启动服务 http://{conn_host}:{port} ...', flush=True)

    from app.utils.logger import setup_logger
    setup_logger()

    try:
        from web.server import app as fastapi_app
    except Exception as e:
        print(f'✗ 加载服务失败: {e}')
        print('  请先安装依赖: python -m pip install -r requirements-web.txt')
        return 1

    if not args.no_browser:
        threading.Thread(target=open_browser_when_ready,
                         args=(port,), daemon=True).start()

    print('  （按 Ctrl+C 停止服务）', flush=True)
    print('=' * 56)

    import uvicorn
    try:
        uvicorn.run(fastapi_app, host=host, port=port, log_level='info')
    except KeyboardInterrupt:
        print('\n服务已停止')
    return 0


if __name__ == '__main__':
    sys.exit(main())
