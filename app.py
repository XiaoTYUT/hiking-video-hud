"""运动轨迹可视化与视频生成 - PyQt5 GUI（v2 修复版）

三步流程：加载 KML → 拖拽编辑 → 生成视频
"""

from __future__ import annotations

import copy
import json
import os
import sys
import time
import traceback
import math
from io import BytesIO
from datetime import datetime
from pathlib import Path
from PyQt5.QtCore import Qt, QPointF, QRectF, QThread, pyqtSignal, QStandardPaths, QTimer
from PyQt5.QtGui import (QPen, QColor, QBrush, QPainterPath, QPainter, QFont,
                         QFontMetrics, QPixmap, QPolygonF, QTransform,
                         QLinearGradient, QCursor, QKeySequence)
from PIL import Image, ImageDraw

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QGraphicsView, QGraphicsScene,
    QGraphicsItem, QGraphicsPathItem, QGraphicsRectItem, QGraphicsEllipseItem,
    QGraphicsTextItem, QGraphicsSimpleTextItem, QGraphicsPolygonItem,
    QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QSpinBox,
    QDoubleSpinBox,
    QFileDialog, QMessageBox, QGroupBox, QFormLayout, QTextEdit,
    QProgressBar, QDockWidget, QStatusBar, QFrame, QSizePolicy,
    QCheckBox, QGridLayout, QColorDialog, QDialog, QDialogButtonBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QMenu, QToolButton,
    QComboBox, QGraphicsPixmapItem,
    QInputDialog, QScrollArea, QTabWidget, QShortcut,
)

from renderer import (Renderer, format_duration,
                      _fetch_tile, _wgs84_to_gcj02, _lonlat_to_webmerc_px,
                      _webmerc_px_to_lonlat,
                      GAUGE_COLD_DEFAULT, GAUGE_WARM_DEFAULT,
                      gauge_footprint,
                      ring_footprint, RING_PROGRESS_DEFAULT,
                      PANEL_BASE_W, PANEL_TOP_PAD, PANEL_ROW_H,
                      PANEL_LAST_H, PANEL_BOTTOM_PAD,
                      _donkey_marker,
                      node_side, node_kind, normalize_key_nodes,
                      NODE_SIDE_LEFT, NODE_SIDE_RIGHT, NODE_KIND_TIMEBAR)
from gauge_paint import paint_gauge
from dashboard_paint import paint_panel
from dashboard_skia import (hr_hit_regions, hr_move_element, hr_scale_element,
                            hr_snap_guides)
import hud_style as HS
from appearance_dialog import AppearanceDialog
from node_editor import NodeEditorDialog, TrackSegmentDialog

# ─────────────────────── 工程文件 & 全局设置 持久化 ───────────────────────
# 全局 settings.json 存放在系统用户配置目录（Windows: %APPDATA%\KmlPath），
# 只保留窗口级状态（最近工程列表 / 视频输出目录 / 默认画布 / 上次工程路径）。
# 每份 KML + 渲染参数 = 一个独立 .kmlproj 工程文件，由用户自选位置保存。

# 工程文件字段：从旧 settings.json 抽出的渲染相关键
_PROJECT_FIELDS = (
    "kml_path", "canvas", "line_width", "node_font_size", "node_radius",
    "position_style", "position_size", "node_color",
    "unvisited_color", "visited_color", "start_color", "end_color",
    "duration", "fps", "seg_fps", "seg_traj_style", "panel_fields", "key_nodes",
    "segments",
    "trajectory", "panel", "map",
    "show_map", "map_zoom", "map_shape", "map_text_delta",
    "map_arrow_size", "map_arrow_style", "map_donkey_twist",
    "map_heading_up", "map_show_trajectory",
    "map_traj_ahead_m", "map_style", "map_traj_style",
    "show_elev_profile", "elev_profile_pos",
    "elev_profile_w", "elev_profile_h",
    "show_time_elev_bar", "time_elev_bar_style", "time_elev_bar_pos",
    "time_elev_bar_w", "time_elev_bar_h",
    "time_bar_bg_color", "time_bar_bg_alpha",
    "time_bar_border_color", "time_bar_border_alpha",
    "time_bar_walk_color", "time_bar_unwalk_alpha",
    "time_bar_area", "time_bar_area_alpha", "time_bar_line_w",
    "time_bar_walk_fill_h", "time_bar_walk_fill_alpha",
    "time_bar_cut_path", "time_bar_cut_segments", "time_bar_cut_total_s",
    "time_bar_node_style", "time_bar_node_alpha",
    "time_bar_node_font_size",
    "time_bar_marker_size",
    "show_progress_ring", "progress_ring_style", "progress_ring_size",
    "progress_ring_pos", "ring_progress_color",
    "show_heart_card", "hr_card_style", "hr_card_w", "hr_card_h", "hr_card_pos",
    "hr_age", "hr_rest", "hr_vo2max", "hr_tau_up", "hr_tau_down", "hr_alt_k",
    "hr_start_bpm", "hr_warmup_s",
    "hr_card_bg_color", "hr_card_bg_alpha",
    "hr_card_border_color", "hr_card_border_alpha", "hr_card_radius",
    "hr_pulse_scale", "hr_pulse_width", "hr_pulse_alpha", "hr_heart_scale",
    "hr_heart_dx", "hr_heart_dy", "hr_label_dx", "hr_label_dy",
    "panel_inner_dx", "panel_inner_dy", "panel_inner_scale",
    "gauge_inner_dx", "gauge_inner_dy", "gauge_inner_scale",
    "elev_inner_dx", "elev_inner_dy", "elev_inner_scale",
    "ring_inner_dx", "ring_inner_dy", "ring_inner_scale",
    "hr_value_dx", "hr_value_dy",
    "hr_label_size", "hr_value_size", "hr_unit_size", "hr_label_color",
)


def _settings_path() -> Path:
    appdata = os.environ.get("APPDATA")   # Windows: C:\Users\<user>\AppData\Roaming
    base = Path(appdata) / "KmlPath" if appdata else Path.home() / ".config" / "kml_path"
    return base / "settings.json"


SETTINGS_PATH = _settings_path()

# 公共外观设置（样式/颜色/位置参数）：新建工程时沿用上次的配置，
# 与工程本身无关的字段（KML 路径、时长、帧率、关键节点、分段）不参与继承
# 读取/写入统一走 hud_style，保证完整仪表盘与小仪表盘用的是同一份配置
STYLE_DEFAULTS_PATH = HS.STYLE_DEFAULTS_PATH
_STYLE_EXCLUDED_KEYS = {
    "version", "kml_path", "canvas", "duration", "fps",
    "key_nodes", "segments",
    "trajectory",   # 轨迹平移/缩放与具体轨迹的包围盒绑定，不继承
}


def _style_payload(project_data: dict) -> dict:
    """从工程数据里剔出与具体轨迹绑定的字段，只留公共外观设置。"""
    return {k: v for k, v in project_data.items()
            if k not in _STYLE_EXCLUDED_KEYS}


def save_style_defaults(project_data: dict) -> None:
    """把当前工程数据里的公共外观设置存盘，供下次新建工程继承。

    用合并写入而不是整份覆盖：小仪表盘写进去的关键节点等配置不会被抹掉，
    两种仪表盘始终保持同一份外观配置。
    """
    HS.merge_style(_style_payload(project_data))
    kml_path = project_data.get("kml_path")
    nodes = project_data.get("key_nodes")
    if kml_path and nodes is not None:
        HS.set_key_nodes(kml_path, nodes)


def _convert_legacy_global_to_project(old: dict) -> dict:
    """旧格式全局 settings（含渲染参数） → 新工程文件 dict。

    兼容旧 segments 格式（list [cuts, durs]）→ 新 dict {"cuts":..., "durations":...}。
    返回新工程 dict；调用方负责写入磁盘。
    """
    proj = {"version": 1}
    for k in _PROJECT_FIELDS:
        if k in old:
            proj[k] = old[k]
    seg = proj.get("segments")
    if isinstance(seg, list) and len(seg) == 2:
        proj["segments"] = {"cuts": list(seg[0]), "durations": list(seg[1])}
    return proj


def _migrate_legacy_settings() -> None:
    """一次性迁移（导入时执行）：

    1) 工程目录里的旧 settings.json → 系统目录（历史行为保留）
    2) 全局 settings.json 旧格式（无 version 字段）→ 新格式：
       把渲染参数抽到 .kmlproj 工程文件（KML 同目录，不可写则退到 Documents），
       全局只留 last_project / recent_projects / last_save_dir / default_canvas
    """
    legacy = Path(__file__).with_name("settings.json")
    target = SETTINGS_PATH
    # 1) 工程目录旧文件 → 系统目录
    if legacy.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            cur = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
        except (OSError, json.JSONDecodeError):
            cur = {}
        if not isinstance(cur, dict) or "version" not in cur:
            # 全局文件不存在或仍是旧格式 → 用工程目录旧文件覆盖
            target.write_text(legacy.read_text(encoding="utf-8"), encoding="utf-8")
        legacy.unlink(missing_ok=True)

    # 2) 全局 settings 旧格式 → 新格式 + 抽工程文件
    if not target.exists():
        return
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict) or "version" in data:
        return   # 已是新格式或损坏 → 不动

    # 旧格式：把渲染字段抽成工程文件
    kml_path = data.get("kml_path")
    proj_path = None
    if kml_path and Path(kml_path).exists():
        proj_data = _convert_legacy_global_to_project(data)
        kml_p = Path(kml_path)
        # 工程文件位置：KML 同目录，文件名 = KML stem + .kmlproj
        candidate = kml_p.with_suffix(".kmlproj")
        try:
            # 避免覆盖已有工程文件：同名时加 _2 _3 后缀
            n, fp = 2, candidate
            while fp.exists():
                fp = kml_p.with_name(f"{kml_p.stem}_{n}.kmlproj")
                n += 1
            fp.write_text(
                json.dumps(proj_data, ensure_ascii=False, indent=2),
                encoding="utf-8")
            proj_path = fp
        except OSError:
            # KML 同目录不可写 → 退到 Documents
            docs = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents"
            try:
                docs.mkdir(parents=True, exist_ok=True)
                fp = docs / f"{kml_p.stem}.kmlproj"
                n = 2
                while fp.exists():
                    fp = docs / f"{kml_p.stem}_{n}.kmlproj"
                    n += 1
                fp.write_text(
                    json.dumps(proj_data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                proj_path = fp
            except OSError:
                proj_path = None   # 放弃，仅重写全局

    # 重写全局 settings.json 为新格式
    new_global = {
        "version": 1,
        "last_project": (str(proj_path) if proj_path else None),
        "recent_projects": ([str(proj_path)] if proj_path else []),
        "last_save_dir": data.get("last_save_dir"),
        "default_canvas": data.get("canvas") or [1920, 1080],
    }
    try:
        target.write_text(
            json.dumps(new_global, ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError:
        pass


_migrate_legacy_settings()   # 导入时执行一次性迁移


def load_global_settings() -> dict:
    """读取全局 settings（不存在/损坏时返回空 dict）。"""
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_global_settings(data: dict) -> None:
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError:
        pass


def load_project(path: Path) -> dict:
    """读取 .kmlproj 工程文件（损坏时抛 ValueError 由调用方处理）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("工程文件不是合法 JSON 对象")
        return data
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"无法读取工程文件: {e}")


def save_project(path: Path, data: dict) -> None:
    """写入 .kmlproj 工程文件（先写临时文件再替换，避免中途失败写出空文件）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


# 兼容旧调用名（部分位置仍用 self.settings = load_settings()）
def load_settings() -> dict:
    return load_global_settings()


def _num(settings: dict, key: str, default):
    """安全读取数值型设置，损坏时回退默认值。"""
    try:
        return type(default)(settings.get(key, default))
    except (TypeError, ValueError):
        return default


def _notify_main_dirty(item) -> None:
    """Item._sync 内调用：通知 MainWindow 标工程变脏。
    scene 的 QObject parent = MainWindow（QGraphicsScene(self) 设定）。
    加载期间 MainWindow._loading=True，_mark_dirty 内部会早返回。
    """
    p = item.scene().parent() if item.scene() else None
    if p is not None and hasattr(p, "_mark_dirty"):
        p._mark_dirty()


def _notify_main_scale(item, kind: str, value: float) -> None:
    """预览框内组件被滚轮缩放后：把最新数值回写到设置面板对应控件。
    kind: "trajectory" / "panel" / "map" / "gauge"
    """
    p = item.scene().parent() if item.scene() else None
    if p is not None and hasattr(p, "_on_preview_scaled"):
        p._on_preview_scaled(kind, value)


def _wheel_dy(event) -> float:
    """兼容 QGraphicsSceneWheelEvent 与 QWheelEvent 的滚轮方向。

    QGraphicsItem 收到的场景滚轮事件在当前 PyQt5 绑定里只有 delta()，
    没有 angleDelta()；QWidget/视图事件两种都有，统一走这里避免崩溃。
    """
    try:
        return float(event.delta())
    except AttributeError:
        return float(event.angleDelta().y())


# ─────────────────────── 可拖拽轨迹 Item ───────────────────────

class DraggablePathItem(QGraphicsPathItem):
    def __init__(self, path: QPainterPath, renderer: Renderer):
        super().__init__(path)
        self.renderer = renderer
        self._apply_pen()  # 未走轨迹色，粗细由 renderer.trajectory_width 决定
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        # 固定缩放锚点 = 路径包围盒中心（与 renderer 模型一致，保证视频输出同所见）
        self._anchor = self.boundingRect().center()
        self.setTransformOriginPoint(self._anchor)

    def wheelEvent(self, event):
        # QGraphicsSceneWheelEvent（场景事件）用 delta()，
        # QWheelEvent（直接收到）才用 angleDelta()；scene 触发的是前者
        try:
            dy = event.delta()
        except AttributeError:
            dy = event.angleDelta().y()
        factor = 1.15 if dy > 0 else 1 / 1.15
        # Qt5 必须用 setScale（scale(sx,sy) 旧 API 已移除）
        self.setScale(self.scale() * factor)
        self._sync()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._sync()

    def _sync(self):
        """把当前布局写回 renderer。
        GUI 映射: x -> anchor + s*(x - anchor) + pos
        renderer: x -> center + s*(x - center) + offset
        两者对齐: center = 固定 anchor, offset = pos
        """
        self.renderer.trajectory_scale = self.scale()
        self.renderer.trajectory_offset = (self.pos().x(), self.pos().y())
        self.renderer.trajectory_center = (self._anchor.x(), self._anchor.y())
        self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "trajectory", self.scale())

    def _apply_pen(self, hover: bool = False):
        """按 renderer.trajectory_width 设置画笔（与视频线宽同源，所见即所得）。"""
        w = self.renderer.trajectory_width + (2 if hover else 0)
        base = self.renderer.unvisited_color
        if hover:
            # 悬停提亮（混合白色）
            base = (min(255, base[0] + 30), min(255, base[1] + 60),
                    min(255, base[2] + 0))
        color = QColor(base[0], base[1], base[2], 250 if hover else 220)
        self.setPen(QPen(color, w))

    def hoverEnterEvent(self, event):
        self._apply_pen(hover=True)
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._apply_pen()
        super().hoverLeaveEvent(event)


# ─────────────────────── 可拖拽数据面板 Item ───────────────────────

def _panel_span_w(r) -> float:
    """数据面板在画布上占用的实际宽度（取「数据矩形」与「背景条」的较宽者）。"""
    s = r.panel_scale
    pad = r.panel_bg_pad * s
    text_w = DataPanelItem.BASE_W * s
    bg_w = r.panel_bg_w * s + 2 * pad
    return max(text_w, bg_w, 1.0)


def _panel_span_h(r) -> float:
    """数据面板在画布上占用的实际高度（数据矩形或背景条取高者）。"""
    s = r.panel_scale
    pad = r.panel_bg_pad * s
    text_h = DataPanelItem._base_h(r) * s
    return max(text_h, text_h + 2 * pad, 1.0)


_CANVAS_SNAP_PX = 10.0    # 拖动组件时吸附画框边缘的屏幕像素阈值


def _snap_to_canvas(item, pos):
    """把组件左上角位置吸附到画框（场景矩形）的四条边。"""
    scene = item.scene()
    if scene is None:
        return pos
    frame = scene.sceneRect()
    if frame.isEmpty():
        return pos
    w = item.rect().width() * item.scale()
    h = item.rect().height() * item.scale()
    views = scene.views()
    view_scale = abs(views[0].transform().m11()) if views else 1.0
    tol = _CANVAS_SNAP_PX / max(0.05, view_scale)
    x, y = float(pos.x()), float(pos.y())
    fx0, fy0, fx1, fy1 = (frame.left(), frame.top(),
                          frame.right(), frame.bottom())
    if abs(x - fx0) <= tol:
        x = fx0
    elif abs(x + w - fx1) <= tol:
        x = fx1 - w
    if abs(y - fy0) <= tol:
        y = fy0
    elif abs(y + h - fy1) <= tol:
        y = fy1 - h
    return QPointF(x, y)


class _CanvasSnapMixin:
    """组件整体拖动时靠近画框边缘自动吸附。"""

    def itemChange(self, change, value):
        if (change == QGraphicsItem.ItemPositionChange
                and self.scene() is not None
                and self.scene().mouseGrabberItem() is self):
            value = _snap_to_canvas(self, value)
        return super().itemChange(change, value)


class _InnerContentMixin(_CanvasSnapMixin):
    """组件内部数据（文字/数值）的整体拖动、滚轮缩放与中线辅助线。

    组件边缘留给整卡拖动/缩放，内部区域用于调整内容；子类提供 cell key、
    参数→item 像素换算系数与刷新方式。
    """

    inner_key = ""
    INNER_EDGE = 12.0      # 边缘保留宽度（整卡拖动）
    INNER_SNAP_PX = 5.0    # 内容回到中线的吸附容差（屏幕像素）

    def _init_inner(self) -> None:
        self._inner_active = False
        self._inner_start = None
        self._inner_origin = (0.0, 0.0)
        self._inner_guides = []

    def _inner_rect(self) -> QRectF:
        rect = self.rect()
        p = min(self.INNER_EDGE, min(rect.width(), rect.height()) * 0.25)
        return rect.adjusted(p, p, -p, -p)

    def _inner_unit(self) -> float:
        """1 个偏移参数对应多少 item 逻辑像素。"""
        return 1.0

    def _inner_hit(self, pos) -> bool:
        return self._inner_rect().contains(QPointF(pos))

    def _inner_get(self):
        r = self.renderer
        key = self.inner_key
        return (float(getattr(r, key + "_inner_dx", 0.0)),
                float(getattr(r, key + "_inner_dy", 0.0)),
                float(getattr(r, key + "_inner_scale", 100.0)))

    def _inner_set(self, dx: float, dy: float, scl: float) -> None:
        r = self.renderer
        key = self.inner_key
        setattr(r, key + "_inner_dx", dx)
        setattr(r, key + "_inner_dy", dy)
        setattr(r, key + "_inner_scale", scl)

    def _inner_refresh(self) -> None:
        if self.scene() is not None:
            self.scene().update()

    def _inner_changed(self) -> None:
        self._inner_refresh()
        _notify_main_dirty(self)
        _notify_main_scale(self, self.inner_key + "_inner", 0.0)

    def mousePressEvent(self, event):
        if (event.button() == Qt.LeftButton and self._inner_hit(event.pos())
                and self._inner_rect().width() > 4):
            self._raise_to_top()
            self._inner_active = True
            self._inner_start = QPointF(event.pos())
            self._inner_origin = self._inner_get()[:2]
            self.setFlag(QGraphicsItem.ItemIsMovable, False)
            self.setCursor(QCursor(Qt.ClosedHandCursor))
            event.accept()
            return
        self._raise_to_top()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._inner_active:
            delta = QPointF(event.pos()) - self._inner_start
            unit = max(1e-6, self._inner_unit())
            dx = self._inner_origin[0] + delta.x() / unit
            dy = self._inner_origin[1] + delta.y() / unit
            tol = self.INNER_SNAP_PX / unit
            snap_v, snap_h = abs(dx) <= tol, abs(dy) <= tol
            if snap_v:
                dx = 0.0
            if snap_h:
                dy = 0.0
            self._inner_guides = [d for d, on in (("v", snap_v), ("h", snap_h))
                                  if on]
            self._inner_set(dx, dy, self._inner_get()[2])
            self._inner_changed()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._inner_active:
            self._inner_active = False
            self._inner_start = None
            self._inner_guides = []
            self.setFlag(QGraphicsItem.ItemIsMovable, True)
            self.unsetCursor()
            self._inner_refresh()
            self.update()
            self._inner_changed()
            event.accept()
            return
        super().mouseReleaseEvent(event)
        self._sync()

    def wheelEvent(self, event):
        if self._inner_hit(event.pos()):
            factor = 1.06 if _wheel_dy(event) > 0 else 1 / 1.06
            dx, dy, scl = self._inner_get()
            scl = max(50.0, min(200.0, scl * factor))
            self._inner_set(dx, dy, scl)
            self._inner_changed()
            self.update()
            event.accept()
            return
        self._wheel_outer(event)

    def _wheel_outer(self, event):
        """整卡缩放；由子类实现原有的整卡滚轮行为。"""

    def _paint_inner_hints(self, painter) -> None:
        if self._inner_active:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(255, 210, 90, 200), 1, Qt.DashLine))
            painter.drawRect(self._inner_rect())
        if not self._inner_guides:
            return
        rect = self.rect()
        cx, cy = rect.center().x(), rect.center().y()
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(90, 225, 255, 225), 1, Qt.DashLine))
        for direction in self._inner_guides:
            if direction == "v":
                painter.drawLine(QPointF(cx, rect.top()),
                                 QPointF(cx, rect.bottom()))
            else:
                painter.drawLine(QPointF(rect.left(), cy),
                                 QPointF(rect.right(), cy))


class DataPanelItem(_InnerContentMixin, QGraphicsRectItem):
    inner_key = "panel"
    BASE_W = PANEL_BASE_W
    # 布局基准（与 renderer._draw_panel 同构）：顶 18 + 行距 32 + 行高 26 + 底 30
    TOP_PAD, ROW_H = PANEL_TOP_PAD, PANEL_ROW_H
    LAST_H, BOTTOM_PAD = PANEL_LAST_H, PANEL_BOTTOM_PAD

    def __init__(self, renderer: Renderer):
        super().__init__(0, 0, self.BASE_W, self._base_h(renderer))
        self.renderer = renderer
        self._s = renderer.panel_scale
        self._init_inner()
        self.setPos(renderer.panel_pos[0], renderer.panel_pos[1])
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        # 缩放锚点=左上角：rect 从原点向右下生长，与视频从 panel_pos 向右下画一致
        self._apply_scale()

    @classmethod
    def _base_h(cls, renderer: Renderer) -> float:
        """按当前勾选的数据项数计算面板基准高度（4 项 = 170）。"""
        n = len(renderer.panel_fields)
        if n == 0:
            return 30.0   # 全不勾选时保留小矩形作拖拽命中区
        return cls.TOP_PAD + (n - 1) * cls.ROW_H + cls.LAST_H + cls.BOTTOM_PAD

    def _inner_unit(self) -> float:
        return max(1e-6, self._s)

    def _wheel_outer(self, event):
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        # 不用 Qt setScale：缩放由 _s 驱动 rect+paint 统一变化，
        # 避免“Qt 变换 × paint 内 s”双重放大导致文字溢出、标签被数值遮挡
        # 下限 0.5：字号有 8px 最小可读下限，再小会导致标签与数值重叠
        self._s = max(0.5, min(6.0, self._s * factor))
        self._apply_scale()
        self._sync()

    def _raise_to_top(self):
        """最后点击的仪表盘压在最上层（zValue 最高）。"""
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _apply_scale(self):
        """按内部缩放系数重建 rect（paint 中所有尺寸 = 基准值 * _s）。"""
        self.setRect(0, 0, self.BASE_W * self._s, self._base_h(self.renderer) * self._s)
        self.update()

    def boundingRect(self):
        """背景条宽度/外扩边距可独立设置，可能超出数据矩形；
        包围矩形取两者并集，避免绘制被裁剪。"""
        rect = self.rect()
        s = self._s
        pad = self.renderer.panel_bg_pad * s
        bg_w = self.renderer.panel_bg_w * s
        x0 = min(0.0, -pad)
        y0 = min(0.0, -pad)
        x1 = max(rect.width(), bg_w + pad)
        y1 = max(rect.height(), rect.height() + pad)
        return QRectF(x0, y0, x1 - x0, y1 - y0)

    def _sync(self):
        pos = self.pos()
        self.renderer.panel_pos = (pos.x(), pos.y())
        self.renderer.panel_scale = self._s
        self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "panel", self._s)

    def paint(self, painter, option, widget=None):
        # 与视频端共用 dashboard_skia.render_panel_rgba（Skia 抗锯齿，WYSIWYG）
        r = self.renderer
        if not r.panel_fields:
            return
        ascent = r.cum_ascent[-1]
        dist_km = r.cum_dist[-1] / 1000.0
        elev = r.points_smoothed[-1][2]
        slope = r.slope_pct[-1]
        pace = r.pace_s[-1]
        # 预览显示终值：运动耗时/总耗时按元数据口径（与视频末帧一致）
        elapsed = r.when_span_s if r.when_span_s > 0 else 1.0
        paint_panel(painter, r, ascent, dist_km, elapsed, elev, slope, pace)
        self._paint_inner_hints(painter)


# ─────────────────────── 可拖拽地图导航面板 Item ───────────────────────

class MapPanelItem(_CanvasSnapMixin, QGraphicsRectItem):
    """地图导航面板的 GUI 预览：直接复用视频渲染代码绘制「视频首帧」的完整地图
    （瓦片底图 + 位置箭头 + 指北针 + 边框 + 可选轨迹），
    调整缩放级别/形状/朝向/文字图例/箭头等设置都会即时刷新预览。
    可拖拽定位 + 滚轮缩放（与视频输出 WYSIWYG）。"""

    def __init__(self, renderer: Renderer):
        s = renderer.map_scale
        size = renderer.map_size * s
        super().__init__(0, 0, size, size)
        self.renderer = renderer
        self._s = s
        self._hover = False
        self.setPos(renderer.map_pos[0], renderer.map_pos[1])
        self.setBrush(QBrush(QColor(10, 10, 20, 120)))
        self.setPen(QPen(QColor(80, 160, 255, 200), 2))
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        # 首帧预览图（含边框/箭头/指北针，铺满整个面板）
        self._pix_item = QGraphicsPixmapItem(self)
        self._pix_item.setAcceptedMouseButtons(Qt.NoButton)
        # 占位文字：未加载轨迹 / 预览尚未生成时可见
        self._label = QGraphicsTextItem("地图导航", self)
        self._label.setDefaultTextColor(QColor(200, 200, 220, 200))
        f = QFont("Microsoft YaHei", 10)
        self._label.setFont(f)
        self._label.setPos(10, 10)
        # 防抖：连续调整数值时合并刷新，避免反复拉瓦片
        self._preview_timer = QTimer()
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._render_preview)

    def refresh_preview(self, delay_ms: int = 120):
        """请求刷新首帧预览（默认 120ms 防抖，连续调数值只渲染最后一次）。"""
        self._preview_timer.start(max(0, int(delay_ms)))

    def _preview_ss(self) -> int:
        """预览倍率：按屏幕像素比放大渲染，屏幕显示尺寸不变、文字边框更清晰。"""
        dpr = 1.0
        sc = self.scene()
        views = sc.views() if sc is not None else []
        if views:
            dpr = float(views[0].devicePixelRatioF())
        return max(1, min(3, int(round(dpr))))

    def _render_preview(self):
        """用视频同一套 _draw_map 绘制首帧（idx=0），转成 QPixmap 显示。

        只临时改写 renderer.map_pos/_ss（把面板摆到临时图片左上角），
        其余参数全部原样复用，因此预览与成片首帧像素级一致。
        """
        r = self.renderer
        if r is None or self.scene() is None or len(r.points) < 2:
            return
        ss = self._preview_ss()
        panel = int(r.map_size * r.map_scale)
        if panel <= 0:
            return
        pad = ss                                    # 四周留 1px（×ss）给边框描边
        img = Image.new("RGBA", (panel + 2 * pad, panel + 2 * pad), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # 浅拷贝承载临时改写：避免与渲染线程竞态（否则成片会偶发把地图摆到左上角）
        prev = copy.copy(r)
        prev._ss = ss
        prev.map_pos = (1.0, 1.0)                   # _draw_map 内部会 ×ss
        prev._draw_map(img, d, 0)                   # 视频首帧 = 轨迹索引 0
        buf = BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        if pix.isNull():
            return
        pix.setDevicePixelRatio(float(ss))
        self._pix_item.setPixmap(pix)
        self._pix_item.setPos(-1.0, -1.0)            # 抵消 1px 边框留白
        self._label.hide()
        # 预览图已自带形状与蓝色边框，去掉占位矩形
        self.setBrush(QBrush(Qt.NoBrush))
        self.setPen(QPen(Qt.NoPen))
        self.update()

    def wheelEvent(self, event):
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        self._s = max(0.3, min(6.0, self._s * factor))
        size = self.renderer.map_size * self._s
        self.setRect(0, 0, size, size)
        self.renderer.map_scale = self._s
        self.refresh_preview(60)
        self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "map", self._s)

    def paint(self, painter, option, widget=None):
        """有预览图时只画悬停高亮轮廓；无预览时按形状画占位框。"""
        if not self._pix_item.pixmap().isNull():
            if self._hover:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(120, 200, 255, 240), 2))
                if getattr(self.renderer, "map_shape", "rect") == "circle":
                    painter.drawEllipse(self.rect())
                else:
                    painter.drawRect(self.rect())
            return
        if getattr(self.renderer, "map_shape", "rect") == "circle":
            painter.setBrush(self.brush())
            painter.setPen(self.pen())
            painter.drawEllipse(self.rect())
        else:
            super().paint(painter, option, widget)

    def mousePressEvent(self, event):
        self._raise_to_top()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._sync()

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.map_pos = (pos.x(), pos.y())
        self.renderer.map_scale = self._s
        self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "map", self._s)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)


# ─────────────────────── 动态坡度仪 Item ───────────────────────

class SlopeGaugeItem(_InnerContentMixin, QGraphicsRectItem):
    inner_key = "gauge"
    """动态坡度仪的 GUI 预览：样式二选一（renderer.gauge_style）。
    - "profile" 方案A 坡度剖面卡：海拔计同款底 + 大字 + 全程坡度剖面曲线
    - "arc"  方案B 半圆弧仪表：暗色轨道 + 渐变刻度弧 + 当前进度弧 + 光点 + 数值
    - "card" 方案D HUD 深色卡片：圆角卡片 + 大号数值 + 渐变指示条 + 白色游标
    可拖拽定位 + 滚轮调大小；绘制调用 gauge_paint.paint_gauge 共享函数，
    与视频端 renderer._draw_slope_gauge 完全同一份 QPainter 代码（WYSIWYG）。"""

    def __init__(self, renderer: Renderer):
        fw, fh = gauge_footprint(renderer.gauge_style,
                                 renderer.slope_gauge_size)
        super().__init__(0, 0, fw, fh)
        self.renderer = renderer
        self._hover = False
        self._init_inner()
        self.setPos(renderer.slope_gauge_pos[0], renderer.slope_gauge_pos[1])
        # rect 只作拖拽命中区，paint 完全自绘（不画默认矩形）
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)

    def _inner_unit(self) -> float:
        return max(1e-6, float(self.renderer.slope_gauge_size) / 100.0)

    def _wheel_outer(self, event):
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        size = max(60.0, min(600.0, self.renderer.slope_gauge_size * factor))
        self.renderer.slope_gauge_size = size
        fw, fh = gauge_footprint(self.renderer.gauge_style, size)
        self.prepareGeometryChange()
        self.setRect(0, 0, fw, fh)
        self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "gauge", size)

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.slope_gauge_pos = (pos.x(), pos.y())
        self.scene().update()
        _notify_main_dirty(self)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        # 透明底：按样式自绘（与视频端共用 gauge_paint.paint_gauge，WYSIWYG）
        painter.setRenderHint(QPainter.Antialiasing, True)

        r = self.renderer
        n = len(r.points)
        idx = r.preview_index() if n else 0.0
        pct = r.gauge_pct(idx) if n else 0.0

        # 选中/悬停时用虚线框标出命中区范围（不参与视频输出）
        if self.isSelected() or self._hover:
            painter.setPen(QPen(QColor(120, 200, 255, 160), 1, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(self.rect())

        # 预览：按画面缩放交给 Skia 光栅化（放大时仍按实际屏幕像素渲染）
        paint_gauge(painter, r, r.slope_gauge_size, pct, idx)
        self._paint_inner_hints(painter)


# ─────────────────────── 海拔一览图 Item ───────────────────────

class ElevProfileItem(_InnerContentMixin, QGraphicsRectItem):
    inner_key = "elev"
    """海拔一览图的 GUI 预览：直接调用视频渲染端 _draw_elev_profile 生成位图，
    与成片像素级一致（WYSIWYG）。可拖拽定位 + 滚轮等比缩放。"""

    def __init__(self, renderer: Renderer):
        w = float(renderer.elev_profile_w)
        h = float(renderer.elev_profile_h)
        super().__init__(0, 0, w, h)
        self.renderer = renderer
        self._hover = False
        self._init_inner()
        self._base_cache = None              # 静态底图缓存（本 item 私有，不写回共享 renderer）
        self.setPos(renderer.elev_profile_pos[0], renderer.elev_profile_pos[1])
        self.setBrush(QBrush(Qt.NoBrush))
        self.setPen(QPen(Qt.NoPen))
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self._pix_item = QGraphicsPixmapItem(self)
        self._pix_item.setAcceptedMouseButtons(Qt.NoButton)
        self.refresh_preview()

    def _preview_ss(self) -> int:
        """预览倍率：按屏幕像素比放大渲染，屏幕显示尺寸不变、文字曲线更清晰。"""
        dpr = 1.0
        sc = self.scene()
        views = sc.views() if sc is not None else []
        if views:
            dpr = float(views[0].devicePixelRatioF())
        return max(1, min(3, int(round(dpr))))

    def refresh_preview(self):
        """用视频同一套 _draw_elev_profile 渲染当前预览索引的一帧。"""
        base = self.renderer
        if base is None or self.scene() is None or len(base.points) < 2:
            return
        ss = self._preview_ss()
        w = max(40.0, float(base.elev_profile_w))
        h = max(24.0, float(base.elev_profile_h))
        pad = ss
        img = Image.new(
            "RGBA",
            (int(round(w * ss)) + 2 * pad, int(round(h * ss)) + 2 * pad),
            (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # 用浅拷贝承载临时改写：直接改共享 renderer 会与渲染线程竞态，
        # 让某几帧把海拔图画到画布左上角（(1,1)）
        r = copy.copy(base)
        r._ss = ss
        r.elev_profile_pos = (1.0, 1.0)      # _draw_elev_profile 内部 ×ss → 1px 留白
        r._elev_cache = self._base_cache     # 复用本 item 私有底图缓存（避免每帧重建）
        r._draw_elev_profile(img, d, base.preview_index())
        self._base_cache = r._elev_cache
        buf = BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        if pix.isNull():
            return
        pix.setDevicePixelRatio(float(ss))
        self._pix_item.setPixmap(pix)
        self._pix_item.setPos(-1.0, -1.0)    # 抵消 1px 边框留白
        self.update()

    def sync_layout(self):
        """按 renderer 的尺寸/位置重建 item（恢复工程布局时调用）。"""
        r = self.renderer
        self.prepareGeometryChange()
        self.setRect(0, 0, float(r.elev_profile_w), float(r.elev_profile_h))
        self.setPos(*r.elev_profile_pos)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def _inner_refresh(self):
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def _wheel_outer(self, event):
        r = self.renderer
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        ratio = r.elev_profile_h / max(1.0, r.elev_profile_w)
        w = max(220.0, min(1400.0, r.elev_profile_w * factor))
        h = max(90.0, min(800.0, w * ratio))
        r.elev_profile_w = w
        r.elev_profile_h = h
        self.prepareGeometryChange()
        self.setRect(0, 0, w, h)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "elev", w)

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.elev_profile_pos = (pos.x(), pos.y())
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.isSelected() or self._hover:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(120, 200, 255, 160), 1, Qt.DashLine))
            painter.drawRect(self.rect())
            self._paint_inner_hints(painter)
            return
        if self._pix_item.pixmap().isNull():
            painter.setBrush(QBrush(QColor(14, 18, 26, 150)))
            painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
            painter.drawRoundedRect(self.rect(), 12, 12)
            painter.setPen(QColor(200, 200, 220, 180))
            painter.drawText(self.rect(), Qt.AlignCenter, "海拔一览")
        self._paint_inner_hints(painter)


# ─────────────────────── 时间海拔条 Item ───────────────────────

class TimeElevBarItem(_InnerContentMixin, QGraphicsRectItem):
    inner_key = "timebar"
    """时间海拔条的 GUI 预览：直接调用视频渲染端 _draw_time_elev_bar 生成位图，
    与成片像素级一致（WYSIWYG）。可拖拽定位 + 滚轮等比缩放。"""

    def __init__(self, renderer: Renderer):
        w = float(renderer.time_elev_bar_w)
        h = float(renderer.time_elev_bar_h)
        super().__init__(0, 0, w, h)
        self.renderer = renderer
        self._hover = False
        self._init_inner()
        self._base_cache = None              # 静态底图缓存（本 item 私有）
        self._marks_cache = None             # 关键点位置缓存（本 item 私有）
        self.setPos(renderer.time_elev_bar_pos[0], renderer.time_elev_bar_pos[1])
        self.setBrush(QBrush(Qt.NoBrush))
        self.setPen(QPen(Qt.NoPen))
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self._pix_item = QGraphicsPixmapItem(self)
        self._pix_item.setAcceptedMouseButtons(Qt.NoButton)
        self.setToolTip("拖动定位；滚轮缩放条体；Ctrl+滚轮调整走路驴大小")
        self.refresh_preview()

    def _preview_ss(self) -> int:
        dpr = 1.0
        sc = self.scene()
        views = sc.views() if sc is not None else []
        if views:
            dpr = float(views[0].devicePixelRatioF())
        return max(1, min(3, int(round(dpr))))

    def _inner_hit(self, pos) -> bool:
        # 时间海拔条的内容与条体同步缩放，不单独拖动内部内容
        return False

    def refresh_preview(self):
        """用视频同一套时间海拔条渲染当前预览索引的一帧（含走路驴透明留白）。"""
        base = self.renderer
        if base is None or self.scene() is None or len(base.points) < 2:
            return
        from dashboard_skia import (render_time_elev_bar_rgba,
                                    time_bar_marker_head)
        ss = self._preview_ss()
        r = copy.copy(base)
        r._ss = ss
        r._time_bar_cache = self._base_cache
        r._time_bar_marks_cache = self._marks_cache
        layer = render_time_elev_bar_rgba(r, base.preview_index(), ss)
        self._base_cache = r._time_bar_cache
        self._marks_cache = r._time_bar_marks_cache
        if layer is None:
            return
        head = time_bar_marker_head(r, ss)
        buf = BytesIO()
        layer.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        if pix.isNull():
            return
        pix.setDevicePixelRatio(float(ss))
        self._pix_item.setPixmap(pix)
        # 图层顶部是驴的留白：整体上移，让条体仍与 item 矩形对齐
        self._pix_item.setPos(0.0, -head / float(ss))
        self._pix_item.update()
        self.update()

    def sync_layout(self):
        r = self.renderer
        self.prepareGeometryChange()
        self.setRect(0, 0, float(r.time_elev_bar_w),
                     float(r.time_elev_bar_h))
        self.setPos(*r.time_elev_bar_pos)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def _inner_refresh(self):
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def wheelEvent(self, event):
        # Ctrl+滚轮：只调走路驴（GIF）大小，条体尺寸不变
        if event.modifiers() & Qt.ControlModifier:
            factor = 1.1 if _wheel_dy(event) > 0 else 1 / 1.1
            size = float(self.renderer.time_bar_marker_size) * factor
            self.renderer.time_bar_marker_size = max(10.0, min(400.0, size))
            self.refresh_preview()
            _notify_main_dirty(self)
            event.accept()
            return
        super().wheelEvent(event)

    def _wheel_outer(self, event):
        r = self.renderer
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        ratio = r.time_elev_bar_h / max(1.0, r.time_elev_bar_w)
        w = max(200.0, min(3800.0, r.time_elev_bar_w * factor))
        h = max(40.0, min(600.0, w * ratio))
        r.time_elev_bar_w = w
        r.time_elev_bar_h = h
        self.prepareGeometryChange()
        self.setRect(0, 0, w, h)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "timebar", w)

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.time_elev_bar_pos = (pos.x(), pos.y())
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.isSelected() or self._hover:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(120, 200, 255, 160), 1, Qt.DashLine))
            painter.drawRect(self.rect())
            self._paint_inner_hints(painter)
            return
        if self._pix_item.pixmap().isNull():
            painter.setBrush(QBrush(QColor(14, 18, 26, 90)))
            painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
            painter.drawRoundedRect(self.rect(), 10, 10)
            painter.setPen(QColor(200, 200, 220, 180))
            painter.drawText(self.rect(), Qt.AlignCenter, "时间海拔条")
        self._paint_inner_hints(painter)


# ─────────────────────── 进度环 Item ───────────────────────

class ProgressRingItem(_InnerContentMixin, QGraphicsRectItem):
    inner_key = "ring"
    """进度环的 GUI 预览：直接调用视频渲染端 _draw_progress_ring 生成位图，
    与成片像素级一致（WYSIWYG）。可拖拽定位 + 滚轮调大小；
    样式（经典满环 / 紧凑胶囊）切换时按 ring_footprint 重建命中区。"""

    def __init__(self, renderer: Renderer):
        fw, fh = ring_footprint(renderer.progress_ring_style,
                                float(renderer.progress_ring_size))
        super().__init__(0, 0, fw, fh)
        self.renderer = renderer
        self._hover = False
        self._init_inner()
        self.setPos(renderer.progress_ring_pos[0], renderer.progress_ring_pos[1])
        self.setBrush(QBrush(Qt.NoBrush))
        self.setPen(QPen(Qt.NoPen))
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self._pix_item = QGraphicsPixmapItem(self)
        self._pix_item.setAcceptedMouseButtons(Qt.NoButton)
        self.refresh_preview()

    def _preview_ss(self) -> int:
        """预览倍率：按屏幕像素比放大渲染，屏幕显示尺寸不变、文字更清晰。"""
        dpr = 1.0
        sc = self.scene()
        views = sc.views() if sc is not None else []
        if views:
            dpr = float(views[0].devicePixelRatioF())
        return max(1, min(3, int(round(dpr))))

    def refresh_preview(self):
        """用视频同一套 _draw_progress_ring 渲染当前预览索引的一帧。"""
        base = self.renderer
        if base is None or self.scene() is None or len(base.points) < 2:
            return
        ss = self._preview_ss()
        s = float(base.progress_ring_size) * ss
        fw, fh = ring_footprint(base.progress_ring_style, s)
        pad = max(2, int(round(0.06 * s)))     # 与渲染端一致的环帽余量
        img = Image.new("RGBA", (int(round(fw)) + 2 * pad,
                                 int(round(fh)) + 2 * pad), (0, 0, 0, 0))
        # 浅拷贝承载临时改写：避免与渲染线程竞态
        r = copy.copy(base)
        r._ss = ss
        r.progress_ring_pos = (pad / ss, pad / ss)   # 绘制内部 ×ss → 留 pad 边
        r._draw_progress_ring(img, int(round(base.preview_index())))
        buf = BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        if pix.isNull():
            return
        pix.setDevicePixelRatio(float(ss))
        self._pix_item.setPixmap(pix)
        self._pix_item.setPos(-pad / ss, -pad / ss)   # 抵消环帽留白，内容对齐命中区
        self.update()

    def _relayout(self):
        """样式/大小变化后按 renderer 重建命中区并重渲预览。"""
        r = self.renderer
        fw, fh = ring_footprint(r.progress_ring_style,
                                float(r.progress_ring_size))
        self.prepareGeometryChange()
        self.setRect(0, 0, fw, fh)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def sync_layout(self):
        """按 renderer 的样式/尺寸/位置重建 item（恢复工程布局时调用）。"""
        self.setPos(*self.renderer.progress_ring_pos)
        self._relayout()

    def _inner_unit(self) -> float:
        return max(1e-6, float(self.renderer.progress_ring_size) / 100.0)

    def _inner_refresh(self):
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def _wheel_outer(self, event):
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        r = self.renderer
        size = max(60.0, min(600.0, float(r.progress_ring_size) * factor))
        r.progress_ring_size = size
        self._relayout()
        _notify_main_dirty(self)
        _notify_main_scale(self, "ring", size)

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.progress_ring_pos = (pos.x(), pos.y())
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.isSelected() or self._hover:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(120, 200, 255, 160), 1, Qt.DashLine))
            painter.drawRect(self.rect())
            self._paint_inner_hints(painter)
            return
        if self._pix_item.pixmap().isNull():
            painter.setBrush(QBrush(QColor(0, 0, 0, 115)))
            painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
            painter.drawRoundedRect(self.rect(), 12, 12)
            painter.setPen(QColor(200, 200, 220, 180))
            painter.drawText(self.rect(), Qt.AlignCenter, "进度环")
        self._paint_inner_hints(painter)


# ─────────────────────── 模拟心电卡 Item ───────────────────────

class HeartCardItem(_CanvasSnapMixin, QGraphicsRectItem):
    """模拟心电卡的 GUI 预览：直接调用视频渲染端 _draw_heart_card 生成位图，
    与成片像素级一致（WYSIWYG）。空白区拖拽/滚轮调整整卡；
    标题、数字和心形可分别拖动、滚轮缩放。
    心率数值由速度 + 坡度模型推导，卡片内不显示速度与坡度。"""

    def __init__(self, renderer: Renderer):
        w = float(renderer.hr_card_w)
        h = float(renderer.hr_card_h)
        super().__init__(0, 0, w, h)
        self.renderer = renderer
        self._hover = False
        self._hover_part = None
        self._active_part = None
        self._last_part_pos = None
        self._guides = []                    # 拖动子元素时的对齐辅助线
        self._cache = None                   # 静态底图缓存（本 item 私有）
        self.setPos(renderer.hr_card_pos[0], renderer.hr_card_pos[1])
        self.setBrush(QBrush(Qt.NoBrush))
        self.setPen(QPen(Qt.NoPen))
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self._pix_item = QGraphicsPixmapItem(self)
        self._pix_item.setAcceptedMouseButtons(Qt.NoButton)
        self.refresh_preview()

    def _preview_ss(self) -> int:
        """预览倍率：最低 3×，避免画布放大时位图边缘出现锯齿块。"""
        dpr = 1.0
        sc = self.scene()
        views = sc.views() if sc is not None else []
        if views:
            dpr = float(views[0].devicePixelRatioF())
        return max(3, min(4, int(round(dpr)) + 2))

    def invalidate_base_cache(self):
        """外观配置变化后丢弃本 item 的静态底图缓存。"""
        self._cache = None

    def refresh_preview(self):
        """用视频同一套 _draw_heart_card 渲染当前预览索引的一帧。"""
        base = self.renderer
        if base is None or self.scene() is None or len(base.points) < 2:
            return
        ss = self._preview_ss()
        w = max(150.0, float(base.hr_card_w))
        h = max(85.0, float(base.hr_card_h))
        pad = ss
        img = Image.new(
            "RGBA",
            (int(round(w * ss)) + 2 * pad, int(round(h * ss)) + 2 * pad),
            (0, 0, 0, 0))
        # 浅拷贝承载临时改写：避免与渲染线程竞态
        r = copy.copy(base)
        r._ss = ss
        r.show_heart_card = True
        r.hr_card_pos = (1.0, 1.0)          # 绘制内部 ×ss → 1px 留白
        r._hr_cache = self._cache           # 复用本 item 私有底图缓存
        r._draw_heart_card(img, base.preview_index())
        self._cache = r._hr_cache
        buf = BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        if pix.isNull():
            return
        pix.setDevicePixelRatio(float(ss))
        self._pix_item.setPixmap(pix)
        self._pix_item.setPos(-1.0, -1.0)    # 抵消 1px 留白
        self.update()

    def sync_layout(self):
        """按 renderer 的尺寸/位置重建 item（恢复工程布局时调用）。"""
        r = self.renderer
        self.prepareGeometryChange()
        self.setRect(0, 0, float(r.hr_card_w), float(r.hr_card_h))
        self.setPos(*r.hr_card_pos)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()

    def _regions(self):
        r = self.renderer
        if len(r.points) < 2 or not r.hr_bpm:
            return {}
        return hr_hit_regions(r, r.preview_index())

    def _part_at(self, pos):
        regions = self._regions()
        for part in ("heart", "value", "label"):
            if part in regions:
                x0, y0, x1, y1 = regions[part]
                if QRectF(x0, y0, x1 - x0, y1 - y0).contains(pos):
                    return part
        return None

    def _part_changed(self):
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "heart_part", 0.0)

    def wheelEvent(self, event):
        r = self.renderer
        factor = 1.15 if _wheel_dy(event) > 0 else 1 / 1.15
        part = self._part_at(event.pos())
        if part is not None:
            hr_scale_element(r, part, factor)
            self._hover_part = part
            self._part_changed()
            event.accept()
            return
        ratio = r.hr_card_h / max(1.0, r.hr_card_w)
        w = max(150.0, min(800.0, r.hr_card_w * factor))
        h = max(85.0, min(460.0, w * ratio))
        r.hr_card_w = w
        r.hr_card_h = h
        self.prepareGeometryChange()
        self.setRect(0, 0, w, h)
        self.refresh_preview()
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)
        _notify_main_scale(self, "heart", w)

    def mousePressEvent(self, event):
        self._raise_to_top()
        self._active_part = (self._part_at(event.pos())
                             if event.button() == Qt.LeftButton else None)
        if self._active_part is not None:
            self._last_part_pos = event.pos()
            self.setSelected(True)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._active_part is not None:
            pos = event.pos()
            last = self._last_part_pos
            delta = pos - last
            hr_move_element(self.renderer, self._active_part,
                            delta.x(), delta.y(),
                            self.renderer.preview_index())
            _dx, _dy, self._guides = hr_snap_guides(
                self.renderer, self._active_part,
                self.renderer.preview_index())
            self._last_part_pos = pos
            self._part_changed()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._active_part is not None:
            self._active_part = None
            self._last_part_pos = None
            self._guides = []
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)
        self._sync()

    def _raise_to_top(self):
        if self.scene() is not None:
            max_z = max((it.zValue() for it in self.scene().items()), default=0)
            self.setZValue(max_z + 1)

    def _sync(self):
        pos = self.pos()
        self.renderer.hr_card_pos = (pos.x(), pos.y())
        if self.scene() is not None:
            self.scene().update()
        _notify_main_dirty(self)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverMoveEvent(self, event):
        self._hover_part = self._part_at(event.pos())
        if self._hover_part is not None:
            self.setCursor(QCursor(Qt.OpenHandCursor))
        else:
            self.unsetCursor()
        self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self._hover_part = None
        self.unsetCursor()
        self.update()
        super().hoverLeaveEvent(event)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.isSelected() or self._hover:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(120, 200, 255, 160), 1, Qt.DashLine))
            painter.drawRect(self.rect())
        elif self._pix_item.pixmap().isNull():
            painter.setBrush(QBrush(QColor(14, 18, 26, 220)))
            painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
            painter.drawRoundedRect(self.rect(), 12, 12)
            painter.setPen(QColor(200, 200, 220, 180))
            painter.drawText(self.rect(), Qt.AlignCenter,
                             "心跳声呐" if getattr(self.renderer, "hr_card_style", "pulse") == "pulse"
                             else "模拟心电")

        part = self._active_part or self._hover_part
        if part is not None:
            regions = self._regions()
            if part in regions:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(255, 210, 90, 230), 1.2,
                                    Qt.DashLine))
                x0, y0, x1, y1 = regions[part]
                painter.drawRect(QRectF(x0, y0, x1 - x0, y1 - y0))

        # 对齐辅助线：卡片中线高亮，子元素之间用橙色虚线
        if self._guides:
            w, h = self.rect().width(), self.rect().height()
            for direction, pos, is_center in self._guides:
                painter.setPen(QPen(QColor(90, 225, 255, 225) if is_center
                                    else QColor(255, 170, 70, 210), 1,
                                    Qt.DashLine))
                if direction == "v":
                    painter.drawLine(QPointF(pos, 0.0), QPointF(pos, h))
                else:
                    painter.drawLine(QPointF(0.0, pos), QPointF(w, pos))


# ─────────────────────── CanvasView ───────────────────────

class CanvasView(QGraphicsView):
    """画布视图：蓝色边框内 = 视频实际输出区域；边框外内容不会进入视频。"""

    def __init__(self, scene):
        super().__init__(scene)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.NoFrame)
        self.setAlignment(Qt.AlignCenter)
        # 画布背景图（仅 GUI 预览；视频输出保持全透明）
        self._bg = QPixmap(str(Path(__file__).with_name("back.png")))
        self._bg_scaled = None
        self._bg_size = None

    def _scaled_bg(self, w: int, h: int):
        """按目标尺寸缓存缩放后的背景图（铺满：保持比例、超出部分裁掉）。

        避免拖拽时反复缩放开销。
        """
        if self._bg.isNull():
            return None
        if self._bg_scaled is None or self._bg_size != (w, h):
            self._bg_scaled = self._bg.scaled(
                w, h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self._bg_size = (w, h)
        return self._bg_scaled

    def drawBackground(self, painter, rect):
        # 背景图铺满整个预览窗口（含画布以外的留白区）；
        # 画布（输出区域）仍用蓝色边框标出，避免背景铺满后分不清输出范围。
        vis = self.mapToScene(self.viewport().rect()).boundingRect()
        bg = self._scaled_bg(int(vis.width()), int(vis.height()))
        if bg is not None:
            painter.drawPixmap(
                QPointF(vis.center().x() - bg.width() / 2,
                        vis.center().y() - bg.height() / 2), bg)
        else:
            # back.png 缺失/改名：回退深色窗口底 + 画布白底
            painter.fillRect(rect, QColor("#0c0c12"))
            painter.fillRect(self.scene().sceneRect(), QColor("#ffffff"))
        sr = self.scene().sceneRect()
        painter.setPen(QPen(QColor(90, 130, 255, 230), 0))
        painter.drawRect(sr)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 窗口尺寸变化时重新适配视野，防止留边区扩大让画布外内容“看起来在画布里”
        if not self.scene().sceneRect().isEmpty():
            self.fitInView(self.scene().sceneRect(), Qt.KeepAspectRatio)


# ─────────────────────── 渲染线程 ───────────────────────

class _RenderCancelled(Exception):
    """用户主动终止渲染。"""


_PREVIEW_MAX_S = 60      # 预览模式最长输出时长（秒）

# 画幅预设：key = 下拉数据，value = 画布宽高（输出倍率在此基础上再乘）
_ASPECT_PRESETS = {"16:9": (1920, 1080), "9:16": (1080, 1920)}


class RenderWorker(QThread):
    progress = pyqtSignal(int, int)
    finished_ok = pyqtSignal(str)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, renderer: Renderer, out_path: Path, fps: int, duration_s: int,
                 render_scale: int = 1, max_duration_s: int = 0):
        super().__init__()
        self.renderer = renderer
        self.out_path = out_path
        self.fps = fps
        self.duration_s = duration_s
        self.render_scale = max(1, int(render_scale or 1))
        self.max_duration_s = max(0, int(max_duration_s or 0))
        self._cancel = False            # 终止标志：progress_cb 检测后抛 _RenderCancelled

    def cancel(self):
        """主线程调用：请求终止。下一帧回调时生效。"""
        self._cancel = True

    def run(self):
        try:
            def _cb(done, total):
                self.progress.emit(done, total)
                if self._cancel:
                    raise _RenderCancelled()
            self.renderer.render_video(
                self.out_path, self.fps, self.duration_s,
                progress_cb=_cb,
                render_scale=self.render_scale,
                max_duration_s=self.max_duration_s,
            )
            self.finished_ok.emit(str(self.out_path))
        except _RenderCancelled:
            # 已写入的临时帧由 render_video 内 TemporaryDirectory 自动清理
            try:
                self.out_path.unlink(missing_ok=True)   # 删半成品视频
            except Exception:
                pass
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(str(e))


class PartsExportWorker(QThread):
    """分件导出：一次渲染，按组件区域裁出多个透明 MOV。"""
    progress = pyqtSignal(int, int)
    finished_ok = pyqtSignal(str, list)      # (输出文件夹, 文件列表)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, renderer: Renderer, out_dir: Path, parts: list,
                 fps: int, duration_s: int, render_scale: int = 1,
                 max_duration_s: int = 0):
        super().__init__()
        self.renderer = renderer
        self.out_dir = Path(out_dir)
        self.parts = parts
        self.fps = fps
        self.duration_s = duration_s
        self.render_scale = max(1, int(render_scale or 1))
        self.max_duration_s = max(0, int(max_duration_s or 0))
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            def _cb(done, total):
                self.progress.emit(done, total)
                if self._cancel:
                    raise _RenderCancelled()
            outs = self.renderer.render_parts(
                self.out_dir, self.parts, self.fps, self.duration_s,
                progress_cb=_cb,
                render_scale=self.render_scale,
                max_duration_s=self.max_duration_s)
            self.finished_ok.emit(str(self.out_dir), [str(p) for p in outs])
        except _RenderCancelled:
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(str(e))


# ─────────────────────── 分段视频设置对话框 ───────────────────────

class SegmentView(QGraphicsView):
    """轨迹预览视图：滚轮缩放、方向键平移、左键添加分割点、右键删除分割点。"""

    def __init__(self, scene, dlg):
        super().__init__(scene)
        self.dlg = dlg
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, ev):
        f = 1.15 if ev.angleDelta().y() > 0 else 1 / 1.15
        self.scale(f, f)
        self.dlg._update_marker_scale()   # 标记反向补偿，屏幕尺寸不变
        # 缩放后视区与缩放级别都变了，延迟刷新瓦片（防抖）
        self.dlg._tile_timer.start(150)
        ev.accept()

    def keyPressEvent(self, ev):
        """上下左右方向键平移视图；按住 Shift 显示各点打点时间。"""
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.dlg.set_point_times_visible(True)
            ev.accept()
            return
        step = max(40, int(self.viewport().width() * 0.08))
        vstep = max(40, int(self.viewport().height() * 0.08))
        hb, vb = self.horizontalScrollBar(), self.verticalScrollBar()
        key = ev.key()
        if key == Qt.Key_Left:
            hb.setValue(hb.value() - step)
        elif key == Qt.Key_Right:
            hb.setValue(hb.value() + step)
        elif key == Qt.Key_Up:
            vb.setValue(vb.value() - vstep)
        elif key == Qt.Key_Down:
            vb.setValue(vb.value() + vstep)
        else:
            super().keyPressEvent(ev)
            return
        # 平移后可见区域改变，延迟刷新瓦片（防抖）
        self.dlg._tile_timer.start(150)
        ev.accept()

    def keyReleaseEvent(self, ev):
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.dlg.set_point_times_visible(False)
            ev.accept()
            return
        super().keyReleaseEvent(ev)

    def focusOutEvent(self, ev):
        self.dlg.set_point_times_visible(False)   # 失焦时收起标注
        super().focusOutEvent(ev)

    def scrollContentsBy(self, dx, dy):
        """滚动条拖动时刷新瓦片（平移后可见区域改变）。"""
        super().scrollContentsBy(dx, dy)
        self.dlg._tile_timer.start(150)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            sp = self.mapToScene(ev.pos())
            self.dlg.try_add_cut_at(sp)
            ev.accept()
        elif ev.button() == Qt.RightButton:
            sp = self.mapToScene(ev.pos())
            self.dlg.try_remove_cut_at(sp)
            ev.accept()
        else:
            super().mousePressEvent(ev)


# ── 分段对话框轨迹配色：按播放进度着色，便于分辨贴在一起的前后两段 ──

# 全轨迹渐变：起点深绿 → 中段青 → 终点珊瑚
_TRAJ_GRAD_STOPS = ((2, 116, 59), (39, 210, 191), (248, 116, 84))
# 单向色阶：暗蓝 → 亮蓝（只变明暗，不换色相）
_TRAJ_MONO_STOPS = ((24, 52, 86), (80, 145, 205), (176, 224, 255))
# 每段独立渐变：循环色相（段内由暗到亮）
_TRAJ_SEG_PALETTE = ((232, 93, 68), (241, 171, 58), (126, 199, 96),
                     (66, 186, 214), (140, 130, 235), (226, 108, 181))

_TRAJ_STYLE_GLOBAL = "global"
_TRAJ_STYLE_SEGMENT = "per_segment"
_TRAJ_STYLE_MONO = "mono"

_TRAJ_STYLES = (
    (_TRAJ_STYLE_GLOBAL, "全轨迹渐变"),
    (_TRAJ_STYLE_SEGMENT, "每段独立渐变"),
    (_TRAJ_STYLE_MONO, "单向色阶"),
)


def _ramp_color(stops, t: float) -> QColor:
    """在 stops 色标之间按 t（0..1）线性插值。"""
    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
    k = t * (len(stops) - 1)
    i = min(int(k), len(stops) - 2)
    f = k - i
    a, b = stops[i], stops[i + 1]
    return QColor(int(round(a[0] + (b[0] - a[0]) * f)),
                  int(round(a[1] + (b[1] - a[1]) * f)),
                  int(round(a[2] + (b[2] - a[2]) * f)))


def _traj_ratios(renderer) -> list:
    """每个轨迹点的播放进度（0..1），优先用渲染器的累计里程保证与播放口径一致。"""
    pts = renderer.base_projected
    n = len(pts)
    if n <= 1:
        return [0.0] * n
    cd = getattr(renderer, "cum_dist", None)
    if cd and len(cd) == n and cd[-1] > 0:
        return [max(0.0, min(1.0, c / cd[-1])) for c in cd]
    acc = [0.0]
    for i in range(1, n):
        acc.append(acc[-1] + math.hypot(pts[i][0] - pts[i - 1][0],
                                        pts[i][1] - pts[i - 1][1]))
    total = acc[-1] or 1.0
    return [a / total for a in acc]


class GradientTrajectoryItem(QGraphicsItem):
    """按播放进度着色的轨迹折线（分段对话框预览用）。

    颜色由「沿轨迹的进度」决定，而不是屏幕位置：两段贴在一起的轨迹
    在同一屏幕位置仍会因进度不同（先走 / 回程）而呈现不同颜色。
    """

    def __init__(self, pts, ratios, style=_TRAJ_STYLE_GLOBAL, cuts=(), width=3.0):
        super().__init__()
        self._pts = list(pts)
        self._ratios = list(ratios)
        self._style = style
        self._cuts = list(cuts)
        self._w = float(width)
        if self._pts:
            xs = [p[0] for p in self._pts]
            ys = [p[1] for p in self._pts]
            rect = QRectF(min(xs), min(ys),
                          max(xs) - min(xs), max(ys) - min(ys))
        else:
            rect = QRectF()
        m = self._w + 12
        self._rect = rect.adjusted(-m, -m, m, m)
        self.setZValue(0)

    def boundingRect(self):
        return self._rect

    def set_style(self, style: str):
        if style != self._style:
            self._style = style
            self.update()

    def set_cuts(self, cuts):
        self._cuts = list(cuts)
        self.update()

    def _seg_progress(self, frac: float):
        """按点索引归一化位置 frac 返回 (段号, 段内进度 0..1)。"""
        prev = 0.0
        for i, c in enumerate(self._cuts):
            if frac < c:
                return i, ((frac - prev) / (c - prev) if c > prev else 0.0)
            prev = c
        return len(self._cuts), ((frac - prev) / (1.0 - prev)
                                 if prev < 1.0 else 0.0)

    def _color_at(self, t_global: float, frac: float) -> QColor:
        if self._style == _TRAJ_STYLE_SEGMENT:
            idx, t_seg = self._seg_progress(frac)
            base = _TRAJ_SEG_PALETTE[idx % len(_TRAJ_SEG_PALETTE)]
            k = 0.45 + 0.55 * max(0.0, min(1.0, t_seg))
            return QColor(int(base[0] * k), int(base[1] * k), int(base[2] * k))
        if self._style == _TRAJ_STYLE_MONO:
            return _ramp_color(_TRAJ_MONO_STOPS, t_global)
        return _ramp_color(_TRAJ_GRAD_STOPS, t_global)

    def paint(self, p: QPainter, opt, widget=None):
        n = len(self._pts)
        if n < 2:
            return
        p.setRenderHint(QPainter.Antialiasing, True)
        # 分块：目标每块 2 屏幕像素；总量上限 ~800 块，避免长轨迹重绘过慢
        m = p.worldTransform().m11() or 1.0
        total = 0.0
        for i in range(n - 1):
            x0, y0 = self._pts[i]
            x1, y1 = self._pts[i + 1]
            total += math.hypot(x1 - x0, y1 - y0)
        if total <= 0:
            return
        n_chunks = max(24, min(800, int(total * m / 2.0)))
        chunk = total / n_chunks

        pen = QPen()
        pen.setWidthF(self._w)
        pen.setCosmetic(True)      # 线宽恒定 3px，缩放不变粗
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)

        for i in range(n - 1):
            x0, y0 = self._pts[i]
            x1, y1 = self._pts[i + 1]
            dx, dy = x1 - x0, y1 - y0
            seg_len = math.hypot(dx, dy)
            if seg_len <= 0:
                continue
            steps = max(1, int(round(seg_len / chunk)))
            t0, t1 = self._ratios[i], self._ratios[i + 1]
            for s in range(steps):
                a0 = s / steps
                a1 = (s + 1) / steps
                a_mid = (a0 + a1) / 2
                pen.setColor(self._color_at(t0 + (t1 - t0) * a_mid,
                                            (i + a_mid) / (n - 1)))
                p.setPen(pen)
                p.drawLine(QPointF(x0 + dx * a0, y0 + dy * a0),
                           QPointF(x0 + dx * a1, y0 + dy * a1))
        self._paint_arrows(p)

    def _paint_arrows(self, p: QPainter):
        """起点附近与终点各画一个小箭头，标明行进方向。"""
        n = len(self._pts)
        if n < 3:
            return
        m = p.worldTransform().m11() or 1.0
        size = 9.0 / m          # 屏幕 9px
        pen = QPen()
        pen.setWidthF(self._w)
        pen.setCosmetic(True)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        for idx in (max(1, int((n - 1) * 0.08)), n - 1):
            x, y = self._pts[idx]
            px, py = self._pts[idx - 1]
            dx, dy = x - px, y - py
            seg_len = math.hypot(dx, dy)
            if seg_len <= 0:
                continue
            ux, uy = dx / seg_len, dy / seg_len
            bx, by = x - ux * size, y - uy * size    # 箭头底边中点
            hw = size * 0.45                         # 半宽
            lx, ly = bx - uy * hw, by + ux * hw
            rx, ry = bx + uy * hw, by - ux * hw
            pen.setColor(self._color_at(self._ratios[idx], idx / (n - 1)))
            p.setPen(pen)
            p.drawLine(QPointF(x, y), QPointF(lx, ly))
            p.drawLine(QPointF(x, y), QPointF(rx, ry))


class _TrajLegend(QWidget):
    """分段对话框的轨迹配色图例：色带（或分段色块），说明颜色代表进度。"""

    def __init__(self, style, parent=None):
        super().__init__(parent)
        self._style = style
        self.setFixedHeight(14)
        self.setMinimumWidth(120)

    def set_style(self, style: str):
        self._style = style
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0, 1, 0, -1)
        if self._style == _TRAJ_STYLE_SEGMENT:
            n = len(_TRAJ_SEG_PALETTE)
            w = r.width() / n
            for i in range(n):
                p.fillRect(QRectF(r.left() + i * w, r.top(),
                                  max(1.0, w - 2), r.height()),
                           QColor(*_TRAJ_SEG_PALETTE[i]))
        else:
            stops = (_TRAJ_MONO_STOPS if self._style == _TRAJ_STYLE_MONO
                     else _TRAJ_GRAD_STOPS)
            g = QLinearGradient(r.left(), 0, r.right(), 0)
            for k, c in enumerate(stops):
                g.setColorAt(k / (len(stops) - 1), QColor(*c))
            p.fillRect(r, QBrush(g))
        p.end()


class CutPointItem(QGraphicsEllipseItem):
    """轨迹上的分割点标记（橙色序号球）。"""

    def __init__(self, cut: float, num: int, x: float, y: float, dlg):
        r = 13
        super().__init__(x - r, y - r, 2 * r, 2 * r)
        self._cut = cut
        self._cx, self._cy = x, y
        self.setTransformOriginPoint(x, y)   # 绕圆心反向缩放，位置不动
        self.setBrush(QBrush(QColor(255, 150, 40, 235)))
        self.setPen(QPen(QColor(255, 255, 255, 235), 2))
        self.setZValue(10)
        # 数字标号：白色粗体居中于圆心，随父项反向缩放保持屏幕尺寸
        label = QGraphicsTextItem(str(num), self)
        label.setDefaultTextColor(QColor(255, 255, 255))
        f = QFont("Microsoft YaHei")
        f.setPixelSize(14)
        f.setBold(True)
        label.setFont(f)
        lw = label.boundingRect().width()
        lh = label.boundingRect().height()
        label.setPos(x - lw / 2, y - lh / 2)
        self.setToolTip(f"分割点 {num}（进度 {cut*100:.1f}%）——右键删除")


class _NoWheelSpin(QSpinBox):
    """禁用滚轮与上下键的 spinbox（方向键留给轨迹预览平移用）。"""

    def wheelEvent(self, e):
        e.ignore()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Up, Qt.Key_Down,
                       Qt.Key_PageUp, Qt.Key_PageDown):
            return
        super().keyPressEvent(e)


class TimeFrameEdit(QWidget):
    """时:分:秒:帧 组合输入框，内部以「帧数」为唯一数据模型。

    帧数 = (h*3600 + m*60 + s) * fps + frame
    改 fps 时帧数不变，仅刷新 4 个 spinbox 的显示与帧范围。
    """

    valueChanged = pyqtSignal(int)   # 参数：总帧数

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fps = 30
        self._frames = 0
        self._block = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self.sp_h = _NoWheelSpin(); self.sp_h.setRange(0, 23)
        self.sp_m = _NoWheelSpin(); self.sp_m.setRange(0, 59)
        self.sp_s = _NoWheelSpin(); self.sp_s.setRange(0, 59)
        self.sp_f = _NoWheelSpin(); self.sp_f.setRange(0, self._fps - 1)

        for sp in (self.sp_h, self.sp_m, self.sp_s, self.sp_f):
            sp.setKeyboardTracking(False)
            sp.setFixedWidth(52)
            sp.setAlignment(Qt.AlignCenter)

        lay.addWidget(self.sp_h)
        lay.addWidget(QLabel(":"))
        lay.addWidget(self.sp_m)
        lay.addWidget(QLabel(":"))
        lay.addWidget(self.sp_s)
        lay.addWidget(QLabel(":"))
        lay.addWidget(self.sp_f)

        self.sp_h.valueChanged.connect(self._on_changed)
        self.sp_m.valueChanged.connect(self._on_changed)
        self.sp_s.valueChanged.connect(self._on_changed)
        self.sp_f.valueChanged.connect(self._on_changed)

    def set_fps(self, fps: int):
        fps = max(1, int(fps))
        if fps == self._fps:
            return
        self._fps = fps
        self.sp_f.setRange(0, fps - 1)
        # 帧数不变，刷新显示
        self._update_spins_from_frames()

    def total_frames(self) -> int:
        h = self.sp_h.value()
        m = self.sp_m.value()
        s = self.sp_s.value()
        f = self.sp_f.value()
        return (h * 3600 + m * 60 + s) * self._fps + f

    def set_total_frames(self, frames: int):
        self._frames = max(0, int(frames))
        self._update_spins_from_frames()

    def _update_spins_from_frames(self):
        self._block = True
        fps = self._fps
        total_s, f = divmod(self._frames, fps)
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        self.sp_h.setValue(h)
        self.sp_m.setValue(m)
        self.sp_s.setValue(s)
        self.sp_f.setValue(f)
        self._block = False

    def _on_changed(self):
        if self._block:
            return
        self._frames = self.total_frames()
        self.valueChanged.emit(self._frames)


class _PointTimeOverlay(QGraphicsItem):
    """按住 Shift 时在轨迹各点旁标注该点的打点时间。

    只有放大到「相邻点平均屏幕间距 ≥ MIN_GAP_PX」才显示：地图缩小时
    整条轨迹的点密密麻麻，标注会糊成一片，此时直接不画。
    """

    LABEL_PX = 11      # 标签字号（屏幕像素，不随画布缩放变化）
    MIN_GAP_PX = 24    # 相邻点平均屏幕间距下限（低于此值视为放得不够大）

    def __init__(self, dlg):
        super().__init__()
        self.dlg = dlg
        self.setZValue(20)
        # 不接收鼠标事件：不能挡住左键加分割点 / 右键删除
        self.setAcceptedMouseButtons(Qt.NoButton)

    def boundingRect(self):
        r = self.dlg.renderer
        return QRectF(0.0, 0.0, float(r.width), float(r.height))

    def paint(self, painter, option, widget=None):
        dlg = self.dlg
        if not getattr(dlg, "_show_point_times", False):
            return
        r = dlg.renderer
        pts = r.base_projected
        if len(pts) < 2:
            return
        view = dlg.view
        vp_rect = view.viewport().rect()
        # 直接按屏幕像素排版：先算各点视口坐标（这样字号/避让都用真实像素）
        vis = []
        for i, (x, y) in enumerate(pts):
            sp = view.mapFromScene(QPointF(x, y))
            if vp_rect.contains(sp):
                vis.append((i, float(sp.x()), float(sp.y())))
        if len(vis) < 2:
            return
        # 放大不够时整体不显示（点太密，标注会互相盖住）
        gap = sum(math.hypot(b[1] - a[1], b[2] - a[2])
                  for a, b in zip(vis, vis[1:])) / (len(vis) - 1)
        if gap < self.MIN_GAP_PX:
            return

        font = QFont("Microsoft YaHei")
        font.setPixelSize(self.LABEL_PX)
        painter.save()
        painter.setWorldMatrixEnabled(False)   # 关闭缩放：用屏幕像素坐标绘制
        painter.setFont(font)
        fm = QFontMetrics(font)
        drawn = []                             # 已画标签矩形，做简单避让
        for i, sx, sy in vis:
            s = max(0, int(round(r.cum_time[i])))
            txt = f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
            w = float(fm.size(0, txt).width())
            h = float(fm.height())
            rect = QRectF(sx + 6.0, sy - h - 3.0, w + 6.0, h)
            if any(rect.intersects(q) for q in drawn):
                continue
            drawn.append(rect)
            # 锚点小圆点
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 230, 120, 230))
            painter.drawEllipse(QPointF(sx, sy), 1.7, 1.7)
            # 半透明黑底 + 时间文字
            painter.setBrush(QColor(0, 0, 0, 170))
            painter.drawRoundedRect(rect, 3.0, 3.0)
            painter.setPen(QColor(255, 230, 120, 240))
            painter.drawText(rect.adjusted(3.0, 1.0, 0.0, 0.0),
                             Qt.AlignLeft | Qt.AlignVCenter, txt)
        painter.restore()


class SegmentDialog(QDialog):
    """分段视频设置：每段填写「截止时间（时:分:秒:帧）」，各段独立，互不联动。

    输入模型：
      - 数据模型 = end_frames（每段在视频中的截止帧数，int），是唯一编辑对象。
      - 表格「截止时间」列（时:分:秒:帧）直接编辑 end_frames[i]，其它段完全不受影响。
      - 视频总长（秒）= 末段截止帧数 / fps（自动）。
      - 校验：截止帧数必须严格递增；若不满足（如前段 ≥ 后段），
        不自动修改任何值，仅标红并禁用「确定」，无法保存。
      - 轨迹进度（cuts）由轨迹预览点击决定，与时间独立。
      - 顶部「分段帧率」= 分段编辑的时间网格（每秒分成多少帧），
        与主界面「输出设置」里的输出视频帧率完全独立、互不影响；
        改分段帧率时帧数不变，仅时分秒帧显示刷新；
        保存时 秒数 = 帧数 ÷ 分段帧率。
    段内仍按真实节奏线性压缩；段与段拼接连续。
    """

    def __init__(self, renderer: Renderer, default_duration: int, fps: int,
                 traj_style: str = _TRAJ_STYLE_GLOBAL, parent=None):
        super().__init__(parent)
        self.setWindowTitle("分段视频设置")
        self.resize(1120, 760)
        self.setModal(False)     # 非 modal：打开后主窗口仍可操作
        self.setWindowFlags(self.windowFlags() | Qt.Tool)   # 不抢主窗口焦点
        self.renderer = renderer
        self.fps = max(1, int(fps))   # 分段帧率（独立设置，非输出帧率）
        # 轨迹配色样式（仅影响本对话框预览，不影响成片渲染）
        self.traj_style = (traj_style if traj_style in
                           [k for k, _ in _TRAJ_STYLES] else _TRAJ_STYLE_GLOBAL)
        # 数据模型：end_frames = 每段截止帧数（唯一编辑对象，各段独立）
        # durations_frames / cut_frames / total_frames 由 end_frames 推导。
        if renderer.segments:
            self.cuts = [float(c) for c in renderer.segments[0]]
            durs = [max(1, float(d)) for d in renderer.segments[1]]   # 秒（可能是 float）
            # durations(秒) → end_frames（累加）
            self.end_frames = []
            acc = 0
            for d in durs:
                acc += max(1, int(round(d * self.fps)))
                self.end_frames.append(acc)
            # 「清除全部分段」回到整段时沿用当前总长，而不是主界面里过期的时长
            self._default_frames = max(1, acc)
        else:
            self.cuts = []
            self._default_frames = max(1, int(round(default_duration * self.fps)))
            self.end_frames = [self._default_frames]
        # 派生量
        self.durations_frames = []
        self.cut_frames = []
        self.total_frames = 0
        self._recompute()

        # 动态瓦片地图状态（_build_map_layer 初始化）
        self._map_tiles = {}              # {(z, tx, ty): QGraphicsPixmapItem}
        self._show_point_times = False     # 按住 Shift 时显示各点打点时间
        self._map_base_z = None           # 基准 zoom（按轨迹包围盒选）
        self._map_zoom_current = None     # 当前已渲染的 zoom
        self._map_gcj_offset = (0.0, 0.0) # GCJ-WGS 偏移（近似常数）
        # 滚轮/平移后延迟刷新瓦片（防抖）
        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.timeout.connect(self._refresh_map_tiles)

        lay = QVBoxLayout(self)
        tip = QLabel("滚轮缩放 · 方向键（↑↓←→）平移 · 左键点击轨迹添加分割点 · 右键删除\n"
                     "不添加分割点 = 整段：只填一段的「截止时间」，即整段视频时长\n"
                     "按住 Shift 显示各点打点时间（放大到足够倍数才会显示）\n"
                     "「截止时间」逐段独立填写（时:分:秒:帧），互不影响；"
                     "若前段截止时间 ≥ 后段，将标红并禁止保存")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        # 顶部：分段帧率设置 + 视频总长
        row_top = QHBoxLayout()
        row_top.addWidget(QLabel("分段帧率"))
        self.spin_fps = QSpinBox()
        self.spin_fps.setRange(1, 120)
        self.spin_fps.setValue(self.fps)
        self.spin_fps.setSuffix(" fps")
        self.spin_fps.setToolTip(
            "分段编辑的时间网格：每秒分成多少帧\n"
            "与主界面「输出设置」的输出视频帧率相互独立，互不影响")
        self.spin_fps.valueChanged.connect(self._on_fps_changed)
        row_top.addWidget(self.spin_fps)
        row_top.addSpacing(24)
        # 轨迹配色（仅预览显示；颜色随播放进度变化，便于分辨贴合的前后两段）
        row_top.addWidget(QLabel("轨迹配色"))
        self.combo_traj_style = QComboBox()
        for key, label in _TRAJ_STYLES:
            self.combo_traj_style.addItem(label, key)
        _tsi = self.combo_traj_style.findData(self.traj_style)
        self.combo_traj_style.setCurrentIndex(_tsi if _tsi >= 0 else 0)
        self.combo_traj_style.setToolTip(
            "轨迹预览的着色方式（只影响本对话框显示，不影响成片）\n"
            "颜色随播放进度变化：贴合的两段轨迹会呈现不同颜色")
        self.combo_traj_style.currentIndexChanged.connect(self._on_traj_style_changed)
        row_top.addWidget(self.combo_traj_style)
        self.legend = _TrajLegend(self.traj_style)
        self.legend.setToolTip("左端 = 起点 · 右端 = 终点")
        row_top.addWidget(self.legend)
        row_top.addSpacing(30)
        self.lbl_total_top = QLabel()
        self.lbl_total_top.setStyleSheet("font-weight: bold;")
        row_top.addWidget(self.lbl_total_top)
        row_top.addStretch()
        lay.addLayout(row_top)

        # 轨迹预览
        self.scene = QGraphicsScene()
        self.view = SegmentView(self.scene, self)
        self.view.setRenderHint(QPainter.Antialiasing)
        self.view.setBackgroundBrush(QBrush(QColor(0x10, 0x10, 0x18)))
        self.view.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        lay.addWidget(self.view, 1)

        # 段表格（5 列：段 / 轨迹进度 / 对应墙钟时间 / 视频时间范围 / 截止时间）
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["段", "轨迹进度", "对应墙钟时间", "视频时间范围", "截止时间 (时:分:秒:帧)"])
        # 列宽策略：
        #   列 0「段」—— ResizeToContents，让段号（1、2…）自然窄
        #   列 1-3   —— Stretch（均分剩余空间）
        #   列 4「截止时间」—— StickyNarrow + 手动设最小宽，尽量宽
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setColumnWidth(4, 240)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        lay.addWidget(self.table, 1)

        # 校验提示（默认隐藏，非法时显示）
        self.lbl_warn = QLabel()
        self.lbl_warn.setStyleSheet("color: #ff7070; font-weight: bold;")
        self.lbl_warn.hide()
        lay.addWidget(self.lbl_warn)

        # 底部
        row2 = QHBoxLayout()
        btn_clear = QPushButton("清除全部分段")
        btn_clear.clicked.connect(self._clear_all)
        row2.addWidget(btn_clear)
        row2.addStretch()
        self.lbl_total = QLabel()
        row2.addWidget(self.lbl_total)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._btn_ok = bb.button(QDialogButtonBox.Ok)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        row2.addWidget(bb)
        lay.addLayout(row2)

        self._build_scene()
        self._refresh_table()

    # ── 帧 ↔ 时:分:秒:帧 转换 ──

    def _frames_to_hmsf(self, frames: int):
        """帧数 → (h, m, s, f)。"""
        total_s, f = divmod(max(0, int(frames)), self.fps)
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        return h, m, s, f

    def _fmt_hmsf(self, frames: int) -> str:
        h, m, s, f = self._frames_to_hmsf(frames)
        return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"

    def _recompute(self):
        """由 end_frames 推算 durations_frames / cut_frames / total_frames（派生量）。"""
        prev = 0
        self.durations_frames = []
        for t in self.end_frames:
            self.durations_frames.append(max(1, t - prev))
            prev = t
        self.cut_frames = list(self.end_frames[:-1])
        self.total_frames = self.end_frames[-1] if self.end_frames else 0

    def _validate(self):
        """校验 end_frames 严格递增；返回 (ok, [非法行号...])。不修改任何值。"""
        bad = []
        for i, t in enumerate(self.end_frames):
            if t < 1 or (i > 0 and t <= self.end_frames[i - 1]):
                bad.append(i)
        return (not bad, bad)

    def _apply_validation(self):
        """根据校验结果刷新：标红非法行 + 提示 + 禁用确定。"""
        ok, bad = self._validate()
        bad_set = set(bad)
        for i in range(self.table.rowCount()):
            w = self.table.cellWidget(i, 4)
            if w is not None:
                w.setStyleSheet(
                    "QSpinBox { border: 2px solid #ff5050; }"
                    if i in bad_set else "")
        if ok:
            self.lbl_warn.hide()
        else:
            rows = "、".join(f"第 {i + 1} 段" for i in bad)
            self.lbl_warn.setText(
                f"⚠ {rows} 的截止时间无效：必须大于 0 且严格大于前一段，否则无法保存")
            self.lbl_warn.show()
        if self._btn_ok is not None:
            self._btn_ok.setEnabled(ok)

    def _on_fps_changed(self, val: int):
        """帧率变化：帧数不变，仅刷新所有 时:分:秒:帧 显示与帧范围。"""
        self.fps = max(1, int(val))
        for i in range(self.table.rowCount()):
            w = self.table.cellWidget(i, 4)
            if isinstance(w, TimeFrameEdit):
                w.set_fps(self.fps)
        # 帧数不变 → 时分秒帧显示刷新；时间范围列也需刷新（秒数 = 帧数/fps 变了）
        self._refresh_time_cols()
        self._update_total()

    def _on_traj_style_changed(self, _idx=None):
        """切换轨迹配色样式：只刷新预览与图例，不改变任何分段数据。"""
        key = self.combo_traj_style.currentData() or _TRAJ_STYLE_GLOBAL
        self.traj_style = key
        if getattr(self, "legend", None) is not None:
            self.legend.set_style(key)
        if getattr(self, "_traj_item", None) is not None:
            self._traj_item.set_style(key)

    def accept(self):
        """保存前最终校验：非法时阻止关闭（双保险，正常已被禁用确定）。"""
        ok, bad = self._validate()
        if not ok:
            QMessageBox.warning(
                self, "无法保存",
                "存在无效的截止时间（必须大于 0 且严格递增）。\n"
                "请修正标红的段后再保存。")
            return
        super().accept()

    # ── 预览场景 ──

    def _build_scene(self):
        r = self.renderer
        self.scene.setSceneRect(0, 0, r.width, r.height)
        # 轨迹：按播放进度渐变着色（同一屏幕位置的前后两段颜色不同，便于分辨）
        self._traj_item = GradientTrajectoryItem(
            r.base_projected, _traj_ratios(r), self.traj_style, self.cuts)
        self.scene.addItem(self._traj_item)
        # 起终点
        self._end_items = []
        if len(r.base_projected) >= 2:
            for (px, py), color in [(r.base_projected[0], r.start_color),
                                     (r.base_projected[-1], r.end_color)]:
                it = QGraphicsEllipseItem(px - 10, py - 10, 20, 20)
                it.setTransformOriginPoint(px, py)
                it.setBrush(QBrush(QColor(*color)))
                it.setPen(QPen(QColor(255, 255, 255, 220), 2))
                self.scene.addItem(it)
                self._end_items.append(it)
        self._cut_items = []
        self._rebuild_cut_items()
        # fitInView 必须先于 _build_map_layer：瓦片选取依赖正确的视图缩放与可见区域
        self.view.fitInView(self.scene.sceneRect().adjusted(-40, -40, 40, 40),
                            Qt.KeepAspectRatio)
        self._update_marker_scale()
        self._build_map_layer()          # 底图（z=-1，随视图缩放平移）
        # 打点时间标注层（按住 Shift 才画，放大不足时自动不画）
        self._point_time_overlay = _PointTimeOverlay(self)
        self.scene.addItem(self._point_time_overlay)

    def set_point_times_visible(self, on: bool):
        """按住 Shift 显示 / 松开隐藏各点打点时间。"""
        on = bool(on)
        if on == self._show_point_times:
            return
        self._show_point_times = on
        self.view.viewport().update()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.set_point_times_visible(True)
            ev.accept()
            return
        super().keyPressEvent(ev)

    def keyReleaseEvent(self, ev):
        if ev.key() == Qt.Key_Shift and not ev.isAutoRepeat():
            self.set_point_times_visible(False)
            ev.accept()
            return
        super().keyReleaseEvent(ev)

    def _update_marker_scale(self):
        """视图缩放时反向补偿标记（分割点/起终点），保持屏幕尺寸不变。"""
        m = self.view.transform().m11()
        inv = 1.0 / m if m > 0 else 1.0
        for it in self._cut_items + getattr(self, "_end_items", []):
            it.setScale(inv)

    def _build_map_layer(self):
        """初始化动态瓦片地图：算基准 zoom + GCJ 偏移，再调 _refresh_map_tiles 渲染。

        视图缩放超过 2 倍自动切到更高 zoom 瓦片（地名更详细），
        平移到新区域自动取该区域瓦片。瓦片是独立 QGraphicsPixmapItem，
        scene→WGS→GCJ→瓦片坐标变换，局部区域内 GCJ 偏移近似常数。
        """
        r = self.renderer
        pts = r.points
        if not pts:
            return
        lons = [p[0] for p in pts]
        lats = [p[1] for p in pts]
        lon_min, lon_max = min(lons), max(lons)
        lat_min, lat_max = min(lats), max(lats)

        # GCJ-02 包围盒（用于选基准 zoom）
        glons, glats = [], []
        for lo, la in ((lon_min, lat_min), (lon_min, lat_max),
                       (lon_max, lat_min), (lon_max, lat_max)):
            glo, gla = _wgs84_to_gcj02(lo, la)
            glons.append(glo)
            glats.append(gla)
        glon0, glon1 = min(glons), max(glons)

        # 基准 zoom：合成图宽度目标 ~2048px
        span_lon = max(1e-6, glon1 - glon0)
        z = int(math.log2(2048.0 * 360.0 / (256.0 * span_lon)))
        self._map_base_z = max(3, min(17, z))

        # GCJ↔WGS 偏移（局部常数近似）：取包围盒中心的偏移
        c_lon = (lon_min + lon_max) / 2
        c_lat = (lat_min + lat_max) / 2
        g_lon, g_lat = _wgs84_to_gcj02(c_lon, c_lat)
        self._map_gcj_offset = (g_lon - c_lon, g_lat - c_lat)

        # 首次渲染（按当前视图缩放选 z_target）
        self._refresh_map_tiles()

    def _refresh_map_tiles(self):
        """按当前视图缩放 + 可见区域，刷新瓦片图层。

        - 视图缩放 m，z_target = base_z + max(0, floor(log2(m)))，夹到 [base_z, 18]
        - 算可见 scene rect → WGS bbox → GCJ bbox → 该 z 的瓦片范围
        - 取瓦片、定位、入 scene；删掉旧 zoom 的瓦片
        """
        if self._map_base_z is None or self.renderer is None:
            return
        m = self.view.transform().m11()
        if m <= 0:
            return
        # 目标 zoom：每放大 2 倍提升 1 级，不放大时维持基准
        z_target = self._map_base_z + max(0, int(math.floor(math.log2(max(m, 1e-6)))))
        z_target = max(self._map_base_z, min(18, z_target))

        # 可见 scene rect → WGS bbox → GCJ bbox
        vis_poly = self.view.mapToScene(self.view.viewport().rect())
        vis = vis_poly.boundingRect()
        inv = getattr(self.renderer._project, "inverse", None)
        if inv is None:
            return
        corners = [(vis.left(), vis.top()), (vis.right(), vis.top()),
                   (vis.left(), vis.bottom()), (vis.right(), vis.bottom())]
        wgs_pts = [inv(x, y) for x, y in corners]
        w_lons = [p[0] for p in wgs_pts]
        w_lats = [p[1] for p in wgs_pts]
        # 可见 WGS bbox → GCJ bbox
        glons, glats = [], []
        for lo, la in ((min(w_lons), min(w_lats)), (min(w_lons), max(w_lats)),
                       (max(w_lons), min(w_lats)), (max(w_lons), max(w_lats))):
            glo, gla = _wgs84_to_gcj02(lo, la)
            glons.append(glo)
            glats.append(gla)
        glon0, glon1 = min(glons), max(glons)
        glat0, glat1 = min(glats), max(glats)

        # 该 z 下覆盖可见 GCJ bbox 的瓦片范围
        def _tile_range(zz):
            tx_a, ty_a = _lonlat_to_webmerc_px(glon0, glat1, zz)
            tx_b, ty_b = _lonlat_to_webmerc_px(glon1, glat0, zz)
            return (int(tx_a // 256), int(tx_b // 256),
                    int(ty_a // 256), int(ty_b // 256))

        tx0, tx1, ty0, ty1 = _tile_range(z_target)
        # 瓦片预算保护：可见范围超出画布很多时（如长窄轨迹默认全览），
        # 逐级降低 zoom 直到瓦片数在预算内；直接放弃会导致底图整块消失
        while (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 64 and z_target > 3:
            z_target -= 1
            tx0, tx1, ty0, ty1 = _tile_range(z_target)
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 64:
            return

        # 清掉旧 zoom 的瓦片
        for key, it in list(self._map_tiles.items()):
            if key[0] != z_target:
                self.scene.removeItem(it)
                del self._map_tiles[key]
        self._map_zoom_current = z_target

        off_lon, off_lat = self._map_gcj_offset
        r = self.renderer
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                key = (z_target, tx, ty)
                if key in self._map_tiles:
                    continue   # 已渲染
                t = _fetch_tile(z_target, tx, ty)
                if t is None:
                    continue
                pix = QPixmap()
                # 瓦片 RGBA → QPixmap（保留半透明边缘，便于无背景融合）
                buf = BytesIO()
                t.save(buf, format="PNG")
                pix.loadFromData(buf.getvalue(), "PNG")
                # 瓦片 GCJ 经纬度四角 → 减偏移得 WGS → project 得 scene 坐标
                gcj_lon_l, gcj_lat_t = _webmerc_px_to_lonlat(tx * 256, ty * 256, z_target)
                gcj_lon_r, gcj_lat_b = _webmerc_px_to_lonlat((tx + 1) * 256, (ty + 1) * 256, z_target)
                w_lon_l = gcj_lon_l - off_lon
                w_lon_r = gcj_lon_r - off_lon
                w_lat_t = gcj_lat_t - off_lat
                w_lat_b = gcj_lat_b - off_lat
                sx0, sy0 = r._project(w_lon_l, w_lat_t)
                sx1, sy1 = r._project(w_lon_r, w_lat_b)
                item = QGraphicsPixmapItem(pix)
                item.setPos(sx0, sy0)
                # 非均匀缩放：墨卡托瓦片横向跨 Δlon、纵向只跨 Δlon·cos(lat)，
                # 而场景投影是线性度数（横纵同比例）。必须横纵各自缩放到投影后
                # 矩形，否则瓦片纵向被拉高 1/cos(lat)≈1.2 倍，相邻瓦片对不齐
                tr = QTransform()
                tr.scale(max(sx1 - sx0, 1e-6) / 256.0,
                         max(sy1 - sy0, 1e-6) / 256.0)
                item.setTransform(tr)
                item.setZValue(-1)
                self.scene.addItem(item)
                self._map_tiles[key] = item

    def _rebuild_cut_items(self):
        for it in self._cut_items:
            self.scene.removeItem(it)
        self._cut_items = []
        n = len(self.renderer.base_projected)
        for i, c in enumerate(self.cuts):
            idx = max(0, min(n - 1, round(c * (n - 1))))
            x, y = self.renderer.base_projected[idx]
            self._cut_items.append(CutPointItem(c, i + 1, x, y, self))
            self.scene.addItem(self._cut_items[-1])
        # 「每段独立渐变」样式依赖分段边界，分段变化时同步给轨迹
        if getattr(self, "_traj_item", None) is not None:
            self._traj_item.set_cuts(self.cuts)
        self._update_marker_scale()

    # ── 分割点编辑 ──

    def try_add_cut_at(self, scene_pos) -> bool:
        r = self.renderer
        n = len(r.base_projected)
        if n < 2:
            return False
        # 距离阈值：屏幕 60px 折算为场景坐标
        m = self.view.transform().m11()
        thr = (60.0 / m if m > 0 else 60.0) ** 2
        best, bd = -1, float("inf")
        for i, (x, y) in enumerate(r.base_projected):
            d2 = (x - scene_pos.x()) ** 2 + (y - scene_pos.y()) ** 2
            if d2 < bd:
                bd, best = d2, i
        if best < 0 or bd > thr:
            return False
        c = best / (n - 1)
        if not (0.005 < c < 0.995):
            return False
        # 只要求不落在同一个整数轨迹点上（相邻点也可各设一个分割点）
        if any(round(e * (n - 1)) == best for e in self.cuts):
            return False
        # 插入新 cut：原段时间范围拆为两半（新段截止 = 原区间中点），总长不变
        import bisect
        pos = bisect.bisect(self.cuts, c)
        self.cuts.insert(pos, c)
        prev_end = self.end_frames[pos - 1] if pos > 0 else 0
        this_end = self.end_frames[pos] if pos < len(self.end_frames) else self._default_frames
        mid = max(prev_end + 1, (prev_end + this_end) // 2)
        self.end_frames.insert(pos, mid)   # 原段截止=mid，新段截止=原截止
        self._recompute()
        self._rebuild_cut_items()
        self._refresh_table()
        return True

    def try_remove_cut_at(self, scene_pos) -> bool:
        """右键：删除 scene_pos 附近（视图 25px 内）的分割点。"""
        m = self.view.transform().m11()
        thr = (25.0 / m if m > 0 else 25.0) ** 2
        for it in self._cut_items:
            d2 = (it._cx - scene_pos.x()) ** 2 + (it._cy - scene_pos.y()) ** 2
            if d2 <= thr:
                self.remove_cut(it._cut)
                return True
        return False

    def remove_cut(self, cut: float):
        """删除一个 cut：合并相邻两段，合并后截止 = 后一段的截止，总长不变。"""
        if cut in self.cuts:
            pos = self.cuts.index(cut)
            self.cuts.pop(pos)
            # 合并段 pos 与 pos+1：删除前段的截止（保留后段截止）
            if pos < len(self.end_frames) - 1:
                del self.end_frames[pos]
            self._recompute()
            self._rebuild_cut_items()
            self._refresh_table()

    def _clear_all(self):
        self.cuts = []
        self.end_frames = [self._default_frames]
        self._recompute()
        self._rebuild_cut_items()
        self._refresh_table()

    # ── 段表格 ──

    def _fmt_time(self, ratio: float) -> str:
        # ratio = 点索引归一化（与 cuts 一致），反查该点的真实墙钟时间
        # 这样表格显示的时间与轨迹该位置的真实时间一致，与视频渲染口径相同
        n = len(self.renderer.points)
        idx = max(0, min(n - 1, int(round(ratio * (n - 1)))))
        s = self.renderer.cum_time[idx]
        h, rem = divmod(int(s), 3600)
        m, sec = divmod(rem, 60)
        return f"{h:d}:{m:02d}:{sec:02d}"

    def _refresh_table(self):
        bounds = [0.0] + self.cuts + [1.0]
        nseg = len(bounds) - 1

        self.table.setRowCount(nseg)
        for i in range(nseg):
            a, b = bounds[i], bounds[i + 1]
            # 段视频帧边界（cut_frames 已由 durations_frames 推导）
            f_start = self.cut_frames[i - 1] if i > 0 else 0
            f_end = self.cut_frames[i] if i < len(self.cut_frames) else self.total_frames

            it = QTableWidgetItem(f"第 {i + 1} 段")
            it.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(i, 0, it)
            it = QTableWidgetItem(f"{a*100:.1f}% → {b*100:.1f}%")
            it.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(i, 1, it)
            it = QTableWidgetItem(f"{self._fmt_time(a)} → {self._fmt_time(b)}")
            it.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(i, 2, it)
            it = QTableWidgetItem(f"{self._fmt_hmsf(f_start)} → {self._fmt_hmsf(f_end)}")
            it.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(i, 3, it)
            # 截止时间 时:分:秒:帧 编辑器：直接编辑 end_frames[i]，各段独立
            edit = TimeFrameEdit()
            edit.set_fps(self.fps)
            edit.set_total_frames(self.end_frames[i])
            edit.setToolTip("该段在视频中截止的时:分:秒:帧；必须大于前一段，否则无法保存")
            edit.valueChanged.connect(lambda v, idx=i: self._on_end_time_changed(idx, v))
            self.table.setCellWidget(i, 4, edit)
        self._update_total()
        self._apply_validation()

    def _on_end_time_changed(self, idx: int, val: int):
        """段idx截止帧数变化：只改 end_frames[idx]，其它段不受影响；校验并联动 UI。"""
        if 0 <= idx < len(self.end_frames):
            self.end_frames[idx] = int(val)
        self._recompute()
        # 只刷新时间范围/总长/校验，不重建输入框（避免打断继续输入）
        self._refresh_time_cols()
        self._apply_validation()

    def _refresh_time_cols(self):
        """只更新「视频时间范围」只读列与总长标签（不动输入框）。"""
        for i in range(self.table.rowCount()):
            f_start = self.cut_frames[i - 1] if i > 0 else 0
            f_end = self.cut_frames[i] if i < len(self.cut_frames) else self.total_frames
            it = self.table.item(i, 3)
            if it is not None:
                it.setText(f"{self._fmt_hmsf(f_start)} → {self._fmt_hmsf(f_end)}")
        self._update_total()

    def _update_total(self):
        nseg = len(self.cuts) + 1
        total_s = self.total_frames / self.fps
        self.lbl_total.setText(
            f"共 {nseg} 段 · 视频总长 {self._fmt_hmsf(self.total_frames)}（{total_s:.2f} s）")
        self.lbl_total_top.setText(
            f"视频总长： {self._fmt_hmsf(self.total_frames)}（= 末段截止时间，{total_s:.2f} s）")

    def result_segments(self):
        """返回 (cuts, durations) 供 Renderer 使用。
        durations 单位为秒（float），renderer 端 round(dur * fps_out) 还原输出帧数。
        cuts 为空 = 未加分割点：durations 只有一段，即整段视频时长。
        换算基准 = 当前「分段帧率」（self.fps）：秒数 = 帧数 ÷ 分段帧率，
        与主界面输出帧率无关。
        """
        durations = []
        prev = 0
        for t in self.end_frames:
            durations.append(max(1, t - prev) / self.fps)
            prev = t
        return (list(self.cuts), durations)


# ─────────────────────── 主窗口 ───────────────────────

class MainWindow(QMainWindow):
    def __init__(self, initial_canvas=None):
        super().__init__()
        self.setWindowTitle("运动轨迹可视化 & 视频生成")
        self.resize(1320, 780)

        self.renderer: Renderer | None = None
        self.current_kml_path: Path | None = None
        # 当前工程文件路径（None = 未保存的新工程）
        self.current_project_path: Path | None = None
        # 子轨迹：只导出选中片段（每个工程目前一段，数据结构留多段冗余）
        self._sub_mode: bool = False          # True = 画布正在编辑子轨迹
        self._sub_range: tuple[int, int] | None = None   # 选中片段（点下标，含两端）
        self._sub_layout: dict | None = None  # 子轨迹自己的仪表盘布局
        self._full_layout: dict | None = None # 编辑子轨迹期间暂存的完整轨迹布局
        self._sub_tracks: list[dict] = []     # 工程里保存的子轨迹条目
        # 工程是否有未保存的改动（拖拽/改参数/改节点/改分段等置 True）
        self._project_dirty: bool = False
        # 分段帧率（分段编辑的时间网格，每秒多少帧；与输出视频帧率独立）
        self._seg_fps: int = 30
        # 分段对话框的轨迹配色样式（仅预览用，随工程保存）
        self._seg_traj_style: str = _TRAJ_STYLE_GLOBAL
        # 加载工程期间置 True：抑制 _sync/_mark_dirty 把"恢复布局"误判为用户改动
        self._loading: bool = False
        # 撤销栈（Ctrl+Z）：只记录仪表盘样式/布局的状态快照，不涉及轨迹数据
        self._undo_stack: list[dict] = []
        self._undo_base: dict | None = None
        self._undo_time: float = 0.0
        self._undo_limit: int = 80
        # 改动后防抖写共享样式：短视频仪表盘随后读取即同步同一套配置
        self._style_sync_timer = QTimer(self)
        self._style_sync_timer.setSingleShot(True)
        self._style_sync_timer.timeout.connect(self._sync_shared_style)
        self.trajectory_item: DraggablePathItem | None = None
        self.panel_item: DataPanelItem | None = None
        self.map_item: MapPanelItem | None = None
        self.gauge_item: SlopeGaugeItem | None = None
        self.elev_item: ElevProfileItem | None = None
        self.time_bar_item: TimeElevBarItem | None = None
        self.ring_item: ProgressRingItem | None = None
        self.heart_item: HeartCardItem | None = None
        self.worker: RenderWorker | None = None
        self.parts_worker: PartsExportWorker | None = None

        # 全局设置（仅窗口级状态：最近工程列表 / 视频输出目录 / 默认画布 / 上次工程路径）
        self.settings = load_global_settings()
        # 新建工程的默认画布尺寸（启动时选中的画幅优先于上次会话）
        cs = initial_canvas or self.settings.get("default_canvas") or [1920, 1080]
        try:
            self._cw, self._ch = int(cs[0]), int(cs[1])
        except (TypeError, ValueError, IndexError):
            self._cw, self._ch = 1920, 1080
        # 竖屏画幅：窗口也偏高一些，画布预览更大（仅启动时决定，切换画幅不改窗口）
        if self._ch > self._cw:
            scr = QApplication.primaryScreen()
            avail_h = (scr.availableGeometry().height()
                       if scr is not None else 1080)
            self.resize(1000, max(820, min(1200, int(avail_h * 0.9))))
        # 上次保存视频的目录（跨工程共享；保存对话框起始位置；None = 桌面）
        self._last_save_dir = self.settings.get("last_save_dir") or None

        self.scene = QGraphicsScene(self)
        self.scene.setSceneRect(0, 0, self._cw, self._ch)
        self.view = CanvasView(self.scene)
        self.setCentralWidget(self.view)

        self._build_toolbar()
        self._build_dock()
        self.statusBar().showMessage("就绪 — 请新建工程或打开已有工程")
        self._update_title()

    # ── 工具栏 ──

    def _build_toolbar(self):
        tb = self.addToolBar("主工具栏")
        tb.setMovable(False)

        # ── 工程操作组 ──
        act_new = tb.addAction("📄 新建工程")
        act_new.triggered.connect(self.on_new_project)

        act_open = tb.addAction("📂 打开工程")
        act_open.triggered.connect(self.on_open_project)

        act_save = tb.addAction("💾 保存")
        act_save.setShortcut("Ctrl+S")          # Ctrl+S 快速保存当前工程
        act_save.setToolTip("保存当前工程（Ctrl+S）")
        act_save.triggered.connect(self.on_save_project)

        act_save_as = tb.addAction("💾 另存为…")
        act_save_as.triggered.connect(self.on_save_project_as)

        # 最近工程下拉（QToolButton + QMenu）
        self.btn_recent = QToolButton()
        self.btn_recent.setText("🕐 最近 ▾")
        self.btn_recent.setPopupMode(QToolButton.InstantPopup)
        self._recent_menu = QMenu(self.btn_recent)
        self.btn_recent.setMenu(self._recent_menu)
        self.btn_recent.clicked.connect(self._rebuild_recent_menu)
        tb.addWidget(self.btn_recent)
        self._rebuild_recent_menu()

        tb.addSeparator()

        act_reset = tb.addAction("↺ 重置布局")
        act_reset.triggered.connect(self.on_reset_layout)

        act_undo = tb.addAction("↶ 撤销")
        act_undo.setToolTip("撤销上一次仪表盘样式/布局改动（Ctrl+Z）")
        act_undo.triggered.connect(self.on_undo)
        # Ctrl+Z 用应用级快捷键：外观配置窗口是独立窗口，聚焦在那里也要能撤销
        self._undo_shortcut = QShortcut(QKeySequence("Ctrl+Z"), self)
        self._undo_shortcut.setContext(Qt.ApplicationShortcut)
        self._undo_shortcut.activated.connect(self.on_undo)

        tb.addSeparator()

        self.btn_render = QPushButton("🎬 生成视频")
        self.btn_render.setEnabled(False)
        self.btn_render.setStyleSheet(
            "QPushButton{background:#2d7ef7;color:#fff;padding:6px 14px;border-radius:6px;font-weight:bold;}"
            "QPushButton:hover{background:#1a6ae5;}"
            "QPushButton:disabled{background:#555;color:#888;}"
        )
        self.btn_render.clicked.connect(self.on_render)
        tb.addWidget(self.btn_render)

    def _rebuild_recent_menu(self):
        """根据全局 settings 的 recent_projects 重建最近工程下拉菜单。"""
        self._recent_menu.clear()
        recents = self.settings.get("recent_projects") or []
        # 过滤已被移动/删除的工程，避免菜单里点了没反应
        alive = [p for p in recents if Path(p).exists()]
        if len(alive) != len(recents):
            self.settings["recent_projects"] = alive
            save_global_settings(self.settings)
        if not alive:
            self._recent_menu.addAction("（无最近工程）").setEnabled(False)
            return
        for p in alive[:10]:
            fp = Path(p)
            act = self._recent_menu.addAction(fp.name)
            act.setToolTip(p)
            act.triggered.connect(lambda _=False, path=fp: self._open_recent(Path(path)))

    def _update_title(self):
        """窗口标题 = 工程名（或未命名）+ dirty 标记 *。"""
        if self.current_project_path is not None:
            name = self.current_project_path.name
        else:
            name = "未命名工程"
        dirty = " *" if self._project_dirty else ""
        self.setWindowTitle(f"{name}{dirty} — 运动轨迹可视化 & 视频生成")

    def _mark_dirty(self):
        """标记工程有未保存改动并刷新标题。加载期间不触发。"""
        if self._loading:
            return
        self._note_visual_change()
        # 共享外观同步：停手 0.8 秒后写入，小仪表盘下次读取即同步
        self._style_sync_timer.start(800)
        if not self._project_dirty:
            self._project_dirty = True
            self._update_title()

    # ── 撤销（Ctrl+Z）──
    # 记录的是「仪表盘外观 + 布局」快照：样式配置项、各组件位置/尺寸/缩放、
    # 数据项与关键节点。轨迹数据、分段、画布尺寸不参与。

    _UNDO_LAYOUT_KEYS = (
        "panel_pos", "panel_scale", "trajectory_offset", "trajectory_scale",
        "map_pos", "map_scale", "map_size",
        "slope_gauge_pos", "slope_gauge_size",
        "elev_profile_pos", "elev_profile_w", "elev_profile_h",
        "time_elev_bar_pos", "time_elev_bar_w", "time_elev_bar_h",
        "progress_ring_pos", "progress_ring_size",
        "hr_card_pos", "hr_card_w", "hr_card_h",
    )
    _UNDO_COALESCE_S = 0.7     # 连续拖动/输入合并成一步的时间窗（秒）

    def _visual_state(self) -> dict:
        """当前仪表盘外观与布局的浅拷贝快照（可直接比较、可直接回写）。"""
        r = self.renderer
        if r is None:
            return {}
        snap: dict = {}
        for attr in list(HS.STYLE_KEYS) + list(self._UNDO_LAYOUT_KEYS):
            if not hasattr(r, attr):
                continue
            v = getattr(r, attr)
            snap[attr] = list(v) if isinstance(v, (list, tuple)) else v
        snap["panel_fields"] = list(getattr(r, "panel_fields", []) or [])
        snap["key_nodes"] = [tuple(n) for n in (getattr(r, "key_nodes", None) or [])]
        return snap

    def _note_visual_change(self) -> None:
        """任何可能改动仪表盘的路径都会走到这里：把上一状态压入撤销栈。

        连续拖动（每帧都会 _sync）按时间窗合并，避免一步拖拽塞满整个栈。
        """
        if self._loading or self.renderer is None:
            return
        snap = self._visual_state()
        if not snap:
            return
        if self._undo_base is None:
            self._undo_base = snap
            return
        if snap == self._undo_base:
            return
        now = time.monotonic()
        if (self._undo_stack and now - self._undo_time < self._UNDO_COALESCE_S):
            self._undo_base = snap          # 并入上一步
            self._undo_time = now
            return
        self._undo_stack.append(self._undo_base)
        if len(self._undo_stack) > self._undo_limit:
            self._undo_stack.pop(0)
        self._undo_base = snap
        self._undo_time = now

    def _reset_undo_baseline(self) -> None:
        """载入工程/重置布局后调用：清空历史，以当前状态作为撤销起点。"""
        self._undo_stack.clear()
        self._undo_base = self._visual_state() or None
        self._undo_time = 0.0

    def on_undo(self):
        """Ctrl+Z：回退到上一次仪表盘样式/布局状态。"""
        if self.renderer is None:
            return
        if not self._undo_stack:
            self.statusBar().showMessage("没有可撤销的操作", 2000)
            return
        snap = self._undo_stack.pop()
        self._apply_visual_state(snap)
        self._undo_base = self._visual_state()
        self._undo_time = 0.0
        self.statusBar().showMessage(
            f"↶ 已撤销（还可撤销 {len(self._undo_stack)} 步）", 2500)

    def _apply_visual_state(self, snap: dict) -> None:
        """把快照写回渲染器并刷新画布预览（不重载 KML、不重置视图）。"""
        r = self.renderer
        if r is None or not snap:
            return
        self._loading = True
        try:
            for attr, val in snap.items():
                if attr == "panel_fields":
                    r.panel_fields = list(val)
                elif attr == "key_nodes":
                    r.key_nodes = normalize_key_nodes(val)
                elif hasattr(r, attr):
                    setattr(r, attr, tuple(val) if isinstance(val, list) else val)
            r.hr_recompute()
            # 显示开关按恢复后的值重建/移除预览项
            for kind, name, cls in (("map", "map_item", MapPanelItem),
                                    ("gauge", "gauge_item", SlopeGaugeItem),
                                    ("elev", "elev_item", ElevProfileItem),
                                    ("timebar", "time_bar_item",
                                     TimeElevBarItem),
                                    ("ring", "ring_item", ProgressRingItem),
                                    ("heart", "heart_item", HeartCardItem)):
                self._ensure_item(kind, name, cls)
            # 位置与缩放
            if self.trajectory_item is not None:
                self.trajectory_item.setPos(*r.trajectory_offset)
                self.trajectory_item.setScale(r.trajectory_scale)
            if self.panel_item is not None:
                self.panel_item.setPos(*r.panel_pos)
                self.panel_item._s = r.panel_scale
                self.panel_item._apply_scale()
            if self.map_item is not None:
                self.map_item.setPos(*r.map_pos)
                self.map_item._s = r.map_scale
                size = r.map_size * r.map_scale
                self.map_item.setRect(0, 0, size, size)
            if self.gauge_item is not None:
                self.gauge_item.setPos(*r.slope_gauge_pos)
            if self.heart_item is not None:
                self.heart_item.invalidate_base_cache()
            self._refresh_style_items()
            self._rebuild_position_preview()
            self._refresh_start_end_dots()
            if self.map_item is not None:
                self.map_item.refresh_preview()
            self.scene.update()
        finally:
            self._loading = False
        self.appearance_dlg.refresh_from_renderer()
        # 只标脏、不再记撤销点（否则回退本身会被当成一次新改动压栈）
        self._style_sync_timer.start(800)
        if not self._project_dirty:
            self._project_dirty = True
            self._update_title()

    def _sync_shared_style(self):
        """把渲染器上的全部外观参数与关键节点写进共享样式文件。

        直接从 renderer 采集（HS.capture_style），不依赖各个设置控件，
        以后新增任何一个外观配置项，两边都自动同步，不会漏掉。
        """
        if self.renderer is None:
            return
        if self._sub_mode:
            return   # 子轨迹布局只存工程文件，不覆盖共享样式/默认仪表盘
        cfg = HS.capture_style(self.renderer)
        if self.current_kml_path:
            cfg["key_nodes_kml"] = self.current_kml_path.name
        HS.merge_style(cfg)
        # 同时更新「上一次长视频仪表盘配置」，新建长视频工程时直接沿用
        HS.save_dashboard_defaults("long", self._collect_project_data())

    # ── 右侧 Dock ──

    def _build_appearance_dialog(self):
        """外观与仪表配置：与短视频仪表盘共用同一个窗口、同一份代码。"""
        self.appearance_dlg = AppearanceDialog(self, self)

    def _open_appearance_dialog(self):
        """打开（或前置）外观设置窗口。"""
        self.appearance_dlg.refresh_from_renderer()
        self.appearance_dlg.show()
        self.appearance_dlg.raise_()
        self.appearance_dlg.activateWindow()

    def _build_dock(self):
        dock = QDockWidget("视频参数", self)
        dock.setAllowedAreas(Qt.RightDockWidgetArea | Qt.LeftDockWidgetArea)

        w = QWidget()
        w.setFixedWidth(272)
        outer = QVBoxLayout(w)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(8)

        # 内容区套滚动条：屏幕矮时内容可滚动，不会被裁掉
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(10)

        # 输出规格（spin 初值从上次会话恢复，首次运行为默认值）
        sg = QGroupBox("输出规格")
        sf = QFormLayout(sg)
        # 画幅预设：16:9 横屏 / 9:16 竖屏，切换时按比例重排仪表盘位置
        self.combo_aspect = QComboBox()
        self.combo_aspect.addItem("16:9 横屏（1920×1080）", "16:9")
        self.combo_aspect.addItem("9:16 竖屏（1080×1920）", "9:16")
        self.combo_aspect.addItem("自定义", "custom")
        self.combo_aspect.setToolTip(
            "视频画幅：16:9 横屏用于常规平台，9:16 竖屏用于抖音/视频号/Reels\n"
            "切换时仪表盘各组件按新旧画布比例重新摆放并夹在画布内，\n"
            "组件尺寸保持不变；手动改宽度/高度会跳到「自定义」")
        self.combo_aspect.currentIndexChanged.connect(self._on_aspect_changed)
        self.spin_width = QSpinBox()
        self.spin_width.setRange(480, 4096)
        self.spin_width.setValue(self._cw)
        self.spin_height = QSpinBox()
        self.spin_height.setRange(270, 2304)
        self.spin_height.setValue(self._ch)
        self.spin_width.valueChanged.connect(lambda v: self._on_size_changed())
        self.spin_height.valueChanged.connect(lambda v: self._on_size_changed())
        sf.addRow("画幅", self.combo_aspect)
        sf.addRow("宽度", self.spin_width)
        sf.addRow("高度", self.spin_height)
        layout.addWidget(sg)
        self._sync_aspect_combo()

        # 外观与仪表配置窗口（与短视频仪表盘共用同一个窗口）
        self._build_appearance_dialog()
        # 数据项显示：与 hud_style 里的定义保持一致
        self.PANEL_FIELDS = tuple(HS.PANEL_FIELD_NAMES)
        # 输出设置（视频时长由「分段设置」决定，这里只留输出相关参数）
        pg = QGroupBox("输出设置")
        pf = QFormLayout(pg)
        self.spin_fps = QSpinBox()
        self.spin_fps.setRange(1, 60); self.spin_fps.setValue(_num(self.settings, "fps", 2))
        self.spin_fps.setSuffix(" fps")
        self.spin_fps.setToolTip(
            "输出视频的帧率：最终渲染视频每秒多少帧\n"
            "与「分段设置」里的分段帧率相互独立，互不影响")
        # 输出倍率（超采样）：画布像素 × 倍率，构图比例不变但文字/线条更清晰
        self.combo_render_scale = QComboBox()
        self.combo_render_scale.addItem("1×（原始尺寸）", 1)
        self.combo_render_scale.addItem("2×（更清晰）", 2)
        self.combo_render_scale.addItem("3×（更清晰）", 3)
        self.combo_render_scale.addItem("4×（最清晰）", 4)
        _rs = int(_num(self.settings, "render_scale", 1) or 1)
        _rsi = self.combo_render_scale.findData(_rs)
        self.combo_render_scale.setCurrentIndex(_rsi if _rsi >= 0 else 0)
        self.combo_render_scale.setToolTip(
            "输出视频的像素密度倍率（超采样）\n"
            "构图与 1× 完全一致，但像素数 ×N²\n"
            "窄画布视频在播放器里被放大时不再发虚，文字/线条更清晰\n"
            "倍率越高渲染越慢、文件越大")
        self.combo_render_scale.currentIndexChanged.connect(self._update_frames_label)
        # 输出实际像素尺寸（画布 × 倍率）：让「清晰度」可见，避免忘记设倍率
        self.lbl_out_size = QLabel()
        self.lbl_out_size.setStyleSheet("color:#8fd0ff; font-weight:bold;")
        self.lbl_frames = QLabel()
        self.spin_fps.valueChanged.connect(self._update_frames_label)
        # 画布尺寸变化时同步刷新「输出尺寸」
        self.spin_width.valueChanged.connect(self._update_frames_label)
        self.spin_height.valueChanged.connect(self._update_frames_label)
        # 生成方式：只有「分段设置」这一种入口；不加分割点 = 整段
        self.btn_segments = QPushButton("✂️ 分段设置…")
        self.btn_segments.clicked.connect(self._open_segment_dialog)
        self.lbl_seg_status = QLabel("未设置（点「分段设置」填写截止时间）")
        self.lbl_seg_status.setWordWrap(True)
        seg_row = QHBoxLayout()
        seg_row.addWidget(self.btn_segments)
        seg_row.addWidget(self.lbl_seg_status, 1)
        _seg_w = QWidget(); _seg_w.setLayout(seg_row)
        # 预览模式：只渲染前 60 秒，快速出片检查效果
        self.chk_preview = QCheckBox("预览模式（只生成前 60 秒）")
        self.chk_preview.setToolTip(
            "勾选后只渲染整条时间线的前 60 秒，用于快速预览效果\n"
            "输出文件完整可播放，时长最长 60 秒；取消勾选则按分段时长完整渲染")
        self.chk_preview.toggled.connect(self._update_frames_label)
        self._update_frames_label()
        pf.addRow("生成方式", _seg_w)
        pf.addRow("帧率", self.spin_fps)
        pf.addRow("", self.chk_preview)
        pf.addRow("输出倍率", self.combo_render_scale)
        pf.addRow("输出尺寸", self.lbl_out_size)
        pf.addRow("", self.lbl_frames)
        # 分件导出：当前显示的每个组件各出一个透明 MOV，放进时间戳文件夹
        self.btn_export_parts = QPushButton("🧩 分件导出（各组件单独视频）")
        self.btn_export_parts.setToolTip(
            "把当前显示出来的轨迹、地图、数据面板、坡度仪、海拔图、进度环、心率卡\n"
            "各自裁成一个透明 MOV（尺寸 = 组件在画布上的实际占位 × 输出倍率），\n"
            "全部放进所选目录下新建的 dashboard_时间戳 文件夹")
        self.btn_export_parts.clicked.connect(self.on_export_parts)
        pf.addRow("", self.btn_export_parts)
        layout.addWidget(pg)

        # 子轨迹：只导出选中的轨迹片段（地图/海拔图/统计都只覆盖该段）
        subg = QGroupBox("子轨迹（只导出选中片段）")
        subl = QVBoxLayout(subg)
        self.btn_sub_pick = QPushButton("✂️ 子轨迹选区…")
        self.btn_sub_pick.setToolTip(
            "在地图上点出起点/终点，只为这一段轨迹生成视频\n"
            "总览地图、主地图、海拔图、里程爬升等只显示该段")
        self.btn_sub_pick.clicked.connect(self._choose_sub_track)
        self.lbl_sub_status = QLabel("未选择子轨迹")
        self.lbl_sub_status.setWordWrap(True)
        self.btn_sub_edit = QPushButton("编辑子轨迹布局")
        self.btn_sub_edit.setCheckable(True)
        self.btn_sub_edit.setEnabled(False)
        self.btn_sub_edit.setToolTip(
            "子轨迹有自己的仪表盘布局：切换后调整的样式/位置只影响子轨迹，\n"
            "切回完整轨迹布局不受影响")
        self.btn_sub_edit.toggled.connect(self._on_sub_edit_toggled)
        self.btn_sub_clear = QPushButton("清除子轨迹")
        self.btn_sub_clear.setEnabled(False)
        self.btn_sub_clear.clicked.connect(self._clear_sub_track)
        subl.addWidget(self.btn_sub_pick)
        subl.addWidget(self.lbl_sub_status)
        subl.addWidget(self.btn_sub_edit)
        subl.addWidget(self.btn_sub_clear)
        layout.addWidget(subg)

        # 外观与仪表配置入口（与短视频仪表盘共用同一个窗口，非模态）
        self.btn_appearance = QPushButton("🎨 外观与仪表配置…")
        self.btn_appearance.setToolTip(
            "数据项与面板背景、地图导航、轨迹与标注等配置项\n"
            "（非模态窗口，可边调边看画布预览；与短视频仪表盘共用同一份配置）")
        self.btn_appearance.clicked.connect(self._open_appearance_dialog)
        layout.addWidget(self.btn_appearance)

        layout.addStretch()
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        # 进度 + 终止按钮（固定在底部，不随内容滚动）
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        outer.addWidget(self.progress)
        self.btn_abort = QPushButton("⛔ 终止")
        self.btn_abort.setEnabled(False)
        self.btn_abort.setStyleSheet(
            "QPushButton{background:#3a1a1a; color:#ff8080; padding:4px 10px;}"
            "QPushButton:hover{background:#5a2020;}"
            "QPushButton:disabled{color:#666; background:#222;}")
        self.btn_abort.clicked.connect(self._on_abort_render)
        outer.addWidget(self.btn_abort)

        dock.setWidget(w)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        self._update_sub_ui()

    def _update_frames_label(self, *_):
        segs = self.renderer.segments if self.renderer is not None else None
        fps = self.spin_fps.value()
        preview = self.chk_preview.isChecked()
        cap = fps * _PREVIEW_MAX_S
        if segs:
            total = int(round(sum(segs[1]) * fps))
            if preview and total > cap:
                self.lbl_frames.setText(
                    f"总帧数: {cap}（预览前 {_PREVIEW_MAX_S} 秒，完整 {total} 帧）")
            else:
                self.lbl_frames.setText(f"总帧数: {total}（按分段时长）")
        elif preview:
            self.lbl_frames.setText(
                f"总帧数: 待设置（预览最多 {cap} 帧）")
        else:
            self.lbl_frames.setText("总帧数: 待设置（在「分段设置」里填截止时间）")
        # 输出实际像素尺寸 = 画布 × 倍率；窄画布倍率=1 时给出提示
        rs = int(self.combo_render_scale.currentData() or 1)
        ow, oh = self._cw * rs, self._ch * rs
        self.lbl_out_size.setText(f"{ow} × {oh} px（{ow * oh / 1e6:.2f} MP）")
        if rs == 1 and self._cw < 1280:
            self.lbl_out_size.setToolTip(
                "画布较窄且倍率为 1×，输出像素偏少；\n"
                "导入剪辑软件放大后容易发虚/发淡，建议把「输出倍率」调到 ≥2×")
        else:
            self.lbl_out_size.setToolTip("")

    def _default_duration_seconds(self) -> int:
        """分段设置里「整段」默认截止时长：轨迹总时长 ÷ 10（1:10 压缩）。

        主界面不再单独配时长，视频长度只由「分段设置」决定；新建/清空分段时
        用这个值作为默认截止时间，用户可在分段对话框里改。
        """
        if self.renderer is None:
            return 20
        if self.renderer.segments:
            return max(1, int(round(sum(self.renderer.segments[1]))))
        span = float(getattr(self.renderer, "when_span_s", 0.0) or 0.0)
        if span <= 0:
            return 20
        return max(1, min(3600, int(round(span / 10.0))))

    def _open_segment_dialog(self):
        """打开分段设置对话框（非 modal，主窗口可继续操作）；
        用户点击确定或关闭时通过 finished 信号应用结果。"""
        if self.renderer is None:
            QMessageBox.information(self, "提示", "请先加载 KML 轨迹")
            return
        # 已有对话框在打开 → 激活它，不重复创建
        if getattr(self, "_seg_dlg", None) is not None:
            self._seg_dlg.raise_()
            self._seg_dlg.activateWindow()
            return
        dlg = SegmentDialog(self.renderer, self._default_duration_seconds(),
                            self._seg_fps, self._seg_traj_style, self)
        dlg.finished.connect(self._on_seg_dlg_finished)
        self._seg_dlg = dlg           # 防止被 GC
        dlg.show()

    def _on_seg_dlg_finished(self, result: int):
        """分段对话框关闭后应用结果。"""
        dlg = getattr(self, "_seg_dlg", None)
        if dlg is None:
            return
        self._seg_dlg = None
        if result == QDialog.Accepted:
            # 分段帧率（dlg.fps）是独立的编辑网格设置，存回工程；
            # 与主界面输出帧率 self.spin_fps 无耦合
            self._seg_fps = dlg.fps
            self._seg_traj_style = dlg.traj_style
            self.renderer.segments = dlg.result_segments()
            self._apply_segments_to_ui()
            self._save_current()   # 立即保存分段设置，防止崩溃丢失
            self._mark_dirty()

    def _apply_segments_to_ui(self):
        """按 renderer.segments 更新主界面状态（标签/时长可用性）。"""
        segs = self.renderer.segments if self.renderer else None
        if segs:
            total = sum(segs[1])
            if segs[0]:
                self.lbl_seg_status.setText(
                    f"已分 {len(segs[1])} 段 · 共 {total:.2f} s")
            else:
                self.lbl_seg_status.setText(f"整段 · 共 {total:.2f} s")
        else:
            self.lbl_seg_status.setText("未设置（点「分段设置」填写截止时间）")
        self._update_frames_label()

    # ── 子轨迹：只导出选中的轨迹片段 ──
    # 子轨迹有独立的仪表盘布局（位置/样式/数据项），随工程单独保存；
    # 渲染时 Renderer 已切成该段点集，地图/海拔图/统计天然只覆盖该段。

    def _choose_sub_track(self):
        """在地图上圈出子轨迹，确定后自动切到子轨迹布局。"""
        if self.renderer is None:
            QMessageBox.information(self, "提示", "请先加载 KML 轨迹")
            return
        if self._sub_mode:
            self.btn_sub_edit.setChecked(False)   # 先回完整轨迹再选区
        dlg = TrackSegmentDialog(self.renderer, self)
        if dlg.exec_() != QDialog.Accepted:
            return
        rng = dlg.result_range()
        if not rng:
            return
        self._sub_range = rng
        self._sub_layout = None       # 新选区 → 布局重新从完整轨迹复制
        self._sub_tracks = []
        if self.btn_sub_edit.isChecked():
            self._enter_sub_mode()
        else:
            self.btn_sub_edit.setChecked(True)    # 触发 toggled → 进入子轨迹
        self._mark_dirty()

    def _on_sub_edit_toggled(self, checked: bool):
        if self.renderer is None:
            return
        if checked:
            if not self._sub_range:
                self.btn_sub_edit.blockSignals(True)
                self.btn_sub_edit.setChecked(False)
                self.btn_sub_edit.blockSignals(False)
                return
            self._enter_sub_mode()
        else:
            self._leave_sub_mode()
        self._mark_dirty()

    def _clear_sub_track(self):
        if self._sub_mode:
            self.btn_sub_edit.setChecked(False)   # 先切回完整轨迹
        self._sub_range = None
        self._sub_layout = None
        self._sub_tracks = []
        self._update_sub_ui()
        self._mark_dirty()

    def _enter_sub_mode(self):
        """切到子轨迹：渲染器只加载该段点集，并套用子轨迹自己的布局。"""
        if self.renderer is None or not self._sub_range:
            return
        if not self._sub_mode:
            self._full_layout = self._collect_layout()
        self._sub_mode = True
        layout = self._sub_layout or self._sub_layout_from_full(
            self._full_layout or {})
        self._sub_layout = layout
        self._reload_with(layout, self._sub_range)
        self._update_sub_ui()

    def _leave_sub_mode(self):
        """切回完整轨迹：先把子轨迹布局存进工程数据，再恢复原布局。"""
        if not self._sub_mode:
            return
        self._sub_layout = self._collect_layout()
        self._sub_tracks = ([{"range": list(self._sub_range),
                              "layout": self._sub_layout}]
                            if self._sub_range else [])
        self._sub_mode = False
        self._reload_with(self._full_layout or {}, None)
        self._update_sub_ui()

    def _reload_with(self, data: dict, subrange):
        """按给定布局数据重建画布；subrange 非空时只加载该段轨迹。"""
        path = self.current_kml_path
        if path is None:
            return
        self._loading = True
        try:
            if data:
                self._apply_state_to_gui(data)
            self._load_kml(path, subrange)
            if data:
                self._apply_state_dict(data)
        finally:
            self._loading = False
        self._reset_undo_baseline()
        self._update_sub_ui()

    def _sub_layout_from_full(self, full: dict) -> dict:
        """子轨迹初始布局：复制完整轨迹布局，去掉与该段无关的配置。"""
        data = {k: (list(v) if isinstance(v, list) else v)
                for k, v in full.items() if k not in ("sub_tracks", "sub_track")}
        data["segments"] = None       # 分段切割点基于整条轨迹，切片后失效
        data["key_nodes"] = self._nodes_in_range(full.get("key_nodes") or [])
        # 投影按选中片段重算，轨迹回到「自适应铺满画布」的默认位置
        data["trajectory"] = {"offset": [0.0, 0.0], "scale": 1.0}
        return data

    def _nodes_in_range(self, nodes) -> list:
        """只保留落在选中片段范围内的关键节点。"""
        r = self.renderer
        if r is None or not self._sub_range:
            return [tuple(n) for n in nodes]
        i0, i1 = self._sub_range
        bp = r.base_projected
        keep = []
        for n in nodes:
            try:
                lon, lat = float(n[1]), float(n[2])
            except (TypeError, ValueError, IndexError):
                continue
            x, y = r._project(lon, lat)
            best, bd = 0, float("inf")
            for i, (px, py) in enumerate(bp):
                d2 = (px - x) ** 2 + (py - y) ** 2
                if d2 < bd:
                    bd, best = d2, i
            if i0 <= best <= i1:
                keep.append(tuple(n))
        return keep

    def _update_sub_ui(self):
        """刷新子轨迹分组里的状态文字与按钮可用性。"""
        rng = self._sub_range
        self.btn_sub_edit.setEnabled(bool(rng))
        self.btn_sub_clear.setEnabled(bool(rng))
        # 按钮勾选状态始终与「是否正在编辑子轨迹」一致（换工程/清空时对齐）
        if self.btn_sub_edit.isChecked() != self._sub_mode:
            self.btn_sub_edit.blockSignals(True)
            self.btn_sub_edit.setChecked(self._sub_mode)
            self.btn_sub_edit.blockSignals(False)
        if not rng:
            self.lbl_sub_status.setText("未选择子轨迹")
            return
        r = self.renderer
        if r is not None and r.subrange:
            dist, asc = r.cum_dist[-1], r.cum_ascent[-1]
        elif r is not None:
            i0, i1 = rng
            dist = r.cum_dist[i1] - r.cum_dist[i0]
            asc = r.cum_ascent[i1] - r.cum_ascent[i0]
        else:
            dist = asc = 0.0
        mode = "正在编辑子轨迹布局" if self._sub_mode else "当前是完整轨迹布局"
        self.lbl_sub_status.setText(
            f"已选片段：{dist / 1000:.2f} km · 爬升 {asc:.0f} m\n{mode}")

    def _sub_timecode(self) -> str:
        """子轨迹起点在「完整轨迹视频」时间轴上的位置，格式 03m54s00f。

        导入剪辑软件后按这个时间码把子轨迹视频对到原片位置。
        """
        r = self.renderer
        if r is None or r.subrange is None:
            return ""
        fps = max(1, self.spin_fps.value())
        full_span = float((r.full_meta or {}).get("when_span_s", 0.0) or 0.0)
        t0 = float(r.sub_start_s)
        layout = self._full_layout or {}
        segs = layout.get("segments") or {}
        cuts = [float(c) for c in (segs.get("cuts") or [])]
        durs = [float(d) for d in (segs.get("durations") or [])]
        play = 0.0
        if durs and len(durs) == len(cuts) + 1 and full_span > 0:
            # 完整轨迹成片按分段时长播放：先算出该段起点落在第几秒
            n = len(r.full_points)
            bounds = [0.0] + cuts + [1.0]
            times = [float(r.full_points[max(0, min(n - 1, int(round(b * (n - 1)))))][3])
                     for b in bounds]
            for k, dur in enumerate(durs):
                if t0 >= times[k + 1]:
                    play += dur
                    continue
                span_k = times[k + 1] - times[k]
                frac = 0.0 if span_k <= 0 else (t0 - times[k]) / span_k
                play += dur * max(0.0, min(1.0, frac))
                break
        elif full_span > 0:
            # 未分段：完整轨迹按 1:10 压缩成片，按比例折算
            play = t0 / full_span * max(1.0, full_span / 10.0)
        total = int(round(play * fps))
        mm = total // (60 * fps)
        ss = (total // fps) % 60
        ff = total % fps
        return f"{mm:02d}m{ss:02d}s{ff:02d}f"

    # ── 外观与仪表配置（与短视频仪表盘共用同一个窗口）──
    def get_renderer(self):
        """共享外观窗口读写的渲染器。"""
        return self.renderer

    def on_appearance_change(self, attr: str) -> None:
        """共享窗口改动后：同步画布预览项并标脏。"""
        if self.renderer is None or getattr(self, "_loading", False):
            return
        r = self.renderer
        item_map = {
            "show_map": ("map", "map_item", MapPanelItem),
            "show_slope_gauge": ("gauge", "gauge_item", SlopeGaugeItem),
            "show_elev_profile": ("elev", "elev_item", ElevProfileItem),
            "show_time_elev_bar": ("timebar", "time_bar_item",
                                   TimeElevBarItem),
            "show_progress_ring": ("ring", "ring_item", ProgressRingItem),
            "show_heart_card": ("heart", "heart_item", HeartCardItem),
        }
        if attr in item_map:
            self._ensure_item(*item_map[attr])
        if attr == "panel_fields" and self.panel_item is not None:
            self.panel_item._apply_scale()
        elif attr == "panel_scale" and self.panel_item is not None:
            self.panel_item._s = r.panel_scale
            self.panel_item._apply_scale()
            self.panel_item._sync()
        elif attr == "trajectory_scale" and self.trajectory_item is not None:
            self.trajectory_item.setScale(r.trajectory_scale)
            self.trajectory_item._sync()
            self._rebuild_position_preview()
        elif attr == "map_scale" and self.map_item is not None:
            self.map_item._s = r.map_scale
            size = r.map_size * r.map_scale
            self.map_item.setRect(0, 0, size, size)
            self.map_item._sync()
        if attr == "show_map" or attr.startswith("map_"):
            if self.map_item is not None:
                self.map_item.refresh_preview()
        if attr in ("start_color", "end_color"):
            self._refresh_start_end_dots()
        if attr in ("node_radius", "node_font_size", "node_text_alpha_pct",
                    "node_text_color", "node_color", "node_scale_with_track",
                    "node_label_bg_color", "node_label_bg_alpha"):
            self._rebuild_node_items()
        if attr in ("position_style", "position_size"):
            self._rebuild_position_preview()
        if attr in ("hr_card_bg_color", "hr_card_bg_alpha",
                    "hr_card_border_color", "hr_card_border_alpha",
                    "hr_card_radius", "hr_card_style") \
                and self.heart_item is not None:
            self.heart_item.invalidate_base_cache()
        if attr in HS.HR_MODEL_KEYS and self.heart_item is not None:
            self.heart_item.sync_layout()
        self._refresh_style_items()
        self.scene.update()
        self._mark_dirty()

    def _ensure_item(self, kind: str, attr_name: str, cls) -> None:
        """按 renderer 的显示开关创建/移除对应的画布预览项。"""
        r = self.renderer
        on = {"map": r.show_map, "gauge": r.show_slope_gauge,
              "elev": r.show_elev_profile,
              "timebar": r.show_time_elev_bar,
              "ring": r.show_progress_ring,
              "heart": r.show_heart_card}[kind]
        item = getattr(self, attr_name)
        if on and item is None:
            item = cls(r)
            self.scene.addItem(item)
            setattr(self, attr_name, item)
            if kind == "map":
                item.refresh_preview(0)
                _notify_main_scale(item, "map", item._s)
            elif hasattr(item, "refresh_preview"):
                item.refresh_preview()
        elif not on and item is not None:
            self.scene.removeItem(item)
            setattr(self, attr_name, None)

    def extra_options(self, page: str, layout) -> None:
        """完整仪表盘专属的「画布预览播放」开关（仅预览，不进成片）。"""
        if page == "gauge":
            self.chk_gauge_preview = QCheckBox("画布预览播放（循环）")
            self.chk_gauge_preview.setToolTip(
                "让坡度仪按轨迹循环演示过渡效果（仅预览，不影响成片）")
            self.chk_gauge_preview.toggled.connect(
                self._on_gauge_preview_toggled)
            layout.addWidget(self.chk_gauge_preview)
        elif page == "heart":
            self.chk_hr_preview = QCheckBox("画布预览播放（循环）")
            self.chk_hr_preview.setToolTip(
                "让心率卡按轨迹循环演示变化（仅预览，不影响成片）")
            self.chk_hr_preview.toggled.connect(self._on_hr_preview_toggled)
            layout.addWidget(self.chk_hr_preview)

    def _on_preview_scaled(self, kind: str, value: float):
        """画布组件被拖动/滚轮缩放后：把最新数值回填共享外观窗口。"""
        if kind == "trajectory":
            # 轨迹缩放变了：同步节点的反向补偿（关闭「节点随轨迹缩放」时生效）
            self._apply_node_scale_compensation()
        self.appearance_dlg.refresh_from_renderer()

    def _any_preview_on(self) -> bool:
        for name in ("chk_gauge_preview", "chk_hr_preview"):
            chk = getattr(self, name, None)
            if chk is not None and chk.isChecked():
                return True
        return False

    def _set_preview(self, on: bool) -> None:
        """开/关画布循环预览：坡度仪、海拔图、进度环、心率卡共用。"""
        if not hasattr(self, "_preview_timer"):
            self._preview_timer = QTimer(self)
            self._preview_timer.setInterval(60)
            self._preview_timer.timeout.connect(self._on_preview_tick)
        if on and self.renderer is not None:
            self._preview_pos = 0.0
            self._preview_timer.start()
            return
        if self._any_preview_on():
            return
        self._preview_timer.stop()
        if self.renderer is not None:
            self.renderer.preview_idx = -1.0
        for item in (self.elev_item, self.time_bar_item,
                     self.ring_item, self.heart_item):
            if item is not None:
                item.refresh_preview()
        if self.gauge_item is not None:
            self.gauge_item.update()
        self.scene.update()

    def _on_hr_preview_toggled(self, on: bool):
        self._set_preview(on)

    def _on_gauge_preview_toggled(self, on: bool):
        self._set_preview(on)

    def _on_preview_tick(self):
        """预览推进一帧：索引循环前进（约 5s 走完整段）。"""
        if self.renderer is None:
            return
        n = len(self.renderer.points)
        if n <= 0:
            self._preview_timer.stop()
            return
        self._preview_pos = (getattr(self, "_preview_pos", 0.0)
                             + max(0.25, n / 83.0)) % n
        self.renderer.preview_idx = self._preview_pos
        if self.gauge_item is not None:
            self.gauge_item.update()
        if self.elev_item is not None:
            self.elev_item.refresh_preview()
        if self.time_bar_item is not None:
            self.time_bar_item.refresh_preview()
        if self.ring_item is not None:
            self.ring_item.refresh_preview()
        if self.heart_item is not None:
            self.heart_item.refresh_preview()

    def _refresh_start_end_dots(self):
        """按 renderer.start_color/end_color 刷新画布上的起终点圆点刷色。"""
        if self.renderer is None or self.trajectory_item is None:
            return
        for item, which in getattr(self, "_start_end_dots", []):
            try:
                item.setBrush(QBrush(QColor(
                    *(self.renderer.start_color if which == "start"
                      else self.renderer.end_color))))
            except RuntimeError:
                pass        # 图形项已随场景重建被删除

    def _open_node_editor(self):
        """打开关键节点编辑器对话框。"""
        if self.renderer is None:
            QMessageBox.warning(self, "提示", "请先加载 KML 文件")
            return
        dlg = NodeEditorDialog(self.renderer, self)
        if dlg.exec_() == QDialog.Accepted:
            self.renderer.key_nodes = dlg.result_nodes()
            self._rebuild_node_items()
            self.appearance_dlg.refresh_key_nodes()
            self.statusBar().showMessage(
                f"已更新关键节点（共 {len(self.renderer.key_nodes)} 个）", 5000)
            self._mark_dirty()

    def _rebuild_node_items(self):
        """重建关键节点图形：彩色标记 + 名称标签，作为轨迹子项跟随拖拽缩放。"""
        for it in getattr(self, "_node_items", []):
            try:
                self.scene.removeItem(it)
            except RuntimeError:
                pass        # 已随 scene.clear() 删除
        self._node_items = []
        self._node_scale_items = []      # [(item, 缩放锚点)] 供反向补偿用
        if self.renderer is None or self.trajectory_item is None:
            return
        node_c = QColor(*self.renderer.node_color)
        node_r = float(self.renderer.node_radius)
        f = QFont("Microsoft YaHei")
        f.setPixelSize(self.renderer.node_font_size)   # 常规字重（与视频端 msyh 一致，WYSIWYG）
        fm = QFontMetrics(f)
        for node in self.renderer.key_nodes:
            if node_kind(node) == NODE_KIND_TIMEBAR:
                continue        # 仅时间条节点不在轨迹画布显示
            name, lon, lat = node[0], node[1], node[2]
            side = node_side(node)
            x, y = self.renderer._project(lon, lat)
            # 圆点
            dot = QGraphicsEllipseItem(x - node_r, y - node_r,
                                       2 * node_r, 2 * node_r, self.trajectory_item)
            dot.setBrush(QBrush(node_c))
            dot.setPen(QPen(QColor(255, 255, 255, 220), 2))
            dot.setAcceptedMouseButtons(Qt.NoButton)
            dot.setFlag(QGraphicsItem.ItemIsSelectable, False)
            # 标签：半透明黑底条(胶囊) + 白字（与视频端一致，任何背景高对比）
            adv = fm.horizontalAdvance(name)
            if side == NODE_SIDE_LEFT:
                bar_left = x - node_r - 4 - 6 - adv      # 标签右边缘让开圆点
            else:
                bar_left = x + node_r + 4 - 6
            bar = QRectF(bar_left, y - 22 - 4, adv + 12, fm.height() + 8)
            bp = QPainterPath()
            bp.addRoundedRect(bar, bar.height() / 2, bar.height() / 2)
            bg = QGraphicsPathItem(bp, self.trajectory_item)
            bg.setPen(QPen(Qt.NoPen))
            _bgc = getattr(self.renderer, "node_label_bg_color", (0, 0, 0))
            _bga = int(round(float(getattr(self.renderer, "node_label_bg_alpha", 45.0))
                              * 255.0 / 100.0))
            bg.setBrush(QBrush(QColor(int(_bgc[0]), int(_bgc[1]), int(_bgc[2]), _bga)))
            bg.setAcceptedMouseButtons(Qt.NoButton)
            bg.setFlag(QGraphicsItem.ItemIsSelectable, False)
            # 白字（用文字项而非路径：文字项按屏幕分辨率栅格化，
            # 缩放预览时笔画不会变细发灰，与视频端不透明白字一致）
            alpha = int(round(float(getattr(self.renderer, "node_text_alpha_pct",
                                            100.0)) * 255.0 / 100.0))
            label = QGraphicsSimpleTextItem(name, self.trajectory_item)
            label.setFont(f)
            label.setPen(QPen(Qt.NoPen))
            _tc = getattr(self.renderer, "node_text_color", (255, 255, 255))
            label.setBrush(QBrush(QColor(int(_tc[0]), int(_tc[1]), int(_tc[2]),
                                        max(0, min(255, alpha)))))
            # 对齐视频端文字左上角锚点（靠右：圆点右侧起排；靠左：右对齐到圆点左侧）
            lb = label.boundingRect()
            if side == NODE_SIDE_LEFT:
                tx = x - node_r - 4 - adv
            else:
                tx = x + node_r + 4
            label.setPos(tx - lb.left(), y - 22 - lb.top())
            label.setAcceptedMouseButtons(Qt.NoButton)
            label.setFlag(QGraphicsItem.ItemIsSelectable, False)
            # 三个图元都以「圆点中心」为缩放锚点：关闭「节点随轨迹缩放」时
            # 统一按 1/轨迹缩放反向补偿，圆点与字号固定在原大小，位置仍跟随轨迹
            # 文字项的锚点要换算到它自己的局部坐标（局部原点 = label.pos()）
            dot.setTransformOriginPoint(x, y)
            bg.setTransformOriginPoint(x, y)
            label.setTransformOriginPoint(x - label.pos().x(), y - label.pos().y())
            self._node_scale_items.extend([dot, bg, label])
            self._node_items.extend([dot, bg, label])
        self._apply_node_scale_compensation()
        self._rebuild_position_preview()
        self.scene.update()

    def _apply_node_scale_compensation(self):
        """「节点随轨迹缩放」关闭时，抵消轨迹缩放对节点圆点/字号的影响。"""
        if self.renderer is None or self.trajectory_item is None:
            return
        s = self.trajectory_item.scale()
        inv = (1.0 / s) if (s > 1e-6 and
                            not getattr(self.renderer, "node_scale_with_track", True)) else 1.0
        for it in getattr(self, "_node_scale_items", []):
            try:
                it.setScale(inv)
            except RuntimeError:
                pass        # 图形项已随场景重建被删除

    def _rebuild_position_preview(self):
        """主画布上的实时位置标记预览（驴头/红点光晕）。

        显示在轨迹起点（= 视频首帧位置），作为轨迹子项跟随拖拽与缩放；
        z=10 保证盖在轨迹线与关键节点文字之上，调大小时所见即所得。
        """
        for it in getattr(self, "_position_preview", []):
            try:
                self.scene.removeItem(it)
            except RuntimeError:
                pass            # 已随轨迹子项一并删除
        self._position_preview = []
        if not self.renderer or not self.trajectory_item:
            return
        # 子项坐标 = base_projected（轨迹 path 也是用它建的），
        # 不能用 get_projected()：它已含 trajectory_offset/scale，会二次变换导致脱轨
        x, y = self.renderer.base_projected[0]
        if getattr(self.renderer, "position_style", "donkey") == "donkey":
            icon = _donkey_marker(max(8, int(round(self.renderer.position_size))))
            if icon is not None:
                buf = BytesIO()
                icon.save(buf, format="PNG")
                pm = QPixmap()
                pm.loadFromData(buf.getvalue())
                item = QGraphicsPixmapItem(pm, self.trajectory_item)
                item.setTransformationMode(Qt.SmoothTransformation)
                item.setOffset(x - pm.width() / 2, y - pm.height() / 2)
                item.setZValue(10)
                item.setAcceptedMouseButtons(Qt.NoButton)
                item.setFlag(QGraphicsItem.ItemIsSelectable, False)
                self._position_preview.append(item)
                return
        # 红点光晕：视频里光晕半径不随 trajectory_scale，这里除以 scale 补偿
        ts = self.trajectory_item.scale() or 1.0
        for rr, a in [(22, 60), (16, 120), (10, 180),
                      (6, 255), (4, 255)]:
            rg = rr / ts
            e = QGraphicsEllipseItem(x - rg, y - rg, 2 * rg, 2 * rg,
                                     self.trajectory_item)
            color = ((255, 80, 80, a) if rr > 6 else
                     (255, 255, 255, 255) if rr == 6 else (255, 60, 60, 255))
            e.setBrush(QBrush(QColor(*color)))
            e.setPen(QPen(Qt.NoPen))
            e.setZValue(10)
            e.setAcceptedMouseButtons(Qt.NoButton)
            e.setFlag(QGraphicsItem.ItemIsSelectable, False)
            self._position_preview.append(e)

    # ── 画幅（16:9 / 9:16）──

    def _sync_aspect_combo(self):
        """按当前画布尺寸把「画幅」下拉同步到对应预设（非预设尺寸 = 自定义）。"""
        if not hasattr(self, "combo_aspect"):
            return
        key = "custom"
        for k, (w, h) in _ASPECT_PRESETS.items():
            if (self._cw, self._ch) == (w, h):
                key = k
                break
        idx = self.combo_aspect.findData(key)
        if idx >= 0 and idx != self.combo_aspect.currentIndex():
            self.combo_aspect.blockSignals(True)
            self.combo_aspect.setCurrentIndex(idx)
            self.combo_aspect.blockSignals(False)

    def _on_aspect_changed(self, _idx: int):
        """下拉切画幅：套用预设尺寸，并按比例重排现有仪表盘。"""
        if self._loading:
            return
        key = self.combo_aspect.currentData()
        if key not in _ASPECT_PRESETS:
            return          # 自定义：交给宽度/高度输入框
        w, h = _ASPECT_PRESETS[key]
        if (w, h) != (self._cw, self._ch):
            self._apply_canvas_size(w, h)

    def _apply_canvas_size(self, w: int, h: int):
        """切换画布尺寸：各组件位置按新旧画布比例映射，尺寸保持不变。

        轨迹投影本来就会按画布重新自适应，只把用户拖出来的偏移量按比例换算；
        重排后统一夹回画布内，避免竖屏时右上角组件跑到画布外。
        """
        w, h = int(w), int(h)
        old_w, old_h = max(1, self._cw), max(1, self._ch)
        if (w, h) == (old_w, old_h):
            return
        sx, sy = w / old_w, h / old_h
        r = self.renderer
        for spin, val in ((self.spin_width, w), (self.spin_height, h)):
            spin.blockSignals(True)
            spin.setValue(val)
            spin.blockSignals(False)
        self._loading = True
        try:
            self._on_size_changed()          # 重算投影 + 重建轨迹/节点
            if r is not None:
                # 尺寸切换会把旧的像素位置写回 renderer，故重排放在其后
                r.panel_pos = (r.panel_pos[0] * sx, r.panel_pos[1] * sy)
                r.map_pos = (r.map_pos[0] * sx, r.map_pos[1] * sy)
                r.slope_gauge_pos = (r.slope_gauge_pos[0] * sx,
                                     r.slope_gauge_pos[1] * sy)
                r.elev_profile_pos = (r.elev_profile_pos[0] * sx,
                                      r.elev_profile_pos[1] * sy)
                r.time_elev_bar_pos = (r.time_elev_bar_pos[0] * sx,
                                       r.time_elev_bar_pos[1] * sy)
                r.progress_ring_pos = (r.progress_ring_pos[0] * sx,
                                       r.progress_ring_pos[1] * sy)
                r.hr_card_pos = (r.hr_card_pos[0] * sx, r.hr_card_pos[1] * sy)
                r.trajectory_offset = (r.trajectory_offset[0] * sx,
                                       r.trajectory_offset[1] * sy)
                self._clamp_layout_to_canvas()
                self._sync_layout_from_renderer()
        finally:
            self._loading = False
        self._sync_aspect_combo()
        self._update_frames_label()
        self._mark_dirty()

    def _clamp_layout_to_canvas(self):
        """把各组件左上角夹进画布（尺寸大于画布时贴左上角）。"""
        r = self.renderer
        if r is None:
            return
        w, h = float(self._cw), float(self._ch)

        def clamp(pos, ew, eh):
            return (min(max(0.0, float(pos[0])), max(0.0, w - ew)),
                    min(max(0.0, float(pos[1])), max(0.0, h - eh)))

        r.panel_pos = clamp(r.panel_pos, _panel_span_w(r), _panel_span_h(r))
        msize = float(r.map_size) * float(r.map_scale)
        r.map_pos = clamp(r.map_pos, msize, msize)
        gw, gh = gauge_footprint(r.gauge_style, r.slope_gauge_size)
        r.slope_gauge_pos = clamp(r.slope_gauge_pos, gw, gh)
        r.elev_profile_pos = clamp(r.elev_profile_pos,
                                   r.elev_profile_w, r.elev_profile_h)
        r.time_elev_bar_pos = clamp(r.time_elev_bar_pos,
                                    r.time_elev_bar_w, r.time_elev_bar_h)
        rw, rh = ring_footprint(r.progress_ring_style, r.progress_ring_size)
        r.progress_ring_pos = clamp(r.progress_ring_pos, rw, rh)
        r.hr_card_pos = clamp(r.hr_card_pos, r.hr_card_w, r.hr_card_h)

    def _sync_layout_from_renderer(self):
        """把 renderer 里的位置/缩放写回各预览项（画幅变化后统一刷新）。"""
        r = self.renderer
        if r is None:
            return
        if self.trajectory_item is not None:
            self.trajectory_item.setPos(*r.trajectory_offset)
            self.trajectory_item.setScale(r.trajectory_scale)
            self.trajectory_item._sync()
        if self.panel_item is not None:
            self.panel_item.setPos(*r.panel_pos)
            self.panel_item._s = r.panel_scale
            self.panel_item._apply_scale()
            self.panel_item._sync()
        if self.map_item is not None:
            self.map_item.setPos(*r.map_pos)
            self.map_item._s = r.map_scale
            size = r.map_size * r.map_scale
            self.map_item.setRect(0, 0, size, size)
            self.map_item._sync()
        if self.gauge_item is not None:
            self.gauge_item.setPos(*r.slope_gauge_pos)
            self.gauge_item._sync()
        if self.elev_item is not None:
            self.elev_item.sync_layout()
        if self.time_bar_item is not None:
            self.time_bar_item.sync_layout()
        if self.ring_item is not None:
            self.ring_item.sync_layout()
        if self.heart_item is not None:
            self.heart_item.sync_layout()
        if self.scene is not None:
            self.scene.update()

    def _on_size_changed(self):
        self._cw = self.spin_width.value()
        self._ch = self.spin_height.value()
        if self.renderer is not None:
            # 保存用户编辑状态
            saved_pos = self.trajectory_item.pos()
            saved_scale = self.trajectory_item.scale()
            saved_panel_pos = self.panel_item.pos()
            saved_panel_scale = self.panel_item._s

            self.renderer.set_size(self._cw, self._ch)
            self.scene.setSceneRect(0, 0, self._cw, self._ch)

            # 重建轨迹 path（用 base_projected 原始坐标，Qt 变换由 setPos/setScale 处理）
            path_item = QPainterPath()
            projected = self.renderer.base_projected
            for i, (x, y) in enumerate(projected):
                if i == 0:
                    path_item.moveTo(x, y)
                else:
                    path_item.lineTo(x, y)
            self.trajectory_item.setPath(path_item)
            # 新的 anchor = 新 path 包围盒中心
            self.trajectory_item._anchor = path_item.boundingRect().center()
            self.trajectory_item.setTransformOriginPoint(self.trajectory_item._anchor)
            # 恢复用户编辑状态
            self.trajectory_item.setPos(saved_pos)
            self.trajectory_item.setScale(saved_scale)
            self.trajectory_item._sync()

            # 重建起终点圆点
            for child in self.trajectory_item.childItems():
                self.scene.removeItem(child)
            sx, sy = projected[0]
            ex, ey = projected[-1]
            self._start_end_dots = []
            for x, y, which in [(sx, sy, "start"), (ex, ey, "end")]:
                rgb = (self.renderer.start_color if which == "start"
                       else self.renderer.end_color)
                dot = QGraphicsEllipseItem(x - 14, y - 14, 28, 28, self.trajectory_item)
                dot.setBrush(QBrush(QColor(*rgb)))
                dot.setPen(QPen(QColor(255, 255, 255, 200), 2))
                dot.setAcceptedMouseButtons(Qt.NoButton)
                dot.setFlag(QGraphicsItem.ItemIsSelectable, False)
                self._start_end_dots.append((dot, which))

            # 重建关键节点（投影已随尺寸变化）
            self._node_items = []   # 旧节点子项已随上面 childItems 循环移除
            self._rebuild_node_items()

            # 恢复面板状态
            self.panel_item.setPos(saved_panel_pos)
            self.panel_item._s = saved_panel_scale
            self.panel_item._apply_scale()
            self.panel_item._sync()

            self.view.fitInView(self.scene.sceneRect(), Qt.KeepAspectRatio)
            self.scene.update()
        self._mark_dirty()   # 画布尺寸变化 = 工程变脏（即便无 KML 也存 canvas）
        self._sync_aspect_combo()   # 手改宽高 → 下拉跳到「自定义」

    # ── 工程加载 ──

    def on_new_project(self):
        """新建工程：选 KML → 全新加载（restore=False）→ 标记未保存。"""
        if not self._maybe_save_dirty():
            return   # 用户取消
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 KML 文件", str(Path.home()), "KML (*.kml)")
        if not path:
            return
        path = path.strip()
        if not path:
            return
        # 新建工程沿用「上一次长视频仪表盘」的完整配置（画布大小/布局/外观/
        # 时长帧率等），只排除与具体轨迹绑定的字段；没有存档时退回共享外观
        # 画幅以当前下拉为准：选了 16:9 / 9:16 就统一套成该尺寸，
        # 并且横屏/竖屏各读各自的存档，互不覆盖
        aspect = self.combo_aspect.currentData()
        target_wh = _ASPECT_PRESETS.get(aspect) or (self._cw, self._ch)
        orient = HS.dashboard_aspect(target_wh)
        style = HS.style_overrides(path)
        defaults = HS.load_dashboard_defaults("long", aspect=orient)
        if defaults:
            style = {**style, **defaults}
        elif not style and self.renderer is not None:
            # 首次使用（还没有存档）：直接沿用当前会话的公共外观设置
            style = _style_payload(self._collect_project_data())
        self._loading = True
        try:
            if style:
                self._apply_state_to_gui(style)
            self._load_kml(Path(path))
            if style:
                self._apply_state_dict(style)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"解析 KML 失败:\n{e}")
            return
        finally:
            self._loading = False
        # 画幅预设与存档尺寸不一致 → 按比例重排到所选画幅
        if aspect in _ASPECT_PRESETS:
            tw, th = _ASPECT_PRESETS[aspect]
            if (self._cw, self._ch) != (tw, th):
                self._apply_canvas_size(tw, th)
                self._reset_undo_baseline()
        self.current_project_path = None
        self._project_dirty = True
        self._sub_mode = False
        self._sub_range = None
        self._sub_layout = None
        self._full_layout = None
        self._sub_tracks = []
        self._update_sub_ui()
        self._update_title()
        self.statusBar().showMessage(
            "新工程已创建（未保存）— 建议点「保存」存为 .kmlproj", 5000)

    def on_open_project(self):
        """打开已有工程文件。"""
        if not self._maybe_save_dirty():
            return
        start = (str(self.current_project_path.parent)
                 if self.current_project_path else str(Path.home()))
        path, _ = QFileDialog.getOpenFileName(
            self, "打开工程", start, "KML 工程 (*.kmlproj)")
        if not path:
            return
        self._load_project_file(Path(path))

    def _open_recent(self, path: Path):
        """从最近列表打开工程。"""
        if not self._maybe_save_dirty():
            return
        self._load_project_file(path)

    def _load_project_file(self, path: Path):
        """加载 .kmlproj 工程文件（含 KML 路径 + 全部渲染设置）。"""
        try:
            data = load_project(path)
        except ValueError as e:
            QMessageBox.critical(self, "打开工程失败", str(e))
            return
        kml_path = data.get("kml_path")
        if not kml_path or not Path(kml_path).exists():
            # KML 路径失效 → 提示重新指定
            QMessageBox.warning(
                self, "KML 文件未找到",
                f"工程引用的 KML 文件不存在：\n{kml_path}\n\n请重新指定 KML 文件。")
            new_kml, _ = QFileDialog.getOpenFileName(
                self, "重新指定 KML 文件", str(Path.home()), "KML (*.kml)")
            if not new_kml:
                return   # 用户放弃
            data["kml_path"] = new_kml.strip()
            kml_path = data["kml_path"]
        # 共享样式覆盖工程里的旧外观：在短视频仪表盘里改过的颜色/字号/数据项
        # （以及同一份 KML 的关键节点）打开工程时立即生效
        shared = HS.style_overrides(kml_path)
        if shared:
            data = dict(data)
            data.update(shared)
        # 同步 GUI 控件初值 + 恢复布局（_loading 抑制 _sync/_mark_dirty 误触）
        self._loading = True
        try:
            self._apply_state_to_gui(data)
            try:
                self._load_kml(Path(kml_path))
            except Exception as e:
                QMessageBox.critical(self, "错误", f"解析 KML 失败:\n{e}")
                return
            # 恢复轨迹/面板/地图布局 + 关键节点 + 分段
            self._apply_state_dict(data)
            # 兜底：把共享样式里的全部外观键直接套到 renderer（包括将来
            # 新增、界面还没接线的配置项），保证两种仪表盘表现完全一致
            if shared:
                HS.apply_style(self.renderer, shared, overlay=True,
                               key_nodes=("key_nodes" in shared))
                self._refresh_style_items()
        finally:
            self._loading = False
        self.current_project_path = path
        self._project_dirty = False
        # 子轨迹条目（含独立布局）：恢复后默认仍停在完整轨迹布局
        subs = [t for t in (data.get("sub_tracks") or [])
                if isinstance(t, dict) and t.get("range")]
        self._sub_mode = False
        self._full_layout = None
        self._sub_tracks = subs
        self._sub_range = (tuple(int(v) for v in subs[0]["range"])
                           if subs else None)
        self._sub_layout = (dict(subs[0].get("layout") or {}) if subs else None)
        self._update_sub_ui()
        self._update_title()
        self._add_recent_project(path)
        self.statusBar().showMessage(f"已打开工程：{path.name}", 5000)

    def _apply_state_to_gui(self, s: dict):
        """从工程数据 dict 同步 GUI 控件初值（屏蔽信号，避免连锁）。"""
        # 画布尺寸
        cs = s.get("canvas")
        if cs and len(cs) >= 2:
            self.spin_width.blockSignals(True)
            self.spin_height.blockSignals(True)
            try:
                self.spin_width.setValue(int(cs[0]))
                self.spin_height.setValue(int(cs[1]))
                self._cw, self._ch = int(cs[0]), int(cs[1])
            except (TypeError, ValueError):
                pass
            self.spin_width.blockSignals(False)
            self.spin_height.blockSignals(False)
            self._sync_aspect_combo()
        # 帧率 / 输出倍率 / 分段设置（新建工程沿用上次长仪表盘参数）
        fps = s.get("fps")
        if fps is not None:
            self.spin_fps.blockSignals(True)
            self.spin_fps.setValue(max(1, min(60, int(fps))))
            self.spin_fps.blockSignals(False)
        rs = s.get("render_scale")
        if rs is not None:
            idx = self.combo_render_scale.findData(int(rs))
            if idx >= 0:
                self.combo_render_scale.blockSignals(True)
                self.combo_render_scale.setCurrentIndex(idx)
                self.combo_render_scale.blockSignals(False)
        if s.get("seg_fps") is not None:
            self._seg_fps = max(1, min(120, int(s["seg_fps"])))
        if s.get("seg_traj_style"):
            self._seg_traj_style = str(s["seg_traj_style"])
        # 外观与仪表：统一交给共享窗口套到 renderer（轨迹/数据项/地图等）
        self.appearance_dlg.apply_project(s)
        self._refresh_style_items()
        # 关键节点（无文本框，仅写回 renderer）
        nodes = s.get("key_nodes")
        if nodes is not None and self.renderer is not None:
            self.renderer.key_nodes = normalize_key_nodes(nodes)

    def _apply_state_dict(self, s: dict):
        """从状态 dict 恢复轨迹/面板/地图位置 + 关键节点 + 分段（_load_kml 后调用）。"""
        if self.renderer is None:
            return
        te = s.get("trajectory")
        if te and self.trajectory_item is not None:
            off = te.get("offset") or [0, 0]
            self.trajectory_item.setPos(float(off[0]), float(off[1]))
            self.trajectory_item.setScale(float(te.get("scale", 1.0)))
            self.renderer.trajectory_scale = float(te.get("scale", 1.0))
            self.trajectory_item._sync()
        pn = s.get("panel")
        if pn and self.panel_item is not None:
            pos = pn.get("pos") or [30, 30]
            self.panel_item.setPos(float(pos[0]), float(pos[1]))
            self.panel_item._s = float(pn.get("scale", 1.0))
            self.renderer.panel_scale = self.panel_item._s
            self.panel_item._apply_scale()
            self.panel_item._sync()
        mp = s.get("map")
        if mp and self.map_item is not None:
            pos = mp.get("pos") or [0, 0]
            self.map_item.setPos(float(pos[0]), float(pos[1]))
            self.map_item._s = float(mp.get("scale", 1.0))
            self.renderer.map_scale = self.map_item._s
            size = self.renderer.map_size * self.map_item._s
            self.map_item.setRect(0, 0, size, size)
            self.map_item._sync()
            self.map_item.refresh_preview(0)     # 恢复工程布局后重渲首帧预览
        # 动态坡度仪位置/大小恢复
        gp = s.get("slope_gauge_pos")
        if gp:
            try:
                self.renderer.slope_gauge_pos = (float(gp[0]), float(gp[1]))
            except (TypeError, ValueError, IndexError):
                pass
        if self.gauge_item is not None:
            gfw, gfh = gauge_footprint(self.renderer.gauge_style,
                                       self.renderer.slope_gauge_size)
            self.gauge_item.prepareGeometryChange()
            self.gauge_item.setRect(0, 0, gfw, gfh)
            self.gauge_item.setPos(*self.renderer.slope_gauge_pos)
            self.gauge_item._sync()
        # 海拔一览图位置/大小恢复
        ep = s.get("elev_profile_pos")
        if ep:
            try:
                self.renderer.elev_profile_pos = (float(ep[0]), float(ep[1]))
            except (TypeError, ValueError, IndexError):
                pass
        if self.elev_item is not None:
            self.elev_item.sync_layout()
        # 时间海拔条位置/大小恢复
        tp = s.get("time_elev_bar_pos")
        if tp:
            try:
                self.renderer.time_elev_bar_pos = (float(tp[0]), float(tp[1]))
            except (TypeError, ValueError, IndexError):
                pass
        if s.get("time_elev_bar_w") is not None:
            try:
                self.renderer.time_elev_bar_w = float(s["time_elev_bar_w"])
            except (TypeError, ValueError):
                pass
        if s.get("time_elev_bar_h") is not None:
            try:
                self.renderer.time_elev_bar_h = float(s["time_elev_bar_h"])
            except (TypeError, ValueError):
                pass
        if self.time_bar_item is not None:
            self.time_bar_item.sync_layout()
        # 进度环位置/大小恢复
        rp = s.get("progress_ring_pos")
        if rp:
            try:
                self.renderer.progress_ring_pos = (float(rp[0]), float(rp[1]))
            except (TypeError, ValueError, IndexError):
                pass
        if self.ring_item is not None:
            self.ring_item.sync_layout()
        # 模拟心电卡位置/尺寸恢复
        hp = s.get("hr_card_pos")
        if hp:
            try:
                self.renderer.hr_card_pos = (float(hp[0]), float(hp[1]))
            except (TypeError, ValueError, IndexError):
                pass
        if self.heart_item is not None:
            self.heart_item.sync_layout()
        nodes = s.get("key_nodes") or []
        if nodes:
            self.renderer.key_nodes = normalize_key_nodes(nodes)
            self._rebuild_node_items()
        # 分段恢复（兼容新 dict 格式与旧 list 格式）
        segs = s.get("segments")
        cuts = durs = None
        if isinstance(segs, dict):
            cuts = segs.get("cuts")
            durs = segs.get("durations")
        elif isinstance(segs, list) and len(segs) == 2:
            cuts, durs = segs[0], segs[1]
        if durs:
            try:
                # durations 是浮点秒（帧数÷分段帧率），必须保留小数，
                # 否则 int() 截断会丢失不足 1 秒的帧零头
                # cuts 为空 = 整段（分段设置里未加分割点）
                self.renderer.segments = (
                    [float(c) for c in (cuts or [])], [float(d) for d in durs])
            except (TypeError, ValueError):
                self.renderer.segments = None
        self._apply_segments_to_ui()
        self.appearance_dlg.refresh_from_renderer()
        self.view.fitInView(self.scene.sceneRect(), Qt.KeepAspectRatio)
        self._reset_undo_baseline()    # 布局恢复完毕，以此状态作为撤销起点

    def _refresh_style_items(self):
        """外观参数被直接套到 renderer 后，刷新各预览项（不改位置）。"""
        if self.renderer is None:
            return
        if self.trajectory_item is not None:
            self.trajectory_item._apply_pen()
            self.trajectory_item._sync()
        if self.panel_item is not None:
            self.panel_item._sync()
        if self.gauge_item is not None:
            gfw, gfh = gauge_footprint(self.renderer.gauge_style,
                                       self.renderer.slope_gauge_size)
            self.gauge_item.prepareGeometryChange()
            self.gauge_item.setRect(0, 0, gfw, gfh)
            self.gauge_item._sync()
        if self.elev_item is not None:
            self.elev_item.sync_layout()
        if self.time_bar_item is not None:
            self.time_bar_item.sync_layout()
        if self.ring_item is not None:
            self.ring_item.sync_layout()
        if self.heart_item is not None:
            self.heart_item.sync_layout()
        self._rebuild_node_items()
        self.view.viewport().update()

    def on_save_project(self):
        """保存工程：已保存过则覆盖，否则弹另存为。"""
        if self.current_project_path is None:
            self.on_save_project_as()
            return
        self._save_project_to(self.current_project_path)

    def on_save_project_as(self):
        """另存为：选位置存 .kmlproj。"""
        if self.renderer is None:
            QMessageBox.information(self, "提示", "请先加载 KML 轨迹")
            return
        # 默认目录 = 当前工程所在目录，否则上次视频输出目录，否则桌面
        if self.current_project_path is not None:
            start_dir = str(self.current_project_path.parent)
        elif self._last_save_dir and Path(self._last_save_dir).is_dir():
            start_dir = self._last_save_dir
        else:
            start_dir = (QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
                         or str(Path.home()))
        # 默认名 = KML stem + .kmlproj
        kml_name = (self.current_kml_path.stem
                    if self.current_kml_path else "未命名")
        default = Path(start_dir) / f"{kml_name}.kmlproj"
        out, _ = QFileDialog.getSaveFileName(
            self, "保存工程", str(default), "KML 工程 (*.kmlproj)")
        if not out:
            return
        out = out.strip()
        if not out.lower().endswith(".kmlproj"):
            out += ".kmlproj"
        self._save_project_to(Path(out))

    def _save_project_to(self, path: Path):
        """把当前状态写入 .kmlproj 工程文件。"""
        data = self._collect_project_data()
        try:
            save_project(path, data)
        except OSError as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return
        self.current_project_path = path
        self._project_dirty = False
        self._update_title()
        self._add_recent_project(path)
        self.statusBar().showMessage(f"已保存工程：{path.name}", 5000)

    def _add_recent_project(self, path: Path):
        """更新全局 settings 的最近工程列表 + last_project。"""
        p = str(path)
        recents = list(self.settings.get("recent_projects") or [])
        # 前置、去重、截断 10
        if p in recents:
            recents.remove(p)
        recents.insert(0, p)
        recents = recents[:10]
        self.settings["recent_projects"] = recents
        self.settings["last_project"] = p
        save_global_settings(self.settings)
        self._rebuild_recent_menu()

    def _maybe_save_dirty(self) -> bool:
        """当前工程有未保存改动时提示用户。返回是否可继续操作。"""
        if not self._project_dirty:
            return True
        ret = QMessageBox.question(
            self, "保存当前工程？",
            "当前工程有未保存的改动，是否保存？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if ret == QMessageBox.Save:
            self.on_save_project()
            # 保存可能被取消（如另存为对话框点取消）→ 再检查 dirty
            return not self._project_dirty
        if ret == QMessageBox.Discard:
            return True
        return False   # Cancel

    def _load_kml(self, path: Path, subrange=None):
        self.current_kml_path = path
        w, h = self._cw, self._ch
        self.renderer = Renderer(path, width=w, height=h)
        if subrange:
            # 只加载选中片段：之后的统计/地图/海拔图都按该段重算
            self.renderer.set_subrange(*subrange)
        # 外观与仪表：把共享窗口当前值整份套到新渲染器（含地图/尺寸）
        self.appearance_dlg.apply_values_to(self.renderer)
        self.renderer.preview_idx = -1.0

        # 清空并重建 scene
        self.scene.clear()
        # scene.clear() 会删掉旧的 Qt 图形项：先清空引用列表，
        # 否则后续按旧引用调用（如节点缩放补偿）会报 "object has been deleted"
        self._node_items = []
        self._node_scale_items = []
        self._position_preview = []
        self._start_end_dots = []
        self.scene.setSceneRect(0, 0, w, h)

        # 轨迹（用 base_projected 原始坐标，Qt 变换由 setPos/setScale 处理）
        path_item = QPainterPath()
        projected = self.renderer.base_projected
        for i, (x, y) in enumerate(projected):
            if i == 0:
                path_item.moveTo(x, y)
            else:
                path_item.lineTo(x, y)
        self.trajectory_item = DraggablePathItem(path_item, self.renderer)
        self.scene.addItem(self.trajectory_item)
        # 初始 center 精确对齐到路径锚点（保证 scale=1 时画布与视频一致）
        a = self.trajectory_item._anchor
        self.renderer.trajectory_center = (a.x(), a.y())

        # 面板
        self.panel_item = DataPanelItem(self.renderer)
        self.scene.addItem(self.panel_item)

        # 地图导航面板（仅当用户勾选时显示）
        self.map_item = None
        if self.renderer.show_map:
            self.map_item = MapPanelItem(self.renderer)
            self.scene.addItem(self.map_item)

        # 动态坡度仪（仅当用户勾选时显示）
        self.gauge_item = None
        if self.renderer.show_slope_gauge:
            self.gauge_item = SlopeGaugeItem(self.renderer)
            self.scene.addItem(self.gauge_item)

        # 海拔一览图（仅当用户勾选时显示）
        self.elev_item = None
        if self.renderer.show_elev_profile:
            self.elev_item = ElevProfileItem(self.renderer)
            self.scene.addItem(self.elev_item)
            self.elev_item.refresh_preview()

        # 时间海拔条（默认关闭，勾选后显示）
        self.time_bar_item = None
        if self.renderer.show_time_elev_bar:
            self.time_bar_item = TimeElevBarItem(self.renderer)
            self.scene.addItem(self.time_bar_item)
            self.time_bar_item.refresh_preview()

        # 进度环（仅当用户勾选时显示）
        self.ring_item = None
        if self.renderer.show_progress_ring:
            self.ring_item = ProgressRingItem(self.renderer)
            self.scene.addItem(self.ring_item)
            self.ring_item.refresh_preview()

        # 模拟心电卡（仅当用户勾选时显示）
        self.heart_item = None
        if self.renderer.show_heart_card:
            self.heart_item = HeartCardItem(self.renderer)
            self.scene.addItem(self.heart_item)
            self.heart_item.refresh_preview()

        # 新建 item 的缩放值与设置项对齐（工程恢复时随后由 _apply_state_dict 覆盖）
        self._on_preview_scaled("trajectory", self.trajectory_item.scale())
        self._on_preview_scaled("panel", self.panel_item._s)
        if self.map_item is not None:
            self._on_preview_scaled("map", self.map_item._s)
            self.map_item.refresh_preview(0)     # 加载 KML 后渲出首帧预览

        # 起/终点：作为轨迹的子项，拖拽/缩放自动跟随（放大到半径14）
        sx, sy = projected[0]
        ex, ey = projected[-1]
        self._start_end_dots = []
        for x, y, which in [(sx, sy, "start"), (ex, ey, "end")]:
            rgb = (self.renderer.start_color if which == "start"
                   else self.renderer.end_color)
            dot = QGraphicsEllipseItem(x - 14, y - 14, 28, 28, self.trajectory_item)
            dot.setBrush(QBrush(QColor(*rgb)))
            dot.setPen(QPen(QColor(255, 255, 255, 200), 2))
            # 不拦截鼠标事件，滚轮/拖拽穿透到轨迹本身
            dot.setAcceptedMouseButtons(Qt.NoButton)
            dot.setFlag(QGraphicsItem.ItemIsSelectable, False)
            self._start_end_dots.append((dot, which))

        # 关键节点（scene.clear 已移除旧图形，重置列表即可）
        self._node_items = []
        self._rebuild_node_items()

        # 重置视图 + 刷新
        self.view.resetTransform()
        self.view.fitInView(self.scene.sceneRect(), Qt.KeepAspectRatio)
        self.scene.update()
        self.view.viewport().update()

        self.btn_render.setEnabled(True)
        self._apply_segments_to_ui()   # 新轨迹 → 分段按 renderer.segments 刷新状态
        self._reset_undo_baseline()    # 换轨迹后旧的撤销点全部失效
        self.statusBar().showMessage(
            f"已加载: {path.name}  |  轨迹点: {len(self.renderer.points)}  |  "
            f"里程: {self.renderer.cum_dist[-1]/1000:.2f} km  |  "
            f"爬升: {self.renderer.cum_ascent[-1]:.1f} m  |  "
            f"时长: {format_duration(self.renderer.total_active_s)}"
        )

    def on_reset_layout(self):
        if self.current_kml_path is None:
            return
        try:
            if self._sub_mode:
                # 子轨迹模式：按完整轨迹布局重新派生一份子轨迹布局，保留选区
                full = self._full_layout or self._collect_layout()
                self._sub_layout = self._sub_layout_from_full(full)
                self._reload_with(self._sub_layout, self._sub_range)
            else:
                self._load_kml(self.current_kml_path)
        except Exception as e:
            QMessageBox.warning(self, "警告", f"重置失败:\n{e}")
            return
        self._mark_dirty()   # 重置布局 = 丢弃用户编辑，工程变脏

    # ── 渲染前边界检查 ──

    def _check_and_fix_bounds(self) -> bool:
        """轨迹/面板超出输出画布时提醒。返回 False 表示取消渲染。"""
        r = self.renderer
        w, h = r.width, r.height
        pad = 20  # 线宽/抗锯齿的视觉容差

        x0, y0, x1, y1 = r.get_bounds()
        traj_bad = x0 < -pad or y0 < -pad or x1 > w + pad or y1 > h + pad

        pw = _panel_span_w(r)
        ph = _panel_span_h(r)
        px, py = r.panel_pos
        # 背景条向外扩的部分也占画布空间，故起点按边距左/上偏移后判定
        panel_pad = r.panel_bg_pad * r.panel_scale
        panel_bad = (px - panel_pad < -2 or py - panel_pad < -2
                     or px - panel_pad + pw > w + 2
                     or py - panel_pad + ph > h + 2)

        if not (traj_bad or panel_bad):
            return True

        msgs = []
        if traj_bad:
            msgs.append(f"轨迹范围 ({x0:.0f},{y0:.0f})~({x1:.0f},{y1:.0f}) "
                        f"超出画布 {w}×{h}")
        if panel_bad:
            msgs.append(f"数据面板 ({px:.0f},{py:.0f})+{pw:.0f}×{ph:.0f} "
                        f"超出画布 {w}×{h}")
        ret = QMessageBox.warning(
            self, "内容超出输出画布",
            "\n".join(msgs) + "\n\n超出部分在生成的视频中会被裁剪。\n"
            "是否自动调整以完整显示？\n\n"
            "[是] 自动缩放居中  [否] 按当前状态渲染  [取消] 停止渲染",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
        if ret == QMessageBox.Yes:
            if traj_bad:
                self._auto_fit_trajectory()
            if panel_bad:
                self._auto_fit_panel()
            return True
        return ret == QMessageBox.No

    def _auto_fit_trajectory(self):
        """把轨迹缩放/平移到画布内居中（保留 60px 边距），并同步 GUI。"""
        r = self.renderer
        if not r.base_projected:
            return
        xs = [p[0] for p in r.base_projected]
        ys = [p[1] for p in r.base_projected]
        bx0, bx1 = min(xs), max(xs)
        by0, by1 = min(ys), max(ys)
        bw, bh = bx1 - bx0, by1 - by0
        if bw <= 0 or bh <= 0:
            return
        m = 60
        s = max(0.05, min((r.width - 2 * m) / bw, (r.height - 2 * m) / bh))
        # 映射 x -> C + s*(x-C) + offset，令 base 包围盒中心映射到画布中心
        bcx, bcy = (bx0 + bx1) / 2, (by0 + by1) / 2
        Cx, Cy = r.trajectory_center
        off_x = r.width / 2 - (Cx + s * (bcx - Cx))
        off_y = r.height / 2 - (Cy + s * (bcy - Cy))
        r.trajectory_scale = s
        r.trajectory_offset = (off_x, off_y)
        # 同步 GUI item（Qt 映射 scene = pos + O + s*(x-O)，O=anchor=C）
        self.trajectory_item.setScale(s)
        self.trajectory_item.setPos(off_x, off_y)
        self.trajectory_item._sync()
        self.scene.update()
        self.view.viewport().update()

    def _auto_fit_panel(self):
        """把数据面板平移回画布内（左上优先）。"""
        r = self.renderer
        pw = _panel_span_w(r)
        ph = _panel_span_h(r)
        px = min(max(r.panel_pos[0], 8), max(8, r.width - pw - 8))
        py = min(max(r.panel_pos[1], 8), max(8, r.height - ph - 8))
        r.panel_pos = (px, py)
        self.panel_item.setPos(px, py)
        self.panel_item._sync()

    # ── 视频生成 ──

    def on_render(self):
        if self.renderer is None:
            return
        # 渲染前边界检查：超出画布的内容会被裁掉，提前提醒并可一键适配
        if not self._check_and_fix_bounds():
            return

        # 起始目录 = 上次保存目录（无则桌面），文件名用时间戳
        start_dir = self._last_save_dir
        if not start_dir or not Path(start_dir).is_dir():
            start_dir = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
        if not start_dir:
            start_dir = str(Path.home() / "Desktop")
        default_name = "dashboard_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".mov"
        if self._sub_mode and self._sub_range:
            # 子轨迹：时间戳命名与完整仪表盘一致，末尾追加该段在完整轨迹
            # 成片里的起始位置（分:秒:帧），导入剪辑软件后按它对齐原片
            tc = self._sub_timecode()
            if tc:
                default_name = default_name[:-4] + f"_{tc}.mov"
        out_str, _ = QFileDialog.getSaveFileName(
            self, "保存视频",
            str(Path(start_dir) / default_name),
            "MOV with alpha (*.mov)")
        out_str = out_str.strip()
        if not out_str:
            return
        out_path = Path(out_str)
        # 记住本次目录，作为下次对话框的起始位置
        self._last_save_dir = str(out_path.parent)

        self.btn_render.setEnabled(False)
        self.btn_export_parts.setEnabled(False)
        self.btn_abort.setEnabled(True)          # 渲染中允许终止
        self.progress.setValue(0)
        fps = self.spin_fps.value()
        dur = self._default_duration_seconds()
        rscale = self.combo_render_scale.currentData() or 1
        max_dur = _PREVIEW_MAX_S if self.chk_preview.isChecked() else 0
        self.worker = RenderWorker(self.renderer, out_path, fps, dur, rscale,
                                   max_dur)
        self.worker.progress.connect(
            lambda done, t: self.progress.setValue(int(done / t * 100)))
        self.worker.finished_ok.connect(self._on_render_done)
        self.worker.failed.connect(self._on_render_fail)
        self.worker.cancelled.connect(self._on_render_cancelled)
        self.statusBar().showMessage("正在渲染视频...")
        # 渲染期间锁定画布，防止中途拖拽导致前后帧不一致
        self.view.setEnabled(False)
        self.worker.start()

    def _on_abort_render(self):
        """用户点击「终止」：置标志 + 立即禁用按钮防重复点击，等待 worker 取消回调。"""
        if self.parts_worker is not None:
            self.btn_abort.setEnabled(False)
            self.btn_abort.setText("终止中…")
            self.parts_worker.cancel()
            return
        if self.worker is None:
            return
        self.btn_abort.setEnabled(False)
        self.btn_abort.setText("终止中…")
        self.worker.cancel()

    def _on_render_cancelled(self):
        self.btn_abort.setEnabled(False)
        self.btn_abort.setText("⛔ 终止")
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.statusBar().showMessage("⛔ 渲染已终止")

    def _on_render_done(self, path: str):
        self.btn_abort.setEnabled(False)
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.progress.setValue(100)
        size_mb = Path(path).stat().st_size / 1024 / 1024
        self.statusBar().showMessage(f"✅ 完成: {path}  ({size_mb:.1f} MB)")
        QMessageBox.information(
            self, "完成", f"视频已保存\n{path}\n\n大小: {size_mb:.1f} MB")

    def _on_render_fail(self, err: str):
        self.btn_abort.setEnabled(False)
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.statusBar().showMessage("❌ 渲染失败")
        QMessageBox.critical(self, "渲染失败", err)

    # ── 分件导出（当前显示的组件各出一个透明 MOV）──

    def _collect_part_rects(self, r) -> list:
        """当前显示组件在 1× 画布上的裁剪区域
        [(文件名, (x, y, w, h), layer_key), ...]。

        layer_key 对应 renderer.render_frame 的 only_layer：分件导出时每个组件
        只渲自己这一层，其他组件整体不画，避免矩形互相重叠时把别人的画面带出来。
        """
        cw, ch = float(r.width), float(r.height)

        def clip(x, y, w, h, pad=0.0):
            x0, y0 = max(0.0, x - pad), max(0.0, y - pad)
            x1, y1 = min(cw, x + w + pad), min(ch, y + h + pad)
            if x1 - x0 < 2 or y1 - y0 < 2:
                return None
            return (x0, y0, x1 - x0, y1 - y0)

        parts = []
        # 轨迹：包围盒 + 当前位置标记/节点标签的余量
        bx0, by0, bx1, by1 = r.get_bounds()
        ts = max(0.25, float(r.trajectory_scale))
        # 先按经验值给一个 pad（兜底）
        pad = max(24.0, r.position_size * ts * 0.75,
                  r.node_font_size * ts * 1.5)
        # 关键节点标签实际占位并入包围盒：估算每个节点标签的文字宽度，
        # 把它从轨迹折线外扩出去，避免分件导出时把中文名字截掉一半
        nts = ts if getattr(r, "node_scale_with_track", True) else 1.0
        char_w = float(r.node_font_size) * nts          # 中文每个字 ≈ 一个全角字宽
        pad_x_node = 6.0 * nts                           # 标签胶囊左右 padding
        gap = (float(r.node_radius) + 4.0) * nts          # 圆点到标签起点的间距
        label_top = 22.0 * nts                            # 标签在圆点上方 22px
        for name, nx, ny, side in r.get_node_projected():
            tw = char_w * max(1, len(name)) + pad_x_node * 2.0
            # 文字胶囊的垂直范围：圆点上方 label_top 起，往下覆盖字高 + pad
            ly0 = ny - label_top - float(r.node_font_size) * nts * 0.6
            ly1 = ny - label_top + float(r.node_font_size) * nts * 0.6
            if side == "left":
                # 靠左：标签右边缘 = nx - gap，向左伸 tw
                lx0 = nx - gap - tw
                lx1 = nx - gap
            else:
                # 靠右：标签左边缘 = nx + gap，向右伸 tw
                lx0 = nx + gap
                lx1 = nx + gap + tw
            bx0 = min(bx0, lx0); bx1 = max(bx1, lx1)
            by0 = min(by0, ly0); by1 = max(by1, ly1)
        box = clip(bx0, by0, bx1 - bx0, by1 - by0, pad)
        if box:
            parts.append(("dashboard_01_轨迹", box, "track"))
        # 地图导航
        if r.show_map:
            size = float(r.map_size) * float(r.map_scale)
            box = clip(r.map_pos[0], r.map_pos[1], size, size)
            if box:
                parts.append(("dashboard_02_地图导航", box, "map"))
        # 数据面板（背景条向外扩的部分也要包含）
        pad = float(r.panel_bg_pad) * float(r.panel_scale)
        box = clip(r.panel_pos[0], r.panel_pos[1],
                   _panel_span_w(r), _panel_span_h(r), pad)
        if box:
            parts.append(("dashboard_03_数据面板", box, "panel"))
        # 动态坡度仪
        if r.show_slope_gauge:
            gw, gh = gauge_footprint(r.gauge_style, r.slope_gauge_size)
            box = clip(r.slope_gauge_pos[0], r.slope_gauge_pos[1], gw, gh)
            if box:
                parts.append(("dashboard_04_坡度仪", box, "gauge"))
        # 海拔一览图
        if r.show_elev_profile:
            box = clip(r.elev_profile_pos[0], r.elev_profile_pos[1],
                       r.elev_profile_w, r.elev_profile_h)
            if box:
                parts.append(("dashboard_05_海拔图", box, "elev"))
        # 时间海拔条（含走路驴向上/向两侧的余量）
        if r.show_time_elev_bar:
            mh = max(8.0, float(r.time_bar_marker_size))
            pad_x = mh
            top = mh * 1.1 + 8.0
            box = clip(r.time_elev_bar_pos[0] - pad_x,
                       r.time_elev_bar_pos[1] - top,
                       r.time_elev_bar_w + 2.0 * pad_x,
                       r.time_elev_bar_h + top)
            if box:
                parts.append(("dashboard_08_时间海拔条", box, "timebar"))
        # 进度环
        if r.show_progress_ring:
            rw, rh = ring_footprint(r.progress_ring_style, r.progress_ring_size)
            box = clip(r.progress_ring_pos[0], r.progress_ring_pos[1], rw, rh)
            if box:
                parts.append(("dashboard_06_进度环", box, "ring"))
        # 心率卡
        if r.show_heart_card:
            box = clip(r.hr_card_pos[0], r.hr_card_pos[1],
                       r.hr_card_w, r.hr_card_h)
            if box:
                parts.append(("dashboard_07_心率卡", box, "heart"))
        return parts

    def _ask_export_parts(self, parts: list):
        """弹窗勾选要导出的分件；默认全选。返回选中列表，取消返回 None。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("选择要导出的分件")
        dlg.setMinimumWidth(340)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("勾选要单独导出的组件（默认全部勾选）："))
        checks = []
        for name, rect, key in parts:
            cb = QCheckBox(name.split("_", 2)[-1])
            cb.setChecked(True)
            lay.addWidget(cb)
            checks.append((cb, (name, rect, key)))
        row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_none = QPushButton("全不选")
        row.addWidget(btn_all)
        row.addWidget(btn_none)
        row.addStretch(1)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("开始导出")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        lay.addWidget(bb)

        def _set_all(v):
            for cb, _p in checks:
                cb.setChecked(v)

        btn_all.clicked.connect(lambda: _set_all(True))
        btn_none.clicked.connect(lambda: _set_all(False))
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        if dlg.exec_() != QDialog.Accepted:
            return None
        return [p for cb, p in checks if cb.isChecked()]

    def on_export_parts(self):
        """选目录 → 建时间戳文件夹 → 把当前显示的组件各导出一个透明 MOV。"""
        if self.renderer is None:
            return
        parts = self._collect_part_rects(self.renderer)
        if not parts:
            QMessageBox.information(self, "提示", "当前没有可导出的仪表盘组件")
            return
        parts = self._ask_export_parts(parts)
        if parts is None:
            return
        if not parts:
            QMessageBox.information(self, "提示", "请至少勾选一个组件")
            return
        start_dir = self._last_save_dir
        if not start_dir or not Path(start_dir).is_dir():
            start_dir = QStandardPaths.writableLocation(
                QStandardPaths.DesktopLocation) or str(Path.home())
        parent = QFileDialog.getExistingDirectory(
            self, "选择保存位置（会在其中新建时间戳文件夹）", str(start_dir))
        if not parent:
            return
        parent = Path(parent)
        self._last_save_dir = str(parent)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # 子轨迹模式：与普通渲染一致，文件夹名末尾追加该段在完整轨迹
        # 成片里的起始位置（分:秒:帧），便于导入剪辑软件后按它对齐原片
        tc = self._sub_timecode() if (self._sub_mode and self._sub_range) else ""
        base_dir = f"dashboard_{stamp}" + (f"_{tc}" if tc else "")
        out_dir = parent / base_dir
        n = 1
        while out_dir.exists():
            out_dir = parent / f"{base_dir}_{n}"
            n += 1
        fps = self.spin_fps.value()
        dur = self._default_duration_seconds()
        rscale = self.combo_render_scale.currentData() or 1
        max_dur = _PREVIEW_MAX_S if self.chk_preview.isChecked() else 0
        self.btn_render.setEnabled(False)
        self.btn_export_parts.setEnabled(False)
        self.btn_abort.setEnabled(True)
        self.progress.setValue(0)
        self.parts_worker = PartsExportWorker(
            self.renderer, out_dir, parts, fps, dur, rscale, max_dur)
        self.parts_worker.progress.connect(
            lambda done, t: self.progress.setValue(int(done / max(1, t) * 100)))
        self.parts_worker.finished_ok.connect(self._on_parts_done)
        self.parts_worker.failed.connect(self._on_parts_fail)
        self.parts_worker.cancelled.connect(self._on_parts_cancelled)
        preview_tag = "（预览模式，仅前 60 秒）" if max_dur else ""
        self.statusBar().showMessage(
            f"正在分件导出 {len(parts)} 个组件视频{preview_tag} → {out_dir.name}")
        self.view.setEnabled(False)
        self.parts_worker.start()

    def _on_parts_done(self, folder: str, files: list):
        self.parts_worker = None
        self.btn_abort.setEnabled(False)
        self.btn_abort.setText("⛔ 终止")
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.progress.setValue(100)
        names = "\n".join(Path(f).name for f in files)
        self.statusBar().showMessage(f"✅ 分件导出完成: {folder}")
        QMessageBox.information(
            self, "分件导出完成",
            f"已导出 {len(files)} 个组件视频：\n{folder}\n\n{names}")

    def _on_parts_fail(self, err: str):
        self.parts_worker = None
        self.btn_abort.setEnabled(False)
        self.btn_abort.setText("⛔ 终止")
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.statusBar().showMessage("❌ 分件导出失败")
        QMessageBox.critical(self, "分件导出失败", err)

    def _on_parts_cancelled(self):
        self.parts_worker = None
        self.btn_abort.setEnabled(False)
        self.btn_abort.setText("⛔ 终止")
        self.btn_render.setEnabled(True)
        self.btn_export_parts.setEnabled(True)
        self.view.setEnabled(True)
        self.statusBar().showMessage("⛔ 分件导出已终止")

    # ── 会话保存 ──

    def _collect_layout(self):
        """收集当前画布（完整轨迹或子轨迹）的全部渲染状态 → 工程数据 dict。"""
        data = {
            "version": 1,
            "kml_path": (str(self.current_kml_path)
                         if self.current_kml_path else None),
            "canvas": [self._cw, self._ch],
            "line_width": (self.renderer.trajectory_width
                           if self.renderer else 16),
            "node_font_size": (self.renderer.node_font_size
                               if self.renderer else 41),
            "node_radius": (self.renderer.node_radius
                            if self.renderer else 8.0),
            "node_text_alpha_pct": (self.renderer.node_text_alpha_pct
                                    if self.renderer else 100.0),
            "node_text_color": (list(self.renderer.node_text_color)
                                if self.renderer else [255, 255, 255]),
            "node_scale_with_track": (self.renderer.node_scale_with_track
                                      if self.renderer else True),
            "position_style": (self.renderer.position_style
                               if self.renderer else "donkey"),
            "position_size": (self.renderer.position_size
                              if self.renderer else 48.0),
            "node_color": (list(self.renderer.node_color)
                           if self.renderer else [255, 200, 60]),
            "node_label_bg_color": (list(self.renderer.node_label_bg_color)
                                    if self.renderer else [0, 0, 0]),
            "node_label_bg_alpha": (self.renderer.node_label_bg_alpha
                                    if self.renderer else 45.0),
            "unvisited_color": (list(self.renderer.unvisited_color)
                                if self.renderer else [180, 100, 255]),
            "visited_color": (list(self.renderer.visited_color)
                              if self.renderer else [255, 70, 70]),
            "start_color": (list(self.renderer.start_color)
                            if self.renderer else [100, 240, 120]),
            "end_color": (list(self.renderer.end_color)
                          if self.renderer else [240, 80, 80]),
            "fps": self.spin_fps.value(),
            "seg_fps": self._seg_fps,
            "seg_traj_style": self._seg_traj_style,
            "render_scale": (self.combo_render_scale.currentData() or 1),
            "panel_fields": (list(self.renderer.panel_fields)
                             if self.renderer
                             else list(HS.PANEL_FIELD_NAMES)),
            "panel_bg_w": (self.renderer.panel_bg_w
                           if self.renderer else 320.0),
            "panel_bg_pad": (self.renderer.panel_bg_pad
                             if self.renderer else 0.0),
            "panel_bg_color": (list(self.renderer.panel_bg_color)
                               if self.renderer else [128, 128, 128]),
            "panel_bg_alpha_pct": (self.renderer.panel_bg_alpha_pct
                                   if self.renderer else 45.0),
            # 节点写 JSON 友好的 list，带方向时保留第 4 位
            "key_nodes": (HS.nodes_payload(self.renderer.key_nodes)
                          if self.renderer else []),
            # segments 用新 dict 格式（cuts / durations）
            "segments": ({"cuts": list(self.renderer.segments[0]),
                           "durations": list(self.renderer.segments[1])}
                         if (self.renderer and self.renderer.segments) else None),
            "show_map": (self.renderer.show_map if self.renderer else False),
            "map_zoom": (self.renderer.map_zoom if self.renderer else 15),
            "map_shape": (self.renderer.map_shape if self.renderer else "rect"),
            "map_style": (self.renderer.map_style
                          if self.renderer else "standard"),
            "map_traj_style": (self.renderer.map_traj_style
                               if self.renderer else "contrast"),
            "map_text_delta": (self.renderer.map_text_delta
                               if self.renderer else 0),
            "map_arrow_size": (self.renderer.map_arrow_size
                               if self.renderer else 14),
            "map_arrow_style": (self.renderer.map_arrow_style
                                if self.renderer else "arrow"),
            "map_donkey_twist": (self.renderer.map_donkey_twist
                                 if self.renderer else True),
            "map_heading_up": (self.renderer.map_heading_up
                               if self.renderer else False),
            "map_show_trajectory": (self.renderer.map_show_trajectory
                                    if self.renderer else False),
            "map_traj_ahead_m": (self.renderer.map_traj_ahead_m
                                 if self.renderer else 0.0),
            "show_slope_gauge": (self.renderer.show_slope_gauge
                                 if self.renderer else False),
            "slope_gauge_size": (self.renderer.slope_gauge_size
                                 if self.renderer else 140.0),
            "slope_gauge_pos": (list(self.renderer.slope_gauge_pos)
                                if self.renderer else [40.0, 880.0]),
            "gauge_label_size": (self.renderer.gauge_label_size
                                 if self.renderer else 20.0),
            "gauge_value_size": (self.renderer.gauge_value_size
                                 if self.renderer else 24.0),
            "gauge_value_dy": (self.renderer.gauge_value_dy
                               if self.renderer else 0.0),
            "gauge_label_dy": (self.renderer.gauge_label_dy
                               if self.renderer else 0.0),
            "gauge_fill_alpha_pct": (self.renderer.gauge_fill_alpha_pct
                                     if self.renderer else 85.0),
            "gauge_brightness_pct": (self.renderer.gauge_brightness_pct
                                     if self.renderer else 82.0),
            "gauge_edge_top_color": (list(self.renderer.gauge_edge_top_color)
                                     if self.renderer else list(GAUGE_WARM_DEFAULT)),
            "gauge_edge_bottom_color": (list(self.renderer.gauge_edge_bottom_color)
                                        if self.renderer else list(GAUGE_COLD_DEFAULT)),
            "gauge_style": (self.renderer.gauge_style
                            if self.renderer else "arc"),
            "show_elev_profile": (self.renderer.show_elev_profile
                                  if self.renderer else True),
            "elev_profile_w": (self.renderer.elev_profile_w
                               if self.renderer else 360.0),
            "elev_profile_h": (self.renderer.elev_profile_h
                               if self.renderer else 190.0),
            "elev_title_scale": (self.renderer.elev_title_scale
                                 if self.renderer else 1.0),
            "elev_stat_scale": (self.renderer.elev_stat_scale
                                if self.renderer else 1.0),
            "elev_axis_scale": (self.renderer.elev_axis_scale
                                if self.renderer else 1.0),
            "elev_profile_pos": (list(self.renderer.elev_profile_pos)
                                 if self.renderer else [1536.0, 866.0]),
            "show_time_elev_bar": (self.renderer.show_time_elev_bar
                                   if self.renderer else False),
            "time_elev_bar_style": (self.renderer.time_elev_bar_style
                                    if self.renderer else "strip"),
            "time_elev_bar_w": (self.renderer.time_elev_bar_w
                                if self.renderer else 1760.0),
            "time_elev_bar_h": (self.renderer.time_elev_bar_h
                                if self.renderer else 90.0),
            "time_elev_bar_pos": (list(self.renderer.time_elev_bar_pos)
                                  if self.renderer else [80.0, 940.0]),
            "time_bar_bg_color": (list(self.renderer.time_bar_bg_color)
                                  if self.renderer else [14, 18, 26]),
            "time_bar_bg_alpha": (self.renderer.time_bar_bg_alpha
                                  if self.renderer else 35.0),
            "time_bar_border_color": (list(self.renderer.time_bar_border_color)
                                      if self.renderer else [255, 255, 255]),
            "time_bar_border_alpha": (self.renderer.time_bar_border_alpha
                                      if self.renderer else 14.0),
            "time_bar_walk_color": (list(self.renderer.time_bar_walk_color)
                                    if self.renderer else [255, 205, 80]),
            "time_bar_unwalk_alpha": (self.renderer.time_bar_unwalk_alpha
                                      if self.renderer else 45.0),
            "time_bar_area": (self.renderer.time_bar_area
                              if self.renderer else True),
            "time_bar_area_alpha": (self.renderer.time_bar_area_alpha
                                    if self.renderer else 16.0),
            "time_bar_walk_fill_h": (self.renderer.time_bar_walk_fill_h
                                     if self.renderer else 0.0),
            "time_bar_walk_fill_alpha": (
                self.renderer.time_bar_walk_fill_alpha
                if self.renderer else 100.0),
            "time_bar_line_w": (self.renderer.time_bar_line_w
                                if self.renderer else 3.0),
            "time_bar_node_style": (self.renderer.time_bar_node_style
                                    if self.renderer else "dashed"),
            "time_bar_node_alpha": (self.renderer.time_bar_node_alpha
                                    if self.renderer else 30.0),
            "time_bar_node_font_size": (self.renderer.time_bar_node_font_size
                                        if self.renderer else 18.0),
            "time_bar_marker_size": (self.renderer.time_bar_marker_size
                                     if self.renderer else 34.0),
            "time_bar_cut_path": (self.renderer.time_bar_cut_path
                                  if self.renderer else ""),
            "time_bar_cut_segments": (
                [list(s) for s in self.renderer.time_bar_cut_segments]
                if self.renderer else []),
            "time_bar_cut_total_s": (self.renderer.time_bar_cut_total_s
                                     if self.renderer else 0.0),
            "show_progress_ring": (self.renderer.show_progress_ring
                                   if self.renderer else False),
            "progress_ring_style": (self.renderer.progress_ring_style
                                    if self.renderer else "circle"),
            "progress_ring_size": (self.renderer.progress_ring_size
                                   if self.renderer else 140.0),
            "progress_ring_pos": (list(self.renderer.progress_ring_pos)
                                  if self.renderer else [200.0, 350.0]),
            "ring_progress_color": (list(self.renderer.ring_progress_color)
                                    if self.renderer
                                    else list(RING_PROGRESS_DEFAULT)),
            "show_heart_card": (self.renderer.show_heart_card
                                if self.renderer else True),
            "hr_card_style": (self.renderer.hr_card_style
                              if self.renderer else "pulse"),
            "hr_card_w": (self.renderer.hr_card_w
                          if self.renderer else 300.0),
            "hr_card_h": (self.renderer.hr_card_h
                          if self.renderer else 170.0),
            "hr_card_pos": (list(self.renderer.hr_card_pos)
                            if self.renderer else [1566.0, 350.0]),
            "hr_age": (self.renderer.hr_age if self.renderer else 35.0),
            "hr_rest": (self.renderer.hr_rest if self.renderer else 62.0),
            "hr_vo2max": (self.renderer.hr_vo2max if self.renderer else 42.0),
            "hr_tau_up": (self.renderer.hr_tau_up if self.renderer else 40.0),
            "hr_tau_down": (self.renderer.hr_tau_down
                            if self.renderer else 100.0),
            "hr_alt_k": (self.renderer.hr_alt_k if self.renderer else 0.0),
            "hr_start_bpm": (self.renderer.hr_start_bpm
                             if self.renderer else 70.0),
            "hr_warmup_s": (self.renderer.hr_warmup_s
                            if self.renderer else 60.0),
            "hr_card_bg_color": (list(self.renderer.hr_card_bg_color)
                                 if self.renderer else [14, 18, 26]),
            "hr_card_bg_alpha": (self.renderer.hr_card_bg_alpha
                                 if self.renderer else 87.0),
            "hr_card_border_color": (list(self.renderer.hr_card_border_color)
                                     if self.renderer else [255, 255, 255]),
            "hr_card_border_alpha": (self.renderer.hr_card_border_alpha
                                     if self.renderer else 16.0),
            "hr_card_radius": (self.renderer.hr_card_radius
                               if self.renderer else 13.0),
            "hr_pulse_scale": (self.renderer.hr_pulse_scale
                               if self.renderer else 100.0),
            "hr_pulse_width": (self.renderer.hr_pulse_width
                               if self.renderer else 1.8),
            "hr_pulse_alpha": (self.renderer.hr_pulse_alpha
                               if self.renderer else 63.0),
            "hr_heart_scale": (self.renderer.hr_heart_scale
                               if self.renderer else 100.0),
            "hr_heart_dx": (self.renderer.hr_heart_dx
                            if self.renderer else 0.0),
            "hr_heart_dy": (self.renderer.hr_heart_dy
                            if self.renderer else 0.0),
            "hr_label_dx": (self.renderer.hr_label_dx
                            if self.renderer else 0.0),
            "hr_label_dy": (self.renderer.hr_label_dy
                            if self.renderer else 0.0),
            "hr_value_dx": (self.renderer.hr_value_dx
                            if self.renderer else 0.0),
            "hr_value_dy": (self.renderer.hr_value_dy
                            if self.renderer else 0.0),
            "hr_label_size": (self.renderer.hr_label_size
                              if self.renderer else 10.0),
            "hr_value_size": (self.renderer.hr_value_size
                              if self.renderer else 28.0),
            "hr_unit_size": (self.renderer.hr_unit_size
                             if self.renderer else 9.5),
            "hr_label_color": (list(self.renderer.hr_label_color)
                               if self.renderer else [147, 160, 180]),
            "panel_inner_dx": (self.renderer.panel_inner_dx
                               if self.renderer else 0.0),
            "panel_inner_dy": (self.renderer.panel_inner_dy
                               if self.renderer else 0.0),
            "panel_inner_scale": (self.renderer.panel_inner_scale
                                  if self.renderer else 100.0),
            "gauge_inner_dx": (self.renderer.gauge_inner_dx
                               if self.renderer else 0.0),
            "gauge_inner_dy": (self.renderer.gauge_inner_dy
                               if self.renderer else 0.0),
            "gauge_inner_scale": (self.renderer.gauge_inner_scale
                                  if self.renderer else 100.0),
            "elev_inner_dx": (self.renderer.elev_inner_dx
                              if self.renderer else 0.0),
            "elev_inner_dy": (self.renderer.elev_inner_dy
                              if self.renderer else 0.0),
            "elev_inner_scale": (self.renderer.elev_inner_scale
                                 if self.renderer else 100.0),
            "ring_inner_dx": (self.renderer.ring_inner_dx
                              if self.renderer else 0.0),
            "ring_inner_dy": (self.renderer.ring_inner_dy
                              if self.renderer else 0.0),
            "ring_inner_scale": (self.renderer.ring_inner_scale
                                 if self.renderer else 100.0),
        }
        if self.trajectory_item is not None:
            p = self.trajectory_item.pos()
            data["trajectory"] = {"offset": [p.x(), p.y()],
                                  "scale": self.trajectory_item.scale()}
        if self.panel_item is not None:
            p = self.panel_item.pos()
            data["panel"] = {"pos": [p.x(), p.y()],
                             "scale": self.panel_item._s}
        if self.map_item is not None:
            p = self.map_item.pos()
            data["map"] = {"pos": [p.x(), p.y()],
                           "scale": self.map_item._s}
        return data

    def _collect_project_data(self):
        """工程数据 = 完整轨迹布局 + 子轨迹条目（含子轨迹自己的布局）。

        编辑子轨迹时当前画布就是子轨迹布局，另存进 sub_tracks[0]，
        完整轨迹布局用进入子轨迹前的快照，互不覆盖。
        """
        layout = self._collect_layout()
        if self._sub_mode:
            full = dict(self._full_layout or {})
            full["kml_path"] = layout.get("kml_path")
            full["canvas"] = layout.get("canvas")
            full["sub_tracks"] = ([{"range": list(self._sub_range),
                                    "layout": layout}]
                                  if self._sub_range else [])
            return full
        layout["sub_tracks"] = [
            {"range": list(t.get("range") or []),
             "layout": dict(t.get("layout") or {})}
            for t in self._sub_tracks if t.get("range")]
        return layout

    def _save_current(self):
        """即时持久化当前工程：
        - 已保存工程（current_project_path 非空）→ 写盘到 .kmlproj
        - 未保存工程 → 仅置 dirty 标记（等用户手动保存）
        同时把 last_save_dir（跨工程）写回全局 settings。
        """
        if self.current_project_path is not None:
            try:
                save_project(self.current_project_path,
                             self._collect_project_data())
            except OSError:
                pass   # 保存失败不阻止操作
        else:
            self._mark_dirty()
        # 公共外观设置 + 上次长视频仪表盘完整配置，供下次新建工程继承
        if self.renderer is not None and not self._sub_mode:
            data = self._collect_project_data()
            save_style_defaults(data)
            HS.save_dashboard_defaults("long", data)
        # last_save_dir 跨工程共享，写回全局 settings
        self.settings["last_save_dir"] = self._last_save_dir
        save_global_settings(self.settings)

    def closeEvent(self, event):
        """关闭时：若工程有未保存改动提示用户；最后写全局 settings。"""
        if self._project_dirty:
            if not self._maybe_save_dirty():
                event.ignore()   # 用户取消 → 不关闭
                return
        # 更新全局 settings（last_save_dir / default_canvas）
        self.settings["last_save_dir"] = self._last_save_dir
        self.settings["default_canvas"] = [self._cw, self._ch]
        save_global_settings(self.settings)
        # 公共外观设置 + 上次长视频仪表盘完整配置，供下次新建工程继承
        if self.renderer is not None and not self._sub_mode:
            data = self._collect_project_data()
            save_style_defaults(data)
            HS.save_dashboard_defaults("long", data)
        super().closeEvent(event)


def _setup_crash_log():
    """未捕获异常 / 原生崩溃写入 crash.log，便于事后定位。"""
    import faulthandler
    # 打包版 __file__ 指向临时解压目录，crash.log 写到 exe 旁边才留得住
    if getattr(sys, "frozen", False):
        log_path = Path(sys.executable).with_name("crash.log")
    else:
        log_path = Path(__file__).with_name("crash.log")
    f = open(log_path, "w", encoding="utf-8")
    faulthandler.enable(f)
    sys.excepthook = lambda t, v, tb: (
        traceback.print_exception(t, v, tb),
        traceback.print_exception(t, v, tb, file=f),
    )
    # PyQt5 事件回调里抛的异常不走 excepthook，qFatal 前会打印 stderr；
    # faulthandler 已兜底原生栈，足够定位


def _build_startup_dialog() -> QDialog:
    """启动模式选择：完整轨迹仪表盘 / 逐段视频小仪表盘。"""
    dlg = QDialog()
    dlg.setWindowTitle("KML 轨迹视频")
    dlg.setMinimumWidth(480)
    dlg.setStyleSheet(
        "QDialog{background:#ffffff;}"
        "QLabel#title{font-size:18px;font-weight:600;color:#1f2328;}"
        "QLabel#hint{font-size:12px;color:#6b7280;}"
        "QPushButton{text-align:left;padding:16px 18px;font-size:15px;"
        "border:1px solid #d0d7de;border-radius:10px;background:#f6f8fa;"
        "color:#1f2328;}"
        "QPushButton:hover{background:#eef4ff;border-color:#5a8dee;}"
    )
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(28, 24, 28, 22)
    lay.setSpacing(12)

    title = QLabel("请选择要生成的内容")
    title.setObjectName("title")
    lay.addWidget(title)

    hint = QLabel("完整仪表盘用于整条轨迹的成片；小仪表盘用于素材文件夹里逐段短视频")
    hint.setObjectName("hint")
    lay.addWidget(hint)
    lay.addSpacing(6)

    dlg.mode = "cancel"
    dlg.canvas = None

    def pick(mode: str, canvas=None) -> None:
        dlg.mode = mode
        dlg.canvas = canvas
        dlg.accept()

    btn_full = QPushButton("生成完整仪表盘 · 16:9 横屏    ·    1920×1080")
    btn_full.clicked.connect(lambda: pick("full", (1920, 1080)))
    lay.addWidget(btn_full)

    btn_vertical = QPushButton("生成完整仪表盘 · 9:16 竖屏    ·    1080×1920")
    btn_vertical.clicked.connect(lambda: pick("full", (1080, 1920)))
    lay.addWidget(btn_vertical)

    btn_clip = QPushButton("为每个视频生成小仪表盘    ·    9:16 / 16:9 烧录或透明 MOV")
    btn_clip.clicked.connect(lambda: pick("clip"))
    lay.addWidget(btn_clip)

    return dlg


def _choose_startup_mode():
    dlg = _build_startup_dialog()
    dlg.exec_()
    return dlg.mode, dlg.canvas


def _auto_open_last_project(win, canvas) -> None:
    """启动时自动打开上次工程：画幅与本次所选一致才打开。

    否则停在空白画布，避免选了竖屏却被上次的横屏工程覆盖。
    """
    last_proj = win.settings.get("last_project")
    if not last_proj or not Path(last_proj).exists():
        return
    same_aspect = True
    if canvas is not None:
        try:
            proj_canvas = load_project(Path(last_proj)).get("canvas") or []
            same_aspect = tuple(int(v) for v in proj_canvas) == tuple(canvas)
        except Exception:
            same_aspect = False
    if same_aspect:
        try:
            win._load_project_file(Path(last_proj))
        except Exception as e:
            print(f"自动打开工程失败: {e}", file=sys.stderr)
    else:
        win.statusBar().showMessage(
            f"上次工程画幅与所选画幅不同，已停在空白画布 "
            f"（{win._cw}×{win._ch}）；点「打开工程」可继续上次工程", 10000)


def main():
    import multiprocessing
    multiprocessing.freeze_support()   # 打包后多进程渲染子进程必需
    _setup_crash_log()
    # 启动调试日志：定位打包版崩溃点
    _log = Path(sys.executable).with_name("startup.log") if getattr(sys, "frozen", False) else Path("startup.log")
    def _step(msg):
        try:
            with open(_log, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass
    _step(f"--- 启动 {datetime.now()} ---")
    # 打包后 Qt 平台插件路径修正：PyInstaller 把 plugins 放在 PyQt5/Qt5/plugins/，
    # 但 Qt 默认从 PyQt5/Qt5/bin/platforms/ 找，不设环境变量会导致窗口创建失败
    if getattr(sys, "frozen", False):
        import os
        _base = Path(getattr(sys, "_MEIPASS", ""))
        _step(f"_MEIPASS={_base}")
        _plugin_path = _base / "PyQt5" / "Qt5" / "plugins"
        if _plugin_path.is_dir():
            os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(_plugin_path / "platforms")
            _step(f"QT_QPA_PLATFORM_PLUGIN_PATH={_plugin_path / 'platforms'}")
    _step("创建 QApplication...")
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    _step("QApplication 创建成功")

    _step("弹出启动对话框...")
    mode, canvas = _choose_startup_mode()
    _step(f"启动对话框返回: mode={mode} canvas={canvas}")
    if mode == "cancel":
        return
    if mode == "clip":
        from hud_editor import HudEditor
        win = HudEditor()
        win.show()
        sys.exit(app.exec_())

    win = MainWindow(initial_canvas=canvas)
    win.show()
    _auto_open_last_project(win, canvas)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
