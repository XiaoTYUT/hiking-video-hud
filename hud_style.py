"""仪表盘外观配置：完整仪表盘与小仪表盘共用的一份定义。

完整视频（app.py）和短视频叠加层（hud_editor.py / clip_hud.py）都从这里
读取同一套配置项、同一份持久化文件（%APPDATA%\\KmlPath\\style_defaults.json），
避免两套界面各存一份、改了一边另一边不生效。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PANEL_FIELD_NAMES = ["当前海拔", "当前坡度", "累计爬升", "已行里程",
                     "当前配速", "运动耗时", "总耗时"]

# 配置项定义：(属性名, 显示名, 控件类型, 其余参数)
#   num    → 最小值, 最大值, 步长, 小数位
#   color  → 无
#   combo  → 可选项列表
STYLE_GROUPS = [
    ("数据面板外观", [
        ("panel_bg_w", "背景宽度", "num", 100, 1400, 10, 0),
        ("panel_bg_alpha_pct", "背景不透明度", "num", 0, 100, 1, 0),
    ]),
    ("轨迹", [
        ("trajectory_width", "线宽", "num", 2, 80, 1, 0),
        ("node_font_size", "节点字号", "num", 8, 140, 1, 0),
        ("unvisited_color", "未走", "color"),
        ("visited_color", "已走", "color"),
        ("start_color", "起点", "color"),
        ("end_color", "终点", "color"),
        ("node_color", "节点", "color"),
    ]),
    ("坡度仪", [
        ("gauge_style", "样式", "combo", ["arc", "card", "profile"]),
        ("gauge_label_size", "标签字号", "num", 6, 90, 1, 1),
        ("gauge_value_size", "数值字号", "num", 6, 120, 1, 1),
        ("gauge_edge_top_color", "上坡色", "color"),
        ("gauge_edge_bottom_color", "下坡色", "color"),
        ("gauge_fill_alpha_pct", "填充不透明度", "num", 0, 100, 1, 0),
        ("gauge_brightness_pct", "亮度", "num", 0, 100, 1, 0),
    ]),
    ("进度环", [
        ("progress_ring_style", "样式", "combo", ["circle", "capsule"]),
        ("ring_progress_color", "进度色", "color"),
    ]),
    ("海拔剖面文字", [
        ("elev_title_scale", "标题倍率", "num", 0.5, 3, 0.05, 2),
        ("elev_stat_scale", "统计倍率", "num", 0.5, 3, 0.05, 2),
        ("elev_axis_scale", "刻度倍率", "num", 0.5, 3, 0.05, 2),
    ]),
    ("心率卡", [
        ("hr_card_style", "样式", "combo", ["pulse", "ecg"]),
        ("hr_age", "年龄", "num", 10, 90, 1, 0),
        ("hr_rest", "静息心率", "num", 35, 110, 1, 0),
        ("hr_vo2max", "最大摄氧量", "num", 20, 80, 1, 0),
        ("hr_tau_up", "心率上升常数", "num", 1, 300, 1, 0),
        ("hr_tau_down", "心率下降常数", "num", 1, 300, 1, 0),
        ("hr_alt_k", "海拔修正", "num", -2, 10, 0.1, 2),
        ("hr_card_bg_color", "卡片底色", "color"),
        ("hr_card_bg_alpha", "底色不透明度", "num", 0, 100, 1, 0),
        ("hr_card_border_color", "边框色", "color"),
        ("hr_card_border_alpha", "边框不透明度", "num", 0, 100, 1, 0),
        ("hr_card_radius", "圆角", "num", 0, 80, 1, 0),
        ("hr_pulse_scale", "脉冲尺寸", "num", 20, 300, 5, 0),
        ("hr_pulse_width", "脉冲线宽", "num", 0.5, 12, 0.1, 1),
        ("hr_pulse_alpha", "脉冲透明度", "num", 0, 100, 1, 0),
        ("hr_heart_scale", "心形尺寸", "num", 20, 300, 5, 0),
        ("hr_label_size", "标签字号", "num", 4, 40, 0.5, 1),
        ("hr_value_size", "数值字号", "num", 6, 100, 1, 1),
        ("hr_unit_size", "单位字号", "num", 3, 40, 0.5, 1),
        ("hr_label_color", "标签颜色", "color"),
    ]),
]

STYLE_KEYS = [item[0] for _, items in STYLE_GROUPS for item in items]

HR_MODEL_KEYS = {"hr_age", "hr_rest", "hr_vo2max", "hr_tau_up",
                 "hr_tau_down", "hr_alt_k"}

# 工程文件字段 → Renderer 属性名的特殊映射（其余同名直接赋值）
STYLE_ALIASES = {"line_width": "trajectory_width"}
STYLE_SKIP = {"version", "kml_path", "canvas", "duration", "fps", "seg_fps",
              "seg_traj_style", "segments", "use_segments", "render_scale",
              "show_map", "map", "trajectory", "panel", "key_nodes"}

STYLE_DEFAULTS_PATH = (Path(os.environ.get("APPDATA", "")) / "KmlPath"
                       / "style_defaults.json")


def apply_style(r, cfg: dict) -> None:
    """把工程/样式文件里的仪表盘参数套到 Renderer 上（与 GUI 所见一致）。"""
    for key, val in cfg.items():
        if key in STYLE_SKIP:
            continue
        attr = STYLE_ALIASES.get(key, key)
        if not hasattr(r, attr):
            continue
        if isinstance(val, list) and val and all(isinstance(x, int) for x in val):
            val = tuple(val)
        setattr(r, attr, val)

    if "panel" in cfg:
        r.panel_pos = tuple(cfg["panel"].get("pos", r.panel_pos))
        r.panel_scale = cfg["panel"].get("scale", r.panel_scale)
    if "trajectory" in cfg:
        r.trajectory_offset = tuple(cfg["trajectory"].get("offset", r.trajectory_offset))
        r.trajectory_scale = cfg["trajectory"].get("scale", r.trajectory_scale)
    r.key_nodes = [tuple(n) for n in cfg["key_nodes"]] \
        if "key_nodes" in cfg else r.key_nodes

    r.show_map = False          # 叠加层不画地图
    r.segments = None
    r.use_segments = False
    r.hr_recompute()


def capture_style(r) -> dict:
    """从 Renderer 反向采集共享配置项，便于存盘或同步给另一种模式。"""
    out: dict = {"panel_fields": list(getattr(r, "panel_fields", []))}
    for key in STYLE_KEYS:
        val = getattr(r, key, None)
        if val is None:
            continue
        out[key] = list(val) if isinstance(val, tuple) else val
    return out


def load_style() -> dict:
    try:
        data = json.loads(STYLE_DEFAULTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    try:
        STYLE_DEFAULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        STYLE_DEFAULTS_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def save_style(data: dict) -> None:
    """整份覆盖写入（完整仪表盘保存工程外观时用）。"""
    _write(data)


def merge_style(data: dict) -> None:
    """只覆盖传入的配置项，保留其它外观设置（小仪表盘同步时用）。"""
    merged = load_style()
    merged.update(data)
    _write(merged)
