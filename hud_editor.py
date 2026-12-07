"""短视频仪表盘可视化编辑器

流程：选素材目录 → 点片段预览真实画面 → 拖动/滚轮调整各仪表盘 →
保存为预设 → 批量烧录成片（原片 + 仪表盘 + 原声）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image
from PyQt5.QtCore import QPoint, QPointF, QRectF, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QKeySequence, QPainter, QPen
from PyQt5.QtWidgets import (QApplication, QComboBox, QDialog, QDoubleSpinBox,
                             QFileDialog, QGridLayout, QHBoxLayout,
                             QLabel, QListWidget,
                             QListWidgetItem, QMainWindow, QMessageBox,
                             QPushButton, QProgressBar, QShortcut, QSlider,
                             QSpinBox, QTextEdit, QVBoxLayout, QWidget)

from appearance_dialog import AppearanceDialog
from dashboard_skia import (hr_hit_regions, hr_move_element, hr_scale_element,
                            hr_snap_guides)
from node_editor import NodeEditorDialog
from track_map_dialog import TrackMapDialog
import clip_hud as C
import hud_style as HS
import renderer as R


def pil_to_qimage(img: Image.Image) -> QImage:
    img = img.convert("RGBA")
    buf = img.tobytes("raw", "RGBA")
    return QImage(buf, img.width, img.height, QImage.Format_RGBA8888).copy()


# 每个组件：canonical key → (显示名, 启用开关属性)
COMPONENTS = [
    ("track", "轨迹", "show_trajectory"),
    ("panel", "数据面板", None),
    ("gauge", "坡度仪", "show_slope_gauge"),
    ("ring", "进度环", "show_progress_ring"),
    ("elev", "海拔剖面", "show_elev_profile"),
    ("timebar", "时间海拔条", "show_time_elev_bar"),
    ("heart", "心率卡", "show_heart_card"),
]

# 配置项定义来自 hud_style，完整仪表盘与小仪表盘共用同一套
PANEL_FIELD_NAMES = HS.PANEL_FIELD_NAMES
STYLE_KEYS = HS.STYLE_KEYS
HR_MODEL_KEYS = HS.HR_MODEL_KEYS

# 短视频仪表盘工程文件：记录素材目录、片段勾选与各画幅的仪表盘设计
PROJECT_SUFFIX = ".hudproj"
LAST_PROJECT_PATH = HS.STYLE_DEFAULTS_PATH.with_name("hud_editor_last.json")
# 全局最近工程列表（用户目录 %APPDATA%\KmlPath），完整仪表盘也读同一份
RECENT_PATH = HS.STYLE_DEFAULTS_PATH.with_name("recent_projects.json")


class HudCanvas(QWidget):
    """预览画布：原片中间帧 + 仪表盘，可拖拽移动、滚轮缩放。"""

    changed = pyqtSignal()
    selected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.base = QImage()
        self.hud_img = QImage()
        self.hud: C.DashboardHud | None = None
        self.renderer: R.Renderer | None = None
        self.ratio = "16:9"
        self.current = ""
        self.current_part = None
        self._guides = []
        self._guide_box = None
        self._inner_active = False
        self._inner_key = ""
        self._inner_start = None
        self._inner_origin = (0.0, 0.0)
        self._drag: tuple[str, QPoint, str | None] | None = None
        self.setMinimumSize(420, 420)
        self.setMouseTracking(True)

    # ── 数据 ──
    def set_images(self, base: QImage, hud_img: QImage,
                   hud: C.DashboardHud, ratio: str) -> None:
        self.base = base
        self.hud_img = hud_img
        self.hud = hud
        self.renderer = hud.r
        self.ratio = ratio
        self.update()

    def reset(self) -> None:
        self.base = QImage()
        self.hud_img = QImage()
        self.hud = None
        self.renderer = None
        self.current = ""
        self.current_part = None
        self._guides = []
        self._guide_box = None
        self._inner_active = False
        self.update()

    def _view_scale(self) -> float:
        if not self.renderer:
            return 1.0
        bw, bh = self.renderer.width, self.renderer.height
        return max(0.01, min((self.width() - 24) / bw, (self.height() - 24) / bh))

    def _origin(self) -> QPoint:
        s = self._view_scale()
        ox = (self.width() - self.renderer.width * s) / 2
        oy = (self.height() - self.renderer.height * s) / 2
        return QPoint(int(ox), int(oy))

    def _to_canvas(self, p: QPoint) -> QPoint:
        s = self._view_scale()
        o = self._origin()
        return QPoint(int((p.x() - o.x()) / s), int((p.y() - o.y()) / s))

    # ── 组件包围盒（画布坐标，未缩放） ──
    def comp_rect(self, key: str) -> QRectF | None:
        r = self.renderer
        if r is None:
            return None
        if key == "panel":
            n = len(r.panel_fields) or 1
            h = (18 + (n - 1) * 32 + 26 + 30) * r.panel_scale
            w = r.panel_bg_w * r.panel_scale
            pad = r.panel_bg_pad * r.panel_scale
            return QRectF(r.panel_pos[0] - pad, r.panel_pos[1] - pad,
                          w + 2 * pad, h + 2 * pad)
        if key == "track":
            x0, y0, x1, y1 = r.get_bounds()
            return QRectF(x0, y0, max(1.0, x1 - x0), max(1.0, y1 - y0))
        if key == "gauge":
            fw, fh = R.gauge_footprint(r.gauge_style, r.slope_gauge_size)
            return QRectF(*r.slope_gauge_pos, fw, fh)
        if key == "ring":
            fw, fh = R.ring_footprint(r.progress_ring_style,
                                      r.progress_ring_size)
            return QRectF(*r.progress_ring_pos, fw, fh)
        if key == "elev":
            return QRectF(*r.elev_profile_pos, r.elev_profile_w,
                          r.elev_profile_h)
        if key == "timebar":
            return QRectF(*r.time_elev_bar_pos, r.time_elev_bar_w,
                          r.time_elev_bar_h)
        if key == "heart":
            return QRectF(*r.hr_card_pos, r.hr_card_w, r.hr_card_h)
        return None

    def _visible(self, key: str) -> bool:
        r = self.renderer
        if r is None:
            return False
        flags = {"panel": bool(r.panel_fields),
                 "track": bool(self.hud and self.hud.show_trajectory),
                 "gauge": r.show_slope_gauge,
                 "ring": r.show_progress_ring,
                 "elev": r.show_elev_profile,
                 "timebar": r.show_time_elev_bar,
                 "heart": r.show_heart_card}
        return flags.get(key, False)

    def _hit(self, canvas: QPoint) -> str:
        for key in reversed([k for k, _, _ in COMPONENTS]):
            rect = self.comp_rect(key)
            if rect and self._visible(key) and rect.contains(canvas):
                return key
        return ""

    def _heart_regions(self):
        r = self.renderer
        if r is None or not r.show_heart_card:
            return {}
        return hr_hit_regions(r, r.preview_index())

    def _heart_part_at(self, canvas: QPoint):
        r = self.renderer
        if r is None:
            return None
        local = QPoint(int(canvas.x() - r.hr_card_pos[0]),
                       int(canvas.y() - r.hr_card_pos[1]))
        regions = self._heart_regions()
        for part in ("heart", "value", "label"):
            if part in regions:
                x0, y0, x1, y1 = regions[part]
                if QRectF(x0, y0, x1 - x0, y1 - y0).contains(local):
                    return part
        return None

    def _heart_part_rect(self, part: str):
        r = self.renderer
        regions = self._heart_regions()
        if r is None or part not in regions:
            return None
        x0, y0, x1, y1 = regions[part]
        return QRectF(r.hr_card_pos[0] + x0, r.hr_card_pos[1] + y0,
                      x1 - x0, y1 - y0)

    # ── 组件内部内容（整体偏移/缩放） ──
    def _inner_rect(self, key: str):
        rect = self.comp_rect(key)
        if rect is None:
            return None
        p = min(12.0, min(rect.width(), rect.height()) * 0.25)
        return rect.adjusted(p, p, -p, -p)

    def _inner_hit(self, key: str, canvas: QPoint) -> bool:
        rect = self._inner_rect(key)
        return bool(rect and rect.width() > 4
                    and rect.contains(QPointF(canvas)))

    def _inner_unit(self, key: str) -> float:
        r = self.renderer
        if key == "panel":
            return max(1e-6, float(r.panel_scale))
        if key == "gauge":
            return max(1e-6, float(r.slope_gauge_size) / 100.0)
        if key == "ring":
            return max(1e-6, float(r.progress_ring_size) / 100.0)
        return 1.0

    def _inner_values(self, key: str):
        return (float(getattr(self.renderer, key + "_inner_dx", 0.0)),
                float(getattr(self.renderer, key + "_inner_dy", 0.0)),
                float(getattr(self.renderer, key + "_inner_scale", 100.0)))

    def _inner_set(self, key: str, dx: float, dy: float, scl: float) -> None:
        setattr(self.renderer, key + "_inner_dx", dx)
        setattr(self.renderer, key + "_inner_dy", dy)
        setattr(self.renderer, key + "_inner_scale", scl)

    # ── 交互 ──
    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton or self.renderer is None:
            return
        canvas = self._to_canvas(ev.pos())
        key = self._hit(canvas)
        part = self._heart_part_at(canvas) if key == "heart" else None
        self.current = key
        self.current_part = part
        self.selected.emit(key)
        self._inner_active = False
        self._guides = []
        self._guide_box = None
        if key and part is None and key != "track" and self._inner_hit(key, canvas):
            self._inner_active = True
            self._inner_key = key
            self._inner_start = ev.pos()
            self._inner_origin = self._inner_values(key)[:2]
            self._drag = None
            self.update()
            return
        self._drag = (key, ev.pos(), part) if key else None
        self.update()

    def mouseMoveEvent(self, ev):
        if self._inner_active and self.renderer is not None:
            s = self._view_scale()
            unit = self._inner_unit(self._inner_key)
            delta = ev.pos() - self._inner_start
            dx = self._inner_origin[0] + delta.x() / s / unit
            dy = self._inner_origin[1] + delta.y() / s / unit
            tol = 5.0 / unit
            snap_v, snap_h = abs(dx) <= tol, abs(dy) <= tol
            if snap_v:
                dx = 0.0
            if snap_h:
                dy = 0.0
            self._guides = [d for d, on in (("v", snap_v), ("h", snap_h)) if on]
            rect = self.comp_rect(self._inner_key)
            self._guide_box = ((rect.x(), rect.y(), rect.width(),
                                rect.height()) if rect else None)
            self._inner_set(self._inner_key, dx, dy,
                            self._inner_values(self._inner_key)[2])
            self.changed.emit()
            self.update()
            return
        if not self._drag or self.renderer is None:
            return
        key, start, part = self._drag
        s = self._view_scale()
        dx = (ev.pos().x() - start.x()) / s
        dy = (ev.pos().y() - start.y()) / s
        if part is not None:
            hr_move_element(self.renderer, part, dx, dy,
                            self.renderer.preview_index())
            _gdx, _gdy, self._guides = hr_snap_guides(
                self.renderer, part, self.renderer.preview_index())
            self._guide_box = None
        else:
            self._move(key, dx, dy)
        self._drag = (key, ev.pos(), part)
        self.changed.emit()
        self.update()

    def mouseReleaseEvent(self, ev):
        self._drag = None
        self._inner_active = False
        self._guides = []
        self._guide_box = None
        self.update()

    def wheelEvent(self, ev):
        if self.renderer is None:
            return
        canvas = self._to_canvas(ev.pos())
        key = self._hit(canvas)
        if not key:
            return
        part = self._heart_part_at(canvas) if key == "heart" else None
        factor = 1.06 if ev.angleDelta().y() > 0 else 1 / 1.06
        if part is not None:
            hr_scale_element(self.renderer, part, factor)
        elif key != "track" and self._inner_hit(key, canvas):
            dx, dy, scl = self._inner_values(key)
            scl = max(50.0, min(200.0, scl * factor))
            self._inner_set(key, dx, dy, scl)
        else:
            self._scale(key, factor)
        self.current = key
        self.current_part = part
        self.selected.emit(key)
        self.changed.emit()
        self.update()

    # ── 修改（供画布与右侧面板共用） ──
    def _move(self, key: str, dx: float, dy: float) -> None:
        r = self.renderer
        attrs = {"panel": "panel_pos", "gauge": "slope_gauge_pos",
                 "ring": "progress_ring_pos", "elev": "elev_profile_pos",
                 "timebar": "time_elev_bar_pos",
                 "heart": "hr_card_pos"}
        if key == "track":
            ox, oy = r.trajectory_offset
            r.trajectory_offset = (ox + dx, oy + dy)
            return
        attr = attrs[key]
        x, y = getattr(r, attr)
        setattr(r, attr, (x + dx, y + dy))

    def _scale(self, key: str, f: float) -> None:
        r = self.renderer
        if key == "track":
            r.trajectory_scale = max(0.1, min(5.0, r.trajectory_scale * f))
        elif key == "panel":
            r.panel_scale = max(0.3, min(4.0, r.panel_scale * f))
        elif key == "gauge":
            r.slope_gauge_size = max(60.0, min(900.0, r.slope_gauge_size * f))
        elif key == "ring":
            r.progress_ring_size = max(50.0, min(900.0, r.progress_ring_size * f))
        elif key == "elev":
            r.elev_profile_w = max(120.0, r.elev_profile_w * f)
            r.elev_profile_h = max(80.0, r.elev_profile_h * f)
        elif key == "timebar":
            r.time_elev_bar_w = max(200.0, r.time_elev_bar_w * f)
            r.time_elev_bar_h = max(40.0, r.time_elev_bar_h * f)
        elif key == "heart":
            r.hr_card_w = max(100.0, r.hr_card_w * f)
            r.hr_card_h = max(60.0, r.hr_card_h * f)

    # ── 绘制 ──
    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(24, 26, 30))
        if self.renderer is None or self.base.isNull():
            p.setPen(QColor(140, 150, 165))
            p.drawText(self.rect(), Qt.AlignCenter, "选择素材目录与片段后预览")
            return

        s = self._view_scale()
        o = self._origin()
        target = QRectF(o.x(), o.y(),
                        self.renderer.width * s, self.renderer.height * s)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(target, self.base)
        if not self.hud_img.isNull():
            p.drawImage(target, self.hud_img)

        rect = self.comp_rect(self.current) if self.current else None
        if rect and self._visible(self.current):
            pen = QPen(QColor(90, 220, 160), 2, Qt.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(o.x() + rect.x() * s, o.y() + rect.y() * s,
                              rect.width() * s, rect.height() * s))
        if self.current == "heart" and self.current_part:
            part_rect = self._heart_part_rect(self.current_part)
            if part_rect is not None:
                p.setPen(QPen(QColor(255, 210, 90), 1.5, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(QRectF(o.x() + part_rect.x() * s,
                                  o.y() + part_rect.y() * s,
                                  part_rect.width() * s,
                                  part_rect.height() * s))
        if self._inner_active and self._guide_box is not None:
            gx, gy, gw, gh = self._guide_box
            p.setPen(QPen(QColor(255, 210, 90, 200), 1, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(o.x() + gx * s, o.y() + gy * s,
                              gw * s, gh * s))
        if self._guides and self.renderer is not None:
            if self._guide_box is not None:
                cx0, cy0, cw, ch = (o.x() + self._guide_box[0] * s,
                                    o.y() + self._guide_box[1] * s,
                                    self._guide_box[2] * s,
                                    self._guide_box[3] * s)
                for direction in self._guides:
                    p.setPen(QPen(QColor(90, 225, 255, 225), 1, Qt.DashLine))
                    if direction == "v":
                        x = cx0 + cw / 2.0
                        p.drawLine(QPointF(x, cy0), QPointF(x, cy0 + ch))
                    else:
                        y = cy0 + ch / 2.0
                        p.drawLine(QPointF(cx0, y), QPointF(cx0 + cw, y))
            else:
                r = self.renderer
                cx0 = o.x() + r.hr_card_pos[0] * s
                cy0 = o.y() + r.hr_card_pos[1] * s
                cw, ch = r.hr_card_w * s, r.hr_card_h * s
                for direction, pos, is_center in self._guides:
                    p.setPen(QPen(QColor(90, 225, 255, 225) if is_center
                                  else QColor(255, 170, 70, 210), 1,
                                  Qt.DashLine))
                    if direction == "v":
                        x = cx0 + pos * s
                        p.drawLine(QPointF(x, cy0), QPointF(x, cy0 + ch))
                    else:
                        y = cy0 + pos * s
                        p.drawLine(QPointF(cx0, y), QPointF(cx0 + cw, y))


class BakeWorker(QThread):
    log = pyqtSignal(str)
    done = pyqtSignal(int, int)
    progress = pyqtSignal(int, str)   # 百分比, 状态文字

    def __init__(self, folder: Path, clips, ratio: str, layout: dict,
                 fit: str = "crop", crop_x: float = 0.5,
                 rotate: int = 90, shift_s: float = 0.0,
                 mode: str = "bake", fps: int = 30,
                 crf: int = 18, preset: str = "veryfast",
                 audio_kbps: int = 192, kml: Path | None = None,
                 encoder: str = "auto", concurrency: int = 2):
        super().__init__()
        self.folder, self.clips = folder, clips
        self.ratio, self.layout = ratio, layout
        self.fit, self.crop_x = fit, crop_x
        self.rotate = rotate
        self.shift_s = shift_s
        self.mode, self.fps = mode, fps
        self.crf, self.preset, self.audio_kbps = crf, preset, audio_kbps
        self.encoder = encoder
        self.concurrency = concurrency
        self.kml = kml
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def should_stop(self) -> bool:
        return self._cancel

    def run(self):
        try:
            clock = C.TrackClock(self.kml or next(self.folder.glob("*.kml")))
        except Exception as exc:
            self.log.emit(f"轨迹读取失败：{exc}")
            self.done.emit(0, 0)
            return
        width, height = C.RATIOS[self.ratio]
        tag = self.ratio.replace(":", "x")
        out_dir = self.folder / "_hud"
        is_mov = self.mode == "mov"
        per_clip = [max(1, int(round(c.duration * self.fps))) for c in self.clips]
        total_frames = max(1, sum(per_clip))
        # 多段并发：同时处理 workers 段，逐帧进程按并发数均分，
        # 这样编码 MOV/MP4 也能并行，不必等上一段合成完。
        workers = max(1, min(self.concurrency, len(self.clips)))
        frame_jobs = max(1, C.auto_jobs() // workers)
        state = {"ok": 0, "fail": 0, "cancelled": False,
                 "done": [0.0] * len(self.clips)}
        lock = threading.Lock()

        def export(idx: int, clip) -> None:
            per_total = per_clip[idx]
            frames_dir = Path(tempfile.mkdtemp(prefix="hud_frames_"))
            out = out_dir / (f"{clip.path.stem}_hud_{tag}.mov" if is_mov
                             else f"{clip.path.stem}_hud_{tag}.mp4")

            def on_progress(done, total, idx=idx, per_total=per_total):
                with lock:
                    state["done"][idx] = done * per_total / max(total, 1)
                    frames = int(sum(state["done"]))
                pct = min(99, frames * 100 // total_frames)
                self.progress.emit(
                    pct, f"并发导出 {workers} 段\n已完成 {frames}/{total_frames} 帧")

            try:
                note = C.clip_range_note(clip, clock, self.shift_s)
                if note:
                    self.log.emit(f"{clip.path.name}：{note}")
                self.log.emit(f"开始{'生成' if is_mov else '烧录'} "
                              f"{clip.path.name} …")
                C.render_frames(clip, clock, frames_dir, self.fps, width, height,
                                frame_jobs, None, self.layout, self.shift_s,
                                progress=on_progress,
                                should_stop=self.should_stop)
                if is_mov:
                    C.encode_mov(frames_dir, out, self.fps, self.should_stop)
                else:
                    C.encode_bake(clip, frames_dir, out, self.fps, width,
                                  height, self.fit, self.crop_x, self.rotate,
                                  self.crf, self.preset, self.audio_kbps,
                                  self.encoder, self.should_stop)
                with lock:
                    state["ok"] += 1
                self.log.emit(f"完成 {out.name}  "
                              f"{out.stat().st_size / 1048576:.1f} MB")
            except C.RenderCancelled:
                with lock:
                    state["cancelled"] = True
                out.unlink(missing_ok=True)   # 清掉写了一半的文件
                self.log.emit(f"已取消 {clip.path.name}")
            except Exception as exc:   # 单段失败不中断其他段
                with lock:
                    state["fail"] += 1
                self.log.emit(f"失败 {clip.path.name}: {str(exc).splitlines()[0]}")
            finally:
                shutil.rmtree(frames_dir, ignore_errors=True)
                with lock:
                    state["done"][idx] = per_total

        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [pool.submit(export, i, c)
                       for i, c in enumerate(self.clips)]
            for fut in futures:
                fut.result()
        finally:
            pool.shutdown(wait=False)
        self.progress.emit(100, "已取消" if state["cancelled"] else "全部完成")
        self.done.emit(state["ok"], state["fail"])


class HudEditor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("短视频仪表盘编辑器")
        self.resize(1360, 860)

        self.folder: Path | None = None
        self.kml: Path | None = None
        self.clips: list[C.ClipInfo] = []
        self.hud: C.DashboardHud | None = None
        self.base_frame: QImage | None = None
        self.clip_mid = 0.0
        self.ratio = "9:16"
        self.fit = "crop"
        self.crop_x = 0.5
        self.rotate = 90
        # 每种画幅各自记住编辑结果
        self.layouts: dict[str, dict] = {"16:9": {}, "9:16": dict(C.LAYOUT_9X16)}
        self.project_path: Path | None = None

        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._render_preview)
        # 改动后防抖写共享样式：完整仪表盘下次打开工程即同步
        self._style_timer = QTimer(self)
        self._style_timer.setSingleShot(True)
        self._style_timer.timeout.connect(self._sync_shared_style)
        QTimer.singleShot(0, self._restore_last_project)

    # ───────── UI ─────────
    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        lay = QHBoxLayout(root)

        # 左：素材与片段
        left = QWidget()
        left.setFixedWidth(250)
        lv = QVBoxLayout(left)
        proj_row = QHBoxLayout()
        for text, slot in (("新建", self._new_project),
                           ("打开", self._open_project),
                           ("保存", self._save_project)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            proj_row.addWidget(b)
        lv.addLayout(proj_row)
        self.cmb_recent = QComboBox()
        self.cmb_recent.setToolTip("历史工程（全局记录，存于用户目录）")
        self.cmb_recent.activated.connect(self._open_recent)
        lv.addWidget(self.cmb_recent)
        self.btn_folder = QPushButton("选择素材目录…")
        self.btn_folder.clicked.connect(self._pick_folder)
        self.btn_kml = QPushButton("更换 KML 轨迹…")
        self.btn_kml.clicked.connect(self._pick_kml)
        self.lbl_kml = QLabel("未选择")
        self.lbl_kml.setWordWrap(True)
        self.lbl_kml.setStyleSheet("color:#8b96a6;font-size:12px")
        self.list_clips = QListWidget()
        self.list_clips.setToolTip("单击预览，Delete 从列表移除（不删除原文件）")
        self.list_clips.currentRowChanged.connect(self._pick_clip)
        self.list_clips.itemDoubleClicked.connect(self._open_clip_external)
        self.delete_clip_shortcut = QShortcut(QKeySequence.Delete, self.list_clips)
        self.delete_clip_shortcut.setContext(Qt.WidgetShortcut)
        self.delete_clip_shortcut.activated.connect(self._delete_selected_clip)
        row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_all.clicked.connect(lambda: self._check_all(True))
        btn_none = QPushButton("全不选")
        btn_none.clicked.connect(lambda: self._check_all(False))
        row.addWidget(btn_all)
        row.addWidget(btn_none)
        lv.addWidget(self.btn_folder)
        lv.addWidget(self.btn_kml)
        self.btn_track_map = QPushButton("查看轨迹地图…")
        self.btn_track_map.setToolTip("整条轨迹地图：滚轮缩放，按住 Shift 看各点到达时间")
        self.btn_track_map.clicked.connect(self._open_track_map)
        lv.addWidget(self.btn_track_map)
        lv.addWidget(self.lbl_kml)
        lv.addWidget(QLabel("片段（勾选输出 · 双击试看）"))
        lv.addWidget(self.list_clips, 1)
        lv.addLayout(row)

        # 中：预览
        self.canvas = HudCanvas()
        self.canvas.changed.connect(self._on_canvas_changed)
        self.canvas.selected.connect(self._on_canvas_selected)

        # 右：参数
        right = QWidget()
        right.setFixedWidth(330)
        rv = QVBoxLayout(right)
        ratio_row = QHBoxLayout()
        ratio_row.addWidget(QLabel("画幅"))
        self.cmb_ratio = QComboBox()
        self.cmb_ratio.addItems(["9:16", "16:9"])
        self.cmb_ratio.setCurrentText(self.ratio)
        self.cmb_ratio.currentTextChanged.connect(self._switch_ratio)
        ratio_row.addWidget(self.cmb_ratio)
        ratio_row.addStretch(1)
        rv.addLayout(ratio_row)

        # 画面适配：铺满裁切（会裁掉两侧）/ 完整画面（模糊底）
        fit_row = QHBoxLayout()
        fit_row.addWidget(QLabel("画面"))
        self.cmb_fit = QComboBox()
        self.cmb_fit.addItems(["铺满裁切", "完整画面(模糊底)"])
        self.cmb_fit.currentIndexChanged.connect(self._switch_fit)
        fit_row.addWidget(self.cmb_fit)
        fit_row.addWidget(QLabel("旋转"))
        self.cmb_rotate = QComboBox()
        self.cmb_rotate.addItems(["0°", "90°", "180°", "270°"])
        self.cmb_rotate.setCurrentIndex(1)
        self.cmb_rotate.currentIndexChanged.connect(self._switch_rotate)
        fit_row.addWidget(self.cmb_rotate)
        fit_row.addStretch(1)
        rv.addLayout(fit_row)

        crop_row = QHBoxLayout()
        crop_row.addWidget(QLabel("裁切位置"))
        self.sld_crop = QSlider(Qt.Horizontal)
        self.sld_crop.setRange(0, 100)
        self.sld_crop.setValue(50)
        self.sld_crop.valueChanged.connect(self._switch_crop_x)
        crop_row.addWidget(self.sld_crop, 1)
        rv.addLayout(crop_row)

        # 时钟校准：设备时间不准时，把所有片段相对 KML 起点整体平移
        cal_row = QHBoxLayout()
        cal_row.addWidget(QLabel("时钟校准"))
        self.cmb_shift_dir = QComboBox()
        self.cmb_shift_dir.addItems(["向后 +", "向前 −"])
        self.cmb_shift_dir.currentIndexChanged.connect(self._switch_shift)
        cal_row.addWidget(self.cmb_shift_dir)
        self.lbl_shift = QLabel("0.0 秒")
        cal_row.addWidget(self.lbl_shift)
        cal_row.addStretch(1)
        rv.addLayout(cal_row)

        cal_grid = QGridLayout()
        cal_grid.setHorizontalSpacing(4)
        self.spin_shift: dict[str, QDoubleSpinBox] = {}
        for col, (key, label, hi, step, dec) in enumerate((
                ("d", "天", 36500, 1, 0), ("h", "时", 23, 1, 0),
                ("m", "分", 59, 1, 0), ("s", "秒", 59, 0.1, 1))):
            cal_grid.addWidget(QLabel(label), 0, col)
            sp = QDoubleSpinBox()
            sp.setRange(0, hi)
            sp.setDecimals(dec)
            sp.setSingleStep(step)
            sp.setFixedWidth(62 if key == "d" else 50)
            sp.valueChanged.connect(self._switch_shift)
            self.spin_shift[key] = sp
            cal_grid.addWidget(sp, 1, col)
        rv.addLayout(cal_grid)

        # 输出方式与编码参数：透明 MOV 只出仪表盘，烧录版叠加原片
        out_grid = QGridLayout()
        out_grid.setHorizontalSpacing(6)
        out_grid.setVerticalSpacing(4)
        out_grid.addWidget(QLabel("输出"), 0, 0)
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItems(["烧录成片 MP4（叠加原片）",
                                "透明仪表盘（无原片）"])
        self.cmb_mode.currentIndexChanged.connect(self._switch_mode)
        out_grid.addWidget(self.cmb_mode, 0, 1, 1, 2)

        out_grid.addWidget(QLabel("帧率"), 1, 0)
        self.spin_fps = QSpinBox()
        self.spin_fps.setRange(12, 120)
        self.spin_fps.setValue(30)
        self.spin_fps.setSuffix(" fps")
        out_grid.addWidget(self.spin_fps, 1, 1, 1, 2)

        self.lbl_crf = QLabel("画质 CRF")
        self.spin_crf = QSpinBox()
        self.spin_crf.setRange(14, 32)
        self.spin_crf.setValue(18)
        self.spin_crf.setToolTip("数值越小画质越好、文件越大；18 接近视觉无损")
        out_grid.addWidget(self.lbl_crf, 2, 0)
        out_grid.addWidget(self.spin_crf, 2, 1, 1, 2)

        self.lbl_preset = QLabel("编码速度")
        self.cmb_preset = QComboBox()
        self.cmb_preset.addItems(["最快（体积大）", "标准", "高质量（慢）"])
        out_grid.addWidget(self.lbl_preset, 3, 0)
        out_grid.addWidget(self.cmb_preset, 3, 1, 1, 2)

        self.lbl_audio = QLabel("音频码率")
        self.spin_audio = QSpinBox()
        self.spin_audio.setRange(96, 320)
        self.spin_audio.setSingleStep(32)
        self.spin_audio.setValue(192)
        self.spin_audio.setSuffix(" kbps")
        out_grid.addWidget(self.lbl_audio, 4, 0)
        out_grid.addWidget(self.spin_audio, 4, 1, 1, 2)

        self.lbl_encoder = QLabel("编码器")
        self.cmb_encoder = QComboBox()
        self.cmb_encoder.addItems(["自动（显卡优先）", "CPU（兼容）"])
        self.cmb_encoder.setToolTip(
            "有 NVIDIA 显卡时用 NVENC 编码，速度快；不可用或出错自动回退 CPU")
        out_grid.addWidget(self.lbl_encoder, 5, 0)
        out_grid.addWidget(self.cmb_encoder, 5, 1, 1, 2)

        self.lbl_workers = QLabel("同时导出")
        self.spin_workers = QSpinBox()
        self.spin_workers.setRange(1, 4)
        self.spin_workers.setValue(2)
        self.spin_workers.setSuffix(" 段")
        self.spin_workers.setToolTip(
            "同时处理多少段视频，各自独立渲染并编码；段数越多越吃 CPU")
        out_grid.addWidget(self.lbl_workers, 6, 0)
        out_grid.addWidget(self.spin_workers, 6, 1, 1, 2)

        self.lbl_mov_hint = QLabel("透明 MOV 为 PNG 无损编码，无需画质设置")
        self.lbl_mov_hint.setWordWrap(True)
        self.lbl_mov_hint.setStyleSheet("color:#8b96a6;font-size:12px")
        out_grid.addWidget(self.lbl_mov_hint, 7, 0, 1, 3)
        self.lbl_mov_hint.setVisible(False)
        self.bake_only = (self.lbl_crf, self.spin_crf, self.lbl_preset,
                          self.cmb_preset, self.lbl_audio, self.spin_audio,
                          self.lbl_encoder, self.cmb_encoder)
        rv.addLayout(out_grid)

        rv.addStretch(1)   # 参数区靠上，按钮与日志贴底

        # 外观与仪表配置：与完整仪表盘共用同一个窗口、同一份代码
        self.btn_appearance = QPushButton("外观与仪表配置…")
        self.btn_appearance.clicked.connect(self._open_appearance)
        rv.addWidget(self.btn_appearance)

        for btn, slot in (("刷新预览", self._render_preview),
                          ("保存预设…", self._save_preset),
                          ("载入预设…", self._load_preset),
                          ("烧录勾选片段", self._bake_checked)):
            b = QPushButton(btn)
            b.clicked.connect(slot)
            if slot == self._bake_checked:
                self.btn_bake = b
            rv.addWidget(b)

        self.prog = QProgressBar()
        self.prog.setRange(0, 100)
        self.prog.setTextVisible(True)
        self.prog.setVisible(False)
        rv.addWidget(self.prog)

        self.lbl_prog = QLabel("")
        self.lbl_prog.setWordWrap(True)
        self.lbl_prog.setVisible(False)
        rv.addWidget(self.lbl_prog)

        self.btn_cancel = QPushButton("取消输出")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_bake)
        rv.addWidget(self.btn_cancel)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFixedHeight(130)
        rv.addWidget(self.log)

        lay.addWidget(left)
        lay.addWidget(self.canvas, 1)
        lay.addWidget(right)
        self._switch_mode(self.cmb_mode.currentIndex())
        self._refresh_recent()

    # ───────── 工程 ─────────
    def _project_data(self) -> dict:
        """当前工程快照：素材、勾选、画幅设置、各画幅的仪表盘设计。"""
        self._capture_layout()
        checked = [self.clips[i].path.name
                   for i in range(self.list_clips.count())
                   if self.list_clips.item(i).checkState() == Qt.Checked]
        row = self.list_clips.currentRow()
        current = self.clips[row].path.name if 0 <= row < len(self.clips) else ""
        return {
            "version": 1,
            "folder": str(self.folder) if self.folder else "",
            "kml": str(self.kml) if self.kml else "",
            "ratio": self.ratio,
            "fit": self.fit,
            "crop_x": self.crop_x,
            "rotate": self.rotate,
            "sync_shift": self.shift_s(),
            "out_mode": self.out_mode,
            "fps": int(self.spin_fps.value()),
            "crf": int(self.spin_crf.value()),
            "preset": self.out_preset(),
            "audio_kbps": int(self.spin_audio.value()),
            "encoder": self.encoder,
            "concurrency": int(self.spin_workers.value()),
            "checked": checked,
            "current": current,
            "layouts": self.layouts,
        }

    def _apply_project(self, data: dict) -> None:
        """还原工程：先恢复设计参数，再载入素材，避免预览用旧布局。"""
        folder = Path(data.get("folder", ""))
        if not folder.is_dir():
            QMessageBox.warning(self, "素材目录不存在",
                                f"工程记录的目录已失效：\n{folder}")
            return

        layouts = data.get("layouts") or {}
        self.layouts = {"16:9": {}, "9:16": dict(C.LAYOUT_9X16)}
        for key, val in layouts.items():
            if key in self.layouts:
                self.layouts[key] = val

        ratio = data.get("ratio", "9:16")
        self.ratio = ratio if ratio in self.layouts else "9:16"
        self.fit = data.get("fit", "crop")
        self.crop_x = float(data.get("crop_x", 0.5))
        self.rotate = int(data.get("rotate", 90))

        # 同步控件状态（阻塞信号，避免重复触发重建）
        for wdg, val in ((self.cmb_ratio, self.ratio),
                         (self.cmb_fit, "完整画面(模糊底)" if self.fit == "blur" else "铺满裁切"),
                         (self.cmb_rotate, f"{self.rotate}°")):
            wdg.blockSignals(True)
            wdg.setCurrentText(val)
            wdg.blockSignals(False)
        self.sld_crop.blockSignals(True)
        self.sld_crop.setValue(int(self.crop_x * 100))
        self.sld_crop.blockSignals(False)
        self.sld_crop.setEnabled(self.fit == "crop")
        self._set_shift(float(data.get("sync_shift", 0.0)))

        self.cmb_mode.setCurrentIndex(1 if data.get("out_mode") == "mov" else 0)
        self.spin_fps.setValue(int(data.get("fps", 30)))
        self.spin_crf.setValue(int(data.get("crf", 18)))
        self.cmb_preset.setCurrentIndex(
            {"veryfast": 0, "medium": 1, "slow": 2}.get(
                data.get("preset", "veryfast"), 0))
        self.spin_audio.setValue(int(data.get("audio_kbps", 192)))
        self.cmb_encoder.setCurrentIndex(
            1 if data.get("encoder") == "cpu" else 0)
        self.spin_workers.setValue(int(data.get("concurrency", 2)))

        if data.get("folder"):
            saved_kml = Path(data["kml"]) if data.get("kml") else None
            if saved_kml and saved_kml.is_file():
                self.load_folder(folder, saved_kml)
            else:
                if saved_kml:
                    self.log.append(f"工程记录的 KML 已不存在，改用目录内轨迹：{saved_kml.name}")
                self.load_folder(folder)

        checked = set(data.get("checked") or [])
        for i in range(self.list_clips.count()):
            item = self.list_clips.item(i)
            item.setCheckState(
                Qt.Checked if self.clips[i].path.name in checked else Qt.Unchecked)

        wanted = data.get("current", "")
        row = next((i for i, c in enumerate(self.clips)
                    if c.path.name == wanted), 0)
        if self.clips:
            self.list_clips.setCurrentRow(row)
        self.log.append(f"已打开工程：{self.project_path or ''}")

    def _new_project(self) -> None:
        """新建工程：先选 KML 轨迹，再以 KML 所在目录作为素材目录。"""
        start = self._kml_start_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, "新建工程 — 选择 KML 轨迹", str(start), "KML 轨迹 (*.kml)")
        if not path:
            return
        kml = Path(path)
        self._reset_project()
        self.load_folder(kml.parent, kml)
        self._update_title()
        self.log.append(f"已新建工程（KML：{kml.name}）")

    def _kml_start_dir(self) -> Path:
        if self.kml:
            return self.kml.parent
        if self.folder:
            return self.folder
        recent = self._recent_paths()
        return Path(recent[0]).parent if recent else Path.home()

    def _reset_project(self) -> None:
        # 清场前快照当前配置，确保未单独点保存的输出参数也能被新工程继承。
        self._save_short_defaults()
        self.folder = None
        self.kml = None
        self.clips = []
        self.hud = None
        self.base_frame = None
        self.list_clips.clear()
        self.canvas.reset()
        if getattr(self, "appearance_dlg", None) is not None:
            self.appearance_dlg.refresh_from_renderer()
        # 新建工程沿用「上一次短视频仪表盘」的配置（画幅/各画幅布局/输出设置），
        # 没有存档时退回默认布局
        self._apply_short_defaults(HS.load_dashboard_defaults("short"))
        self._set_shift(0.0)
        self.lbl_kml.setText("未选择")
        self.project_path = None

    def _apply_short_defaults(self, d: dict) -> None:
        """把上次短视频仪表盘的参数套回控件与各画幅布局。"""
        layouts = d.get("layouts") or {}
        self.layouts = {"16:9": {}, "9:16": dict(C.LAYOUT_9X16)}
        for key, val in layouts.items():
            if key in self.layouts and isinstance(val, dict):
                self.layouts[key] = val
        ratio = d.get("ratio", "9:16")
        self.ratio = ratio if ratio in self.layouts else "9:16"
        self.fit = d.get("fit", "crop")
        self.crop_x = float(d.get("crop_x", 0.5))
        self.rotate = int(d.get("rotate", 90))
        for wdg, val in ((self.cmb_ratio, self.ratio),
                         (self.cmb_fit,
                          "完整画面(模糊底)" if self.fit == "blur" else "铺满裁切"),
                         (self.cmb_rotate, f"{self.rotate}°")):
            wdg.blockSignals(True)
            wdg.setCurrentText(val)
            wdg.blockSignals(False)
        self.sld_crop.blockSignals(True)
        self.sld_crop.setValue(int(self.crop_x * 100))
        self.sld_crop.blockSignals(False)
        self.sld_crop.setEnabled(self.fit == "crop")
        self.cmb_mode.setCurrentIndex(1 if d.get("out_mode") == "mov" else 0)
        self.spin_fps.setValue(int(d.get("fps", 30)))
        self.spin_crf.setValue(int(d.get("crf", 18)))
        self.cmb_preset.setCurrentIndex(
            {"veryfast": 0, "medium": 1, "slow": 2}.get(
                d.get("preset", "veryfast"), 0))
        self.spin_audio.setValue(int(d.get("audio_kbps", 192)))
        self.cmb_encoder.setCurrentIndex(1 if d.get("encoder") == "cpu" else 0)
        self.spin_workers.setValue(int(d.get("concurrency", 2)))

    def _short_defaults_data(self) -> dict:
        """当前短视频仪表盘可复用的配置：画幅设置 + 各画幅布局。"""
        self._capture_layout()
        return {
            "ratio": self.ratio,
            "fit": self.fit,
            "crop_x": self.crop_x,
            "rotate": self.rotate,
            "out_mode": self.out_mode,
            "fps": int(self.spin_fps.value()),
            "crf": int(self.spin_crf.value()),
            "preset": self.out_preset(),
            "audio_kbps": int(self.spin_audio.value()),
            "encoder": self.encoder,
            "concurrency": int(self.spin_workers.value()),
            "layouts": self.layouts,
        }

    def _save_short_defaults(self) -> Path | None:
        """存一份「上一次短视频仪表盘配置」，新建工程时直接沿用。"""
        if self.hud is None:
            return None
        return HS.save_dashboard_defaults("short", self._short_defaults_data())

    def _open_project(self) -> None:
        start = (self.project_path.parent if self.project_path
                 else (self.folder or Path.home()))
        path, _ = QFileDialog.getOpenFileName(
            self, "打开仪表盘工程", str(start),
            f"仪表盘工程 (*{PROJECT_SUFFIX});;JSON (*.json)")
        if path:
            self._load_project(Path(path))

    def _load_project(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, "打开失败", f"工程文件读取失败：\n{exc}")
            return
        self.project_path = path
        self._apply_project(data)
        self._remember(path)
        self._update_title()
        self.cmb_recent.setCurrentIndex(0)

    def _save_project(self) -> None:
        if not self.folder:
            QMessageBox.information(self, "提示", "请先选择素材目录")
            return
        path = self.project_path
        if path is None:
            default = str(Path(self.folder).with_suffix(PROJECT_SUFFIX))
            path, _ = QFileDialog.getSaveFileName(
                self, "保存仪表盘工程", default,
                f"仪表盘工程 (*{PROJECT_SUFFIX})")
            if not path:
                return
            path = Path(path)
        if path.suffix.lower() != PROJECT_SUFFIX:
            path = path.with_suffix(PROJECT_SUFFIX)
        path.write_text(json.dumps(self._project_data(), ensure_ascii=False,
                                   indent=2), encoding="utf-8")
        self.project_path = path
        self._remember(path)
        self._update_title()
        self.log.append(f"已保存工程：{path}")
        defaults_path = self._save_short_defaults()
        if defaults_path:
            self.log.append(f"全局默认配置已更新：{defaults_path}")
        else:
            self.log.append("全局默认配置保存失败（工程文件已保存）")

    def _restore_last_project(self) -> None:
        try:
            path = Path(json.loads(LAST_PROJECT_PATH.read_text(
                encoding="utf-8")).get("last_project", ""))
        except (OSError, json.JSONDecodeError):
            return
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.project_path = path
        self._apply_project(data)
        self._update_title()

    def _remember(self, path: Path) -> None:
        try:
            LAST_PROJECT_PATH.parent.mkdir(parents=True, exist_ok=True)
            LAST_PROJECT_PATH.write_text(
                json.dumps({"last_project": str(path)}, ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass
        self._push_recent(path)

    # ───────── 全局历史工程 ─────────
    def _recent_paths(self) -> list[str]:
        try:
            data = json.loads(RECENT_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = data.get("projects", []) if isinstance(data, dict) else data
        return [str(p) for p in (items or []) if Path(p).is_file()]

    def _push_recent(self, path: Path) -> None:
        items = [str(path)] + [p for p in self._recent_paths()
                               if p != str(path)]
        try:
            RECENT_PATH.parent.mkdir(parents=True, exist_ok=True)
            RECENT_PATH.write_text(
                json.dumps({"projects": items[:12]}, ensure_ascii=False,
                           indent=2), encoding="utf-8")
        except OSError:
            pass
        self._refresh_recent()

    def _refresh_recent(self) -> None:
        self.cmb_recent.blockSignals(True)
        self.cmb_recent.clear()
        self.cmb_recent.addItem("最近工程…")
        for p in self._recent_paths():
            self.cmb_recent.addItem(Path(p).name, p)
            self.cmb_recent.setItemData(self.cmb_recent.count() - 1, p,
                                        Qt.ToolTipRole)
        self.cmb_recent.setCurrentIndex(0)
        self.cmb_recent.blockSignals(False)

    def _open_recent(self, idx: int) -> None:
        if idx <= 0:
            return
        path = self.cmb_recent.itemData(idx)
        if path:
            self._load_project(Path(path))

    def _update_title(self) -> None:
        name = (self.project_path.stem if self.project_path
                else (self.folder.name if self.folder else "未命名"))
        self.setWindowTitle(f"短视频仪表盘编辑器 — {name}")

    def closeEvent(self, ev) -> None:
        # 有工程就自动保存，下次打开直接回到这里的视频和设计
        if self.folder:
            if self.project_path is None:
                self.project_path = LAST_PROJECT_PATH.with_name(
                    f"{self.folder.name}{PROJECT_SUFFIX}")
            try:
                self.project_path.write_text(
                    json.dumps(self._project_data(), ensure_ascii=False,
                               indent=2), encoding="utf-8")
                self._remember(self.project_path)
            except OSError:
                pass
            self._save_short_defaults()
        super().closeEvent(ev)

    # ───────── 素材 ─────────
    def _pick_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择素材目录")
        if d:
            self.project_path = None    # 换素材目录视为新工程，避免覆盖旧工程
            self._set_shift(0.0)        # 新拍摄任务，时钟偏差重新校准
            self.load_folder(Path(d))
            self._update_title()

    def _pick_kml(self) -> None:
        """单独更换 KML 轨迹（素材目录不变，仍扫描原目录内视频）。"""
        start = self._kml_start_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 KML 轨迹", str(start), "KML 轨迹 (*.kml)")
        if not path:
            return
        kml = Path(path)
        folder = self.folder or kml.parent
        self.project_path = None
        self._set_shift(0.0)
        self.load_folder(folder, kml)
        self._update_title()
        self.log.append(f"已选择 KML：{kml.name}")

    def _open_track_map(self) -> None:
        """打开轨迹地图；工程已有 KML 时直接打开，不再重复选择。"""
        if not self.kml and self.folder:
            found = sorted(self.folder.glob("*.kml"))
            if found:
                self.kml = found[0]
                self.lbl_kml.setText(f"KML：{self.kml.name}")
        if not self.kml:
            path, _ = QFileDialog.getOpenFileName(
                self, "查看轨迹地图 — 选择 KML 轨迹",
                str(self._kml_start_dir()), "KML 轨迹 (*.kml)")
            if not path:
                return
            self.kml = Path(path)
            self.lbl_kml.setText(f"KML：{self.kml.name}")
        start_s = None
        row = self.list_clips.currentRow()
        if 0 <= row < len(self.clips):
            try:
                clock = C.TrackClock(self.kml)
                start_s = ((self.clips[row].start - clock.begin).total_seconds()
                           + self.shift_s())
            except Exception:
                start_s = None
        try:
            dlg = TrackMapDialog(self.kml, self, start_s=start_s)
        except Exception as exc:  # 打开失败给出提示，不影响编辑器
            QMessageBox.warning(self, "地图打开失败", f"{exc}")
            return
        self.log.append(f"打开轨迹地图：{self.kml.name}" +
                        (f"（片段首帧 {start_s:+.0f}s 处）" if start_s is not None else ""))
        dlg.exec_()

    def load_folder(self, folder: Path, kml: Path | None = None) -> None:
        self.folder = folder
        self.kml = kml or next(folder.glob("*.kml"), None)
        if not self.kml:
            chosen, _ = QFileDialog.getOpenFileName(
                self, f"{folder.name} 内没有 KML，请选择轨迹文件",
                str(folder), "KML 轨迹 (*.kml)")
            if not chosen:
                QMessageBox.warning(self, "缺少 KML",
                                    "未选择 KML 轨迹，无法对齐仪表盘数据")
                return
            self.kml = Path(chosen)
        self.lbl_kml.setText(f"KML：{self.kml.name}")
        self.clips = C.scan_clips(folder)
        self.list_clips.clear()
        for c in self.clips:
            item = QListWidgetItem(f"{c.path.name}   {c.start:%H:%M:%S}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            self.list_clips.addItem(item)
        if self.clips:
            self.list_clips.setCurrentRow(0)

    def _check_all(self, on: bool) -> None:
        for i in range(self.list_clips.count()):
            self.list_clips.item(i).setCheckState(
                Qt.Checked if on else Qt.Unchecked)

    def _open_clip_external(self, item: QListWidgetItem) -> None:
        """双击片段：用系统默认播放器打开原始视频。"""
        row = self.list_clips.row(item)
        if not (0 <= row < len(self.clips)):
            return
        path = self.clips[row].path
        self.log.append(f"用系统播放器打开：{path.name}")
        os.startfile(str(path))

    def _delete_selected_clip(self) -> None:
        """从当前列表移除选中片段，不删除磁盘上的原视频。"""
        row = self.list_clips.currentRow()
        if not (0 <= row < len(self.clips)):
            return
        clip = self.clips.pop(row)
        self.list_clips.blockSignals(True)
        self.list_clips.takeItem(row)
        next_row = min(row, len(self.clips) - 1)
        if self.clips:
            self.list_clips.setCurrentRow(next_row)
        self.list_clips.blockSignals(False)

        if self.clips:
            self._pick_clip(next_row)
        else:
            self.hud = None
            self.base_frame = None
            self.canvas.reset()
            if getattr(self, "appearance_dlg", None) is not None:
                self.appearance_dlg.refresh_from_renderer()
        self.log.append(f"已从列表移除：{clip.path.name}（原文件未删除）")

    def _pick_clip(self, row: int) -> None:
        if row < 0 or row >= len(self.clips):
            return
        clip = self.clips[row]
        self.clip_mid = clip.duration / 2
        self._build_hud()
        self._extract_base(clip)
        self._render_preview()

    # ───────── 预览 ─────────
    def _build_hud(self) -> None:
        if not self.kml:
            return
        width, height = C.RATIOS[self.ratio]
        self.hud = C.DashboardHud(self.kml, width, height, None,
                                  self.layouts[self.ratio])
        self.canvas.renderer = self.hud.r
        self.canvas.ratio = self.ratio
        if getattr(self, "appearance_dlg", None) is not None:
            self.appearance_dlg.refresh_from_renderer()

    def _extract_base(self, clip: C.ClipInfo) -> None:
        width, height = C.RATIOS[self.ratio]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "mid.png"
            vf = C.fit_chain(width, height, self.fit, self.crop_x, self.rotate)
            subprocess.run(
                [R._ffmpeg_exe(), "-y", "-ss", f"{self.clip_mid:.3f}",
                 "-i", str(clip.path), "-frames:v", "1", "-vf", vf, str(out)],
                capture_output=True)
            img = Image.open(out).convert("RGB")
            self.base_frame = pil_to_qimage(img)

    def _render_preview(self) -> None:
        if not self.hud or self.base_frame is None:
            return
        offset = (self.clips[self.list_clips.currentRow()].start
                  - self.hud.clock.begin).total_seconds() + self.clip_mid \
            + self.shift_s()
        hud_img = pil_to_qimage(self.hud.frame(offset))
        self.canvas.set_images(self.base_frame, hud_img, self.hud, self.ratio)

    # ───────── 参数联动 ─────────
    def _on_canvas_changed(self) -> None:
        self._schedule()
        if getattr(self, "appearance_dlg", None) is not None:
            self.appearance_dlg.refresh_from_renderer()

    def _on_canvas_selected(self, key: str) -> None:
        self.canvas.current = key
        self.canvas.update()

    def _schedule(self) -> None:
        self._capture_layout()
        self._timer.start(160)
        self._style_timer.start(400)

    def _capture_layout(self) -> None:
        """把画布当前参数记成可保存/可烧录的布局字典。"""
        if not self.hud:
            return
        r = self.hud.r
        self.layouts[self.ratio] = {
            "show_trajectory": self.hud.show_trajectory,
            "trajectory_offset": list(r.trajectory_offset),
            "trajectory_scale": r.trajectory_scale,
            "show_slope_gauge": r.show_slope_gauge,
            "show_progress_ring": r.show_progress_ring,
            "show_elev_profile": r.show_elev_profile,
            "show_time_elev_bar": r.show_time_elev_bar,
            "show_heart_card": r.show_heart_card,
            "panel_pos": list(r.panel_pos),
            "panel_scale": r.panel_scale,
            "slope_gauge_pos": list(r.slope_gauge_pos),
            "slope_gauge_size": r.slope_gauge_size,
            "progress_ring_pos": list(r.progress_ring_pos),
            "progress_ring_size": r.progress_ring_size,
            "elev_profile_pos": list(r.elev_profile_pos),
            "elev_profile_w": r.elev_profile_w,
            "elev_profile_h": r.elev_profile_h,
            "time_elev_bar_style": r.time_elev_bar_style,
            "time_elev_bar_pos": list(r.time_elev_bar_pos),
            "time_elev_bar_w": r.time_elev_bar_w,
            "time_elev_bar_h": r.time_elev_bar_h,
            "hr_card_pos": list(r.hr_card_pos),
            "hr_card_w": r.hr_card_w,
            "hr_card_h": r.hr_card_h,
            # 地图导航（9:16 也可开启，勾选后叠加层同样绘制）
            "show_map": r.show_map,
            "map_show_trajectory": r.map_show_trajectory,
            "map_traj_ahead_m": r.map_traj_ahead_m,
            "map_zoom": r.map_zoom,
            "map_scale": r.map_scale,
            "map_shape": r.map_shape,
            "map_style": r.map_style,
            "map_traj_style": r.map_traj_style,
            "map_heading_up": r.map_heading_up,
            "map_text_delta": r.map_text_delta,
            "map_arrow_size": r.map_arrow_size,
            "map_arrow_style": r.map_arrow_style,
            "map_donkey_twist": r.map_donkey_twist,
        }
        # 外观参数由 hud_style 统一采集，完整仪表盘用的也是这一份
        self.layouts[self.ratio].update(HS.capture_style(r))

    # ── 外观与仪表配置（与完整仪表盘共用同一个窗口、同一份代码）──
    def get_renderer(self):
        """共享外观窗口读写的渲染器。"""
        return self.hud.r if self.hud else None

    def get_kml_name(self) -> str:
        return self.kml.name if self.kml else ""

    def on_appearance_change(self, attr: str) -> None:
        """共享窗口改动后：重画预览并把外观同步进共享样式。"""
        self._schedule()

    def open_node_editor(self) -> None:
        """共享窗口的「编辑节点…」：与完整仪表盘同一个地图选点编辑器。"""
        if self.hud is None:
            QMessageBox.information(self, "提示", "请先选择素材目录和片段")
            return
        dlg = NodeEditorDialog(self.hud.r, self)
        if dlg.exec_() == QDialog.Accepted:
            self.hud.r.key_nodes = dlg.result_nodes()
            self._schedule()

    def _open_appearance(self) -> None:
        if self.hud is None:
            QMessageBox.information(self, "提示", "请先选择素材目录和片段")
            return
        if getattr(self, "appearance_dlg", None) is None:
            self.appearance_dlg = AppearanceDialog(self, self)
        else:
            self.appearance_dlg.refresh_from_renderer()
        self.appearance_dlg.show()
        self.appearance_dlg.raise_()
        self.appearance_dlg.activateWindow()

    def _sync_shared_style(self) -> None:
        """把外观 + 关键节点写进共享样式，完整仪表盘随后读取即同步。"""
        if not self.hud or not self.kml:
            return
        cfg = HS.capture_style(self.hud.r)
        cfg["key_nodes_kml"] = self.kml.name
        HS.merge_style(cfg)
        # 同时更新「上一次短视频仪表盘配置」，新建短工程时直接沿用
        self._save_short_defaults()

    def _switch_mode(self, idx: int) -> None:
        """切换输出方式：透明 MOV 隐藏画质项（PNG 无损），烧录版显示。"""
        is_mov = idx == 1
        for wdg in self.bake_only:
            wdg.setVisible(not is_mov)
        self.lbl_mov_hint.setVisible(is_mov)
        self.btn_bake.setText("生成勾选片段" if is_mov else "烧录勾选片段")

    @property
    def out_mode(self) -> str:
        return "mov" if self.cmb_mode.currentIndex() == 1 else "bake"

    def out_preset(self) -> str:
        return ("veryfast", "medium", "slow")[self.cmb_preset.currentIndex()]

    @property
    def encoder(self) -> str:
        """auto = 有显卡就优先 NVENC；cpu = 强制 libx264。"""
        return "auto" if self.cmb_encoder.currentIndex() == 0 else "cpu"

    def _switch_ratio(self, ratio: str) -> None:
        self._capture_layout()
        self.ratio = ratio
        # 竖拍横存素材：9:16 默认转 90°，16:9 不转
        target = 1 if ratio == "9:16" else 0
        if self.cmb_rotate.currentIndex() != target:
            self.cmb_rotate.blockSignals(True)
            self.cmb_rotate.setCurrentIndex(target)
            self.cmb_rotate.blockSignals(False)
            self.rotate = [0, 90, 180, 270][target]
        row = self.list_clips.currentRow()
        self._build_hud()
        if row >= 0 and row < len(self.clips):
            self._extract_base(self.clips[row])
            self._render_preview()

    def _switch_rotate(self, idx: int) -> None:
        self.rotate = [0, 90, 180, 270][idx]
        row = self.list_clips.currentRow()
        if row >= 0 and row < len(self.clips):
            self._extract_base(self.clips[row])
            self._render_preview()

    def _switch_fit(self, idx: int) -> None:
        self.fit = "blur" if idx == 1 else "crop"
        self.sld_crop.setEnabled(self.fit == "crop")
        row = self.list_clips.currentRow()
        if row >= 0 and row < len(self.clips):
            self._extract_base(self.clips[row])
            self._render_preview()

    def _switch_crop_x(self, val: int) -> None:
        self.crop_x = val / 100.0
        if self.fit != "crop":
            return
        row = self.list_clips.currentRow()
        if row >= 0 and row < len(self.clips):
            self._extract_base(self.clips[row])
            self._render_preview()

    # ───────── 时钟校准 ─────────
    def shift_s(self) -> float:
        """所有片段相对 KML 起点的平移秒数：正数向后（更晚），负数向前。"""
        total = (self.spin_shift["d"].value() * 86400
                 + self.spin_shift["h"].value() * 3600
                 + self.spin_shift["m"].value() * 60
                 + self.spin_shift["s"].value())
        return -total if self.cmb_shift_dir.currentIndex() == 1 else total

    def _set_shift(self, total: float) -> None:
        """把总秒数拆回 天/时/分/秒 并同步方向控件（不触发渲染）。"""
        sign_idx = 0 if total >= 0 else 1
        rest = abs(total)
        days, rest = divmod(rest, 86400)
        hours, rest = divmod(rest, 3600)
        minutes, seconds = divmod(rest, 60)
        widgets = (self.cmb_shift_dir, *self.spin_shift.values())
        for wdg in widgets:
            wdg.blockSignals(True)
        self.cmb_shift_dir.setCurrentIndex(sign_idx)
        self.spin_shift["d"].setValue(int(days))
        self.spin_shift["h"].setValue(int(hours))
        self.spin_shift["m"].setValue(int(minutes))
        self.spin_shift["s"].setValue(round(seconds, 1))
        for wdg in widgets:
            wdg.blockSignals(False)
        self.lbl_shift.setText(f"{total:+.1f} 秒")

    def _switch_shift(self, *_args) -> None:
        self.lbl_shift.setText(f"{self.shift_s():+.1f} 秒")
        if self.hud and self.base_frame is not None:
            self._render_preview()

    # ───────── 预设 & 出片 ─────────
    def _save_preset(self) -> None:
        self._capture_layout()
        path, _ = QFileDialog.getSaveFileName(
            self, "保存仪表盘预设", str(self.folder or Path.cwd()),
            "仪表盘预设 (*.json)")
        if not path:
            return
        data = {"ratio": self.ratio, "layouts": self.layouts}
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        self.log.append(f"已保存预设：{path}")

    def _load_preset(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "载入仪表盘预设", "",
                                              "仪表盘预设 (*.json)")
        if not path:
            return
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for k, v in (data.get("layouts") or {}).items():
            self.layouts[k] = v
        ratio = data.get("ratio", self.ratio)
        self.cmb_ratio.setCurrentText(ratio)
        self._switch_ratio(ratio)
        self.log.append(f"已载入预设：{path}")

    def _bake_checked(self) -> None:
        if not self.folder or not self.clips:
            return
        if getattr(self, "worker", None) and self.worker.isRunning():
            QMessageBox.information(self, "正在输出", "当前任务还没结束，请先取消或等待完成")
            return
        picked = [self.clips[i] for i in range(self.list_clips.count())
                  if self.list_clips.item(i).checkState() == Qt.Checked]
        if not picked:
            QMessageBox.information(self, "未选择", "请先勾选要输出的片段")
            return
        self._capture_layout()
        layout = dict(self.layouts[self.ratio])
        mode = self.out_mode
        self.worker = BakeWorker(self.folder, picked, self.ratio, layout,
                                 self.fit, self.crop_x, self.rotate,
                                 self.shift_s(), mode,
                                 int(self.spin_fps.value()),
                                 int(self.spin_crf.value()), self.out_preset(),
                                 int(self.spin_audio.value()), kml=self.kml,
                                 encoder=self.encoder,
                                 concurrency=int(self.spin_workers.value()))
        self.worker.log.connect(self.log.append)
        self.worker.progress.connect(self._on_bake_progress)
        self.worker.done.connect(self._on_bake_done)
        self.prog.setValue(0)
        self.prog.setVisible(True)
        self.lbl_prog.setText("准备中…")
        self.lbl_prog.setVisible(True)
        self.btn_bake.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setVisible(True)
        self.worker.start()
        self.log.append(f"开始{'生成透明 MOV' if mode == 'mov' else '烧录'}"
                        f" {len(picked)} 段（{self.ratio}，"
                        f"{self.spin_fps.value()} fps）…")
        workers = min(int(self.spin_workers.value()), max(1, len(picked)))
        self.log.append(f"同时导出 {workers} 段 · 每段 "
                        f"{max(1, C.auto_jobs() // workers)} 个渲染进程")
        if mode == "bake":
            enc = ("显卡 NVENC（失败自动回退 CPU）"
                   if self.encoder != "cpu" and C.has_nvenc() else "CPU")
            self.log.append(f"编码器：{enc}")

    def _on_bake_progress(self, pct: int, text: str) -> None:
        self.prog.setValue(pct)
        self.lbl_prog.setText(text)
        self.prog.setFormat(f"{pct}%")

    def _on_bake_done(self, ok: int, fail: int) -> None:
        self.log.append(f"批量结束：成功 {ok}，失败 {fail}")
        self.btn_bake.setEnabled(True)
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setEnabled(True)
        self.prog.setValue(100)
        QTimer.singleShot(1500, self._hide_progress)

    def _hide_progress(self) -> None:
        w = getattr(self, "worker", None)
        if w and w.isRunning():
            return
        self.prog.setVisible(False)
        self.lbl_prog.setVisible(False)

    def _cancel_bake(self) -> None:
        w = getattr(self, "worker", None)
        if w and w.isRunning():
            w.cancel()
            self.btn_cancel.setEnabled(False)
            self.lbl_prog.setText("正在取消…")
            self.log.append("已请求取消，正在停止渲染与编码…")


def main() -> None:
    app = QApplication(sys.argv)
    win = HudEditor()
    win.show()

    args = sys.argv[1:]
    if "--shot" in args:
        out = Path(args[args.index("--shot") + 1])
        if "--folder" in args:
            win.load_folder(Path(args[args.index("--folder") + 1]))
        if "--clip" in args:
            name = args[args.index("--clip") + 1].lower()
            for i, c in enumerate(win.clips):
                if c.path.name.lower() == name:
                    win.list_clips.setCurrentRow(i)
                    break
        app.processEvents()
        if "--shot-tab" in args:
            win.tabs.setCurrentIndex(int(args[args.index("--shot-tab") + 1]))
            app.processEvents()
        win.grab().save(str(out))
        return
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
