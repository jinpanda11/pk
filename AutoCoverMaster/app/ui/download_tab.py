"""视频下载选项卡 — 按番号去 jav8.pro 自动找磁力并下载

不再依赖 missav.ai 登录/收藏页爬取。
"""
import logging
import os
import re

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QSplitter, QVBoxLayout,
    QWidget,
)

from app.core.download_worker import DownloadWorker
from app.core.scanner import extract_fanhao

logger = logging.getLogger('AutoCoverMaster')

_SPLIT_RE = re.compile(r'[\s,;、，；|]+')


class DownloadTab(QWidget):
    """下载功能选项卡"""

    log_signal = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker = None
        self._setup_ui()

    # ══════════════════════════════════════
    #  UI
    # ══════════════════════════════════════

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # ── 番号输入 ──
        input_group = QGroupBox('番号输入（每行一个，也可用逗号/空格分隔）')
        input_layout = QVBoxLayout(input_group)

        self.fanhao_input = QPlainTextEdit()
        self.fanhao_input.setPlaceholderText(
            '例如：\nURE-097\nABC-123\n200GANA-3069'
        )
        self.fanhao_input.setMaximumHeight(110)
        self.fanhao_input.setStyleSheet("""
            QPlainTextEdit {
                background-color: #1e1e1e;
                color: #d4d4d4;
                font-family: Consolas, monospace;
                font-size: 13px;
                border: 1px solid #333;
                border-radius: 4px;
                padding: 6px;
            }
        """)
        input_layout.addWidget(self.fanhao_input)

        input_btns = QHBoxLayout()
        self.import_btn = QPushButton('从文件夹读取番号')
        self.import_btn.setToolTip('扫描文件夹里的视频文件名，自动提取番号')
        self.import_btn.clicked.connect(self._import_from_folder)
        input_btns.addWidget(self.import_btn)

        self.clear_btn = QPushButton('清空')
        self.clear_btn.clicked.connect(self._clear_input)
        input_btns.addWidget(self.clear_btn)

        self.count_label = QLabel('已识别 0 个番号')
        self.count_label.setStyleSheet('color: #888;')
        self.fanhao_input.textChanged.connect(self._update_count)
        input_btns.addWidget(self.count_label)
        input_btns.addStretch(1)
        input_layout.addLayout(input_btns)

        layout.addWidget(input_group)

        # ── 下载设置 ──
        settings_group = QGroupBox('下载设置')
        settings_layout = QVBoxLayout(settings_group)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel('下载目录:'))
        self.save_dir_edit = QPlainTextEdit()
        self.save_dir_edit.setMaximumHeight(28)
        self.save_dir_edit.setPlaceholderText('选择视频保存目录...')
        self.save_dir_edit.setPlainText(
            os.path.join(os.path.expanduser('~'), 'Downloads', 'AV')
        )
        browse_btn = QPushButton('浏览')
        browse_btn.clicked.connect(self._browse_save_dir)
        row1.addWidget(self.save_dir_edit, 1)
        row1.addWidget(browse_btn)
        settings_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel('同时下载:'))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 6)
        self.concurrency_spin.setValue(2)
        self.concurrency_spin.setFixedWidth(60)
        self.concurrency_spin.setToolTip('BT 下载建议 1~3，太多会互相抢带宽')
        row2.addWidget(self.concurrency_spin)
        row2.addSpacing(20)

        self.prefer_uncensored_check = QCheckBox('优先无码版本')
        self.prefer_uncensored_check.setToolTip(
            '勾选后，在同等或更低分辨率下优先选择无码磁力'
        )
        row2.addWidget(self.prefer_uncensored_check)
        row2.addSpacing(20)

        self.auto_cover_check = QCheckBox('下载后自动植入封面')
        self.auto_cover_check.setChecked(True)
        row2.addWidget(self.auto_cover_check)
        row2.addStretch(1)
        settings_layout.addLayout(row2)

        layout.addWidget(settings_group)

        # ── 列表 + 控制台 ──
        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel('任务列表:'))
        self.task_list = QListWidget()
        self.task_list.setStyleSheet("""
            QListWidget {
                background-color: #1e1e1e;
                color: #d4d4d4;
                font-family: Consolas, monospace;
                font-size: 12px;
                border: 1px solid #333;
                border-radius: 4px;
            }
            QListWidget::item { padding: 4px 8px; }
            QListWidget::item:alternate { background-color: #252525; }
        """)
        left_layout.addWidget(self.task_list, 1)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(QLabel('运行日志:'))
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setStyleSheet("""
            QPlainTextEdit {
                background-color: #1e1e1e;
                color: #d4d4d4;
                font-family: Consolas, 'Courier New', monospace;
                font-size: 12px;
                border: 1px solid #333;
                border-radius: 4px;
                padding: 6px;
            }
        """)
        right_layout.addWidget(self.console, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        right_layout.addWidget(self.progress_bar)
        splitter.addWidget(right)

        splitter.setSizes([320, 420])
        layout.addWidget(splitter, 1)

        # ── 按钮 ──
        btn_layout = QHBoxLayout()

        self.start_btn = QPushButton('开始下载')
        self.start_btn.setStyleSheet("""
            QPushButton {
                background-color: #4caf50;
                color: white;
                font-size: 14px;
                font-weight: bold;
                padding: 10px 28px;
                border: none;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #66bb6a; }
            QPushButton:disabled { background-color: #555; color: #999; }
        """)
        self.start_btn.clicked.connect(self._start_download)

        self.cancel_btn = QPushButton('取消')
        self.cancel_btn.setStyleSheet("""
            QPushButton {
                font-size: 14px;
                padding: 10px 24px;
                border: 1px solid #555;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #3a3a3a; }
            QPushButton:disabled { color: #555; }
        """)
        self.cancel_btn.clicked.connect(self._cancel)
        self.cancel_btn.setEnabled(False)

        btn_layout.addWidget(self.start_btn)
        btn_layout.addStretch(1)
        btn_layout.addWidget(self.cancel_btn)
        layout.addLayout(btn_layout)

    # ══════════════════════════════════════
    #  输入解析
    # ══════════════════════════════════════

    def _parse_fanhaos(self):
        """从输入框解析番号列表（归一化 + 去重 + 保序）"""
        raw = self.fanhao_input.toPlainText()
        seen = set()
        result = []

        for token in _SPLIT_RE.split(raw):
            token = token.strip()
            if not token:
                continue
            found = extract_fanhao(token) or token.upper()
            key = found.upper()
            if key in seen:
                continue
            seen.add(key)
            result.append(found)

        return result

    def _update_count(self):
        self.count_label.setText(f'已识别 {len(self._parse_fanhaos())} 个番号')

    def _clear_input(self):
        self.fanhao_input.clear()

    def _import_from_folder(self):
        """扫描文件夹中的视频文件名 → 提取番号填入输入框"""
        folder = QFileDialog.getExistingDirectory(self, '选择包含视频的文件夹')
        if not folder:
            return

        from app.core.scanner import scan_videos
        videos = scan_videos(folder)
        if not videos:
            QMessageBox.information(self, '提示', '该文件夹中没有识别到番号')
            return

        existing = self._parse_fanhaos()
        merged = existing + [f for _p, f in videos if f not in existing]
        self.fanhao_input.setPlainText('\n'.join(dict.fromkeys(merged)))
        self._append_console(f'从文件夹导入 {len(videos)} 个番号')

    def _browse_save_dir(self):
        folder = QFileDialog.getExistingDirectory(self, '选择下载目录')
        if folder:
            self.save_dir_edit.setPlainText(folder)

    # ══════════════════════════════════════
    #  任务控制
    # ══════════════════════════════════════

    def _start_download(self):
        fanhaos = self._parse_fanhaos()
        if not fanhaos:
            QMessageBox.warning(self, '提示', '请先输入番号')
            return

        save_dir = self.save_dir_edit.toPlainText().strip()
        if not save_dir:
            QMessageBox.warning(self, '提示', '请先选择下载目录')
            return

        os.makedirs(save_dir, exist_ok=True)
        self.console.clear()

        # 填充任务列表
        self.task_list.clear()
        for fanhao in fanhaos:
            item = QListWidgetItem(f'{fanhao}  等待中')
            self.task_list.addItem(item)

        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat('0 / %m')

        self._worker = DownloadWorker(
            fanhaos,
            save_dir,
            max_workers=self.concurrency_spin.value(),
            auto_cover=self.auto_cover_check.isChecked(),
            prefer_uncensored=self.prefer_uncensored_check.isChecked(),
        )
        self._worker.log_line.connect(self._append_console)
        self._worker.item_status.connect(self._on_item_status)
        self._worker.progress_updated.connect(self._on_progress)
        self._worker.download_finished.connect(self._on_download_finished)
        self._worker.all_done.connect(self._on_all_done)
        self._worker.start()

    def _cancel(self):
        if self._worker and self._worker.isRunning():
            self._worker.cancel()
            self._append_console('正在取消...（当前下载需等 aria2c 结束）')
        self.cancel_btn.setEnabled(False)

    def _on_all_done(self, success, fail):
        self._append_console(f'任务结束：成功 {success}，失败 {fail}')
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)

    # ══════════════════════════════════════
    #  信号处理
    # ══════════════════════════════════════

    def _append_console(self, msg):
        self.console.appendPlainText(msg)
        bar = self.console.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.log_signal.emit(msg)

    def _on_item_status(self, fanhao, status):
        for i in range(self.task_list.count()):
            item = self.task_list.item(i)
            if item and item.text().startswith(fanhao + ' '):
                item.setText(f'{fanhao}  {status}')
                break

    def _on_progress(self, current, total):
        if total <= 0:
            return
        pct = int(current / total * 100)
        self.progress_bar.setValue(pct)
        self.progress_bar.setFormat(f'{current} / {total}  ({pct}%)')

    def _on_download_finished(self, fanhao, success, info):
        icon = '✅' if success else '❌'
        self._append_console(f'{icon} [{fanhao}] {info}')
