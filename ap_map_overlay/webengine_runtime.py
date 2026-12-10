"""Configure the embedded Qt web runtime before QApplication is constructed."""
import logging
import os
from pathlib import Path
import sys

from .diagnostics import log_directory, redact

log = logging.getLogger(__name__)
_qt_log = None


def prepare():
    from PyQt5.QtCore import QCoreApplication, QLibraryInfo, Qt, qInstallMessageHandler
    global _qt_log
    directory = log_directory()
    _qt_log = (directory / "webengine_startup.log").open("a", encoding="utf-8", buffering=1)
    def qt_message(kind, context, message):
        # Write synchronously so fatal Qt messages survive process termination.
        _qt_log.write(f"{int(kind)} {redact(str(message))}\n")
        _qt_log.flush()
    qInstallMessageHandler(qt_message)
    _qt_log.write("\n--- Qt WebEngine startup ---\n")
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    # The atlas is Canvas 2D; the separate native D3D11 overlay uses its own device.
    QCoreApplication.setAttribute(Qt.AA_UseSoftwareOpenGL)
    os.environ["QT_OPENGL"] = "software"
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (flags + " --disable-gpu --enable-logging").strip()
    if getattr(sys, "frozen", False):
        from PyQt5 import QtCore
        qt_root = Path(QtCore.__file__).resolve().parent / "Qt5"
        process = next((p for p in (qt_root / "bin" / "QtWebEngineProcess.exe",
                                    qt_root / "libexec" / "QtWebEngineProcess.exe",
                                    Path(QLibraryInfo.location(QLibraryInfo.LibraryExecutablesPath)) / "QtWebEngineProcess.exe")
                        if p.is_file()), None)
        resources = qt_root / "resources"
        locales = qt_root / "translations" / "qtwebengine_locales"
        if not process or not (resources / "qtwebengine_resources.pak").is_file() or not locales.is_dir():
            raise RuntimeError("内嵌地图运行库或资源缺失，请完整解压测试包。")
        qt_data = Path(QLibraryInfo.location(QLibraryInfo.DataPath))
        qt_translations = Path(QLibraryInfo.location(QLibraryInfo.TranslationsPath))
        if not (qt_data / "resources" / "qtwebengine_resources.pak").is_file() or not (qt_translations / "qtwebengine_locales").is_dir():
            raise RuntimeError("Qt WebEngine 资源路径解析失败，请将完整程序目录放在纯英文路径下。")
        os.environ["QTWEBENGINEPROCESS_PATH"] = str(process)
        log.info("WebEngine 便携运行库、资源和语言目录已确认")
    log.info("WebEngine 初始化：软件 OpenGL / Canvas 2D")
    from PyQt5 import QtWebEngine
    QtWebEngine.QtWebEngine.initialize()
    from PyQt5 import QtWebEngineWidgets
    log.info("WebEngine 初始化接口调用完成")
