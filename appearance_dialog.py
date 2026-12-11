"""外观与仪表配置窗口：完整仪表盘与短视频仪表盘共用的唯一实现。

两种仪表盘都只创建一个 AppearanceDialog，宿主（app.MainWindow /
hud_editor.HudEditor）实现下面几个钩子即可：

    get_renderer()               当前 Renderer（可能为 None）
    on_appearance_change(attr)   某个外观属性改完后回调（标脏 / 刷新画布）
    get_kml_name()               当前 KML 文件名（可选）
    open_node_editor()           打开地图选点的关键节点编辑器（两种仪表盘都有）
    add_key_node()               没有地图编辑器时的兜底添加方式（可选）
    extra_options(page, layout)  追加宿主专属项（可选）

配置项全部来自 hud_style.STYLE_GROUPS；尺寸与地图导航项定义在本文件，
因此两边看到的窗口、控件、取值范围完全一致。改动即时写入 Renderer 并
回调宿主，没有「确定 / 取消」按钮。
"""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDialog,
                             QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                             QFormLayout, QFrame, QGridLayout, QGroupBox,
                             QHBoxLayout, QInputDialog, QLabel, QListWidget,
                             QListWidgetItem, QMessageBox, QPushButton,
                             QScrollArea, QTabWidget, QVBoxLayout, QWidget)

import hud_style as HS
from renderer import (GAUGE_COLD_DEFAULT, GAUGE_WARM_DEFAULT,
                      RING_PROGRESS_DEFAULT, node_side, node_kind,
                      NODE_SIDE_LEFT, NODE_KIND_TIMEBAR,
                      load_time_bar_cuts, format_duration,
                      normalize_time_bar_value)

# 不属于通用外观控件、但随工程保存的属性（时间海拔条的视频裁切）
_EXTRA_PROJECT_ATTRS = ("time_bar_cut_path", "time_bar_cut_segments",
                        "time_bar_cut_total_s")

# 以百分比显示的缩放项（Renderer 里存的是 0.1~6 的倍率）
PERCENT_ATTRS = {"panel_scale", "trajectory_scale", "map_scale"}

# 尺寸项：(所在页, 属性, 标签, 最小, 最大, 步长, 小数, 插到哪一项之后)
# 尺寸不再集中放在一个「尺寸」分组里，而是插回各自组件的分组内；
# 锚点为样式属性名或前面已插入的尺寸属性名，None = 放在分组最前。
SIZE_ITEMS = [
    ("panel", "panel_scale", "面板缩放", 10, 600, 5, 0, None),
    ("gauge", "slope_gauge_size", "坡度仪大小", 60, 900, 5, 0,
     "show_slope_gauge"),
    ("elev", "elev_profile_w", "海拔图宽度", 120, 1600, 10, 0,
     "show_elev_profile"),
    ("elev", "elev_profile_h", "海拔图高度", 80, 900, 5, 0, "elev_profile_w"),
    ("timebar", "time_elev_bar_w", "时间海拔条宽度", 200, 3800, 10, 0,
     "show_time_elev_bar"),
    ("timebar", "time_elev_bar_h", "时间海拔条高度", 40, 600, 5, 0,
     "time_elev_bar_w"),
    ("ring", "progress_ring_size", "进度环大小", 50, 900, 5, 0,
     "show_progress_ring"),
    ("heart", "hr_card_w", "心率卡宽度", 100, 900, 10, 0, "show_heart_card"),
    ("heart", "hr_card_h", "心率卡高度", 60, 600, 5, 0, "hr_card_w"),
    ("track", "trajectory_scale", "轨迹缩放", 10, 800, 5, 0,
     "trajectory_width"),
]

# 尺寸项所在页 → 页面里的分组标题
PAGE_GROUP = {"panel": "面板背景", "gauge": "动态坡度仪", "elev": "海拔一览图",
              "timebar": "时间海拔条",
              "ring": "进度环", "heart": "心率卡", "track": "轨迹"}

# 地图导航项：(属性, 标签, 类型, 其余参数)
MAP_ITEMS = [
    ("show_map", "显示地图导航面板", "bool"),
    ("map_show_trajectory", "在地图上显示轨迹", "bool"),
    ("map_traj_ahead_m", "轨迹显示距离", "num", 0, 20000, 10, 0, " 米"),
    ("map_zoom", "缩放级别", "num", 3, 18, 1, 0, ""),
    ("map_scale", "面板缩放", "num", 30, 600, 5, 0, " %"),
    ("map_shape", "地图形状", "combo", [("方形", "rect"), ("圆形", "circle")]),
    ("map_style", "底图样式", "combo", [("标准地图", "standard"),
                                        ("卫星影像", "satellite"),
                                        ("卫星影像（含地名）",
                                         "satellite_labels")]),
    ("map_traj_style", "轨迹样式", "combo", [("高对比（白+主色）", "contrast"),
                                             ("经典（同主画布配色）", "classic")]),
    ("map_heading_up", "朝向模式", "combo", [("正北朝上", False),
                                             ("运动方向朝上", True)]),
    ("map_arrow_style", "位置标记", "combo", [("方向箭头", "arrow"),
                                              ("驴头图标", "donkey")]),
    ("map_donkey_twist", "驴头扭转", "combo", [("跟随运动方向", True),
                                               ("保持正立", False)]),
    ("map_text_delta", "文字图例", "combo", [("较小（更多地名）", 1),
                                             ("标准", 0),
                                             ("较大", -1),
                                             ("特大", -2)]),
    ("map_arrow_size", "标记大小", "num", 4, 80, 2, 0, " px"),
]

# STYLE_GROUPS 里的分组落在哪一页
GROUP_PAGES = {
    "面板背景": "panel",
    "动态坡度仪": "gauge",
    "海拔一览图": "elev",
    "时间海拔条": "timebar",
    "进度环": "ring",
    "心率卡": "heart",
    "心率模型": "heart",
    "心率卡外观": "heart",
    "轨迹": "track",
}

# combo 的显示文案（值仍用 hud_style / Renderer 里的英文代号）
COMBO_LABELS = {
    "gauge_style": [("坡度剖面卡（方案A）", "profile"),
                    ("半圆弧仪表（方案B）", "arc"),
                    ("HUD 深色卡片（方案D）", "card")],
    "progress_ring_style": [("经典满环", "circle"),
                            ("紧凑胶囊", "capsule")],
    "hr_card_style": [("心跳声呐（推荐）", "pulse"),
                      ("心电波形（ECG）", "ecg")],
    "time_elev_bar_style": [("半透明底条", "strip"), ("裸线", "bare")],
    "time_bar_node_style": [("实线", "solid"), ("虚线", "dashed"),
                            ("点线", "dotted")],
    "position_style": [("红点光晕", "dot"), ("驴头图标", "donkey")],
}

# 没有任何配色/样式存档时的兜底初值（与 Renderer 默认值一致）
DEFAULTS = {
    "panel_bg_w": 320, "panel_bg_pad": 0, "panel_bg_alpha_pct": 45,
    "panel_bg_color": (128, 128, 128),
    "panel_inner_dx": 0.0, "panel_inner_dy": 0.0, "panel_inner_scale": 100.0,
    "gauge_inner_dx": 0.0, "gauge_inner_dy": 0.0, "gauge_inner_scale": 100.0,
    "elev_inner_dx": 0.0, "elev_inner_dy": 0.0, "elev_inner_scale": 100.0,
    "ring_inner_dx": 0.0, "ring_inner_dy": 0.0, "ring_inner_scale": 100.0,
    "trajectory_width": 16, "node_font_size": 41, "node_radius": 8,
    "node_text_alpha_pct": 100, "node_text_color": (255, 255, 255),
    "node_scale_with_track": True,
    "position_style": "donkey", "position_size": 48,
    "unvisited_color": (180, 100, 255), "visited_color": (255, 70, 70),
    "start_color": (100, 240, 120), "end_color": (240, 80, 80),
    "node_color": (255, 200, 60),
    "node_label_bg_color": (0, 0, 0), "node_label_bg_alpha": 45,
    "show_slope_gauge": True, "gauge_style": "arc",
    "gauge_label_size": 20, "gauge_value_size": 24,
    "gauge_edge_top_color": tuple(GAUGE_WARM_DEFAULT),
    "gauge_edge_bottom_color": tuple(GAUGE_COLD_DEFAULT),
    "gauge_fill_alpha_pct": 85, "gauge_brightness_pct": 82,
    "gauge_label_dy": 0, "gauge_value_dy": 0,
    "show_progress_ring": True, "progress_ring_style": "circle",
    "ring_progress_color": tuple(RING_PROGRESS_DEFAULT),
    "show_elev_profile": True,
    "elev_title_scale": 1.0, "elev_stat_scale": 1.0, "elev_axis_scale": 1.0,
    "show_time_elev_bar": False, "time_elev_bar_style": "strip",
    "time_bar_bg_color": (14, 18, 26), "time_bar_bg_alpha": 35,
    "time_bar_border_color": (255, 255, 255), "time_bar_border_alpha": 14,
    "time_bar_walk_color": (24, 112, 74), "time_bar_unwalk_alpha": 60,
    "time_bar_area": True, "time_bar_area_alpha": 16, "time_bar_line_w": 3.0,
    "time_bar_walk_fill_h": 0.0, "time_bar_walk_fill_alpha": 100.0,
    "time_bar_node_style": "dashed", "time_bar_node_alpha": 30,
    "time_bar_node_font_size": 18, "time_bar_marker_size": 34,
    "show_heart_card": True, "hr_card_style": "pulse",
    "hr_age": 35, "hr_rest": 62, "hr_vo2max": 42,
    "hr_tau_up": 40, "hr_tau_down": 100, "hr_alt_k": 0.0,
    "hr_start_bpm": 70, "hr_warmup_s": 60,
    "hr_card_bg_color": (14, 18, 26), "hr_card_bg_alpha": 87,
    "hr_card_border_color": (255, 255, 255), "hr_card_border_alpha": 16,
    "hr_card_radius": 13, "hr_pulse_scale": 100, "hr_pulse_width": 1.8,
    "hr_pulse_alpha": 63, "hr_heart_scale": 100, "hr_label_size": 10,
    "hr_heart_dx": 0.0, "hr_heart_dy": 0.0,
    "hr_label_dx": 0.0, "hr_label_dy": 0.0,
    "hr_value_dx": 0.0, "hr_value_dy": 0.0,
    "hr_value_size": 28,
    "hr_label_color": (147, 160, 180),
    # 尺寸 / 缩放 / 地图（不属于共享样式，只随工程保存）
    "panel_scale": 1.0, "trajectory_scale": 1.0, "slope_gauge_size": 140.0,
    "elev_profile_w": 360.0, "elev_profile_h": 190.0,
    "time_elev_bar_w": 1760.0, "time_elev_bar_h": 90.0,
    "progress_ring_size": 140.0, "hr_card_w": 300.0, "hr_card_h": 170.0,
    "show_map": False, "map_show_trajectory": False, "map_traj_ahead_m": 0.0,
    "map_zoom": 15, "map_scale": 1.0, "map_shape": "rect",
    "map_style": "standard", "map_traj_style": "contrast",
    "map_heading_up": False, "map_text_delta": 0, "map_arrow_size": 14,
    "map_arrow_style": "arrow", "map_donkey_twist": True,
}

def _scroll_page():
    """一页 = 滚动区 + 靠上排版的内容容器。"""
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


class AppearanceDialog(QDialog):
    """两种仪表盘共用的「外观与仪表配置」窗口（非模态，改动即时生效）。"""

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.setWindowTitle("外观与仪表配置")
        self.setModal(False)
        self.setMinimumSize(540, 600)

        self._controls: dict[str, tuple] = {}
        self._field_checks: dict[str, QCheckBox] = {}
        self.list_nodes: QListWidget | None = None

        self._values: dict = dict(DEFAULTS)
        style = HS.load_style()
        for key in HS.STYLE_KEYS:
            if key in style:
                self._values[key] = style[key]
        self._values["panel_fields"] = list(HS.PANEL_FIELD_NAMES)

        self._build_ui()
        self.refresh_from_renderer()

    # ── UI 构建 ──
    def _build_ui(self) -> None:
        tabs = QTabWidget()

        panel_tabs = QTabWidget()
        p1, l1 = _scroll_page()
        p2, l2 = _scroll_page()
        p_elev, l_elev = _scroll_page()
        p_time, l_time = _scroll_page()
        p_ring, l_ring = _scroll_page()
        p_heart, l_heart = _scroll_page()
        panel_tabs.addTab(p1, "面板与背景")
        panel_tabs.addTab(p2, "动态坡度仪")
        panel_tabs.addTab(p_elev, "海拔一览图")
        panel_tabs.addTab(p_time, "时间海拔条")
        panel_tabs.addTab(p_ring, "进度环")
        panel_tabs.addTab(p_heart, "心率卡")
        tabs.addTab(panel_tabs, "数据面板")

        p_map, l_map = _scroll_page()
        tabs.addTab(p_map, "地图导航")
        p_track, l_track = _scroll_page()
        tabs.addTab(p_track, "轨迹与标注")

        pages = {"panel": l1, "gauge": l2, "elev": l_elev, "timebar": l_time,
                 "ring": l_ring, "heart": l_heart, "track": l_track}

        # 数据项显示
        fg = QGroupBox("数据项显示")
        fgrid = QGridLayout(fg)
        for i, name in enumerate(HS.PANEL_FIELD_NAMES):
            chk = QCheckBox(name)
            chk.toggled.connect(self._on_fields_changed)
            self._field_checks[name] = chk
            fgrid.addWidget(chk, i // 2, i % 2)
        l1.addWidget(fg)

        # 各组件的配置：样式项 + 尺寸项按阅读顺序合并，
        # 尺寸（宽/高/大小/缩放）放回各自组件分组，不再集中成一个「尺寸」组
        by_title = dict(HS.STYLE_GROUPS)
        size_by_title = {}
        for page, attr, label, lo, hi, step, dec, anchor in SIZE_ITEMS:
            size_by_title.setdefault(PAGE_GROUP[page], []).append(
                ("size", attr, label, lo, hi, step, dec, anchor))
        for title in ("面板背景", "动态坡度仪", "海拔一览图", "时间海拔条",
                      "进度环", "心率卡", "心率模型", "心率卡外观", "轨迹"):
            rows = [("style",) + item for item in by_title[title]]
            for spec in size_by_title.get(title, ()):
                anchor = spec[-1]
                pos = 0 if anchor is None else next(
                    (i + 1 for i, r in enumerate(rows) if r[1] == anchor),
                    len(rows))
                rows.insert(pos, spec)
            self._add_group(pages[GROUP_PAGES[title]], title, rows)

        # 地图导航
        mg = QGroupBox("地图导航")
        mf = QFormLayout(mg)
        for item in MAP_ITEMS:
            attr, label, kind = item[0], item[1], item[2]
            if kind == "bool":
                self._add_bool(mf, attr, label)
            elif kind == "num":
                self._add_num(mf, attr, label, *item[3:])
            elif kind == "combo":
                self._add_combo(mf, attr, label, item[3])
        l_map.addWidget(mg)

        # 时间海拔条：导入原始视频的裁切文件（按剪辑后时间轴绘制）
        cut_box = QGroupBox("时间海拔条 · 视频裁切")
        cut_lay = QVBoxLayout(cut_box)
        row_cut = QHBoxLayout()
        btn_cut_import = QPushButton("导入裁切文件…")
        btn_cut_import.clicked.connect(self._import_time_bar_cuts)
        btn_cut_clear = QPushButton("清除")
        btn_cut_clear.clicked.connect(self._clear_time_bar_cuts)
        row_cut.addWidget(btn_cut_import)
        row_cut.addWidget(btn_cut_clear)
        row_cut.addStretch(1)
        cut_lay.addLayout(row_cut)
        self.lbl_time_cut = QLabel("未导入裁切文件：时间海拔条按完整时间轴绘制。")
        self.lbl_time_cut.setWordWrap(True)
        self.lbl_time_cut.setStyleSheet("color:#8b96a6;font-size:11px")
        cut_lay.addWidget(self.lbl_time_cut)
        l_time.addWidget(cut_box)

        self._build_nodes_group(l_track)

        # 宿主专属项（完整仪表盘的「画布预览播放」等）
        extra = getattr(self.host, "extra_options", None)
        if callable(extra):
            extra("gauge", l2)
            extra("heart", l_heart)

        for lay in (l1, l2, l_elev, l_ring, l_heart, l_map, l_track):
            lay.addStretch(1)

        v = QVBoxLayout(self)
        hint = QLabel("改动即时生效，无需保存；两种仪表盘共用这一份配置。")
        hint.setStyleSheet("color:#8b96a6;font-size:11px;padding:2px 4px")
        v.addWidget(hint)
        v.addWidget(tabs)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.hide)
        v.addWidget(bb)

    def _add_group(self, page_layout, title: str, rows) -> None:
        gb = QGroupBox(title)
        form = QFormLayout(gb)
        for row in rows:
            if row[0] == "size":
                # ("size", 属性, 标签, 最小, 最大, 步长, 小数, 锚点)
                _, attr, label, lo, hi, step, dec = row[:7]
                suffix = " %" if attr in PERCENT_ATTRS else " px"
                self._add_num(form, attr, label, lo, hi, step, dec, suffix)
                continue
            # ("style", 属性, 标签, 类型, 其余参数)
            attr, label, kind = row[1], row[2], row[3]
            if kind == "num":
                self._add_num(form, attr, label, *row[4:])
            elif kind == "color":
                self._add_color(form, attr, label)
            elif kind == "combo":
                self._add_combo(form, attr, label,
                                COMBO_LABELS.get(attr, row[4]))
            elif kind == "bool":
                self._add_bool(form, attr, label)
        page_layout.addWidget(gb)

    def _add_num(self, form: QFormLayout, attr: str, label: str,
                 lo: float, hi: float, step: float, dec: float,
                 suffix: str = "") -> None:
        sp = QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setSingleStep(step)
        sp.setDecimals(int(dec))
        sp.setSuffix(suffix)
        sp.setFixedWidth(118)
        sp.valueChanged.connect(lambda v, a=attr: self._on_num(a, v))
        form.addRow(label, sp)
        self._controls[attr] = ("num", sp, int(dec))

    def _add_bool(self, form: QFormLayout, attr: str, label: str) -> None:
        chk = QCheckBox(label)
        chk.toggled.connect(lambda on, a=attr: self._apply(a, bool(on)))
        form.addRow(chk)
        self._controls[attr] = ("bool", chk, None)

    def _add_color(self, form: QFormLayout, attr: str, label: str) -> None:
        btn = QPushButton()
        btn.setFixedWidth(118)
        btn.clicked.connect(lambda _=False, a=attr: self._pick_color(a))
        form.addRow(label, btn)
        self._controls[attr] = ("color", btn, None)

    def _add_combo(self, form: QFormLayout, attr: str, label: str,
                   items) -> None:
        cmb = QComboBox()
        for text, data in items:
            cmb.addItem(text, data)
        cmb.setFixedWidth(150)
        cmb.currentIndexChanged.connect(
            lambda idx, a=attr: self._on_combo(a, idx))
        form.addRow(label, cmb)
        self._controls[attr] = ("combo", cmb, None)

    def _build_nodes_group(self, page_layout) -> None:
        gb = QGroupBox("关键节点")
        v = QVBoxLayout(gb)
        self.list_nodes = QListWidget()
        self.list_nodes.setFixedHeight(100)
        self.list_nodes.itemDoubleClicked.connect(lambda *_: self._rename_node())
        v.addWidget(self.list_nodes)
        row = QHBoxLayout()
        editor = (getattr(self.host, "open_node_editor", None)
                  or getattr(self.host, "_open_node_editor", None))
        if callable(editor):
            b = QPushButton("编辑节点…")
            b.clicked.connect(self._edit_nodes)
            row.addWidget(b)
        elif callable(getattr(self.host, "add_key_node", None)):
            b = QPushButton("添加当前点")
            b.clicked.connect(self._add_node)
            row.addWidget(b)
        for text, slot in (("重命名", self._rename_node),
                           ("删除", self._delete_node)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        v.addLayout(row)
        hint = QLabel("「编辑节点…」打开地图，右键点击轨迹选点添加、左键点击节点删除；"
                      "与另一种仪表盘共用同一份节点配置（按 KML 分开保存）")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#8b96a6;font-size:11px")
        v.addWidget(hint)
        page_layout.addWidget(gb)

    # ── 值读写 ──
    def _on_num(self, attr: str, v: float) -> None:
        dec = self._controls[attr][2]
        if attr in PERCENT_ATTRS:
            val = float(v) / 100.0
        elif dec == 0:
            val = int(round(v))
        else:
            val = float(v)
        self._apply(attr, val)

    def _on_combo(self, attr: str, idx: int) -> None:
        cmb = self._controls[attr][1]
        self._apply(attr, cmb.itemData(idx))

    def _pick_color(self, attr: str) -> None:
        cur = QColor(*self._values.get(attr, (255, 255, 255)))
        c = QColorDialog.getColor(cur, self, "选择颜色")
        if c.isValid():
            self._apply(attr, (c.red(), c.green(), c.blue()))

    def _apply(self, attr: str, val) -> None:
        """写进当前 Renderer 并回调宿主（改动即时生效）。"""
        self._values[attr] = val
        r = self.host.get_renderer()
        if r is not None and hasattr(r, attr):
            setattr(r, attr, val)
            if attr in HS.HR_MODEL_KEYS:
                r.hr_recompute()
        self._refresh_control(attr)
        self._sync_enabled()
        self.host.on_appearance_change(attr)

    def _sync_enabled(self) -> None:
        """从属项联动：未显示地图轨迹时，轨迹显示距离不可调。"""
        ahead = self._controls.get("map_traj_ahead_m")
        if ahead:
            ahead[1].setEnabled(bool(self._values.get("map_show_trajectory")))

    def _on_fields_changed(self) -> None:
        fields = [n for n in HS.PANEL_FIELD_NAMES
                  if self._field_checks[n].isChecked()]
        self._values["panel_fields"] = fields
        r = self.host.get_renderer()
        if r is not None:
            r.panel_fields = list(fields)
        self.host.on_appearance_change("panel_fields")

    def _refresh_control(self, attr: str) -> None:
        if attr not in self._controls:
            return
        kind, w, _ = self._controls[attr]
        val = self._values.get(attr)
        if val is None:
            return
        w.blockSignals(True)
        try:
            if kind == "num":
                w.setValue(float(val) * 100.0 if attr in PERCENT_ATTRS
                           else float(val))
            elif kind == "bool":
                w.setChecked(bool(val))
            elif kind == "color":
                self._style_color_btn(w, val)
            elif kind == "combo":
                idx = w.findData(val)
                if idx < 0:
                    idx = w.findData(bool(val))
                w.setCurrentIndex(max(0, idx))
        finally:
            w.blockSignals(False)

    @staticmethod
    def _style_color_btn(btn: QPushButton, val) -> None:
        c = QColor(int(val[0]), int(val[1]), int(val[2]))
        btn.setText(c.name())
        txt = "#000" if (c.red() + c.green() + c.blue()) > 420 else "#fff"
        btn.setStyleSheet(f"background-color:{c.name()};color:{txt};"
                          "border:1px solid #666;")

    def refresh_from_renderer(self, attrs=None) -> None:
        """把 Renderer 上的当前值回填到控件（工程载入 / 画布拖动后调用）。"""
        r = self.host.get_renderer()
        if r is not None:
            for attr in self._controls:
                val = getattr(r, attr, None)
                if val is None:
                    continue
                self._values[attr] = (list(val) if isinstance(val, tuple)
                                      else val)
            fields = getattr(r, "panel_fields", None)
            if fields is not None:
                self._values["panel_fields"] = list(fields)
        for attr in (self._controls if attrs is None else attrs):
            self._refresh_control(attr)
        cur = set(self._values.get("panel_fields") or [])
        for name, chk in self._field_checks.items():
            chk.blockSignals(True)
            chk.setChecked(name in cur)
            chk.blockSignals(False)
        self._sync_enabled()
        self.refresh_key_nodes()
        self._update_time_cut_label()

    # ── 时间海拔条：视频裁切文件 ──
    def _update_time_cut_label(self) -> None:
        lbl = getattr(self, "lbl_time_cut", None)
        if lbl is None:
            return
        r = self.host.get_renderer()
        path = (getattr(r, "time_bar_cut_path", "")
                or self._values.get("time_bar_cut_path") or "")
        segs = (getattr(r, "time_bar_cut_segments", None)
                or self._values.get("time_bar_cut_segments") or [])
        if not path or not segs:
            lbl.setText("未导入裁切文件：时间海拔条按完整时间轴绘制。")
            return
        kept = sum(max(0.0, float(e) - float(s)) for s, e in segs)
        lbl.setText(
            f"已导入：{Path(path).name}　保留 {len(segs)} 段，共 "
            f"{format_duration(kept)}；其余时间段已剪掉，"
            "关键节点吸附到剪接点。")

    def _import_time_bar_cuts(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入视频裁切文件", "",
            "裁切文件 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            info = load_time_bar_cuts(path)
        except Exception as e:      # 文件缺失 / JSON 损坏 / 格式不符
            QMessageBox.warning(self, "导入失败",
                                f"无法解析裁切文件：\n{e}")
            return
        kept = info["kept"]
        r = self.host.get_renderer()
        if r is not None:
            r.set_time_bar_cuts(path, kept, info["total_s"])
        self._values["time_bar_cut_path"] = path
        self._values["time_bar_cut_segments"] = [list(s) for s in kept]
        self._values["time_bar_cut_total_s"] = float(info["total_s"])
        self._update_time_cut_label()
        self.host.on_appearance_change("time_bar_cut")

    def _clear_time_bar_cuts(self) -> None:
        r = self.host.get_renderer()
        if r is not None:
            r.clear_time_bar_cuts()
        self._values.pop("time_bar_cut_path", None)
        self._values.pop("time_bar_cut_segments", None)
        self._values.pop("time_bar_cut_total_s", None)
        self._update_time_cut_label()
        self.host.on_appearance_change("time_bar_cut")

    def refresh_key_nodes(self) -> None:
        """刷新关键节点列表（工程载入 / 节点编辑器关闭后调用）。"""
        if self.list_nodes is None:
            return
        r = self.host.get_renderer()
        nodes = list(getattr(r, "key_nodes", None) or []) if r else []
        self.list_nodes.clear()
        for node in nodes:
            name, lon, lat = node[0], node[1], node[2]
            side = "左" if node_side(node) == NODE_SIDE_LEFT else "右"
            kind = (" · 仅时间条" if node_kind(node) == NODE_KIND_TIMEBAR
                    else "")
            item = QListWidgetItem(
                f"{name}   ({lon:.5f}, {lat:.5f})  标签靠{side}{kind}")
            self.list_nodes.addItem(item)

    # ── 工程数据 ──
    def apply_project(self, data: dict) -> None:
        """把工程里的外观字段套进来（Renderer 尚未创建时也能生效）。"""
        for key, val in data.items():
            attr = HS.STYLE_ALIASES.get(key, key)
            if (attr in self._controls or attr == "panel_fields"
                    or attr in _EXTRA_PROJECT_ATTRS):
                self._values[attr] = normalize_time_bar_value(attr, val)
        for attr in self._controls:
            self._refresh_control(attr)
        fields = self._values.get("panel_fields")
        if fields is not None:
            cur = set(fields)
            for name, chk in self._field_checks.items():
                chk.blockSignals(True)
                chk.setChecked(name in cur)
                chk.blockSignals(False)
        r = self.host.get_renderer()
        if r is not None:
            self.apply_values_to(r)
        self._update_time_cut_label()

    def apply_values_to(self, r) -> None:
        """把窗口当前值整份写到指定 Renderer（新建/切换 KML 时用）。"""
        for attr, val in self._values.items():
            if attr == "panel_fields":
                r.panel_fields = list(val or [])
                continue
            if not hasattr(r, attr):
                continue
            val = normalize_time_bar_value(attr, val)
            setattr(r, attr, tuple(val) if isinstance(val, list) else val)
        r.hr_recompute()

    # ── 关键节点 ──
    def _nodes(self) -> list:
        r = self.host.get_renderer()
        return list(getattr(r, "key_nodes", None) or []) if r else []

    def _set_nodes(self, nodes) -> None:
        r = self.host.get_renderer()
        if r is not None:
            r.key_nodes = list(nodes)
        self.refresh_key_nodes()
        self.host.on_appearance_change("key_nodes")

    def _add_node(self) -> None:
        if self.host.add_key_node():
            self.refresh_key_nodes()

    def _edit_nodes(self) -> None:
        cb = (getattr(self.host, "open_node_editor", None)
              or getattr(self.host, "_open_node_editor", None))
        if callable(cb):
            cb()
        self.refresh_key_nodes()

    def _rename_node(self) -> None:
        nodes = self._nodes()
        row = self.list_nodes.currentRow() if self.list_nodes else -1
        if not (0 <= row < len(nodes)):
            return
        name, lon, lat = nodes[row]
        new, ok = QInputDialog.getText(self, "重命名关键节点", "节点名称：",
                                       text=name)
        if not ok or not new.strip():
            return
        nodes[row] = (new.strip(), lon, lat)
        self._set_nodes(nodes)

    def _delete_node(self) -> None:
        nodes = self._nodes()
        row = self.list_nodes.currentRow() if self.list_nodes else -1
        if not (0 <= row < len(nodes)):
            return
        nodes.pop(row)
        self._set_nodes(nodes)
