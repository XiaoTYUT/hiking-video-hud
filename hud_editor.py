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
                             QDoubleSpinBox, QFileDialog, QFrame, QGridLayout,
                             QGroupBox, QHBoxLayout, QInputDialog, QLabel,
                             QListWidget, QListWidgetItem, QMainWindow,
                             QMessageBox, QPushButton, QScrollArea, QSlider,
                             QTabWidget, QTextEdit, QVBoxLayout, QWidget)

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
    ("heart", "心率卡", "show_heart_card"),
]

# 配置项定义来自 hud_style，完整仪表盘与小仪表盘共用同一套
PANEL_FIELD_NAMES = HS.PANEL_FIELD_NAMES
STYLE_KEYS = HS.STYLE_KEYS
HR_MODEL_KEYS = HS.HR_MODEL_KEYS

# 短视频仪表盘工程文件：记录素材目录、片段勾选与各画幅的仪表盘设计
PROJECT_SUFFIX = ".hudproj"
LAST_PROJECT_PATH = HS.STYLE_DEFAULTS_PATH.with_name("hud_editor_last.json")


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

    def reset(self) -> None:
        self.base = QImage()
        self.hud_img = QImage()
        self.hud = None
        self.renderer = None
        self.current = ""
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
        self.tabs.addTab(self._build_style_tab(), "外观与仪表配置")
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
            "ratio": self.ratio,
            "fit": self.fit,
            "crop_x": self.crop_x,
            "rotate": self.rotate,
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

        if data.get("folder"):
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
        self.folder = None
        self.kml = None
        self.clips = []
        self.hud = None
        self.base_frame = None
        self.list_clips.clear()
        self.canvas.reset()
        self.list_nodes.clear()
        self.layouts = {"16:9": {}, "9:16": dict(C.LAYOUT_9X16)}
        self.ratio, self.fit, self.crop_x, self.rotate = "9:16", "crop", 0.5, 90
        for wdg, val in ((self.cmb_ratio, "9:16"), (self.cmb_fit, "铺满裁切"),
                         (self.cmb_rotate, "90°")):
            wdg.blockSignals(True)
            wdg.setCurrentText(val)
            wdg.blockSignals(False)
        self.sld_crop.blockSignals(True)
        self.sld_crop.setValue(50)
        self.sld_crop.blockSignals(False)
        self.lbl_kml.setText("未选择")
        self.project_path = None
        self._update_title()
        self.log.append("已新建工程")

    def _open_project(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "打开仪表盘工程", str(self.folder or Path.home()),
            f"仪表盘工程 (*{PROJECT_SUFFIX});;JSON (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, "打开失败", f"工程文件读取失败：\n{exc}")
            return
        self.project_path = Path(path)
        self._apply_project(data)
        self._remember(Path(path))
        self._update_title()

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
        super().closeEvent(ev)

    # ───────── 素材 ─────────
    def _pick_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择素材目录")
        if d:
            self.project_path = None    # 换素材目录视为新工程，避免覆盖旧工程
            self.load_folder(Path(d))
            self._update_title()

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
        self._refresh_nodes()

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
        self._style_timer.start(400)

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
        # 外观参数由 hud_style 统一采集，完整仪表盘用的也是这一份
        self.layouts[self.ratio].update(HS.capture_style(r))

    # ── 关键节点（与完整仪表盘共用配置）──
    def _refresh_nodes(self) -> None:
        self.list_nodes.clear()
        if not self.hud:
            return
        for name, lon, lat in self.hud.r.key_nodes:
            item = QListWidgetItem(f"{name}    {lon:.5f}, {lat:.5f}")
            self.list_nodes.addItem(item)

    def _clip_track_point(self) -> tuple[float, float] | None:
        """当前片段中间帧对应的轨迹坐标（用于添加关键节点）。"""
        if not self.hud or not self.clips:
            return None
        row = self.list_clips.currentRow()
        if row < 0 or row >= len(self.clips):
            return None
        offset = (self.clips[row].start
                  - self.hud.clock.begin).total_seconds() + self.clip_mid
        idx, _, _ = self.hud.clock.sample(offset)
        idx = max(0, min(len(self.hud.r.points) - 1, int(round(idx))))
        lon, lat = self.hud.r.points[idx][0], self.hud.r.points[idx][1]
        return float(lon), float(lat)

    def _add_node(self) -> None:
        point = self._clip_track_point()
        if point is None:
            QMessageBox.information(self, "提示", "请先选择素材目录和片段")
            return
        name, ok = QInputDialog.getText(
            self, "添加关键节点", "节点名称：",
            text=f"节点 {len(self.hud.r.key_nodes) + 1}")
        if not ok or not name.strip():
            return
        self.hud.r.key_nodes = list(self.hud.r.key_nodes) + [
            (name.strip(), point[0], point[1])]
        self._refresh_nodes()
        self._schedule()

    def _rename_node(self) -> None:
        if not self.hud:
            return
        row = self.list_nodes.currentRow()
        if not (0 <= row < len(self.hud.r.key_nodes)):
            return
        name, lon, lat = self.hud.r.key_nodes[row]
        new, ok = QInputDialog.getText(self, "重命名关键节点", "节点名称：",
                                       text=name)
        if not ok or not new.strip():
            return
        nodes = list(self.hud.r.key_nodes)
        nodes[row] = (new.strip(), lon, lat)
        self.hud.r.key_nodes = nodes
        self._refresh_nodes()
        self._schedule()

    def _delete_node(self) -> None:
        if not self.hud:
            return
        row = self.list_nodes.currentRow()
        if not (0 <= row < len(self.hud.r.key_nodes)):
            return
        nodes = list(self.hud.r.key_nodes)
        nodes.pop(row)
        self.hud.r.key_nodes = nodes
        self._refresh_nodes()
        self._schedule()

    def _sync_shared_style(self) -> None:
        """把外观 + 关键节点写进共享样式，完整仪表盘随后读取即同步。"""
        if not self.hud or not self.kml:
            return
        cfg = HS.capture_style(self.hud.r)
        cfg["key_nodes_kml"] = self.kml.name
        HS.merge_style(cfg)

    # ── 样式（与横屏工程一致的配置项）──
    def _build_style_tab(self) -> QWidget:
        """外观与仪表配置：与完整仪表盘的“外观与标注设置”同结构。

        页签与分组名称、配置项完全一致（数据面板：面板与背景 / 坡度仪 /
        海拔图 & 进度环；轨迹与标注：轨迹 / 关键节点），控件全部由
        hud_style.STYLE_GROUPS 生成，两条仪表盘共用这一份定义。
        地图导航只属于完整视频，短视频叠加层不画地图，故不设该页。
        """
        def scroll_page():
            sc = QScrollArea()
            sc.setWidgetResizable(True)
            sc.setFrameShape(QFrame.NoFrame)
            inner = QWidget()
            lay = QVBoxLayout(inner)
            lay.setContentsMargins(8, 8, 8, 8)
            lay.setSpacing(10)
            lay.setAlignment(Qt.AlignTop)
            sc.setWidget(inner)
            return sc, lay

        def add_group(lay: QVBoxLayout, title: str) -> None:
            items = next(v for t, v in HS.STYLE_GROUPS if t == title)
            gb = QGroupBox(title)
            g = QGridLayout(gb)
            for row, item in enumerate(items):
                attr, label, kind = item[0], item[1], item[2]
                if kind == "num":
                    self._add_spin(g, row, label, attr, *item[3:])
                elif kind == "color":
                    self._add_color(g, row, label, attr)
                elif kind == "combo":
                    self._add_combo(g, row, label, attr, item[3])
            lay.addWidget(gb)

        root = QTabWidget()

        # 数据面板：与完整仪表盘相同的三个子页
        panel_tabs = QTabWidget()
        p1, l1 = scroll_page()
        p2, l2 = scroll_page()
        p3, l3 = scroll_page()
        panel_tabs.addTab(p1, "面板与背景")
        panel_tabs.addTab(p2, "坡度仪")
        panel_tabs.addTab(p3, "海拔图 & 进度环")
        root.addTab(panel_tabs, "数据面板")

        # 面板与背景：数据项显示 + 背景
        gb = QGroupBox("数据项显示")
        g = QGridLayout(gb)
        for i, name in enumerate(PANEL_FIELD_NAMES):
            chk = QCheckBox(name)
            chk.toggled.connect(self._on_fields_changed)
            g.addWidget(chk, i // 2, i % 2)
            self.field_checks[name] = chk
        l1.addWidget(gb)

        def refresh_fields() -> None:
            if not self.hud:
                return
            cur = set(self.hud.r.panel_fields)
            for n, chk in self.field_checks.items():
                chk.blockSignals(True)
                chk.setChecked(n in cur)
                chk.blockSignals(False)

        self._refreshers.append(refresh_fields)
        add_group(l1, "面板背景")

        # 坡度仪
        add_group(l2, "动态坡度仪")

        # 海拔图 & 进度环（心率卡与完整仪表盘一样放在这一页）
        add_group(l3, "海拔一览图")
        add_group(l3, "进度环")
        add_group(l3, "心率卡")
        add_group(l3, "心率卡外观")

        # 轨迹与标注：轨迹 + 关键节点
        p4, l4 = scroll_page()
        root.addTab(p4, "轨迹与标注")
        add_group(l4, "轨迹")

        gb = QGroupBox("关键节点")
        nv = QVBoxLayout(gb)
        self.list_nodes = QListWidget()
        self.list_nodes.setFixedHeight(92)
        self.list_nodes.itemDoubleClicked.connect(lambda *_: self._rename_node())
        nv.addWidget(self.list_nodes)
        nrow = QHBoxLayout()
        for text, slot in (("添加当前点", self._add_node),
                           ("重命名", self._rename_node),
                           ("删除", self._delete_node)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            nrow.addWidget(b)
        nv.addLayout(nrow)
        hint = QLabel("在当前片段中间帧位置添加标注点，与完整仪表盘共用同一份节点配置")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#8b96a6;font-size:11px")
        nv.addWidget(hint)
        l4.addWidget(gb)

        btn_sync = QPushButton("保存为全局样式（完整仪表盘同步生效）")
        btn_sync.clicked.connect(self._save_global_style)
        l4.addWidget(btn_sync)

        l4.addStretch(1)
        return root

    def _save_global_style(self) -> None:
        """把当前外观参数与关键节点写进共享样式，完整仪表盘同步生效。"""
        if not self.hud:
            QMessageBox.information(self, "提示", "请先选择素材目录和片段")
            return
        self._sync_shared_style()
        self.log.append(f"已同步全局样式：{HS.STYLE_DEFAULTS_PATH}")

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
