import os
import sys
import logging
from datetime import datetime

MAX_LOG_FILES = 5  # 只保留最近 5 个日志文件


def _get_logs_dir():
    """返回 logs 目录（exe 同目录或项目根目录）"""
    if getattr(sys, 'frozen', False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    logs_dir = os.path.join(base, 'logs')
    os.makedirs(logs_dir, exist_ok=True)
    return logs_dir


def _cleanup_old_logs(logs_dir):
    """只保留最近 MAX_LOG_FILES 个日志文件"""
    try:
        log_files = sorted(
            [f for f in os.listdir(logs_dir) if f.startswith('autocovermaster_') and f.endswith('.log')],
            reverse=True,
        )
        for old in log_files[MAX_LOG_FILES:]:
            os.remove(os.path.join(logs_dir, old))
    except OSError:
        pass


class QtSignalHandler(logging.Handler):
    """日志处理器：将日志发射为 Qt 信号，供 GUI 实时显示"""

    def __init__(self, signal, level=logging.INFO):
        super().__init__(level)
        self.signal = signal

    def emit(self, record):
        try:
            msg = self.format(record)
            self.signal.emit(msg)
        except Exception:
            self.handleError(record)


def setup_logger(signal=None):
    """初始化日志系统：同时输出到文件和控制台"""
    logger = logging.getLogger('AutoCoverMaster')
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    logs_dir = _get_logs_dir()
    _cleanup_old_logs(logs_dir)

    # 文件日志：logs/autocovermaster_20260506_163000.log
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_path = os.path.join(logs_dir, f'autocovermaster_{timestamp}.log')
    file_handler = logging.FileHandler(log_path, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter(
        '[%(asctime)s] %(levelname)s - %(message)s',
        datefmt='%H:%M:%S',
    )
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # GUI 信号处理器
    if signal is not None:
        gui_handler = QtSignalHandler(signal)
        gui_handler.setLevel(logging.INFO)
        gui_formatter = logging.Formatter('%(message)s')
        gui_handler.setFormatter(gui_formatter)
        logger.addHandler(gui_handler)

    return logger
