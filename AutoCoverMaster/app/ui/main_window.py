import os
import logging

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLineEdit, QLabel, QPlainTextEdit,
    QProgressBar, QSpinBox, QCheckBox, QFileDialog, QMessageBox,
    QTabWidget,
)
from PyQt6.QtCore import Qt, pyqtSignal

from app.core.worker import CoverWorker
from app.ui.download_tab import DownloadTab

logger = logging.getLogger('AutoCoverMaster')


class CoverTab(QWidget):
    """封面处理选项卡（从原 MainWindow 抽离）"""

    log_signal = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.worker = None
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # ── 路径选择 ──
        path_layout = QHBoxLayout()
        path_label = QLabel('视频目录:')
        path_label.setFixedWidth(70)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText('请选择存放视频文件的文件夹...')
        browse_btn = QPushButton('浏览')
        browse_btn.clicked.connect(self._browse_folder)
        path_layout.addWidget(path_label)
        path_layout.addWidget(self.path_edit, 1)
        path_layout.addWidget(browse_btn)
        layout.addLayout(path_layout)

        # ── 设置行 ──
        settings_layout = QHBoxLayout()
        settings_layout.addWidget(QLabel('并发数:'))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 10)
        self.concurrency_spin.setValue(10)
        self.concurrency_spin.setFixedWidth(60)
        settings_layout.addWidget(self.concurrency_spin)

        settings_layout.addSpacing(20)

        self.mkv_to_mp4_check = QCheckBox('MKV 自动转 MP4 (封面兼容性更好)')
        self.mkv_to_mp4_check.setToolTip(
            '勾选后，MKV 文件将自动转为 MP4 容器并植入封面\n'
            '视频和音频流直接拷贝，零画质损失'
        )
        self.mkv_to_mp4_check.setChecked(True)
        settings_layout.addWidget(self.mkv_to_mp4_check)

        settings_layout.addSpacing(20)

        self.auto_rename_check = QCheckBox('自动整理文件名（只保留番号和清晰度标记）')
        self.auto_rename_check.setToolTip(
            '去除文件名中的网址、描述等无关内容\n'
            '如 "4k2.me@300MIUM-1287.mp4" → "300MIUM-1287.mp4"'
        )
        self.auto_rename_check.setChecked(True)
        settings_layout.addWidget(self.auto_rename_check)
        settings_layout.addStretch(1)
        layout.addLayout(settings_layout)

        # ── 控制台 ──
        console_label = QLabel('控制台输出:')
        layout.addWidget(console_label)

        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setStyleSheet("""
            QPlainTextEdit {
                background-color: #1e1e1e;
                color: #d4d4d4;
                font-family: Consolas, 'Courier New', monospace;
                font-size: 13px;
                border: 1px solid #333;
                border-radius: 4px;
                padding: 8px;
            }
        """)
        layout.addWidget(self.console, 1)

        # ── 进度条 ──
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        # ── 按钮 ──
        btn_layout = QHBoxLayout()
        self.start_btn = QPushButton('开始处理')
        self.start_btn.setStyleSheet("""
            QPushButton {
                background-color: #0078d4;
                color: white;
                font-size: 15px;
                font-weight: bold;
                padding: 10px 32px;
                border: none;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #1a8ad4; }
            QPushButton:disabled { background-color: #555; color: #999; }
        """)
        self.start_btn.clicked.connect(self._toggle_processing)

        self.cancel_btn = QPushButton('取消')
        self.cancel_btn.setStyleSheet("""
            QPushButton {
                font-size: 15px;
                padding: 10px 32px;
                border: 1px solid #555;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #3a3a3a; }
            QPushButton:disabled { color: #555; }
        """)
        self.cancel_btn.clicked.connect(self._cancel_processing)
        self.cancel_btn.setEnabled(False)

        btn_layout.addStretch(1)
        btn_layout.addWidget(self.start_btn)
        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addStretch(1)
        layout.addLayout(btn_layout)

    # ── 槽函数 ──

    def _browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, '选择视频文件夹')
        if folder:
            self.path_edit.setText(folder)

    def _append_log(self, message):
        self.console.appendPlainText(message)
        scrollbar = self.console.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _toggle_processing(self):
        folder = self.path_edit.text().strip()
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(self, '提示', '请先选择有效的视频目录')
            return

        if self.worker and self.worker.isRunning():
            return

        self.console.clear()
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat('准备中...')

        max_workers = self.concurrency_spin.value()
        convert_mkv = self.mkv_to_mp4_check.isChecked()
        auto_rename = self.auto_rename_check.isChecked()
        self.worker = CoverWorker(folder, max_workers, convert_mkv, auto_rename)

        self.worker.progress_updated.connect(self._on_progress)
        self.worker.log_line.connect(self._append_log)
        self.worker.file_finished.connect(self._on_file_finished)
        self.worker.scan_complete.connect(self._on_scan_complete)
        self.worker.scan_exhausted.connect(self._on_scan_exhausted)
        self.worker.process_finished.connect(self._on_process_finished)

        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.worker.start()

    def _on_scan_complete(self, total, skip_count):
        msg = f'扫描完成！\n\n  需要处理: {total} 个视频\n'
        if skip_count > 0:
            msg += f'  已有封面跳过: {skip_count} 个\n\n'
        msg += '\n是否开始更换封面？'

        reply = QMessageBox.question(
            self, '确认操作', msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )

        if reply == QMessageBox.StandardButton.Yes:
            self.worker.start_processing()
        else:
            self._append_log('操作已取消')
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)

    def _on_scan_exhausted(self, reason):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

    def _on_process_finished(self, success, fail):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self._append_log('任务结束')

    def _cancel_processing(self):
        if self.worker and self.worker.isRunning():
            self._append_log('正在取消...')
            self.worker.cancel()

    def _on_progress(self, current, total):
        if total > 0:
            self.progress_bar.setRange(0, 100)
            pct = int(current / total * 100)
            self.progress_bar.setValue(pct)
            self.progress_bar.setFormat(f'{current} / {total}  ({pct}%)')
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat('等待中...')

    def _on_file_finished(self, filename, success, error_msg):
        if success:
            msg = f'✅ {filename}'
        else:
            msg = f'❌ {filename} — {error_msg[:60]}'
        self._append_log(msg)


class MainWindow(QMainWindow):
    """AutoCoverMaster 主窗口（含选项卡）"""

    log_signal = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._setup_ui()
        self.log_signal.connect(self._on_log)

    def _setup_ui(self):
        self.setWindowTitle('AutoCoverMaster - 自动视频封面匹配工具')
        self.setMinimumSize(900, 700)
        self.resize(1100, 750)

        # 选项卡控件
        tabs = QTabWidget()
        self.setCentralWidget(tabs)

        # Tab 1: 封面处理
        self.cover_tab = CoverTab()
        tabs.addTab(self.cover_tab, '封面处理')

        # Tab 2: 视频下载
        self.download_tab = DownloadTab()
        tabs.addTab(self.download_tab, '视频下载')

        # 连接下载选项卡的日志到主窗口信号
        self.download_tab.log_signal.connect(self._on_log)

    def closeEvent(self, event):
        """窗口关闭时停止后台下载线程"""
        worker = getattr(self.download_tab, '_worker', None)
        if worker is not None and worker.isRunning():
            worker.cancel()
            worker.wait(1500)
        super().closeEvent(event)

    def _on_log(self, message):
        """处理日志信号——当前由两个选项卡共享"""
        pass  # 每个选项卡有自己的控制台，无需额外处理
