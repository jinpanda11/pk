# AutoCoverMaster · 网页版

把原来只能在本机窗口里操作的工具，改成「本地服务器 + 浏览器操作」的前后端结构。

## 结构

```
AutoCoverMaster/
├── app/core/            ← 纯 Python 核心库（无 Qt，桌面版/网页版共用）
│   ├── scanner.py         从文件名提取番号
│   ├── scraper.py         jav8.pro 抓封面图
│   ├── cover.py           ffmpeg 零重编码植入封面（MKV→MP4 降级）
│   ├── jav8.py            番号 → 搜索 → 磁力链接 → 评分择优
│   ├── download.py        aria2c / yt-dlp 下载引擎
│   └── jobs.py            任务引擎（后台线程 + 进度 + 日志）
├── app/ui/              ← 桌面版（PyQt6，保留不动）
├── web/
│   ├── server.py          FastAPI 后端（REST API + 任务控制）
│   └── static/            前端单页（HTML/CSS/JS，无需构建）
├── main.py              桌面版入口
└── 启动网页版.bat        网页版一键启动
```

## 启动

```bash
python -m pip install -r requirements-web.txt     # 首次
python 启动.py                                    # 一键启动（推荐）
```

**`启动.py` 的行为**（也可双击 `启动网页版.bat`）：

- 服务已经在运行 → 只打开网页，秒退（不会重复启动）
- 服务没在运行 → 启动服务，等就绪后自动打开网页
- 端口被别的程序占用 → 自动换一个空闲端口
- 参数：`--port 8010` / `--host 0.0.0.0`（局域网）/ `--no-browser`

也可以双击 `启动网页版.bat`，或：

```bash
python -m web.server --host 0.0.0.0 --port 8000   # 让局域网其他设备访问
python -m web.server --no-browser                 # 不自动开浏览器
```

启动后浏览器自动打开，两个页面：

- **封面处理** — 选目录 → 扫描出番号 → 并发抓封面并用 ffmpeg 零重编码植入
- **视频下载** — 粘贴番号（每行一个）→ jav8 找磁力 → 按优先级择优 → aria2c 下载 → 可选自动植入封面

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/system` | FFmpeg 状态、默认设置、历史任务 |
| GET | `/api/browse?path=` | 目录浏览（Windows 空路径返回盘符） |
| POST | `/api/scan` | 预览某目录的视频与番号 |
| POST | `/api/cover` | 创建封面处理任务 → `{job_id}` |
| POST | `/api/resolve` | 只搜索不下载，预览最优磁力 |
| POST | `/api/download` | 创建下载任务 → `{job_id}` |
| GET | `/api/jobs/{id}?log_from=N` | 轮询任务状态 + 增量日志 |
| POST | `/api/jobs/{id}/cancel` | 取消任务（会终止 aria2c） |
| GET/POST | `/api/settings` | 读取 / 保存默认下载目录 |

前端用 800ms 轮询 `/api/jobs/{id}` 并带上 `log_from` 偏移量，只取新增日志，
比 SSE / WebSocket 更简单，断线重连也天然幂等。

## 下载引擎

三选一，网页下拉切换：

| 引擎 | 说明 |
|---|---|
| `auto`（默认） | 有 libtorrent 就用它，失败回退 aria2c |
| `libtorrent` | qBittorrent 同款内核，实测比 aria2c 快约 4 倍 |
| `aria2c` | 传统多线程/BT |
| **`pikpak`** | **云端离线下载**：本地不下载任何文件，PikPak 服务器侧完成，秒传秒完成 |

### PikPak 引擎（推荐）

需要官方 CLI：

```bash
# 下载 Windows 版，放到 app/pikpak_bin/pikpak.exe
https://download.mypikpak.com/cli/release/v0.6.0/pikpak_windows_amd64.exe
```

首次使用在网页上下载页点「登录」→ 页面显示设备码 → 手机/浏览器确认即可，token 存本地。

流程：`番号 → jav8 找磁力 → pikpak task add 提交云端 → 轮询任务 → 完成后自动清理非视频文件`

- 只保留视频本体：广告图/文本自动删到回收站（30 天内可恢复）
- **自动剔除广告视频**：小于最大视频 20% 的 mp4 视为推广片（CD1/CD2 分段不受影响）
- **拍平目录**：不留子文件夹，视频直接放在落地目录根层
- **文件名规范化**：`169bbs.com@WAAA-546_[4K].mkv` → `WAAA-546-4K.mkv`（重名自动加 `-2`）
- **整理云端**：网页上的「整理云端」按钮一键把已有文件拍平 + 清广告 + 删空/广告文件夹
- **失效磁力记忆**：云端失败的磁力会按 infohash 记到 `app/data/bad_magnets.json`，
  下次同番号自动跳过它、改试其它候选；云端失败/卡死/超时的任务会自动删除释放配额。
  网页上「失效磁力 N」按钮可查看数量并清空（清空后会重新尝试全部磁力）
- **磁力池扩大**：`jav8.resolve(max_works=3)` 会从多个作品页收集磁力，候选更多
- **重复检测**：云端/本地已有同番号视频则直接跳过，不重复下载（可关）
  - 匹配规则：`WAAA-236-C-2.mp4` 命中 `WAAA-236`；`WAAA-2360.mp4` 不会误命中
  - 查重在搜索之前执行，跳过时几乎不耗时
- 云端完成后本地目录是空的，封面植入会跳过（文件不在本地）
- 需要 PikPak 会员才能使用离线下载
- **CLI 调用是全局串行的**：多个 pikpak.exe 并发刷新 OAuth token 会互相作废凭证
  （表现为 401 UNAUTHENTICATED，且 CLI 会删掉 `.credentials.json` 强制重新登录）。
  所以 PikPak 引擎固定 `max_workers=1`，且 `pikpak.run()` 有全局锁。
- 登录失效时任务会立刻中止并提示重新登录，不会对着一堆候选反复失败
- 设备码登录用的是 `verification_uri + &user_code=...` 拼出的完整链接
  （CLI 的 `-F json` 会丢掉 `verification_uri_complete`，导致激活页报"缺少 Client ID"）

## 说明

- 任务状态存在内存里（`app/core/jobs.py` 的 `JobManager`），重启服务后历史丢失；
  最多保留最近 30 条任务。
- 只监听 `127.0.0.1` 时外部访问不到；要局域网访问用 `--host 0.0.0.0`。
  当前没有登录鉴权，**在公网暴露前请自己加一层反向代理 + 认证**。
- FFmpeg 缺失时首次运行会自动下载（约 50MB）；aria2c 同理（约 5MB），
  也可手动放到 `app/aria2_bin/aria2c.exe`。
