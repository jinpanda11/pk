import sys

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt

from app.ui.main_window import MainWindow
from app.utils.logger import setup_logger


def main():
    # 高 DPI 支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setStyle('Fusion')

    window = MainWindow()

    # 初始化日志系统（传入 GUI 信号）
    setup_logger(signal=window.log_signal)

    window.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
