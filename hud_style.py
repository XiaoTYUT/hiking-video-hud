"""仪表盘外观配置：完整仪表盘与小仪表盘共用的一份定义。

完整视频（app.py）和短视频叠加层（hud_editor.py / clip_hud.py）都从这里
读取同一套配置项、同一份持久化文件（%APPDATA%\\KmlPath\\style_defaults.json），
避免两套界面各存一份、改了一边另一边不生效。

新增外观配置项的正确做法：只在 STYLE_GROUPS 里加一行（渲染器要先有同名
属性）。小仪表盘的样式页、capture_style / apply_style / 共享文件读写都按
STYLE_KEYS 自动遍历，不需要改第二处；完整仪表盘的设置窗口若想单独给控件，
再在那里接线，但即使不接线，共享样式也会通过 apply_style 作用到渲染器。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from renderer import normalize_key_nodes, normalize_time_bar_value

PANEL_FIELD_NAMES = ["当前海拔", "当前坡度", "累计爬升", "已行里程",
                     "当前配速", "运动耗时", "总耗时"]

# 配置项定义：(属性名, 显示名, 控件类型, 其余参数)
#   num    → 最小值, 最大值, 步长, 小数位
#   color  → 无
#   combo  → 可选项列表
STYLE_GROUPS = [
    ("面板背景", [
        ("panel_bg_w", "背景宽度", "num", 100, 1400, 10, 0),
        ("panel_bg_pad", "背景外扩", "num", 0, 200, 1, 0),
        ("panel_bg_alpha_pct", "背景不透明度", "num", 0, 100, 1, 0),
        ("panel_bg_color", "背景颜色", "color"),
        ("panel_inner_dx", "内容 X 偏移", "num", -600, 600, 1, 1),
        ("panel_inner_dy", "内容 Y 偏移", "num", -600, 600, 1, 1),
        ("panel_inner_scale", "内容缩放 %", "num", 50, 200, 1, 0),
    ]),
    ("轨迹", [
        ("trajectory_width", "线宽", "num", 2, 80, 1, 0),
        ("node_font_size", "节点字号", "num", 8, 140, 1, 0),
        ("node_text_alpha_pct", "节点文字不透明度", "num", 0, 100, 1, 0),
        ("node_text_color", "节点文字颜色", "color"),
        ("node_radius", "节点大小", "num", 2, 60, 1, 0),
        ("node_scale_with_track", "节点随轨迹缩放", "bool"),
        ("position_style", "位置标记", "combo", ["dot", "donkey"]),
        ("position_size", "驴头大小", "num", 16, 800, 2, 0),
        ("unvisited_color", "未走颜色", "color"),
        ("visited_color", "已走颜色", "color"),
        ("start_color", "起点颜色", "color"),
        ("end_color", "终点颜色", "color"),
        ("node_color", "节点颜色", "color"),
        ("node_label_bg_color", "节点标签底色", "color"),
        ("node_label_bg_alpha", "节点标签底不透明度", "num", 0, 100, 1, 0),
    ]),
    ("动态坡度仪", [
        ("show_slope_gauge", "显示坡度仪", "bool"),
        ("gauge_style", "样式", "combo", ["arc", "card", "profile"]),
        ("gauge_label_size", "标签字号", "num", 6, 90, 1, 1),
        ("gauge_value_size", "数值字号", "num", 6, 120, 1, 1),
        ("gauge_edge_top_color", "上坡色", "color"),
        ("gauge_edge_bottom_color", "下坡色", "color"),
        ("gauge_fill_alpha_pct", "填充不透明度", "num", 0, 100, 1, 0),
        ("gauge_brightness_pct", "亮度", "num", 0, 100, 1, 0),
        ("gauge_label_dy", "标签偏移", "num", -300, 300, 1, 0),
        ("gauge_value_dy", "数值偏移", "num", -300, 300, 1, 0),
        ("gauge_inner_dx", "内容 X 偏移", "num", -300, 300, 1, 1),
        ("gauge_inner_dy", "内容 Y 偏移", "num", -300, 300, 1, 1),
        ("gauge_inner_scale", "内容缩放 %", "num", 50, 200, 1, 0),
    ]),
    ("进度环", [
        ("show_progress_ring", "显示进度环", "bool"),
        ("progress_ring_style", "样式", "combo", ["circle", "capsule"]),
        ("ring_progress_color", "进度色", "color"),
        ("ring_inner_dx", "内容 X 偏移", "num", -300, 300, 1, 1),
        ("ring_inner_dy", "内容 Y 偏移", "num", -300, 300, 1, 1),
        ("ring_inner_scale", "内容缩放 %", "num", 50, 200, 1, 0),
    ]),
    ("海拔一览图", [
        ("show_elev_profile", "显示海拔剖面", "bool"),
        ("elev_title_scale", "标题倍率", "num", 0.5, 3, 0.05, 2),
        ("elev_stat_scale", "统计倍率", "num", 0.5, 3, 0.05, 2),
        ("elev_axis_scale", "刻度倍率", "num", 0.5, 3, 0.05, 2),
        ("elev_inner_dx", "内容 X 偏移", "num", -600, 600, 1, 1),
        ("elev_inner_dy", "内容 Y 偏移", "num", -600, 600, 1, 1),
        ("elev_inner_scale", "内容缩放 %", "num", 50, 200, 1, 0),
    ]),
    ("时间海拔条", [
        ("show_time_elev_bar", "显示时间海拔条", "bool"),
        ("time_elev_bar_style", "样式", "combo", ["strip", "bare"]),
        ("time_bar_bg_color", "底条颜色", "color"),
        ("time_bar_bg_alpha", "底条不透明度", "num", 0, 100, 1, 0),
        ("time_bar_border_color", "边框颜色", "color"),
        ("time_bar_border_alpha", "边框不透明度", "num", 0, 100, 1, 0),
        ("time_bar_walk_color", "已走颜色", "color"),
        ("time_bar_unwalk_alpha", "未走曲线不透明度", "num", 0, 100, 1, 0),
        ("time_bar_area", "显示面积", "bool"),
        ("time_bar_area_alpha", "面积不透明度", "num", 0, 100, 1, 0),
        ("time_bar_walk_fill_h", "已走涂色向下延伸(px)", "num", 0, 600, 5, 0),
        ("time_bar_walk_fill_alpha", "已走涂色不透明度", "num", 0, 100, 1, 0),
        ("time_bar_line_w", "曲线线宽", "num", 1, 12, 0.5, 1),
        ("time_bar_node_style", "关键点线型", "combo",
         ["solid", "dashed", "dotted"]),
        ("time_bar_node_alpha", "关键点线不透明度", "num", 0, 100, 1, 0),
        ("time_bar_node_font_size", "关键点名字号", "num", 8, 40, 1, 0),
        ("time_bar_marker_size", "走路驴大小（Ctrl+滚轮）", "num", 10, 400, 2, 0),
    ]),
    ("心率卡", [
        ("show_heart_card", "显示心率卡", "bool"),
        ("hr_card_style", "样式", "combo", ["pulse", "ecg"]),
    ]),
    ("心率模型", [
        ("hr_age", "年龄", "num", 10, 90, 1, 0),
        ("hr_rest", "静息心率", "num", 35, 110, 1, 0),
        ("hr_vo2max", "最大摄氧量", "num", 20, 80, 1, 0),
        ("hr_tau_up", "心率上升常数", "num", 1, 300, 1, 0),
        ("hr_tau_down", "心率下降常数", "num", 1, 300, 1, 0),
        ("hr_alt_k", "海拔修正", "num", -2, 10, 0.1, 2),
        ("hr_warmup_s", "起步平稳时长", "num", 0, 900, 5, 0),
        ("hr_start_bpm", "起步心率", "num", 40, 160, 1, 0),
    ]),
    ("心率卡外观", [
        ("hr_card_bg_color", "卡片底色", "color"),
        ("hr_card_bg_alpha", "底色不透明度", "num", 0, 100, 1, 0),
        ("hr_card_border_color", "边框色", "color"),
        ("hr_card_border_alpha", "边框不透明度", "num", 0, 100, 1, 0),
        ("hr_card_radius", "圆角", "num", 0, 80, 1, 0),
        ("hr_pulse_scale", "脉冲尺寸", "num", 20, 300, 5, 0),
        ("hr_pulse_width", "脉冲线宽", "num", 0.5, 12, 0.1, 1),
        ("hr_pulse_alpha", "脉冲透明度", "num", 0, 100, 1, 0),
        ("hr_heart_scale", "心形尺寸", "num", 20, 300, 5, 0),
        ("hr_heart_dx", "心形 X 偏移", "num", -300, 300, 1, 1),
        ("hr_heart_dy", "心形 Y 偏移", "num", -300, 300, 1, 1),
        ("hr_label_size", "标签字号", "num", 4, 40, 0.5, 1),
        ("hr_label_dx", "标签 X 偏移", "num", -300, 300, 1, 1),
        ("hr_label_dy", "标签 Y 偏移", "num", -300, 300, 1, 1),
        ("hr_value_size", "数值字号", "num", 6, 100, 1, 1),
        ("hr_value_dx", "数值 X 偏移", "num", -300, 300, 1, 1),
        ("hr_value_dy", "数值 Y 偏移", "num", -300, 300, 1, 1),
        ("hr_label_color", "标签颜色", "color"),
    ]),
]

STYLE_KEYS = [item[0] for _, items in STYLE_GROUPS for item in items]

HR_MODEL_KEYS = {"hr_age", "hr_rest", "hr_vo2max", "hr_tau_up",
                 "hr_tau_down", "hr_alt_k", "hr_start_bpm", "hr_warmup_s"}

# 工程文件字段 → Renderer 属性名的特殊映射（其余同名直接赋值）
STYLE_ALIASES = {"line_width": "trajectory_width"}
STYLE_SKIP = {"version", "kml_path", "canvas", "duration", "fps", "seg_fps",
              "seg_traj_style", "segments", "render_scale",
              "show_map", "map", "trajectory", "panel", "key_nodes"}

_appdata = os.environ.get("APPDATA")
CONFIG_DIR = (Path(_appdata) / "KmlPath" if _appdata
              else Path.home() / ".config" / "kml_path")
STYLE_DEFAULTS_PATH = CONFIG_DIR / "style_defaults.json"

# 两种仪表盘各自的「上一次配置」：新建工程时直接沿用同类仪表盘的最后参数
LONG_DEFAULTS_PATH = STYLE_DEFAULTS_PATH.with_name("long_dashboard_defaults.json")
SHORT_DEFAULTS_PATH = STYLE_DEFAULTS_PATH.with_name("short_dashboard_defaults.json")

# 长仪表盘按画布方向分开存档：横屏工程与竖屏工程的布局/外观互不覆盖
# （LONG_DEFAULTS_PATH 仅作为升级前的旧存档兜底读取）
LONG_DEFAULTS_PATHS = {
    "landscape": STYLE_DEFAULTS_PATH.with_name(
        "long_dashboard_defaults_landscape.json"),
    "portrait": STYLE_DEFAULTS_PATH.with_name(
        "long_dashboard_defaults_portrait.json"),
}

# 与具体轨迹/工程绑定的字段，不写进公共默认配置
_DASHBOARD_BOUND_KEYS = {"version", "kml_path", "key_nodes", "key_nodes_kml",
                         "key_nodes_by_kml", "segments",
                         "trajectory"}   # 轨迹平移/缩放随轨迹包围盒，不继承


def dashboard_aspect(canvas) -> str | None:
    """画布 (宽, 高) → "portrait"（竖屏）/ "landscape"（横屏）。"""
    try:
        w, h = int(canvas[0]), int(canvas[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return "portrait" if h > w else "landscape"


def _dashboard_defaults_path(kind: str, aspect: str | None = None) -> Path:
    if kind == "long" and aspect in LONG_DEFAULTS_PATHS:
        return LONG_DEFAULTS_PATHS[aspect]
    return LONG_DEFAULTS_PATH if kind == "long" else SHORT_DEFAULTS_PATH


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_dashboard_defaults(kind: str, aspect: str | None = None) -> dict:
    """读取长/短视频仪表盘上一次的完整配置（不含轨迹绑定项）。

    长仪表盘按 aspect 分方向读取；该方向还没存过时退回旧的单文件存档。
    """
    path = _dashboard_defaults_path(kind, aspect)
    data = _read_json(path)
    if not data and kind == "long" and aspect and path != LONG_DEFAULTS_PATH:
        data = _read_json(LONG_DEFAULTS_PATH)
    return data


def save_dashboard_defaults(kind: str, data: dict,
                            aspect: str | None = None) -> Path | None:
    """把当前仪表盘的配置存成同类仪表盘下次新建工程的默认值。

    长仪表盘按数据里的 canvas 自动判定横屏/竖屏，分别写入各自的存档。
    """
    if kind == "long":
        aspect = aspect or dashboard_aspect(data.get("canvas"))
    clean = {k: v for k, v in data.items() if k not in _DASHBOARD_BOUND_KEYS}
    layouts = data.get("layouts")
    if isinstance(layouts, dict):
        # 短仪表盘把各画幅配置嵌在 layouts 里，同样不能带走轨迹绑定项。
        clean["layouts"] = {
            ratio: ({k: v for k, v in layout.items()
                     if k not in _DASHBOARD_BOUND_KEYS}
                    if isinstance(layout, dict) else layout)
            for ratio, layout in layouts.items()
        }
    try:
        path = _dashboard_defaults_path(kind, aspect)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(clean, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path
    except OSError:
        return None


def apply_style(r, cfg: dict, overlay: bool = False,
                key_nodes: bool = False) -> None:
    """把工程/样式文件里的仪表盘参数套到 Renderer 上（与 GUI 所见一致）。

    overlay=True：只覆盖外观配置（STYLE_KEYS / panel_fields），
    不动各组件位置、显隐与分段。两种仪表盘共用一份外观配置时用，
    避免把 16:9 的布局套到 9:16 竖屏上。
    key_nodes=True：同时套用 cfg 里的关键节点（调用方需确认属于同一份 KML）。
    """
    for key, val in cfg.items():
        if key in STYLE_SKIP:
            continue
        attr = STYLE_ALIASES.get(key, key)
        if overlay and attr not in STYLE_KEYS:
            continue
        if not hasattr(r, attr):
            continue
        if isinstance(val, list) and val and all(isinstance(x, int) for x in val):
            val = tuple(val)
        val = normalize_time_bar_value(attr, val)
        setattr(r, attr, val)

    if overlay:
        if "panel_fields" in cfg:
            r.panel_fields = list(cfg["panel_fields"])
    else:
        if "panel" in cfg:
            r.panel_pos = tuple(cfg["panel"].get("pos", r.panel_pos))
            r.panel_scale = cfg["panel"].get("scale", r.panel_scale)
        if "trajectory" in cfg:
            r.trajectory_offset = tuple(cfg["trajectory"].get("offset", r.trajectory_offset))
            r.trajectory_scale = cfg["trajectory"].get("scale", r.trajectory_scale)

    if key_nodes and "key_nodes" in cfg:
        r.key_nodes = normalize_key_nodes(cfg["key_nodes"])

    if not overlay:
        # 叠加层默认不画地图；工程/样式里显式开启时遵从（短视频仪表盘也能带地图）
        r.show_map = bool(cfg.get("show_map", False))
        r.segments = None
    r.hr_recompute()


def capture_style(r) -> dict:
    """从 Renderer 反向采集共享配置项，便于存盘或同步给另一种模式。"""
    out: dict = {"panel_fields": list(getattr(r, "panel_fields", []))}
    for key in STYLE_KEYS:
        val = getattr(r, key, None)
        if val is None:
            continue
        out[key] = list(val) if isinstance(val, tuple) else val
    # 关键节点属于轨迹配置，但只对同一份 KML 有意义，配 key_nodes_kml 标记
    out["key_nodes"] = _nodes_list(getattr(r, "key_nodes", None))
    return out


def load_style() -> dict:
    try:
        data = json.loads(STYLE_DEFAULTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    # 线宽两种写法（line_width / trajectory_width）保持同步，谁写都一致
    if "line_width" in data:
        data["trajectory_width"] = data["line_width"]
    elif "trajectory_width" in data:
        data["line_width"] = data["trajectory_width"]
    try:
        STYLE_DEFAULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        STYLE_DEFAULTS_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def merge_style(data: dict) -> None:
    """只覆盖传入的配置项，保留其它外观设置（小仪表盘同步时用）。

    关键节点按 KML 分表存储：data 里带了 key_nodes + key_nodes_kml 时，
    写进 key_nodes_by_kml[文件名]，不会顶掉其它素材目录的节点。
    """
    merged = load_style()
    kml_name = Path(str(data.get("key_nodes_kml") or "")).name
    if kml_name and "key_nodes" in data:
        by = merged.get("key_nodes_by_kml")
        if not isinstance(by, dict):
            by = {}
        by[kml_name] = _nodes_list(data["key_nodes"])
        merged["key_nodes_by_kml"] = by
    merged.update(data)
    _write(merged)


def _nodes_list(nodes) -> list:
    """节点 → JSON 友好结构；带方向/种类时保留第 4、5 位（兼容旧三元组）。"""
    out = []
    for n in (nodes or []):
        row = [str(n[0]), float(n[1]), float(n[2])]
        if len(n) >= 4:
            row.append(str(n[3]))
        if len(n) >= 5:
            row.append(str(n[4]))
        out.append(row)
    return out


def nodes_payload(nodes) -> list:
    """工程存档用：节点列表 → 可 JSON 序列化的 list。"""
    return _nodes_list(nodes)


def key_nodes_for(kml_path, data: dict | None = None) -> list | None:
    """共享样式里属于这份 KML 的关键节点。

    关键节点是经纬度，只对生成它的那份 KML 有效；没有这份 KML 的记录时
    返回 None（保持当前 renderer 的节点不变），避免把别的轨迹的标注套过来。
    """
    if not kml_path:
        return None
    data = load_style() if data is None else data
    name = Path(kml_path).name
    by = data.get("key_nodes_by_kml")
    if isinstance(by, dict) and name in by:
        return by[name] or []
    # 兼容旧格式：只有一份 key_nodes + key_nodes_kml
    if "key_nodes" in data:
        tag = Path(str(data.get("key_nodes_kml") or "")).name
        if tag == name:
            return data.get("key_nodes") or []
    return None


def set_key_nodes(kml_path, nodes) -> None:
    """把关键节点写进共享样式（按 KML 文件名分表）。"""
    if not kml_path:
        return
    name = Path(kml_path).name
    merged = load_style()
    by = merged.get("key_nodes_by_kml")
    if not isinstance(by, dict):
        by = {}
    by[name] = _nodes_list(nodes)
    merged["key_nodes_by_kml"] = by
    merged["key_nodes"] = by[name]
    merged["key_nodes_kml"] = name
    _write(merged)


def style_overrides(kml_path) -> dict:
    """取出共享样式里可跨画幅复用的部分，用于覆盖工程自带的旧外观。

    只含外观键与数据项；关键节点仅在 KML 同名时加入。
    """
    data = load_style()
    out: dict = {}
    for key in STYLE_KEYS:
        if key in data:
            out[key] = data[key]
    if "panel_fields" in data:
        out["panel_fields"] = data["panel_fields"]
    # 线宽在完整工程里叫 line_width，统一两种写法，谁读到都能用
    if "trajectory_width" in out:
        out.setdefault("line_width", out["trajectory_width"])
    if "line_width" in data:
        out["line_width"] = data["line_width"]
    nodes = key_nodes_for(kml_path, data)
    if nodes is not None:
        out["key_nodes"] = nodes
    return out
