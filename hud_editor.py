"""短视频仪表盘可视化编辑器

流程：选素材目录 → 点片段预览真实画面 → 拖动/滚轮调整各仪表盘 →
保存为预设 → 批量烧录成片（原片 + 仪表盘 + 原声）。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image
from PyQt5.QtCore import QPoint, QRectF, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QPainter, QPen
from PyQt5.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox,
                             QDoubleSpinBox, QFileDialog, QGridLayout,
                             QGroupBox, QHBoxLayout, QLabel, QListWidget,
                             QListWidgetItem, QMainWindow, QMessageBox,
                             QPushButton, QScrollArea, QSlider, QTabWidget,
                             QTextEdit, QVBoxLayout, QWidget)

import clip_hud as C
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
    ("heart", "心率卡", "show_heart_card"),
]

# 与横屏工程一致的仪表盘外观配置项（面板字段单独处理）
PANEL_FIELD_NAMES = ["当前海拔", "当前坡度", "累计爬升", "已行里程",
                     "当前配速", "运动耗时", "总耗时"]

STYLE_KEYS = [
    "panel_bg_w", "panel_bg_alpha_pct",
    "trajectory_width", "node_font_size", "unvisited_color", "visited_color",
    "start_color", "end_color", "node_color",
    "gauge_style", "gauge_label_size", "gauge_value_size",
    "gauge_edge_top_color", "gauge_edge_bottom_color",
    "gauge_fill_alpha_pct", "gauge_brightness_pct",
    "progress_ring_style", "ring_progress_color",
    "elev_title_scale", "elev_stat_scale", "elev_axis_scale",
    "hr_card_style", "hr_age", "hr_rest", "hr_vo2max", "hr_tau_up",
    "hr_tau_down", "hr_alt_k", "hr_card_bg_color", "hr_card_bg_alpha",
    "hr_card_border_color", "hr_card_border_alpha", "hr_card_radius",
    "hr_pulse_scale", "hr_pulse_width", "hr_pulse_alpha", "hr_heart_scale",
    "hr_label_size", "hr_value_size", "hr_unit_size", "hr_label_color",
]

HR_MODEL_KEYS = {"hr_age", "hr_rest", "hr_vo2max", "hr_tau_up",
                 "hr_tau_down", "hr_alt_k"}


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
        self._drag: tuple[str, QPoint] | None = None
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
                 "heart": r.show_heart_card}
        return flags.get(key, False)

    def _hit(self, canvas: QPoint) -> str:
        for key in reversed([k for k, _, _ in COMPONENTS]):
            rect = self.comp_rect(key)
            if rect and self._visible(key) and rect.contains(canvas):
                return key
        return ""

    # ── 交互 ──
    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton or self.renderer is None:
            return
        key = self._hit(self._to_canvas(ev.pos()))
        self.current = key
        self.selected.emit(key)
        self._drag = (key, ev.pos()) if key else None
        self.update()

    def mouseMoveEvent(self, ev):
        if not self._drag or self.renderer is None:
            return
        key, start = self._drag
        s = self._view_scale()
        dx = (ev.pos().x() - start.x()) / s
        dy = (ev.pos().y() - start.y()) / s
        self._move(key, dx, dy)
        self._drag = (key, ev.pos())
        self.changed.emit()
        self.update()

    def mouseReleaseEvent(self, ev):
        self._drag = None

    def wheelEvent(self, ev):
        if self.renderer is None:
            return
        key = self._hit(self._to_canvas(ev.pos()))
        if not key:
            return
        self._scale(key, 1.06 if ev.angleDelta().y() > 0 else 1 / 1.06)
        self.current = key
        self.selected.emit(key)
        self.changed.emit()
        self.update()

    # ── 修改（供画布与右侧面板共用） ──
    def _move(self, key: str, dx: float, dy: float) -> None:
        r = self.renderer
        attrs = {"panel": "panel_pos", "gauge": "slope_gauge_pos",
                 "ring": "progress_ring_pos", "elev": "elev_profile_pos",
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


class BakeWorker(QThread):
    log = pyqtSignal(str)
    done = pyqtSignal(int, int)

    def __init__(self, folder: Path, clips, ratio: str, layout: dict,
                 fit: str = "crop", crop_x: float = 0.5,
                 rotate: int = 90):
        super().__init__()
        self.folder, self.clips = folder, clips
        self.ratio, self.layout = ratio, layout
        self.fit, self.crop_x = fit, crop_x
        self.rotate = rotate

    def run(self):
        ok = fail = 0
        kml = next(self.folder.glob("*.kml"))
        clock = C.TrackClock(kml)
        width, height = C.RATIOS[self.ratio]
        out_dir = self.folder / "_hud"
        for clip in self.clips:
            try:
                self.log.emit(f"开始 {clip.path.name} …")
                out = out_dir / f"{clip.path.stem}_hud_{self.ratio.replace(':', 'x')}.mp4"
                C.bake_clip(clip, clock, out, 30, width, height, 8, None,
                            self.layout, self.fit, self.crop_x, self.rotate)
                ok += 1
                self.log.emit(f"完成 {out.name}  {out.stat().st_size / 1048576:.1f} MB")
            except Exception as exc:  # 单段失败不中断
                fail += 1
                self.log.emit(f"失败 {clip.path.name}: {str(exc).splitlines()[0]}")
        self.done.emit(ok, fail)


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
        self._refreshers: list = []
        self.field_checks: dict = {}
        # 每种画幅各自记住编辑结果
        self.layouts: dict[str, dict] = {"16:9": {}, "9:16": dict(C.LAYOUT_9X16)}

        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._render_preview)

    # ───────── UI ─────────
    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        lay = QHBoxLayout(root)

        # 左：素材与片段
        left = QWidget()
        left.setFixedWidth(250)
        lv = QVBoxLayout(left)
        self.btn_folder = QPushButton("选择素材目录…")
        self.btn_folder.clicked.connect(self._pick_folder)
        self.lbl_kml = QLabel("未选择")
        self.lbl_kml.setWordWrap(True)
        self.lbl_kml.setStyleSheet("color:#8b96a6;font-size:12px")
        self.list_clips = QListWidget()
        self.list_clips.currentRowChanged.connect(self._pick_clip)
        row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_all.clicked.connect(lambda: self._check_all(True))
        btn_none = QPushButton("全不选")
        btn_none.clicked.connect(lambda: self._check_all(False))
        row.addWidget(btn_all)
        row.addWidget(btn_none)
        lv.addWidget(self.btn_folder)
        lv.addWidget(self.lbl_kml)
        lv.addWidget(QLabel("片段（勾选后批量烧录）"))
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

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        box = QWidget()
        bv = QVBoxLayout(box)
        self.spins: dict[str, dict[str, QDoubleSpinBox]] = {}
        self.checks: dict[str, QCheckBox] = {}
        for key, name, flag in COMPONENTS:
            gb = QGroupBox(name)
            gv = QVBoxLayout(gb)
            chk = QCheckBox("显示")
            self.checks[key] = chk
            if flag:
                chk.toggled.connect(lambda on, f=flag: self._toggle(f, on))
            else:
                chk.setChecked(True)
                chk.setEnabled(False)
            gv.addWidget(chk)
            grid = QGridLayout()
            grid.setHorizontalSpacing(4)
            grid.setVerticalSpacing(4)
            # 第一行：位置 X / Y；第二行：尺寸
            self.spins[key] = {}
            for col, (attr, label) in enumerate((("x", "X"), ("y", "Y"))):
                grid.addWidget(QLabel(label), 0, col * 2)
                sp = QDoubleSpinBox()
                sp.setRange(-2000, 4000)
                sp.setDecimals(1)
                sp.setSingleStep(5)
                sp.setFixedWidth(84)
                sp.valueChanged.connect(
                    lambda _v, k=key, a=attr: self._on_spin(k, a))
                self.spins[key][attr] = sp
                grid.addWidget(sp, 0, col * 2 + 1)

            size_specs = ([("scale", "大小")] if key in ("panel", "track") else
                          [("w", "宽"), ("h", "高")] if key in ("elev", "heart")
                          else [("size", "大小")])
            for col, (attr, label) in enumerate(size_specs):
                grid.addWidget(QLabel(label), 1, col * 2)
                sp = QDoubleSpinBox()
                sp.setRange(0, 4000)
                sp.setDecimals(2 if key in ("panel", "track") else 1)
                sp.setSingleStep(0.05 if key in ("panel", "track") else 5)
                sp.setFixedWidth(84)
                sp.valueChanged.connect(
                    lambda _v, k=key, a=attr: self._on_spin(k, a))
                self.spins[key][attr] = sp
                grid.addWidget(sp, 1, col * 2 + 1)
            gv.addLayout(grid)
            bv.addWidget(gb)
        bv.addStretch(1)
        scroll.setWidget(box)
        self.tabs = QTabWidget()
        self.tabs.addTab(scroll, "布局")
        self.tabs.addTab(self._build_style_tab(), "样式")
        rv.addWidget(self.tabs, 1)

        for btn, slot in (("刷新预览", self._render_preview),
                          ("保存预设…", self._save_preset),
                          ("载入预设…", self._load_preset),
                          ("烧录勾选片段", self._bake_checked)):
            b = QPushButton(btn)
            b.clicked.connect(slot)
            rv.addWidget(b)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFixedHeight(130)
        rv.addWidget(self.log)

        lay.addWidget(left)
        lay.addWidget(self.canvas, 1)
        lay.addWidget(right)

    # ───────── 素材 ─────────
    def _pick_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择素材目录")
        if d:
            self.load_folder(Path(d))

    def load_folder(self, folder: Path) -> None:
        self.folder = folder
        self.kml = next(folder.glob("*.kml"), None)
        if not self.kml:
            QMessageBox.warning(self, "缺少 KML", "目录内没有 .kml 轨迹文件")
            return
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
        self._sync_spins()
        self._refresh_style()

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
                  - self.hud.clock.begin).total_seconds() + self.clip_mid
        hud_img = pil_to_qimage(self.hud.frame(offset))
        self.canvas.set_images(self.base_frame, hud_img, self.hud, self.ratio)
        self._sync_spins()

    # ───────── 参数联动 ─────────
    def _toggle(self, flag: str, on: bool) -> None:
        if not self.hud:
            return
        if flag == "show_trajectory":
            self.hud.show_trajectory = on
        else:
            setattr(self.hud.r, flag, on)
        self._schedule()

    def _on_canvas_changed(self) -> None:
        self._schedule()

    def _on_canvas_selected(self, key: str) -> None:
        self._sync_spins(selected=key)

    def _schedule(self) -> None:
        self._capture_layout()
        self._sync_spins()
        self._timer.start(160)

    def _on_spin(self, key: str, attr: str) -> None:
        if not self.hud:
            return
        r = self.hud.r
        sp = self.spins[key]
        x, y = sp["x"].value(), sp["y"].value()
        if key == "track":
            r.trajectory_offset = (x, y)
            r.trajectory_scale = max(0.1, min(5.0, sp["scale"].value()))
        elif key == "panel":
            r.panel_pos = (x, y)
            r.panel_scale = max(0.3, min(4.0, sp["scale"].value()))
        elif key == "gauge":
            r.slope_gauge_pos = (x, y)
            r.slope_gauge_size = sp["size"].value()
        elif key == "ring":
            r.progress_ring_pos = (x, y)
            r.progress_ring_size = sp["size"].value()
        elif key == "elev":
            r.elev_profile_pos = (x, y)
            r.elev_profile_w = max(120.0, sp["w"].value())
            r.elev_profile_h = max(80.0, sp["h"].value())
        elif key == "heart":
            r.hr_card_pos = (x, y)
            r.hr_card_w = max(100.0, sp["w"].value())
            r.hr_card_h = max(60.0, sp["h"].value())
        self._schedule()

    def _sync_spins(self, selected: str = "") -> None:
        if not self.hud:
            return
        r = self.hud.r
        vals = {
            "track": (r.trajectory_offset, {"scale": r.trajectory_scale}),
            "panel": (r.panel_pos, {"scale": r.panel_scale}),
            "gauge": (r.slope_gauge_pos, {"size": r.slope_gauge_size}),
            "ring": (r.progress_ring_pos, {"size": r.progress_ring_size}),
            "elev": (r.elev_profile_pos, {"w": r.elev_profile_w,
                                          "h": r.elev_profile_h}),
            "heart": (r.hr_card_pos, {"w": r.hr_card_w, "h": r.hr_card_h}),
        }
        self.checks["track"].setChecked(self.hud.show_trajectory)
        self.checks["gauge"].setChecked(r.show_slope_gauge)
        self.checks["ring"].setChecked(r.show_progress_ring)
        self.checks["elev"].setChecked(r.show_elev_profile)
        self.checks["heart"].setChecked(r.show_heart_card)
        for key, (pos, extra) in vals.items():
            sp = self.spins[key]
            for name, val in (("x", pos[0]), ("y", pos[1]), *extra.items()):
                sp[name].blockSignals(True)
                sp[name].setValue(float(val))
                sp[name].blockSignals(False)
                sp[name].setEnabled(self.checks[key].isChecked())
        if selected:
            self.canvas.current = selected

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
            "hr_card_pos": list(r.hr_card_pos),
            "hr_card_w": r.hr_card_w,
            "hr_card_h": r.hr_card_h,
        }
        # 与横屏工程一致的完整外观参数
        style = {}
        for key in STYLE_KEYS:
            val = getattr(r, key, None)
            style[key] = list(val) if isinstance(val, tuple) else val
        style["panel_fields"] = list(r.panel_fields)
        self.layouts[self.ratio].update(style)

    # ── 样式（与横屏工程一致的配置项）──
    def _build_style_tab(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        box = QWidget()
        bv = QVBoxLayout(box)

        gb = QGroupBox("数据面板字段")
        g = QGridLayout(gb)
        for i, name in enumerate(PANEL_FIELD_NAMES):
            chk = QCheckBox(name)
            chk.toggled.connect(self._on_fields_changed)
            g.addWidget(chk, i // 2, i % 2)
            self.field_checks[name] = chk

        def refresh_fields() -> None:
            if not self.hud:
                return
            cur = set(self.hud.r.panel_fields)
            for n, chk in self.field_checks.items():
                chk.blockSignals(True)
                chk.setChecked(n in cur)
                chk.blockSignals(False)

        self._refreshers.append(refresh_fields)
        bv.addWidget(gb)

        gb = QGroupBox("数据面板外观")
        g = QGridLayout(gb)
        self._add_spin(g, 0, "背景宽度", "panel_bg_w", 100, 1400, 10, 0)
        self._add_spin(g, 1, "背景不透明度", "panel_bg_alpha_pct", 0, 100, 1, 0)
        bv.addWidget(gb)

        gb = QGroupBox("轨迹")
        g = QGridLayout(gb)
        self._add_spin(g, 0, "线宽", "trajectory_width", 2, 80, 1, 0)
        self._add_spin(g, 1, "节点字号", "node_font_size", 8, 140, 1, 0)
        self._add_color(g, 2, "未走", "unvisited_color")
        self._add_color(g, 3, "已走", "visited_color")
        self._add_color(g, 4, "起点", "start_color")
        self._add_color(g, 5, "终点", "end_color")
        self._add_color(g, 6, "节点", "node_color")
        bv.addWidget(gb)

        gb = QGroupBox("坡度仪")
        g = QGridLayout(gb)
        self._add_combo(g, 0, "样式", "gauge_style", ["arc", "card", "profile"])
        self._add_spin(g, 1, "标签字号", "gauge_label_size", 6, 90, 1)
        self._add_spin(g, 2, "数值字号", "gauge_value_size", 6, 120, 1)
        self._add_color(g, 3, "上坡色", "gauge_edge_top_color")
        self._add_color(g, 4, "下坡色", "gauge_edge_bottom_color")
        self._add_spin(g, 5, "填充不透明度", "gauge_fill_alpha_pct", 0, 100, 1, 0)
        self._add_spin(g, 6, "亮度", "gauge_brightness_pct", 0, 100, 1, 0)
        bv.addWidget(gb)

        gb = QGroupBox("进度环")
        g = QGridLayout(gb)
        self._add_combo(g, 0, "样式", "progress_ring_style", ["circle", "capsule"])
        self._add_color(g, 1, "进度色", "ring_progress_color")
        bv.addWidget(gb)

        gb = QGroupBox("海拔剖面文字")
        g = QGridLayout(gb)
        self._add_spin(g, 0, "标题倍率", "elev_title_scale", 0.5, 3, 0.05, 2)
        self._add_spin(g, 1, "统计倍率", "elev_stat_scale", 0.5, 3, 0.05, 2)
        self._add_spin(g, 2, "刻度倍率", "elev_axis_scale", 0.5, 3, 0.05, 2)
        bv.addWidget(gb)

        gb = QGroupBox("心率卡")
        g = QGridLayout(gb)
        self._add_combo(g, 0, "样式", "hr_card_style", ["pulse", "ecg"])
        self._add_spin(g, 1, "年龄", "hr_age", 10, 90, 1, 0)
        self._add_spin(g, 2, "静息心率", "hr_rest", 35, 110, 1, 0)
        self._add_spin(g, 3, "最大摄氧量", "hr_vo2max", 20, 80, 1, 0)
        self._add_spin(g, 4, "心率上升常数", "hr_tau_up", 1, 300, 1, 0)
        self._add_spin(g, 5, "心率下降常数", "hr_tau_down", 1, 300, 1, 0)
        self._add_spin(g, 6, "海拔修正", "hr_alt_k", -2, 10, 0.1, 2)
        self._add_color(g, 7, "卡片底色", "hr_card_bg_color")
        self._add_spin(g, 8, "底色不透明度", "hr_card_bg_alpha", 0, 100, 1, 0)
        self._add_color(g, 9, "边框色", "hr_card_border_color")
        self._add_spin(g, 10, "边框不透明度", "hr_card_border_alpha", 0, 100, 1, 0)
        self._add_spin(g, 11, "圆角", "hr_card_radius", 0, 80, 1, 0)
        self._add_spin(g, 12, "脉冲尺寸", "hr_pulse_scale", 20, 300, 5, 0)
        self._add_spin(g, 13, "脉冲线宽", "hr_pulse_width", 0.5, 12, 0.1, 1)
        self._add_spin(g, 14, "脉冲透明度", "hr_pulse_alpha", 0, 100, 1, 0)
        self._add_spin(g, 15, "心形尺寸", "hr_heart_scale", 20, 300, 5, 0)
        self._add_spin(g, 16, "标签字号", "hr_label_size", 4, 40, 0.5, 1)
        self._add_spin(g, 17, "数值字号", "hr_value_size", 6, 100, 1, 1)
        self._add_spin(g, 18, "单位字号", "hr_unit_size", 3, 40, 0.5, 1)
        self._add_color(g, 19, "标签颜色", "hr_label_color")
        bv.addWidget(gb)

        bv.addStretch(1)
        scroll.setWidget(box)
        return scroll

    def _add_spin(self, grid: QGridLayout, row: int, label: str, attr: str,
                  lo: float, hi: float, step: float, decimals: float = 1) -> None:
        grid.addWidget(QLabel(label), row, 0)
        sp = QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setSingleStep(step)
        sp.setDecimals(int(decimals))
        sp.setFixedWidth(96)
        sp.valueChanged.connect(lambda v, a=attr: self._style_set(a, v))
        grid.addWidget(sp, row, 1)

        def refresh() -> None:
            if not self.hud:
                return
            sp.blockSignals(True)
            sp.setValue(float(getattr(self.hud.r, attr)))
            sp.blockSignals(False)

        self._refreshers.append(refresh)

    def _add_color(self, grid: QGridLayout, row: int, label: str,
                   attr: str) -> None:
        grid.addWidget(QLabel(label), row, 0)
        btn = QPushButton()
        btn.setFixedWidth(96)
        btn.clicked.connect(lambda _=False, a=attr: self._pick_color(a))
        grid.addWidget(btn, row, 1)

        def refresh() -> None:
            if not self.hud:
                return
            c = tuple(getattr(self.hud.r, attr))
            btn.setText("#%02x%02x%02x" % c)
            btn.setStyleSheet(f"background:rgb({c[0]},{c[1]},{c[2]});"
                              f"color:#fff;border:1px solid #555")

        self._refreshers.append(refresh)

    def _add_combo(self, grid: QGridLayout, row: int, label: str,
                   attr: str, items: list) -> None:
        grid.addWidget(QLabel(label), row, 0)
        cmb = QComboBox()
        cmb.addItems(items)
        cmb.setFixedWidth(96)
        cmb.currentTextChanged.connect(lambda v, a=attr: self._style_set(a, v))
        grid.addWidget(cmb, row, 1)

        def refresh() -> None:
            if not self.hud:
                return
            cmb.blockSignals(True)
            cmb.setCurrentText(str(getattr(self.hud.r, attr)))
            cmb.blockSignals(False)

        self._refreshers.append(refresh)

    def _refresh_style(self) -> None:
        if not self.hud:
            return
        for fn in self._refreshers:
            fn()

    def _style_set(self, attr: str, val) -> None:
        if not self.hud:
            return
        setattr(self.hud.r, attr, val)
        if attr in HR_MODEL_KEYS:
            self.hud.r.hr_recompute()
        self._schedule()

    def _on_fields_changed(self) -> None:
        if not self.hud:
            return
        self.hud.r.panel_fields = [n for n in PANEL_FIELD_NAMES
                                   if self.field_checks[n].isChecked()]
        self._schedule()

    def _pick_color(self, attr: str) -> None:
        if not self.hud:
            return
        col = QColorDialog.getColor(QColor(*getattr(self.hud.r, attr)), self,
                                    "选择颜色")
        if col.isValid():
            setattr(self.hud.r, attr, (col.red(), col.green(), col.blue()))
            self._refresh_style()
            self._schedule()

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
        picked = [self.clips[i] for i in range(self.list_clips.count())
                  if self.list_clips.item(i).checkState() == Qt.Checked]
        if not picked:
            QMessageBox.information(self, "未选择", "请先勾选要烧录的片段")
            return
        self._capture_layout()
        layout = dict(self.layouts[self.ratio])
        self.worker = BakeWorker(self.folder, picked, self.ratio, layout,
                                 self.fit, self.crop_x, self.rotate)
        self.worker.log.connect(self.log.append)
        self.worker.done.connect(
            lambda ok, fail: self.log.append(f"批量结束：成功 {ok}，失败 {fail}"))
        self.worker.start()
        self.log.append(f"开始烧录 {len(picked)} 段（{self.ratio}）…")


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
