"""桌面版封面处理线程（PyQt6 包装层）

核心逻辑在 app/core/cover.py，这里只负责 Qt 信号与两阶段流程。
"""
import logging
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import QThread, pyqtSignal

from app.core.cover import (
    ensure_ffmpeg, get_ffmpeg_path, has_attached_pic, process_single,
)
from app.core.scanner import scan_videos, clean_filename

logger = logging.getLogger('AutoCoverMaster')

# 兼容旧引用（app/core/download_worker.py 等曾直接调用这些私有名）
_get_ffmpeg_path = get_ffmpeg_path
_has_attached_pic = has_attached_pic
_process_single = process_single


class CoverWorker(QThread):
    """后台工作线程：扫描、刮削、植入封面

    两阶段流程：
      1. 扫描阶段 —— 找出没有封面的视频，发 scan_complete 信号等待用户确认
      2. 处理阶段 —— 调用 start_processing() 重新启动线程执行
    """

    progress_updated = pyqtSignal(int, int)      # (current, total)
    log_line = pyqtSignal(str)
    file_finished = pyqtSignal(str, bool, str)   # (filename, success, error_msg)
    scan_complete = pyqtSignal(int, int)         # (total, skip_count)
    scan_exhausted = pyqtSignal(str)             # (reason)
    process_finished = pyqtSignal(int, int)      # (success, fail)

    def __init__(self, folder_path, max_workers=3,
                 convert_mkv=False, auto_rename=False, parent=None):
        super().__init__(parent)
        self.folder_path = folder_path
        self.max_workers = max_workers
        self.convert_mkv = convert_mkv
        self.auto_rename = auto_rename
        self._cancelled = False
        self._ffmpeg_path = None
        self._videos_to_process = None

    def cancel(self):
        self._cancelled = True

    def start_processing(self):
        """主线程确认后调用：重新启动线程进入处理阶段"""
        self._cancelled = False
        self.start()

    def _ensure_ffmpeg(self):
        return ensure_ffmpeg(self.log_line.emit)

    # ── 入口 ──

    def run(self):
        self._ffmpeg_path = self._ensure_ffmpeg()
        if not self._ffmpeg_path:
            self.progress_updated.emit(0, 0)
            self.scan_exhausted.emit('FFmpeg 不可用')
            return

        if self._videos_to_process is not None:
            self._process_phase()
        else:
            self._scan_phase()

    # ── Phase 1: 扫描 ──

    def _scan_phase(self):
        logger.info(f'开始扫描: {self.folder_path}')
        self.log_line.emit('正在扫描视频文件...')
        all_videos = scan_videos(self.folder_path)

        if not all_videos:
            self.log_line.emit('未找到可处理的视频文件')
            self.progress_updated.emit(0, 0)
            self.scan_exhausted.emit('未找到视频文件')
            return

        if self.auto_rename:
            self.log_line.emit('正在整理文件名...')
            renamed = 0
            for i, (filepath, fanhao) in enumerate(all_videos):
                if self._cancelled:
                    break
                dirpath = os.path.dirname(filepath)
                old_name = os.path.basename(filepath)
                new_name = clean_filename(old_name, fanhao)
                if new_name and new_name != old_name:
                    new_path = os.path.join(dirpath, new_name)
                    if not os.path.exists(new_path):
                        try:
                            os.rename(filepath, new_path)
                            all_videos[i] = (new_path, fanhao)
                            renamed += 1
                            self.log_line.emit(f'  {old_name} → {new_name}')
                        except OSError as e:
                            logger.warning(f'重命名失败 {old_name}: {e}')
            if renamed:
                self.log_line.emit(f'文件名整理完成，已重命名 {renamed} 个文件')

        self.log_line.emit('正在检测已有封面...')
        videos_to_process = []
        skip_count = 0
        total_videos = len(all_videos)

        for i, (filepath, fanhao) in enumerate(all_videos):
            if self._cancelled:
                self.log_line.emit('扫描已取消')
                self.scan_exhausted.emit('已取消')
                return

            self.progress_updated.emit(i + 1, total_videos)

            if has_attached_pic(filepath, self._ffmpeg_path):
                skip_count += 1
                self.log_line.emit(f'跳过已有封面: {os.path.basename(filepath)}')
            else:
                videos_to_process.append((filepath, fanhao))

        if skip_count:
            self.log_line.emit(f'检测完成，{skip_count} 个视频已有封面，将跳过')
        else:
            self.log_line.emit('检测完成，所有视频均需处理')

        if not videos_to_process:
            self.log_line.emit('没有需要处理的视频')
            self.progress_updated.emit(0, 0)
            self.scan_exhausted.emit('无需处理')
            return

        self._videos_to_process = videos_to_process
        self.scan_complete.emit(len(videos_to_process), skip_count)

    # ── Phase 2: 处理 ──

    def _process_phase(self):
        videos = self._videos_to_process
        total = len(videos)
        logger.info(f'开始处理 {total} 个视频（并发 {self.max_workers}）')

        completed = success_count = fail_count = 0
        self.progress_updated.emit(0, total)

        with tempfile.TemporaryDirectory(prefix='av_cover_') as tmpdir:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                future_map = {
                    executor.submit(
                        process_single, fp, fh, tmpdir,
                        self._ffmpeg_path, self.convert_mkv
                    ): (fp, fh)
                    for fp, fh in videos
                }

                for future in as_completed(future_map):
                    if self._cancelled:
                        self.log_line.emit('任务已取消')
                        break

                    result = future.result()
                    completed += 1
                    if result['success']:
                        success_count += 1
                    else:
                        fail_count += 1

                    self.file_finished.emit(
                        os.path.basename(result['filepath']),
                        result['success'],
                        result['error'],
                    )
                    self.progress_updated.emit(completed, total)

        self.log_line.emit(f'处理完成！成功: {success_count}, 失败: {fail_count}')
        self.progress_updated.emit(completed, total)
        self.process_finished.emit(success_count, fail_count)
