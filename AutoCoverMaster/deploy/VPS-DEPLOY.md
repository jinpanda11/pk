# AutoCoverMaster · VPS 部署（Ubuntu 24.04）

面向 headless Linux 服务器：无桌面、systemd 常驻、hermes（Telegram bot）通过 HTTP API 调用。

## 1. 系统依赖

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip ffmpeg aria2 xz-utils
```

- `ffmpeg` / `aria2c` 装到系统 PATH 即可，代码会自动找到（不再下载 Windows exe）。
- `libtorrent`：如果你只用 PikPak 引擎可以**不装**（跳过第 2 步里的 libtorrent）。

## 2. Python 环境

```bash
cd /opt && sudo git clone <你的仓库地址> AutoCoverMaster   # 或 scp 上传代码
cd /opt/AutoCoverMaster
python3 -m venv .venv
source .venv/bin/activate
pip install requests beautifulsoup4 Pillow yt-dlp fastapi uvicorn
# 需要 torrent_lt 功能才装： pip install libtorrent  （Python 3.12 有 wheel）
```

## 3. PikPak CLI（Linux 版）

官方一键安装（装到 ~/.local/bin 或 /usr/local/bin）：

```bash
curl -fsSL https://download.mypikpak.com/cli/install.sh | bash
```

或者把 linux 二进制放到项目 `app/pikpak_bin/pikpak`（无 .exe 后缀）并 `chmod +x`。
然后登录一次（凭证存在 ~/.config 下，服务进程同用户即可复用）：

```bash
pikpak login     # 或 pikpak auth login
pikpak auth status -F json   # 验证
```

## 4. 配置

编辑 `web/settings.json`，把 Windows 路径改成 Linux 路径，例如：

```json
{
  "download_dir": "/home/你的用户/downloads",
  ...
}
```

## 5. 生成 Token 并测试

```bash
openssl rand -hex 32          # 生成一个 token，记下来
source .venv/bin/activate
export ACM_TOKEN=<刚生成的token>
python -m web.server --host 127.0.0.1 --port 8000

# 另开终端验证：
curl http://127.0.0.1:8000/api/system
curl -H "X-API-Token: <token>" http://127.0.0.1:8000/api/jobs
```

## 6. systemd 常驻服务

```bash
sudo cp deploy/autocovermaster.service /etc/systemd/system/
# 编辑该文件：改 User、WorkingDirectory、ExecStart 里的 python 路径、ACM_TOKEN
sudo systemctl daemon-reload
sudo systemctl enable --now autocovermaster
journalctl -u autocovermaster -f    # 看日志
```

## 7. hermes 对接

- **hermes 和本网页服务在同一台 VPS** → 最安全：服务只绑 `127.0.0.1`，hermes 直接调
  `http://127.0.0.1:8000/api/...`（带 token），不用开任何防火墙端口。
- **hermes 在别的机器** → 二选一：
  1. SSH 隧道：hermes 端 `ssh -L 8000:127.0.0.1:8000 vps`，仍走本机回环；
  2. 公网直连：`--host 0.0.0.0` + `ufw allow from <hermes出口IP> to any port 8000`，
     且必须设置 token（没 token 会拒绝启动警告并在日志提示）。

主要 API（都走 JSON）：

| 接口 | 作用 |
|---|---|
| `GET /api/system` | 引擎状态（ffmpeg/aria2/pikpak）、任务列表 |
| `GET /api/jobs` / `POST /api/jobs` | 查询 / 创建下载、封面任务 |
| `GET /api/browse?path=` | 浏览目录 |
| `POST /api/mkdir` | 新建文件夹 |
| `GET /api/settings` / `POST /api/settings` | 读写配置 |

完整接口见 `/api/docs`（Swagger）。