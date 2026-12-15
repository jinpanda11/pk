"""任务引擎（无 Qt 依赖）

网页版后端用它驱动后台任务：
  - CoverJob   ：扫描目录 → 跳过已有封面 → 并发植入封面
  - DownloadJob：番号 → jav8 搜磁力 → 择优 → aria2c 下载 → 可选植入封面
                 支持"运行中追加番号"（多个任务也可并行）

任务状态保存为普通 Python 对象，前端轮询 /api/jobs/{id} 拉取增量日志。
"""
import logging
import os
import queue
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.core import cover, jav8, magnet_memory, pikpak
from app.core.download import cancel_download, download, ensure_aria2c
from app.core.scanner import clean_filename, scan_videos

logger = logging.getLogger('AutoCoverMaster')

# 账号/配额类错误：不是磁力的问题，不能拉黑磁力，应中止任务
ACCOUNT_ERROR_KEYS = (
    'quota', 'space', 'not enough', 'out of', 'limit', 'traffic',
    'captcha', 'unauth', 'login', 're-login', 'too many', 'forbidden',
    '401', '403', '429', 'banned', 'vip', 'membership', 'insufficient',
    # 中文提示
    '空间不足', '配额', '超出', '流量', '次数', '会员', '验证码', '频繁',
)


def is_account_error(msg):
    """判断失败原因是不是账号/配额/风控问题（而非磁力本身）"""
    low = (msg or '').lower()
    return any(k in low for k in ACCOUNT_ERROR_KEYS)


PRIORITY_LABELS = {
    600: 'P1 4K无码', 500: 'P2 4K有码', 400: 'P3 2K有码', 300: 'P4 2K无码',
    200: 'P5 1080P有码', 100: 'P6 1080P无码', 80: 'P7 720P有码', 50: 'P8 720P无码',
}

FINAL_STATUSES = ('done', 'cancelled', 'error')

# 下载临时目录（放在下载目录内，保证同盘 rename 秒完成，而不是跨盘拷贝几十 GB）
STAGING_DIR_NAME = '.incomplete'


def _fmt_speed(bps):
    if not bps:
        return '0B/s'
    for unit, size in (('MB/s', 1024 ** 2), ('KB/s', 1024)):
        if bps >= size:
            return f'{bps / size:.1f}{unit}'
    return f'{bps}B/s'


class JobCancelled(Exception):
    """任务被用户取消"""


class Job:
    """一个后台任务：日志 + 进度 + 条目状态，线程安全、可轮询"""

    def __init__(self, kind, title=''):
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind                 # 'cover' | 'download'
        self.title = title
        self.status = 'pending'          # pending/running/done/cancelled/error
        self.stage = ''
        self.current = 0
        self.total = 0
        self.bytes_done = 0        # 字节级进度（磁力下载时有意义）
        self.bytes_total = 0
        self.items = []
        self.summary = {}
        self.error = ''
        self.created_at = time.time()
        self.finished_at = None

        self._logs = deque(maxlen=3000)
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread = None

    # ── 供任务体调用 ──

    def log(self, message):
        with self._lock:
            self._logs.append([time.strftime('%H:%M:%S'), str(message)])

    def set_progress(self, current, total, stage=None):
        with self._lock:
            self.current, self.total = int(current), int(total)
            if stage is not None:
                self.stage = stage

    def set_stage(self, stage):
        with self._lock:
            self.stage = stage

    def add_item(self, name, status='等待中', message=''):
        with self._lock:
            item = {'name': name, 'status': status, 'message': message}
            self.items.append(item)
            return item

    def update_item(self, name, status=None, message=None, live=None):
        with self._lock:
            for item in self.items:
                if item['name'] == name:
                    if status is not None:
                        item['status'] = status
                    if message is not None:
                        item['message'] = message
                    if live is not None:
                        item['live'] = live
                    return

    def raise_if_cancelled(self):
        if self._cancel.is_set():
            raise JobCancelled()

    # ── 外部控制 / 查询 ──

    def cancel(self):
        self._cancel.set()
        cancel_download(self.id)  # 两个引擎都通知，只终止本任务
        with self._lock:
            for item in self.items:
                st = item.get('status') or ''
                if ('等待中' in st or '排队' in st or '搜索中' in st
                        or '待下载' in st or '下载中' in st):
                    item['status'] = '⏹ 已取消'
        self.log('正在取消...')

    @property
    def cancelled(self):
        return self._cancel.is_set()

    @property
    def finished(self):
        return self.status in FINAL_STATUSES

    def snapshot(self, log_from=0):
        with self._lock:
            logs = list(self._logs)[log_from:]
            return {
                'id': self.id,
                'kind': self.kind,
                'title': self.title,
                'dir': getattr(self, 'download_dir', None) or getattr(self, 'folder', '') or '',
                'status': self.status,
                'stage': self.stage,
                'current': self.current,
                'total': self.total,
                'bytes_done': self.bytes_done,
                'bytes_total': self.bytes_total,
                'percent': int(self.current / self.total * 100) if self.total else 0,
                'items': [dict(i) for i in self.items],
                'summary': dict(self.summary),
                'error': self.error,
                'logs': logs,
                'log_count': log_from + len(logs),
                'elapsed': round((self.finished_at or time.time()) - self.created_at, 1),
            }


# ═══════════════════════════════════════════
#  封面任务
# ═══════════════════════════════════════════

class CoverJob(Job):
    def __init__(self, folder, max_workers=3, convert_mkv=False,
                 auto_rename=False, skip_existing=True, only_names=None):
        super().__init__('cover', f'封面处理 · {os.path.basename(folder) or folder}')
        self.folder = folder
        self.max_workers = max(1, min(8, max_workers))
        self.convert_mkv = convert_mkv
        self.auto_rename = auto_rename
        self.skip_existing = skip_existing
        self.only_names = set(only_names or [])

    def run_body(self):
        self.set_stage('检查环境')
        ffmpeg_path = cover.ensure_ffmpeg(self.log)
        if not ffmpeg_path:
            raise RuntimeError('FFmpeg 不可用')

        self.raise_if_cancelled()
        self.set_stage('扫描文件')
        self.log(f'扫描目录: {self.folder}')
        videos = scan_videos(self.folder)
        if self.only_names:
            videos = [(p, f) for p, f in videos if os.path.basename(p) in self.only_names]
        if not videos:
            self.log('未找到可处理的视频')
            self.summary = {'success': 0, 'fail': 0, 'skip': 0}
            return

        # 整理文件名
        if self.auto_rename:
            self.set_stage('整理文件名')
            renamed = 0
            for i, (path, fanhao) in enumerate(videos):
                self.raise_if_cancelled()
                old = os.path.basename(path)
                new = clean_filename(old, fanhao)
                if new and new != old:
                    new_path = os.path.join(os.path.dirname(path), new)
                    if not os.path.exists(new_path):
                        try:
                            os.rename(path, new_path)
                            videos[i] = (new_path, fanhao)
                            renamed += 1
                            self.log(f'  {old} → {new}')
                        except OSError as e:
                            logger.warning(f'重命名失败 {old}: {e}')
            self.log(f'文件名整理完成，重命名 {renamed} 个')

        # 检测已有封面
        self.set_stage('检测已有封面')
        todo, skip = [], 0
        for i, (path, fanhao) in enumerate(videos, 1):
            self.raise_if_cancelled()
            self.set_progress(i, len(videos))
            name = os.path.basename(path)
            if self.skip_existing and cover.has_attached_pic(path, ffmpeg_path):
                skip += 1
                self.log(f'跳过（已有封面）: {name}')
            else:
                todo.append((path, fanhao))
                self.add_item(name, '待处理')

        if not todo:
            self.log('没有需要处理的视频')
            self.set_progress(0, 0)
            self.summary = {'success': 0, 'fail': 0, 'skip': skip}
            return

        # 并发植入
        self.set_stage('植入封面')
        ok = bad = 0
        self.set_progress(0, len(todo))

        with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                futures = {
                    executor.submit(
                        cover.process_single, path, fanhao, tmpdir,
                        ffmpeg_path, self.convert_mkv
                    ): path
                    for path, fanhao in todo
                }

                for i, future in enumerate(as_completed(futures), 1):
                    path = futures[future]
                    name = os.path.basename(path)
                    try:
                        result = future.result()
                    except Exception as e:
                        result = {'success': False, 'error': str(e), 'filepath': path}

                    if result.get('success'):
                        ok += 1
                        new_name = os.path.basename(result.get('filepath', path))
                        self.update_item(name, '✅ 完成',
                                         new_name if new_name != name else '')
                        self.log(f'✅ {name}')
                    else:
                        bad += 1
                        self.update_item(name, '❌ 失败', result.get('error', ''))
                        self.log(f'❌ {name}: {result.get("error", "")}')

                    self.set_progress(i, len(todo))

        self.summary = {'success': ok, 'fail': bad, 'skip': skip}
        self.log(f'封面处理完成：成功 {ok}，失败 {bad}，跳过 {skip}')


# ═══════════════════════════════════════════
#  下载任务（支持运行中追加番号）
# ═══════════════════════════════════════════

class DownloadJob(Job):
    def __init__(self, fanhaos, download_dir, max_workers=2,
                 auto_cover=True, prefer_uncensored=False,
                 infer_resolution=True, stall_timeout=600, engine='auto',
                 pikpak_dir='av', skip_existing=True):
        super().__init__('download', f'下载 {len(fanhaos)} 个番号')
        self.download_dir = download_dir
        self.max_workers = max(1, min(6, max_workers))
        self.auto_cover = auto_cover
        self.prefer_uncensored = prefer_uncensored
        self.infer_resolution = infer_resolution
        self.stall_timeout = max(0, int(stall_timeout))
        self.engine = engine if engine in ('auto', 'libtorrent', 'aria2c', 'pikpak') else 'auto'
        if self.engine == 'pikpak':
            # PikPak CLI 内部有登录态文件，并发会互相作废凭证 → 强制串行
            self.max_workers = 1
        self.pikpak_dir = (pikpak_dir or 'av').strip()
        self.skip_existing = bool(skip_existing)
        self._skipped = 0
        self._pikpak_parent = None      # 解析后的 folder_id，首用时计算

        self._pending = queue.Queue()
        self._fanhaos = []
        self._ok = 0
        self._fail = 0
        self._downloaded = []          # 本次任务下载成功的文件

        for fanhao in fanhaos:
            self._enqueue(fanhao)

    # ── 追加 ──

    def _enqueue(self, fanhao):
        with self._lock:
            if fanhao in self._fanhaos:
                return False
            self._fanhaos.append(fanhao)
        self._pending.put(fanhao)
        self.add_item(fanhao, '等待中')
        self._sync_progress()
        return True

    def append(self, fanhaos):
        """运行中追加番号，返回实际新增的列表"""
        added = [f for f in fanhaos if self._enqueue(f)]
        if added:
            with self._lock:
                self.title = f'下载 {len(self._fanhaos)} 个番号'
            self.log(f'➕ 追加 {len(added)} 个番号：{", ".join(added)}')
        return added

    def _sync_progress(self):
        with self._lock:
            self.total = len(self._fanhaos)
            self.current = self._ok + self._fail + self._skipped

    # ── 主流程 ──

    def run_body(self):
        os.makedirs(self.download_dir, exist_ok=True)
        self._cleanup_stale_staging()

        self.set_stage('准备下载引擎')
        from app.core.download import libtorrent_available
        aria2c = None

        if self.engine == 'pikpak':
            if not pikpak.available():
                raise RuntimeError('pikpak CLI 不存在，请放到 app/pikpak_bin/')
            status = pikpak.auth_status()
            if not status:
                raise RuntimeError(
                    'PikPak 未登录（凭证可能已失效）。请在网页上重新登录')
            vip = '会员' if pikpak.is_vip(status) else '非会员'
            storage = (status.get('storage') or {})
            self.log(f"下载引擎: PikPak 云端（{status.get('name','?')} · {vip} · "
                     f"{storage.get('used','?')}/{storage.get('total','?')}）")
            if not pikpak.is_vip(status):
                self.log('⚠ 非会员账号可能无法使用离线下载')

            # 解析云端落地文件夹（默认根目录下的 av）
            self._pikpak_parent = pikpak.resolve_parent(
                self.pikpak_dir, log_emit=self.log)
            pikpak.invalidate_index(self._pikpak_parent)
            if self._pikpak_parent:
                self.log(f'云端落地目录: /{self.pikpak_dir}')
            elif self.pikpak_dir:
                self.log(f'⚠ 未能定位/创建云端文件夹 {self.pikpak_dir}，将投到根目录')
        elif self.engine in ('auto', 'libtorrent') and libtorrent_available():
            self.log('下载引擎: libtorrent（BT 速度快）')
        else:
            aria2c = ensure_aria2c(self.log)
            if not aria2c:
                raise RuntimeError('aria2c 不可用')
            self.log('下载引擎: aria2c')

        pool = ThreadPoolExecutor(max_workers=self.max_workers)
        futures = []

        try:
            while True:
                self.raise_if_cancelled()

                batch = self._drain()
                if batch:
                    resolved = self._resolve_batch(batch)
                    for fanhao, result in resolved:
                        self.update_item(fanhao, '排队下载')
                        target = (self._pikpak_one if self.engine == 'pikpak'
                                  else self._download_one)
                        futures.append(pool.submit(target, fanhao, result, aria2c))
                    if resolved:
                        self.set_stage('下载中')
                    futures = [f for f in futures if not f.done()]
                    continue

                # 队列空：等下载收尾，同时给"追加"留机会
                if not futures:
                    break
                futures = [f for f in futures if not f.done()]
                if not futures:
                    break
                time.sleep(0.5)
        finally:
            pool.shutdown(wait=True)

        if self.engine == 'pikpak' and self.auto_cover and self._ok:
            self.log('提示：文件在 PikPak 云端，本地没有文件，跳过封面植入')
        if self.auto_cover and self._downloaded and not self.cancelled:
            self.set_stage('植入封面')
            self._process_covers()

        self.summary = {'success': self._ok, 'fail': self._fail, 'skip': self._skipped}
        tail = f'，跳过 {self._skipped}' if self._skipped else ''
        self.log(f'下载结束：成功 {self._ok}，失败 {self._fail}{tail}')

        # 收尾：清掉空的暂存目录
        staging = os.path.join(self.download_dir, STAGING_DIR_NAME)
        try:
            if os.path.isdir(staging) and not os.listdir(staging):
                os.rmdir(staging)
        except OSError:
            pass

    def _drain(self):
        batch = []
        while True:
            try:
                batch.append(self._pending.get_nowait())
            except queue.Empty:
                return batch

    def _already_exists(self, fanhao):
        """检查是否已有该番号（云端或本地），有则标记跳过并返回 True"""
        # 1) PikPak 云端
        if self.engine == 'pikpak' and self._pikpak_parent is not None:
            try:
                exists = pikpak.find_existing_videos(self._pikpak_parent, fanhao)
            except pikpak.AuthError:
                raise RuntimeError(
                    'PikPak 登录已失效（凭证被清除）。请在网页上重新登录后再试')
            except Exception as e:
                exists = []
                self.log(f'[{fanhao}] 重复检测出错: {e}')
            if exists:
                f = exists[0]
                with self._lock:
                    self._skipped += 1
                self.update_item(fanhao, '⏭ 已存在，跳过', live={})
                self.log(f'[{fanhao}] ⏭ 云端已有同番号文件，跳过：'
                         f"{f.get('name','')[:60]} ({f.get('size','?')})")
                self._sync_progress()
                return True

            # 云端已有"正在下载/排队"的任务 → 别重复提交
            try:
                active = pikpak.find_active_tasks(fanhao)
            except pikpak.AuthError:
                raise RuntimeError('PikPak 登录已失效，请在网页重新登录')
            except Exception:
                active = []
            if active:
                t = active[0]
                with self._lock:
                    self._skipped += 1
                self.update_item(fanhao, '⏭ 云端任务进行中', live={})
                self.log(f"[{fanhao}] ⏭ 云端已有任务在跑，跳过："
                         f"{t.get('name','')[:50]} ({t.get('status','')} "
                         f"{t.get('progress','')})")
                self._sync_progress()
                return True

        # 2) 本地目录
        try:
            from app.core.scanner import scan_videos
            local = [p for p, _f in scan_videos(self.download_dir)
                     if pikpak.matches_fanhao(os.path.basename(p), fanhao)]
        except Exception:
            local = []
        if local:
            with self._lock:
                self._skipped += 1
            self.update_item(fanhao, '⏭ 已存在，跳过', live={})
            self.log(f'[{fanhao}] ⏭ 本地已有同番号文件，跳过：'
                     f'{os.path.basename(local[0])}')
            self._sync_progress()
            return True

        return False

    def _resolve_batch(self, batch):
        """搜索 + 择优（串行，日志可读）"""
        self.set_stage('搜索磁力链接')
        resolved = []

        for fanhao in batch:
            if self.cancelled:
                break

            # 先查重：已存在就不必浪费时间搜索
            if self.skip_existing and self._already_exists(fanhao):
                continue

            self.update_item(fanhao, '🔍 搜索中')
            self.log(f'[{fanhao}] 搜索中...')

            try:
                # max_works=3：同一个番号可能有多个作品页，磁力池更大，
                # 死种时更容易换到能用的
                result = jav8.resolve(
                    fanhao, self.prefer_uncensored, self.infer_resolution,
                    max_works=3)
            except Exception as e:
                logger.error(f'[{fanhao}] 搜索异常: {e}')
                result = {'error': f'搜索异常: {e}'}

            if not result.get('download_link'):
                reason = result.get('error') or '未找到磁力链接'
                self._fail += 1
                self.update_item(fanhao, '❌ ' + reason)
                self.log(f'[{fanhao}] {reason}，跳过')
                self._sync_progress()
                continue

            uc = '无码' if result['uncensored'] else '有码'
            label = PRIORITY_LABELS.get(result['score'], f'评分{result["score"]}')
            self.update_item(
                fanhao, '待下载',
                f'{label} · {result["resolution"]} {uc} · {result["size_text"]}')
            self.log(
                f'[{fanhao}] {label} | {result["resolution"]} {uc} | '
                f'{result["size_text"]} | {result["title"]}'
            )
            resolved.append((fanhao, result))

        resolved.sort(key=lambda x: x[1]['score'], reverse=True)
        return resolved

    def _download_one(self, fanhao, result, aria2c):
        """单个番号的下载：按优先级逐个尝试候选磁力，死种自动换下一个"""
        if self.cancelled:
            self.update_item(fanhao, '⏹ 已取消', live={})
            return

        candidates = result.get('candidates') or []
        if not candidates and result.get('download_link'):
            candidates = [{
                'link': result['download_link'],
                'name': result.get('title', fanhao),
                'size_text': result.get('size_text', '未知'),
                'score': result.get('score', 0),
                'resolution': result.get('resolution', '未知'),
                'uncensored': result.get('uncensored', False),
            }]

        if not candidates:
            self.update_item(fanhao, '❌ 磁力均已失效', live={})
            self.log(f'[{fanhao}] 所有候选磁力都标记过失效，跳过（可清空失效记录后重试）')
            with self._lock:
                self._fail += 1
            self._sync_progress()
            return

        total = len(candidates)
        wait_min = max(1, self.stall_timeout // 60)

        for idx, cand in enumerate(candidates, 1):
            if self.cancelled:
                break

            label = f"{cand['size_text']} · {cand['resolution']}"
            self.update_item(fanhao, f'⬇ 尝试 {idx}/{total} · {label}', live={})
            self.log(
                f"[{fanhao}] 尝试候选 {idx}/{total}"
                f"（{label}，最多等 {wait_min} 分钟）: {cand['name'][:70]}"
            )

            tmpdir = os.path.join(
                self.download_dir, STAGING_DIR_NAME, f'{self.id}-{fanhao}')
            os.makedirs(tmpdir, exist_ok=True)

            try:
                def _on_progress(info, _fh=fanhao):
                    self._update_live(_fh, info)

                filepath = download(
                    cand['link'], tmpdir, aria2c, fanhao,
                    lambda msg, _fh=fanhao: self.log(f'[{_fh}] {msg}'),
                    owner=self.id,
                    on_progress=_on_progress,
                    stall_timeout=self.stall_timeout,
                    engine=self.engine,
                )

                # 成功：先把文件移出暂存目录，再让 finally 清空目录
                if filepath and os.path.isfile(filepath):
                    dest = self._move_to_library(filepath, fanhao)
                    if dest:
                        size_gb = os.path.getsize(dest) / 1024 ** 3
                        with self._lock:
                            self._ok += 1
                            self._downloaded.append(dest)
                        self.update_item(fanhao, f'✅ {size_gb:.2f}GB', live={})
                        self.log(f'[{fanhao}] ✅ 完成 {os.path.basename(dest)}')
                        self._sync_progress()
                        return
                    self.log(f'[{fanhao}] 候选 {idx} 已下载但移动失败')
                elif not self.cancelled:
                    self.log(f'[{fanhao}] 候选 {idx} 没下到数据（多半没有做种）')
            except Exception as e:
                logger.error(f'[{fanhao}] 候选 {idx} 下载异常: {e}')
                self.log(f'[{fanhao}] 候选 {idx} 异常: {e}')
            finally:
                import shutil as _shutil
                _shutil.rmtree(tmpdir, ignore_errors=True)
                try:
                    staging = os.path.dirname(tmpdir)
                    if os.path.isdir(staging) and not os.listdir(staging):
                        os.rmdir(staging)
                except OSError:
                    pass

            if self.cancelled:
                break
            if idx < total:
                self.update_item(fanhao, f'⏭ 候选 {idx} 无源，换下一个…', live={})

        if self.cancelled:
            self.update_item(fanhao, '⏹ 已取消', live={})
        else:
            self.update_item(fanhao, f'❌ {total} 个候选均无可用源', live={})
            self.log(f'[{fanhao}] ❌ 所有 {total} 个候选都没下到数据（资源已冷）')

        with self._lock:
            self._fail += 1
        self._sync_progress()

    def _cleanup_stale_staging(self, max_age_hours=3):
        """清理历史残留的未完成下载（进程被强杀时会留下）"""
        staging = os.path.join(self.download_dir, STAGING_DIR_NAME)
        if not os.path.isdir(staging):
            return

        import shutil as _shutil
        cutoff = time.time() - max_age_hours * 3600
        removed = 0
        for entry in os.scandir(staging):
            try:
                if entry.stat().st_mtime < cutoff:
                    _shutil.rmtree(entry.path, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        if removed:
            self.log(f'清理了 {removed} 个残留的未完成下载')
        try:
            if not os.listdir(staging):
                os.rmdir(staging)
        except OSError:
            pass

    # ── PikPak 云端入库 ──

    def _pikpak_one(self, fanhao, result, _aria2c=None):
        """把磁力提交到 PikPak 云端离线下载，完成后清掉非视频文件

        本地不产生任何文件；番号候选按优先级逐个尝试。
        """
        if self.cancelled:
            self.update_item(fanhao, '⏹ 已取消', live={})
            return

        candidates = result.get('candidates') or []
        if not candidates and result.get('download_link'):
            candidates = [{'link': result['download_link'],
                           'infohash': result.get('infohash', ''),
                           'name': result.get('title', fanhao),
                           'size_text': result.get('size_text', '未知'),
                           'resolution': result.get('resolution', '未知')}]

        # 跳过历史上失效过的磁力，改试其它候选
        total_found = len(candidates)
        candidates, skipped_bad = magnet_memory.filter_candidates(candidates)
        if skipped_bad:
            self.log(f'[{fanhao}] 跳过 {skipped_bad} 个已知失效的磁力'
                     f'（共 {total_found} 个候选），试剩下的 {len(candidates)} 个')

        if not candidates:
            self.update_item(fanhao, '❌ 磁力均已失效', live={})
            self.log(f'[{fanhao}] 所有候选磁力都标记过失效，跳过（可清空失效记录后重试）')
            with self._lock:
                self._fail += 1
            self._sync_progress()
            return

        total = len(candidates)
        for idx, cand in enumerate(candidates, 1):
            if self.cancelled:
                break

            label = f"{cand.get('size_text','?')} · {cand.get('resolution','?')}"
            self.update_item(fanhao, f'☁ 提交 {idx}/{total} · {label}', live={})
            self.log(f'[{fanhao}] 提交云端 {idx}/{total}（{label}）: '
                     f"{cand.get('name','')[:60]}")

            try:
                task_id, info = pikpak.add_task(
                    cand['link'], parent_id=self._pikpak_parent)
            except pikpak.AuthError:
                self.update_item(fanhao, '❌ 登录失效', live={})
                raise RuntimeError(
                    'PikPak 登录已失效（凭证被清除）。请在网页上重新登录后再试')
            if not task_id:
                err_text = str(info)[:200]
                if is_account_error(err_text):
                    self.update_item(fanhao, '⚠ 账号受限', live={})
                    raise RuntimeError(
                        f'PikPak 提交被拒（{err_text}）：可能是配额/流量/风控限制')
                self.log(f'[{fanhao}] 提交失败: {err_text}')
                if idx < total:
                    self.update_item(fanhao, '⏭ 提交失败，换下一个…', live={})
                continue

            # 新任务已建 → 任务列表缓存失效
            pikpak.invalidate_tasks()

            self.log(f'[{fanhao}] 云端任务已创建: {task_id}')

            # 轮询云端进度
            last_log = {'t': 0.0}

            def _on_task(task, _fh=fanhao):
                import time as _t
                state = task.get('state')
                prog = task.get('progress', '')
                if state in ('complete', 'error'):
                    return
                self.update_item(_fh, f'☁ 云端下载中 {prog}', live={})

                # 每 2 分钟在日志里报一次，避免看起来"卡住"
                now = _t.time()
                if now - last_log['t'] > 120:
                    last_log['t'] = now
                    self.log(f'[{_fh}] 云端下载中 {prog}（等待 PikPak 服务器）')

            try:
                state, task = pikpak.poll_until_done(
                    task_id, on_progress=_on_task,
                    timeout=1200, interval=6.0, stall_timeout=300)
            except pikpak.AuthError:
                raise RuntimeError(
                    'PikPak 登录已失效（凭证被清除）。请在网页上重新登录后再试')

            if self.cancelled:
                self.update_item(fanhao, '⏹ 已取消（云端任务保留）', live={})
                break

            if state == 'stalled':
                prog = (task or {}).get('progress', '?')
                magnet_memory.mark_bad(
                    cand.get('infohash'), fanhao, f'云端卡在 {prog}',
                    cand.get('name', ''))
                self.log(f'[{fanhao}] 云端卡在 {prog} 没进展（无源），'
                         f'已记录该磁力失效，换下一个候选')
                self.update_item(fanhao, f'⚠ 卡在 {prog}，换磁力', live={})
                # 删掉这个卡住的任务，别占配额
                try:
                    pikpak.remove_task(task_id, delete_files=True)
                except Exception:
                    pass
                if idx < total:
                    continue
                break

            if state == 'timeout':
                magnet_memory.mark_bad(
                    cand.get('infohash'), fanhao, '云端超时',
                    cand.get('name', ''))
                self.log(f'[{fanhao}] 云端超时，已记录该磁力失效')
                self.update_item(fanhao, '⚠ 云端超时', live={})
                continue

            if state == 'error':
                msg = (task or {}).get('message') or '未知原因'

                # 配额/账号/风控类错误：跟磁力无关，不能拉黑，直接中止
                if is_account_error(msg):
                    self.update_item(fanhao, f'⚠ 账号受限', live={})
                    raise RuntimeError(
                        f'PikPak 账号问题（{msg}）：可能是配额/流量/风控限制，'
                        f'请稍后重试或检查会员状态')

                magnet_memory.mark_bad(
                    cand.get('infohash'), fanhao, f'云端失败: {msg}',
                    cand.get('name', ''))
                self.log(f'[{fanhao}] 云端任务失败: {msg}（已记录该磁力失效）')
                self.update_item(fanhao, f'❌ 云端失败: {msg[:22]}', live={})
                # 清掉失败的云端任务，避免占配额/列表
                try:
                    pikpak.remove_task(task_id, delete_files=True)
                except Exception:
                    pass
                if idx < total:
                    continue
                break

            # 完成 → 标记结果（清理/拍平/改名统一放到批次末尾做，省时间）
            file_id = (task or {}).get('file_id')
            file_name = (task or {}).get('file_name') or ''
            size_text = (task or {}).get('file_size') or cand.get('size_text', '?')

            # 定点整理这一个文件夹（只碰它，不扫目标目录全表）
            if file_id:
                try:
                    kind = pikpak.get_kind(file_id)
                    if kind == 'folder':
                        moved, renamed, deleted = pikpak.tidy_task_folder(
                            file_id, self._pikpak_parent, log_emit=self.log)
                        if deleted:
                            self.log(f'[{fanhao}] 清理广告 {deleted} 个')
                        if moved:
                            self.log(f'[{fanhao}] 已搬出 {moved} 个视频')
                    else:
                        pikpak.normalize_name(
                            file_id, fanhao, self._pikpak_parent, log_emit=self.log)
                except pikpak.AuthError:
                    raise RuntimeError('整理时登录失效，请重新登录')
                except Exception as e:
                    self.log(f'[{fanhao}] 整理出错: {e}')

            self.update_item(fanhao, f'✅ 已入库 {size_text}', live={})
            self.log(f'[{fanhao}] ✅ 已入库 {size_text}')

            with self._lock:
                self._ok += 1
            # 注意：不要 invalidate_index —— tidy/normalize 内部已用
            # register_file 增量登记，清了反而要重扫 500 个文件（20 秒）
            self._sync_progress()
            return

        # 所有候选都失败
        if not self.cancelled:
            self.update_item(fanhao, '❌ 云端全部失败', live={})
        with self._lock:
            self._fail += 1
        self._sync_progress()

    def _update_live(self, fanhao, info):
        """把 aria2c 的实时进度写进条目并汇总字节进度"""
        speed = info.get('speed') or 0
        live = {
            'done': info.get('done', 0),
            'total': info.get('total', 0),
            'percent': info.get('percent', 0),
            'speed': speed,
            'peers': info.get('peers', 0),
            'seeds': info.get('seeds', 0),
            'has_meta': info.get('has_meta', False),
        }

        if not live['has_meta']:
            text = '⏳ 找种中'
            if live['peers'] or live['seeds']:
                text += f" · 节点{live['peers']}/种{live['seeds']}"
        else:
            text = f"⬇ {live['percent']}% · {_fmt_speed(speed)}"
            text += f" · 节点{live['peers']}/种{live['seeds']}"

        self.update_item(fanhao, text, live=live)

        # 汇总所有条目的字节进度
        with self._lock:
            done = sum((i.get('live') or {}).get('done', 0) for i in self.items)
            total = sum((i.get('live') or {}).get('total', 0) for i in self.items)
            self.bytes_done, self.bytes_total = done, total

    def _move_to_library(self, src, fanhao):
        """把临时目录里的文件移到下载目录（同名自动加后缀）"""
        name, ext = os.path.splitext(os.path.basename(src))
        dest = os.path.join(self.download_dir, f'{name}{ext}')

        counter = 0
        while os.path.exists(dest):
            counter += 1
            suffix = f'_{fanhao}' if counter == 1 else f'_{fanhao}_{counter}'
            dest = os.path.join(self.download_dir, f'{name}{suffix}{ext}')

        try:
            os.replace(src, dest)
            return dest
        except OSError:
            pass
        try:
            import shutil
            shutil.move(src, dest)
            return dest
        except OSError as e:
            logger.error(f'[{fanhao}] 移动文件失败: {e}')
            return None

    def _process_covers(self):
        ffmpeg_path = cover.get_ffmpeg_path()
        if not ffmpeg_path:
            self.log('FFmpeg 不可用，跳过封面处理')
            return

        targets = []
        for path in self._downloaded:
            if not os.path.isfile(path):
                continue
            from app.core.scanner import extract_fanhao
            fanhao = extract_fanhao(os.path.basename(path))
            if not fanhao:
                continue
            if cover.has_attached_pic(path, ffmpeg_path):
                self.log(f'跳过（已有封面）: {os.path.basename(path)}')
                continue
            targets.append((path, fanhao))

        if not targets:
            self.log('没有需要植入封面的视频')
            return

        self.log(f'开始为 {len(targets)} 个视频植入封面...')
        ok = bad = 0
        with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
            for path, fanhao in targets:
                if self.cancelled:
                    break
                result = cover.process_single(
                    path, fanhao, tmpdir, ffmpeg_path, True)
                if result.get('success'):
                    ok += 1
                    self.log(f'[{fanhao}] 封面完成 ✅')
                else:
                    bad += 1
                    self.log(f'[{fanhao}] 封面失败: {result.get("error", "")}')
        self.log(f'封面处理结束：成功 {ok}，失败 {bad}')


# ═══════════════════════════════════════════
#  任务管理
# ═══════════════════════════════════════════

class JobManager:
    """持有所有任务，任务体在独立线程中执行"""

    def __init__(self, max_history=40, keep_finished_minutes=30):
        self._jobs = {}
        self._order = []
        self._lock = threading.Lock()
        self._max_history = max_history
        self._keep_finished = keep_finished_minutes * 60
        self._start_sweeper()

    def _start_sweeper(self, interval=120):
        """后台线程：定期回收已完成任务，避免内存无限增长"""
        def _sweep():
            while True:
                time.sleep(interval)
                try:
                    self.sweep()
                except Exception as e:
                    logger.debug(f'任务回收异常: {e}')

        threading.Thread(target=_sweep, daemon=True, name='job-sweeper').start()

    def sweep(self):
        """回收：超时完成的整条删除；刚完成的只截断日志"""
        now = time.time()
        dropped = 0
        with self._lock:
            for jid in list(self._order):
                job = self._jobs.get(jid)
                if job is None:
                    self._order.remove(jid)
                    continue
                if not job.finished:
                    continue

                age = now - (job.finished_at or job.created_at)
                if age > self._keep_finished:
                    self._order.remove(jid)
                    self._jobs.pop(jid, None)
                    dropped += 1
                elif age > 120:
                    # 已结束 2 分钟以上：只留最后 100 行日志
                    with job._lock:
                        if len(job._logs) > 100:
                            kept = list(job._logs)[-100:]
                            job._logs.clear()
                            job._logs.extend(kept)

        if dropped:
            logger.info(f'已回收 {dropped} 个历史任务')

    def submit(self, job):
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._trim()

        def _run():
            job.status = 'running'
            job.log('任务开始')
            try:
                job.run_body()
                if job.cancelled:
                    job.status = 'cancelled'
                    job.log('任务已取消')
                else:
                    job.status = 'done'
                    job.set_stage('完成')
            except JobCancelled:
                job.status = 'cancelled'
                job.log('任务已取消')
            except Exception as e:
                import traceback
                job.status = 'error'
                job.error = str(e)
                job.log(f'任务失败: {e}')
                logger.error(f'任务 {job.id} 失败: {e}')
                logger.debug(traceback.format_exc())
            finally:
                job.finished_at = time.time()

        job._thread = threading.Thread(target=_run, daemon=True,
                                       name=f'job-{job.id}')
        job._thread.start()
        return job

    def _trim(self):
        """只保留最近 N 个任务（优先清理已结束的）"""
        while len(self._order) > self._max_history:
            for i, jid in enumerate(self._order):
                job = self._jobs.get(jid)
                if job is None or job.finished:
                    self._order.pop(i)
                    self._jobs.pop(jid, None)
                    break
            else:
                break   # 全是运行中的任务，不清理

    def get(self, job_id):
        with self._lock:
            return self._jobs.get(job_id)

    def find_running(self, kind, predicate=None):
        """找出某类正在运行的任务（可选过滤条件）"""
        with self._lock:
            candidates = [self._jobs[i] for i in self._order if i in self._jobs]
        for job in candidates:
            if job.kind != kind or job.finished:
                continue
            if predicate is None or predicate(job):
                return job
        return None

    def list(self):
        with self._lock:
            jobs = [self._jobs[i] for i in reversed(self._order) if i in self._jobs]
        result = []
        for job in jobs:
            snap = job.snapshot(0)
            snap['logs'] = []
            result.append(snap)
        return result


manager = JobManager()
