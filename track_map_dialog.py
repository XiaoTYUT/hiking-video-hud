"""轨迹地图查看器

展示当前工程 KML 的整条轨迹：高德瓦片底图、滚轮缩放、拖动平移，
按住 Shift 时在轨迹点旁显示到达时间（北京时间）。
"""

from __future__ import annotations

import math
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from PyQt5.QtCore import (QObject, QPointF, QRunnable, QRectF, Qt, QThreadPool,
                          QTimer, pyqtSignal)
from PyQt5.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QPainter,
                         QPainterPath, QPen, QPixmap, QTransform)
from PyQt5.QtWidgets import (QDialog, QGraphicsEllipseItem, QGraphicsItem,
                             QGraphicsPathItem, QGraphicsPixmapItem,
                             QGraphicsScene, QGraphicsView, QHBoxLayout,
                             QLabel, QPushButton, QVBoxLayout)

import clip_hud as C
from renderer import _fetch_tile, _lonlat_to_webmerc_px, _wgs84_to_gcj02

TILE_PX = 256
MAX_TILES = 64       # 单次刷新瓦片预算，超出时降低底图级别
LABEL_GAP = 74       # 时间标签最小屏幕间距（px）
MAX_LABELS = 160


class _TileSignals(QObject):
    loaded = pyqtSignal(int, int, int, bytes)


class _TileJob(QRunnable):
    """后台下载单个瓦片，避免地图窗口打开时卡住界面。"""

    def __init__(self, z: int, tx: int, ty: int):
        super().__init__()
        self.z, self.tx, self.ty = z, tx, ty

    def run(self) -> None:
        img = _fetch_tile(self.z, self.tx, self.ty)
        if img is None:
            return
        buf = BytesIO()
        img.save(buf, format="PNG")
        _TILE_SIGNALS.loaded.emit(self.z, self.tx, self.ty, buf.getvalue())


_TILE_SIGNALS = _TileSignals()
_TILE_POOL = QThreadPool()
_TILE_POOL.setMaxThreadCount(6)


class TimeTag(QGraphicsItem):
    """固定屏幕尺寸的到达时间标签（黑底白字），带引线指向轨迹点。"""

    def __init__(self, text: str):
        super().__init__()
        self.text = text
        self.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
        self.setAcceptedMouseButtons(Qt.NoButton)
        self.setZValue(30)
        self._font = QFont("Microsoft YaHei", 8)
        fm = QFontMetricsF(self._font)
        w = fm.horizontalAdvance(text) + 10
        h = fm.height() + 5
        # 标签居中悬在点上方，底部留 14px 引线
        self._gap = 14
        self._rect = QRectF(-w / 2, -h - self._gap, w, h)

    def boundingRect(self) -> QRectF:
        return self._rect.adjusted(-4, -3, 4, self._gap)

    def paint(self, p: QPainter, opt, widget=None) -> None:
        p.setRenderHint(QPainter.Antialiasing, True)
        # 引线：从轨迹点竖直连到标签底部（深色描边 + 白色实线，保证浅色底图上也清楚）
        p.setPen(QPen(QColor(0, 0, 0, 130), 3.5))
        p.drawLine(QPointF(0, -self._gap + 1), QPointF(0, 0))
        p.setPen(QPen(QColor(255, 255, 255, 240), 1.6))
        p.drawLine(QPointF(0, -self._gap + 1), QPointF(0, 0))
        # 轨迹点上的锚点
        p.setPen(QPen(QColor(0, 0, 0, 190), 1))
        p.setBrush(QBrush(QColor(255, 255, 255, 245)))
        p.drawEllipse(QPointF(0, 0), 3, 3)
        # 标签
        p.setPen(QPen(QColor(0, 0, 0, 160), 1))
        p.setBrush(QBrush(QColor(0, 0, 0, 185)))
        p.drawRoundedRect(self._rect.adjusted(0.5, 0.5, -0.5, -0.5), 3, 3)
        p.setFont(self._font)
        p.setPen(QColor(255, 255, 255))
        p.drawText(self._rect, Qt.AlignCenter, self.text)


class StartMarker(QGraphicsItem):
    """当前片段第一帧所在位置：蓝色锚点 + 引线 + 标签。"""

    def __init__(self, text: str):
        super().__init__()
        self.text = text
        self.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
        self.setAcceptedMouseButtons(Qt.NoButton)
        self.setZValue(40)
        self._font = QFont("Microsoft YaHei", 8, QFont.Bold)
        fm = QFontMetricsF(self._font)
        w = fm.horizontalAdvance(text) + 12
        h = fm.height() + 6
        self._gap = 16
        self._rect = QRectF(-w / 2, -h - self._gap, w, h)

    def boundingRect(self) -> QRectF:
        return self._rect.adjusted(-6, -4, 6, self._gap + 2)

    def paint(self, p: QPainter, opt, widget=None) -> None:
        p.setRenderHint(QPainter.Antialiasing, True)
        blue = QColor(47, 128, 237)
        p.setPen(QPen(QColor(0, 0, 0, 130), 3.5))
        p.drawLine(QPointF(0, -self._gap + 1), QPointF(0, 0))
        p.setPen(QPen(QColor(255, 255, 255, 240), 1.6))
        p.drawLine(QPointF(0, -self._gap + 1), QPointF(0, 0))
        # 锚点：蓝色实心 + 白边，比时间标签的锚点更醒目
        p.setPen(QPen(QColor(255, 255, 255, 240), 2))
        p.setBrush(QBrush(blue))
        p.drawEllipse(QPointF(0, 0), 5, 5)
        p.setPen(QPen(QColor(255, 255, 255, 230), 1.2))
        p.setBrush(QBrush(blue))
        p.drawRoundedRect(self._rect.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        p.setFont(self._font)
        p.setPen(QColor(255, 255, 255))
        p.drawText(self._rect, Qt.AlignCenter, self.text)


class TrackMapView(QGraphicsView):
    """地图视图：滚轮缩放、拖动平移、Shift 显示时间。

    只发信号，不反向持有对话框，避免窗口销毁时回调到已析构对象。
    """

    zoomRequested = pyqtSignal(float)
    viewChanged = pyqtSignal()
    shiftState = pyqtSignal(bool)

    def __init__(self, scene: QGraphicsScene):
        super().__init__(scene)
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor(14, 18, 26)))
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, ev) -> None:
        step = 1.25 if ev.angleDelta().y() > 0 else 0.8
        self.zoomRequested.emit(step)
        ev.accept()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self.viewChanged.emit()

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.shiftState.emit(True)
            return
        super().keyPressEvent(ev)

    def keyReleaseEvent(self, ev) -> None:
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.shiftState.emit(False)
            return
        super().keyReleaseEvent(ev)

    def focusOutEvent(self, ev) -> None:
        self.shiftState.emit(False)
        super().focusOutEvent(ev)


class TrackMapDialog(QDialog):
    """整条轨迹地图：缩放查看路线，按住 Shift 看每个点的到达时间。"""

    def __init__(self, kml_path: Path, parent=None, start_s: float | None = None):
        super().__init__(parent)
        self.kml_path = Path(kml_path)
        self.setWindowTitle(f"轨迹地图 — {self.kml_path.name}")
        self.resize(1180, 800)

        self._clock = C.TrackClock(self.kml_path)
        self._start_s = start_s
        self._start_outside = False
        self._start_text = self._format_start_text()
        self._start_marker: StartMarker | None = None
        self._pts: list[tuple[float, float, str]] = []
        self._labels: list[TimeTag] = []
        self._labels_on = False
        self._fitted = False
        self._m_min, self._m_max = 0.05, 8.0
        self._tile_items: dict[tuple[int, int, int], QGraphicsPixmapItem] = {}
        self._pending_tiles: set[tuple[int, int, int]] = set()
        self._tile_z = -1
        _TILE_SIGNALS.loaded.connect(self._on_tile_loaded)

        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.timeout.connect(self._refresh_tiles)
        self._label_timer = QTimer(self)
        self._label_timer.setSingleShot(True)
        self._label_timer.timeout.connect(self._rebuild_labels)

        lay = QVBoxLayout(self)
        info = QLabel()
        dist_km = float(self._clock.dist[-1]) / 1000.0 if len(self._clock.dist) else 0.0
        info.setText(f"{self.kml_path.name} · {len(self._clock.points)} 个轨迹点 · "
                     f"{dist_km:.2f} km · 滚轮缩放 / 拖动平移 / "
                     f"<b>按住 Shift 显示到达时间（北京时间）</b>"
                     + (f"<br><b style='color:#2F80ED'>{self._start_text}</b>"
                        + ("（超出轨迹范围，取最近端点）"
                           if self._start_outside else "")
                        if self._start_text else ""))
        info.setWordWrap(True)
        lay.addWidget(info)

        self.scene = QGraphicsScene(self)
        self.view = TrackMapView(self.scene)
        self.view.zoomRequested.connect(self._zoom_by)
        self.view.viewChanged.connect(self._on_view_changed)
        self.view.shiftState.connect(self.set_time_labels)
        lay.addWidget(self.view, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_close)
        lay.addLayout(row)

        if self._build_track():
            self._fitted = False
            self._add_start_marker()

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if not self._fitted and self._pts:
            self._fit_view()
        self.view.setFocus()

    # ── 轨迹与投影 ──
    def _build_track(self) -> bool:
        pts = self._clock.points
        if len(pts) < 2:
            return False
        begin = self._clock.begin
        gcj: list[tuple[float, float]] = []
        texts: list[str] = []
        for (lon, lat, _elev, _t), t in zip(pts, self._clock.cum_t):
            glon, glat = _wgs84_to_gcj02(lon, lat)
            gcj.append((glon, glat))
            t = float(t)
            if begin.year >= 2000:
                texts.append((begin + timedelta(seconds=t)).strftime("%H:%M:%S"))
            else:
                sec = int(max(0.0, t))
                texts.append(f"T+{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}")

        lons = [p[0] for p in gcj]
        lats = [p[1] for p in gcj]
        span_lon = max(1e-6, max(lons) - min(lons))
        z = int(math.log2(2048.0 * 360.0 / (TILE_PX * span_lon)))
        self._z_fit = max(3, min(17, z))

        for (glon, glat), text in zip(gcj, texts):
            x, y = _lonlat_to_webmerc_px(glon, glat, self._z_fit)
            self._pts.append((x, y, text))

        xs = [p[0] for p in self._pts]
        ys = [p[1] for p in self._pts]
        self._track_rect = QRectF(min(xs), min(ys),
                                  max(1.0, max(xs) - min(xs)),
                                  max(1.0, max(ys) - min(ys)))

        # 轨迹线：白色描边 + 彩色主线，缩放时线宽保持屏幕像素
        p = QPainterPath()
        for i, (x, y, _t) in enumerate(self._pts):
            if i == 0:
                p.moveTo(x, y)
            else:
                p.lineTo(x, y)
        outline = QGraphicsPathItem(p)
        op = QPen(QColor(0, 0, 0, 120), 7)
        op.setCosmetic(True)
        outline.setPen(op)
        outline.setZValue(4)
        self.scene.addItem(outline)
        line = QGraphicsPathItem(p)
        pen = QPen(QColor(255, 90, 90, 235), 4)
        pen.setCosmetic(True)
        line.setPen(pen)
        line.setZValue(5)
        self.scene.addItem(line)

        # 起终点：固定屏幕尺寸的圆点
        for (x, y, _t), color in ((self._pts[0], QColor(80, 230, 130)),
                                  (self._pts[-1], QColor(255, 90, 90))):
            dot = QGraphicsEllipseItem(-6, -6, 12, 12)
            dot.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
            dot.setPos(x, y)
            dot.setBrush(QBrush(color))
            dot.setPen(QPen(QColor(255, 255, 255, 230), 2))
            dot.setZValue(10)
            self.scene.addItem(dot)

        pad = max(self._track_rect.width(), self._track_rect.height()) * 0.35 + 200
        self.scene.setSceneRect(self._track_rect.adjusted(-pad, -pad, pad, pad))
        return True

    # ── 片段首帧位置 ──
    def _format_start_text(self) -> str | None:
        """把片段首帧在轨迹上的秒数格式化成显示文字。"""
        if self._start_s is None:
            return None
        wall = float(getattr(self._clock, "wall_s", 0.0) or 0.0)
        t = float(self._start_s)
        self._start_outside = wall > 0 and (t < 0 or t > wall)
        t = min(max(t, 0.0), wall) if wall > 0 else max(0.0, t)
        if self._clock.begin.year >= 2000:
            txt = (self._clock.begin + timedelta(seconds=t)).strftime("%H:%M:%S")
        else:
            sec = int(t)
            txt = f"T+{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"
        return "首帧 " + txt

    def _add_start_marker(self) -> None:
        """在轨迹上标出当前片段第一帧的位置。"""
        if not self._start_text or not self._pts:
            return
        wall = float(getattr(self._clock, "wall_s", 0.0) or 0.0)
        t = float(self._start_s)
        t = min(max(t, 0.0), wall) if wall > 0 else max(0.0, t)
        idx_f, _, _ = self._clock.sample(t)
        pts = self._clock.points
        idx_f = max(0.0, min(len(pts) - 1.0, float(idx_f)))
        j = int(idx_f)
        f = idx_f - j
        lon, lat = pts[j][0], pts[j][1]
        if j < len(pts) - 1 and f > 0.0:
            lon += (pts[j + 1][0] - lon) * f
            lat += (pts[j + 1][1] - lat) * f
        x, y = _lonlat_to_webmerc_px(*_wgs84_to_gcj02(lon, lat), self._z_fit)
        tag = StartMarker(self._start_text)
        tag.setPos(x, y)
        self.scene.addItem(tag)
        self._start_marker = tag

    def _fit_view(self) -> None:
        pad = max(self._track_rect.width(), self._track_rect.height()) * 0.08 + 20
        self.view.fitInView(self._track_rect.adjusted(-pad, -pad, pad, pad),
                            Qt.KeepAspectRatio)
        self._m_min = 0.05
        self._m_max = max(6.0, 2.0 ** (18 - self._z_fit))
        self._fitted = True
        self.schedule_tiles(150)

    # ── 缩放与瓦片 ──
    def _zoom_by(self, factor: float) -> None:
        if self.try_zoom(factor):
            self.schedule_tiles()
            self.schedule_labels()

    def _on_view_changed(self) -> None:
        self.schedule_tiles()
        self.schedule_labels()

    def try_zoom(self, factor: float) -> bool:
        m = self.view.transform().m11()
        m_new = max(self._m_min, min(self._m_max, m * factor))
        if abs(m_new - m) < 1e-9:
            return False
        self.view.scale(m_new / m, m_new / m)
        return True

    def schedule_tiles(self, delay: int = 120) -> None:
        if self._pts:
            self._tile_timer.start(delay)

    def _refresh_tiles(self) -> None:
        m = self.view.transform().m11()
        if m <= 0:
            return
        vis = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
        z = self._z_fit + int(math.ceil(math.log2(max(m, 1e-9))))
        z = max(3, min(18, z))

        while True:
            scale = 2.0 ** (self._z_fit - z)
            size = TILE_PX * scale
            tx0 = int(math.floor(vis.left() / size))
            tx1 = int(math.floor(vis.right() / size))
            ty0 = int(math.floor(vis.top() / size))
            ty1 = int(math.floor(vis.bottom() / size))
            if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) <= MAX_TILES or z <= 3:
                break
            z -= 1

        n = 2 ** z
        tx0, tx1 = max(0, tx0), min(n - 1, tx1)
        ty0, ty1 = max(0, ty0), min(n - 1, ty1)
        if tx1 < tx0 or ty1 < ty0:
            return

        if z != self._tile_z:
            self._tile_z = z
            for key, item in list(self._tile_items.items()):
                if key[0] != z:
                    self.scene.removeItem(item)
                    del self._tile_items[key]
            self._pending_tiles = {k for k in self._pending_tiles if k[0] == z}

        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                key = (z, tx, ty)
                if key in self._tile_items or key in self._pending_tiles:
                    continue
                self._pending_tiles.add(key)
                _TILE_POOL.start(_TileJob(z, tx, ty))

    def _on_tile_loaded(self, z: int, tx: int, ty: int, data: bytes) -> None:
        self._pending_tiles.discard((z, tx, ty))
        if z != self._tile_z:
            return
        pix = QPixmap()
        if not pix.loadFromData(data, "PNG"):
            return
        scale = 2.0 ** (self._z_fit - z)
        item = QGraphicsPixmapItem(pix)
        item.setTransform(QTransform().scale(scale, scale))
        item.setPos(tx * TILE_PX * scale, ty * TILE_PX * scale)
        item.setZValue(-1)
        self.scene.addItem(item)
        self._tile_items[(z, tx, ty)] = item

    # ── Shift 时间标签 ──
    def set_time_labels(self, on: bool) -> None:
        if on == self._labels_on:
            return
        self._labels_on = on
        if on:
            self._rebuild_labels()
        else:
            self._clear_labels()

    def schedule_labels(self, delay: int = 60) -> None:
        if self._labels_on:
            self._label_timer.start(delay)

    def _clear_labels(self) -> None:
        for it in self._labels:
            self.scene.removeItem(it)
        self._labels.clear()

    def _rebuild_labels(self) -> None:
        self._clear_labels()
        if not self._labels_on or not self._pts:
            return
        vp = self.view.viewport().rect()
        scene_rect = self.view.mapToScene(vp).boundingRect()
        taken: list[QPointF] = []
        for x, y, text in self._pts:
            if not scene_rect.contains(QPointF(x, y)):
                continue
            sp = self.view.mapFromScene(QPointF(x, y))
            if any(abs(sp.x() - q.x()) < LABEL_GAP
                   and abs(sp.y() - q.y()) < LABEL_GAP for q in taken):
                continue
            tag = TimeTag(text)
            tag.setPos(x, y)
            self.scene.addItem(tag)
            self._labels.append(tag)
            taken.append(QPointF(sp))
            if len(self._labels) >= MAX_LABELS:
                break
