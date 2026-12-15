"""番号下载工作线程

流程：
  Phase 1 — 逐个番号搜索 jav8.pro，提取磁力链接并评分择优（串行，便于看日志）
  Phase 2 — 按优先级排序后并发下载（aria2c）
  Phase 3 — 可选：下载完成后自动匹配并植入封面
"""
import logging
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import QThread, pyqtSignal

from app.core import jav8
from app.core import cover as cover_mod
from app.core.download import ensure_aria2c, download, cancel_all

logger = logging.getLogger('AutoCoverMaster')

PRIORITY_LABELS = {
    600: 'P1 4K无码',
    500: 'P2 4K有码',
    400: 'P3 2K有码',
    300: 'P4 2K无码',
    200: 'P5 1080P有码',
    100: 'P6 1080P无码',
    80: 'P7 720P有码',
    50: 'P8 720P无码',
}


class DownloadWorker(QThread):
    """按番号列表下载视频"""

    progress_updated = pyqtSignal(int, int)          # (已完成, 总数)
    log_line = pyqtSignal(str)
    item_status = pyqtSignal(str, str)               # (番号, 状态文本)
    download_started = pyqtSignal(str, str)          # (番号, 磁力名)
    download_finished = pyqtSignal(str, bool, str)   # (番号, 成功, 信息)
    priority_info = pyqtSignal(str, int, str, bool)  # (番号, 评分, 分辨率, 是否无码)
    all_done = pyqtSignal(int, int)                  # (成功数, 失败数)

    def __init__(self, fanhaos, download_dir, max_workers=2,
                 auto_cover=True, prefer_uncensored=False, parent=None):
        super().__init__(parent)
        self._fanhaos = list(fanhaos)
        self._download_dir = download_dir
        self._max_workers = max(1, min(8, max_workers))
        self._auto_cover = auto_cover
        self._prefer_uncensored = prefer_uncensored
        self._cancelled = False

    def cancel(self):
        self._cancelled = True
        cancel_all()   # 终止正在跑的 aria2c

    # ── 主流程 ──

    def run(self):
        try:
            self._run()
        except Exception as e:
            import traceback
            self.log_line.emit(f'线程异常: {e}')
            self.log_line.emit(traceback.format_exc()[-300:])
            self.all_done.emit(0, 0)

    def _run(self):
        total = len(self._fanhaos)
        if total == 0:
            self.log_line.emit('番号列表为空')
            self.all_done.emit(0, 0)
            return

        os.makedirs(self._download_dir, exist_ok=True)
        self.log_line.emit(f'共 {total} 个番号，开始搜索 jav8.pro ...')
        self.progress_updated.emit(0, total)

        aria2c_path = ensure_aria2c(self.log_line.emit)
        if not aria2c_path:
            self.all_done.emit(0, 0)
            return

        # ── Phase 1: 搜索 + 择优 ──
        resolved, fail_count = self._resolve_all(total)
        if self._cancelled:
            self.log_line.emit('已取消')
            self.all_done.emit(0, fail_count)
            return
        if not resolved:
            self.log_line.emit('所有番号均未找到可用磁力链接')
            self.all_done.emit(0, fail_count)
            return

        # ── Phase 2: 并发下载 ──
        success_count = self._download_all(resolved, aria2c_path, total, fail_count)

        # ── Phase 3: 封面 ──
        if self._auto_cover and success_count > 0 and not self._cancelled:
            self._process_covers()

        self.log_line.emit(f'全部结束！成功 {success_count}，失败 {fail_count}')
        self.all_done.emit(success_count, fail_count)

    def _resolve_all(self, total):
        """Phase 1：串行搜索，返回 ([(番号, 结果)], 失败数)"""
        resolved = []
        fail_count = 0

        for i, fanhao in enumerate(self._fanhaos, 1):
            if self._cancelled:
                break

            self.item_status.emit(fanhao, '搜索中...')
            self.log_line.emit(f'[{fanhao}] 搜索中（{i}/{total}）...')

            result = jav8.resolve(fanhao, self._prefer_uncensored)

            if not result.get('download_link'):
                reason = result.get('error') or '未找到磁力链接'
                self.log_line.emit(f'[{fanhao}] {reason}，跳过')
                self.item_status.emit(fanhao, f'❌ {reason}')
                self.download_finished.emit(fanhao, False, reason)
                fail_count += 1
                continue

            priority = PRIORITY_LABELS.get(result['score'], f'评分{result["score"]}')
            uc = '无码' if result['uncensored'] else '有码'
            self.log_line.emit(
                f'[{fanhao}] {priority} | {result["resolution"]} {uc} | '
                f'{result["size_text"]} | {result["title"]}'
            )
            self.item_status.emit(
                fanhao,
                f'{result["resolution"]} {uc} · {result["size_text"]}',
            )
            self.priority_info.emit(
                fanhao, result['score'], result['resolution'], result['uncensored']
            )
            resolved.append((fanhao, result))

        resolved.sort(key=lambda x: x[1]['score'], reverse=True)
        self.progress_updated.emit(fail_count, total)
        return resolved, fail_count

    def _download_all(self, resolved, aria2c_path, total, fail_count):
        """Phase 2：按优先级并发下载，返回成功数"""
        success_count = 0
        self.log_line.emit(
            f'开始下载 {len(resolved)} 个视频（并发 {self._max_workers}）...'
        )

        with tempfile.TemporaryDirectory(prefix='av_dl_') as tmpdir:
            with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
                future_map = {}
                for fanhao, result in resolved:
                    if self._cancelled:
                        break
                    self.download_started.emit(fanhao, result['title'])
                    self.item_status.emit(fanhao, '⬇ 下载中...')
                    self.log_line.emit(
                        f'[{fanhao}] 开始下载 {result["size_text"]} → {result["title"]}'
                    )
                    future = executor.submit(
                        download,
                        result['download_link'], tmpdir, aria2c_path, fanhao,
                        self.log_line.emit,
                    )
                    future_map[future] = fanhao

                for future in as_completed(future_map):
                    fanhao = future_map[future]
                    try:
                        filepath = future.result()
                    except Exception as e:
                        logger.error(f'[{fanhao}] 下载异常: {e}')
                        filepath = None

                    if filepath and os.path.isfile(filepath):
                        dest = self._move_to_library(filepath, fanhao)
                        if dest:
                            size_gb = os.path.getsize(dest) / 1024 ** 3
                            self.log_line.emit(
                                f'[{fanhao}] ✅ 完成 {os.path.basename(dest)} '
                                f'({size_gb:.2f}GB)'
                            )
                            self.item_status.emit(fanhao, f'✅ {size_gb:.2f}GB')
                            self.download_finished.emit(fanhao, True, dest)
                            success_count += 1
                        else:
                            self.log_line.emit(f'[{fanhao}] 移动文件失败')
                            self.item_status.emit(fanhao, '❌ 移动失败')
                            self.download_finished.emit(fanhao, False, '移动文件失败')
                            fail_count += 1
                    else:
                        self.log_line.emit(f'[{fanhao}] ❌ 下载失败')
                        self.item_status.emit(fanhao, '❌ 下载失败')
                        self.download_finished.emit(fanhao, False, '下载失败')
                        fail_count += 1

                    self.progress_updated.emit(success_count + fail_count, total)

        return success_count

    def _move_to_library(self, src, fanhao):
        """把临时目录里的文件按番号命名移动到下载目录"""
        name, ext = os.path.splitext(os.path.basename(src))
        dest = os.path.join(self._download_dir, f'{name}{ext}')

        if os.path.exists(dest):
            dest = os.path.join(self._download_dir, f'{name}_{fanhao}{ext}')
        counter = 1
        while os.path.exists(dest):
            dest = os.path.join(
                self._download_dir, f'{name}_{fanhao}_{counter}{ext}')
            counter += 1

        try:
            os.replace(src, dest)   # 同盘快速移动
            return dest
        except OSError:
            pass

        try:
            import shutil as _shutil
            _shutil.move(src, dest)  # 跨盘：复制后删除
            return dest
        except OSError as e:
            logger.error(f'[{fanhao}] 移动文件失败: {e}')
            return None

    def _process_covers(self):
        """Phase 3：为下载目录中的视频植入封面"""
        from app.core.scanner import scan_videos

        ffmpeg_path = cover_mod.get_ffmpeg_path()
        if not ffmpeg_path:
            self.log_line.emit('FFmpeg 不可用，跳过封面处理')
            return

        videos = scan_videos(self._download_dir)
        if not videos:
            self.log_line.emit('未找到需要处理封面的视频')
            return

        self.log_line.emit(f'开始为 {len(videos)} 个视频植入封面...')
        ok = bad = 0

        with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
            for filepath, fanhao in videos:
                if self._cancelled:
                    break
                result = cover_mod.process_single(
                    filepath, fanhao, tmpdir, ffmpeg_path, convert_mkv=True
                )
                if result.get('success'):
                    ok += 1
                    self.log_line.emit(f'[{fanhao}] 封面完成')
                else:
                    bad += 1
                    self.log_line.emit(
                        f'[{fanhao}] 封面失败: {result.get("error", "未知错误")}')

        self.log_line.emit(f'封面处理结束！成功 {ok}，失败 {bad}')
