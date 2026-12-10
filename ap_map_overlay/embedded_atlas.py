"""Embedded local atlas with restricted navigation and native route downloads."""
from pathlib import Path
import logging

from PyQt5.QtCore import QTimer, QUrl
from PyQt5 import sip
from PyQt5.QtGui import QColor
from PyQt5.QtWebEngineCore import QWebEngineUrlRequestInterceptor
from PyQt5.QtWebEngineWidgets import QWebEnginePage, QWebEngineProfile, QWebEngineSettings, QWebEngineView
from PyQt5.QtWidgets import QApplication, QFileDialog, QLabel, QPushButton, QVBoxLayout, QWidget

from .app_meta import state_dir
from . import diagnostics

log = logging.getLogger(__name__)


def stage(message):
    log.info(message)
    session = diagnostics.current()
    if session is not None:
        session.pending.join()


def same_origin(url, origin):
    return (url.scheme() == origin.scheme() and url.host() == origin.host()
            and url.port() == origin.port() and not url.userInfo())


def local_resource(url, origin):
    if same_origin(url, origin):
        return True
    if url.scheme() == "blob":
        return same_origin(QUrl(url.toString()[5:]), origin)
    return url.scheme() == "data" or url.toString() == "about:blank"


class LocalRequests(QWebEngineUrlRequestInterceptor):
    def __init__(self, origin, parent=None):
        super().__init__(parent)
        self.origin = QUrl(origin)

    def interceptRequest(self, info):
        if not local_resource(info.requestUrl(), self.origin):
            info.block(True)


class AtlasPage(QWebEnginePage):
    def __init__(self, profile, origin, parent=None):
        super().__init__(profile, parent)
        self.origin = QUrl(origin)

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        return same_origin(url, self.origin) or url.toString() == "about:blank"

    def createWindow(self, window_type):
        return None

    def javaScriptConsoleMessage(self, level, message, line, source):
        if level == QWebEnginePage.ErrorMessageLevel:
            log.error("地图脚本 %s:%s %s", QUrl(source).path(), line, message)
        elif level == QWebEnginePage.WarningMessageLevel:
            log.warning("地图脚本 %s:%s %s", QUrl(source).path(), line, message)


class EmbeddedAtlas(QWidget):
    def __init__(self, origin, parent=None):
        super().__init__(parent)
        self.origin = QUrl(origin)
        self._panel_visible = False
        self._loaded = False
        self._guide_pending = False
        self._closing = False
        self._initialization_timer = QTimer(self, interval=250)
        self._initialization_timer.timeout.connect(self._check_initialization)
        self._initialization_attempts = 0
        stage("WebEngine 创建独立地图配置")
        self.profile = QWebEngineProfile("StarAtlas", self)
        storage = state_dir() / "webengine"
        storage.mkdir(parents=True, exist_ok=True)
        self.profile.setPersistentStoragePath(str(storage))
        self.profile.setHttpCacheType(QWebEngineProfile.MemoryHttpCache)
        self.profile.setPersistentCookiesPolicy(QWebEngineProfile.NoPersistentCookies)
        self.interceptor = LocalRequests(self.origin, self.profile)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.profile.downloadRequested.connect(self._download)
        stage("WebEngine 创建地图视图")
        self.view = QWebEngineView(self)
        stage("WebEngine 创建地图页面")
        self.page = AtlasPage(self.profile, self.origin, self.view)
        self.page.setBackgroundColor(QColor("#18252e"))
        self.view.setPage(self.page)
        settings = self.page.settings()
        for attribute in (QWebEngineSettings.LocalContentCanAccessRemoteUrls,
                          QWebEngineSettings.LocalContentCanAccessFileUrls,
                          QWebEngineSettings.JavascriptCanOpenWindows,
                          QWebEngineSettings.JavascriptCanAccessClipboard,
                          QWebEngineSettings.PluginsEnabled):
            settings.setAttribute(attribute, False)
        self.page.featurePermissionRequested.connect(
            lambda url, feature: self.page.setFeaturePermission(
                url, feature, QWebEnginePage.PermissionDeniedByUser))
        self.view.loadStarted.connect(self._load_started)
        self.view.loadFinished.connect(self._load_finished)
        self.page.renderProcessTerminated.connect(self._renderer_stopped)
        self.status = QLabel("正在加载互动地图…", self)
        self.status.setWordWrap(True)
        self.retry = QPushButton("重新加载", self)
        self.retry.clicked.connect(self._reload)
        self.retry.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.status)
        layout.addWidget(self.retry)
        layout.addWidget(self.view, 1)
        stage("WebEngine 加载本地地图")
        self.view.load(self.origin)

    def _reload(self):
        self.view.load(self.origin)

    def _load_started(self):
        self._initialization_timer.stop()
        self._initialization_attempts = 0
        self._loaded = False
        self.status.setText("正在加载互动地图…")
        self.status.show()
        self.retry.hide()
        self.view.show()

    def _load_finished(self, ok):
        log.info("WebEngine 页面加载结果：%s", ok)
        self._loaded = bool(ok)
        if not ok:
            self._show_error("互动地图加载失败。")
            return
        self._apply_visibility()
        self._initialization_timer.start()

    def _check_initialization(self):
        if self._closing or not self._loaded:
            self._initialization_timer.stop()
            return
        self._initialization_attempts += 1
        self.page.runJavaScript(
            "window.atlasInitializationError || (window.atlasInitialized === true)",
            self._initialization_result)

    def _initialization_result(self, result):
        if self._closing:
            return
        if result is True:
            self._initialization_timer.stop()
            self.status.hide()
            self.retry.hide()
            log.info("地图脚本初始化完成")
            if self._guide_pending:
                self.show_gps_guide()
        elif isinstance(result, str) or self._initialization_attempts >= 120:
            self._initialization_timer.stop()
            log.error("地图脚本初始化失败：%s", result or "超时")
            self._show_error("地图初始化失败，请检查 logs 目录。")

    def shutdown(self):
        if self._closing:
            return
        self._closing = True
        self._initialization_timer.stop()
        self.view.stop()
        self.hide()
        # Destroy the page before its profile.
        sip.delete(self.view)
        sip.delete(self.profile)

    def _renderer_stopped(self, status, exit_code):
        log.error("WebEngine 渲染进程退出 status=%s exit_code=%s", status, exit_code)
        self._initialization_timer.stop()
        self._loaded = False
        self._show_error("地图渲染进程已退出。")

    def _show_error(self, message):
        self.status.setText(message)
        self.status.show()
        self.retry.show()
        self.view.hide()

    def set_panel_visible(self, visible):
        visible = bool(visible)
        if visible != self._panel_visible:
            self._panel_visible = visible
            self._apply_visibility()

    def _apply_visibility(self):
        if self._loaded and not self._closing:
            value = "true" if self._panel_visible else "false"
            self.page.runJavaScript(
                f"window.atlasPanelVisible = {value}; "
                f"if (window.atlasSetPanelVisible) window.atlasSetPanelVisible({value});")

    def show_gps_guide(self):
        self._guide_pending = not self._loaded
        if self._loaded:
            self.page.runJavaScript("window.atlasGpsGuideRequested = true; "
                                    "if (window.atlasShowGpsGuide) window.atlasShowGpsGuide();")

    def focus_map(self):
        self.view.setFocus()

    def _download(self, item):
        name = Path(item.suggestedFileName()).name
        if (item.page() != self.page or item.url().scheme() != "blob"
                or not local_resource(item.url(), self.origin)
                or not name.lower().endswith(".apbroute.json")):
            item.cancel()
            return
        folder = Path(QApplication.instance().property("atlas_export_dir") or Path.home())
        path, _ = QFileDialog.getSaveFileName(self, "导出路线", str(folder / name),
                                               "路线文件 (*.apbroute.json)")
        if not path:
            item.cancel()
            return
        if not path.lower().endswith(".apbroute.json"):
            path += ".apbroute.json"
        QApplication.instance().setProperty("atlas_export_dir", str(Path(path).parent))
        item.setPath(path)
        item.accept()
