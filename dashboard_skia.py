"""仪表盘组件（数据面板 / 进度环 / 海拔剖面 / 心率卡）的 Skia 渲染实现。

与 gauge_skia 同样的理由：PIL ImageDraw 没有几何抗锯齿，QPainter 需要 Qt 应用实例；
Skia 的圆弧、圆角、折线、文字全部解析抗锯齿，且能直接输出预乘 RGBA 位图，
视频端与 GUI 预览共用同一份代码（WYSIWYG）。

约定：
- 每个 render_*_rgba 都接受 scale（视频端 = 输出超采样倍率，GUI = 画布缩放 × DPR），
  内部所有几何尺寸按 scale 放大，返回 PIL RGBA 图。
- 静态底图（面板背景 / 海拔剖面底 / 卡底）按 scale 分档缓存，逐帧只叠加动态内容。
"""

from __future__ import annotations

import math

import skia
from PIL import Image

from renderer import (
    ELEV_BG, ELEV_BORDER, ELEV_GRID, ELEV_LINE, ELEV_PROGRESS,
    ELEV_AREA_TOP, ELEV_AREA_BOTTOM,
    RING_TRACK, RING_CAPSULE_BG,
    PANEL_TOP_PAD, PANEL_ROW_H, PANEL_LAST_H, PANEL_BOTTOM_PAD,
    ring_footprint, ring_circle_layout, ring_capsule_layout,
    elev_profile_layout, elev_profile_range,
    time_elev_bar_layout,
    TIME_BAR_BG, TIME_BAR_BORDER, TIME_BAR_WALK, TIME_BAR_LINE, TIME_BAR_NODE,
    HR_ZONE_COLORS, HR_ZONE_NAMES, HR_WAVE_WINDOW_S,
    ecg_wave, hr_zone_index, hr_ramp_color,
    format_pace, format_duration,
    _fit_font_size, _pct_alpha, _donkey_marker, _climber_marker,
)
from gauge_skia import _font, _fill, _stroke, _text_bitmap, _fit_px


# ─────────────────────── Skia 小工具 ───────────────────────

def _c(rgb, alpha=None) -> int:
    """PIL 颜色 → Skia ARGB（4 元组时第 4 位即 alpha）。"""
    a = alpha if alpha is not None else (rgb[3] if len(rgb) > 3 else 255)
    return skia.ColorSetARGB(int(max(0, min(255, a))),
                             int(max(0, min(255, rgb[0]))),
                             int(max(0, min(255, rgb[1]))),
                             int(max(0, min(255, rgb[2]))))


def _surface(w: int, h: int):
    """预乘 raster 表面（Skia 原生合成格式，绘制/导出最快）。"""
    info = skia.ImageInfo.Make(max(1, int(w)), max(1, int(h)),
                               skia.kRGBA_8888_ColorType, skia.kPremul_AlphaType)
    surf = skia.Surface.MakeRaster(info)
    surf.getCanvas().clear(0)
    return surf


def _to_pil(surf) -> Image.Image:
    raw = surf.makeImageSnapshot().tobytes()
    return Image.frombytes("RGBa", (surf.width(), surf.height()), raw).convert("RGBA")


def _text(canvas, text: str, x: float, y: float, px: float, color: int,
          bold: bool = False, outline: int = None, ow: float = 0.0,
          align: str = "left", valign: str = "top"):
    """文字（描边 + 填充），返回 (宽, 高)。

    align: left/center/right（x 为对应锚点）
    valign: top（y 为 asender 顶部，与 PIL text 的 (x,y) 同义）/
            center（y 为文本框几何中心）/ baseline
    """
    img, pad, w, asc, desc = _text_bitmap(text, px, bold, color, outline, ow)
    if align == "center":
        x0 = x - w / 2.0
    elif align == "right":
        x0 = x - w
    else:
        x0 = x
    if valign == "center":
        y0 = y - (asc + desc) / 2.0
    elif valign == "baseline":
        y0 = y - asc
    else:
        y0 = y
    canvas.drawImage(img, int(round(x0)) - pad, int(round(y0)) - pad)
    return w, asc + desc


def _text_w(text: str, px: float, bold: bool = False) -> float:
    return _font(px, bold).measureText(text)


def _dtext(canvas, text: str, x: float, y: float, px: float, color: int,
           bold: bool = False, outline: int = None, ow: float = 0.0,
           align: str = "left", valign: str = "top"):
    """逐帧变化的文字：直接 drawString（不做位图缓存，避免缓存抖动）。

    数值类文字多为 ASCII，直接光栅化比「建表面 + 快照」的小位图便宜一个量级。
    """
    f = _font(px, bold)
    m = f.getMetrics()
    asc, desc = -m.fAscent, m.fDescent
    w = f.measureText(text)
    if align == "center":
        x0 = x - w / 2.0
    elif align == "right":
        x0 = x - w
    else:
        x0 = x
    if valign == "center":
        base = y + (asc - desc) / 2.0
    elif valign == "baseline":
        base = y
    else:
        base = y + asc
    if outline is not None and ow > 0:
        canvas.drawString(text, x0, base, f,
                          _stroke(outline, ow * 2.0, skia.Paint.kRound_Cap))
    canvas.drawString(text, x0, base, f, _fill(color))
    return w, asc + desc


def _text_h(px: float, bold: bool = False) -> float:
    m = _font(px, bold).getMetrics()
    return (-m.fAscent) + m.fDescent


def _text_asc(px: float, bold: bool = False) -> float:
    return -_font(px, bold).getMetrics().fAscent


# ═══════════════════════ 数据面板 ═══════════════════════

_PANEL_BG_CACHE = {}     # (宽, 高, 圆角, 颜色, alpha) → skia.Image
_PANEL_LABEL_CACHE = {}  # (宽, 高, 缩放, 标签) → (skia.Image, x, y)


def panel_rows(r, ascent, dist_km, elapsed, elev, slope, pace):
    """面板行内容（标签 / 数值 / 颜色）；视频与 GUI 预览共用。"""
    # when 时间轴 → 两个时长口径的线性映射（首 0、末值锚定元数据）
    k = (elapsed / r.when_span_s) if r.when_span_s > 0 else 0.0
    active_elapsed = r.total_active_s * k
    wall_elapsed = r.total_wall_s * k
    all_rows = [
        ("当前海拔", f"{elev:.0f} m",          (200, 160, 255, 255)),
        ("当前坡度", f"{slope:+.0f}%",         (255, 170, 200, 255)),
        ("累计爬升", f"{ascent:.1f} m",         (80, 220, 120, 255)),
        ("已行里程", f"{dist_km:.2f} km",        (255, 210,  90, 255)),
        ("当前配速", format_pace(pace),          (140, 255, 220, 255)),
        ("运动耗时", format_duration(active_elapsed), (120, 200, 255, 255)),
        ("总耗时",   format_duration(wall_elapsed),  (255, 150, 80, 255)),
    ]
    fields = set(r.panel_fields)
    return [row for row in all_rows if row[0] in fields]


def _src_image(canvas, img, x: float = 0.0, y: float = 0.0) -> None:
    """以「覆盖」模式贴静态底图：不透明/半透明像素直接拷贝，不做逐像素混合。

    Skia 对大面积半透明源做 SrcOver 合成约 100ns/px（面板/剖面/卡底几十万像素
    时每帧几毫秒）；kSrc 是纯拷贝，快一个数量级。
    """
    p = skia.Paint()
    p.setBlendMode(skia.BlendMode.kSrc)
    canvas.drawImage(img, x, y, skia.SamplingOptions(), p)


def _panel_bg(w: float, h: float, rx: float, color, alpha: int):
    """纯圆角底板（不含文字）；内容可单独平移/缩放。"""
    key = (int(round(w)), int(round(h)), round(rx, 2), tuple(color), alpha)
    img = _PANEL_BG_CACHE.get(key)
    if img is None:
        surf = _surface(key[0], key[1])
        surf.getCanvas().drawRoundRect(
            skia.Rect.MakeXYWH(0, 0, key[0], key[1]), rx, rx,
            _fill(_c(tuple(color), alpha)))
        img = surf.makeImageSnapshot()
        if len(_PANEL_BG_CACHE) > 6:
            _PANEL_BG_CACHE.clear()
        _PANEL_BG_CACHE[key] = img
    return img


_PANEL_PEAK_CACHE = {}   # 面板字段 → 整条时间轴最宽数值字符串


def _panel_peak_values(r):
    """各字段在整条时间轴上可能出现的最宽数值字符串。

    累计量（爬升/里程/耗时）单调递增，终值即最宽；海拔取元数据极值，
    坡度按物理裁剪 ±60% 取常数。用于把数值右边缘提前钉死在最宽位置，
    运行时位数变化（如 59m59s → 1h00m00s）不会让整列左右跳动。
    """
    ascent = getattr(r, "cum_ascent", None) or []
    dist = getattr(r, "cum_dist", None) or []
    pace = getattr(r, "pace_s", None) or []
    key = (id(r), id(ascent), len(ascent), id(dist), len(dist),
           id(pace), len(pace),
           round(float(getattr(r, "total_active_s", 0.0) or 0.0), 3),
           round(float(getattr(r, "total_wall_s", 0.0) or 0.0), 3),
           round(float(getattr(r, "elev_min", 0.0) or 0.0), 3),
           round(float(getattr(r, "elev_max", 0.0) or 0.0), 3))
    hit = _PANEL_PEAK_CACHE.get(key)
    if hit is not None:
        return hit

    def num(attr):
        try:
            return float(getattr(r, attr, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    peak = {
        "当前海拔": [f"{num('elev_min'):.0f} m", f"{num('elev_max'):.0f} m"],
        "当前坡度": ["+60%", "-60%"],     # compute_slope_pct 物理裁剪 ±60%
        "累计爬升": [f"{float(ascent[-1]):.1f} m"] if ascent else [],
        "已行里程": [f"{float(dist[-1]) / 1000.0:.2f} km"] if dist else [],
        "当前配速": [format_pace(None)],
        "运动耗时": [format_duration(num("total_active_s"))],
        "总耗时": [format_duration(num("total_wall_s"))],
    }
    slowest = max((float(v) for v in pace if v and v > 0), default=None)
    if slowest:
        peak["当前配速"].append(format_pace(slowest))
    if len(_PANEL_PEAK_CACHE) > 32:
        _PANEL_PEAK_CACHE.clear()
    _PANEL_PEAK_CACHE[key] = peak
    return peak


def _panel_labels(s: float, labels, widths):
    """标签文字层（透明底），按字号缓存；内容偏移时整层一次绘制。

    返回 (图层, 留白边距)；贴图位置由调用方按 pad 计算，避免外扩参数
    变化时复用旧坐标。
    """
    label_px = max(8, int(round(20 * s)))
    lh = _text_h(label_px, True)
    ow = max(1.0, float(round(s)))
    m = ow + 2 * s
    bw = max(widths) + 2 * m if widths else 1.0
    bh = (len(labels) - 1) * PANEL_ROW_H * s + lh + 2 * m
    key = (int(round(bw)), int(round(bh)), round(s, 3), tuple(labels))
    hit = _PANEL_LABEL_CACHE.get(key)
    if hit is None:
        surf = _surface(key[0], key[1])
        c = surf.getCanvas()
        black = skia.ColorSetARGB(255, 0, 0, 0)
        for i, label in enumerate(labels):
            _text(c, label, m, m + i * PANEL_ROW_H * s,
                  label_px, skia.ColorSetARGB(255, 255, 255, 255),
                  bold=True, outline=black, ow=ow)
        hit = (surf.makeImageSnapshot(), m)
        if len(_PANEL_LABEL_CACHE) > 8:
            _PANEL_LABEL_CACHE.clear()
        _PANEL_LABEL_CACHE[key] = hit
    return hit


def render_panel_rgba(r, ascent: float, dist_km: float, elapsed: float,
                      elev: float, slope: float, pace: float,
                      scale: float = 1.0):
    """左上数据面板 → (PIL RGBA 图层, 背景外扩像素 pad)。

    图层原点 = 面板矩形左上角向左上偏移 pad（背景可外扩/内收，position 仍指数据区左上角）。
    面板内容（标签 + 数值）可整体偏移/缩放，背景条保持不动。
    """
    rows = panel_rows(r, ascent, dist_km, elapsed, elev, slope, pace)
    if not rows:
        return None, 0
    s = float(r.panel_scale) * max(0.05, float(scale))
    n = len(r.panel_fields)
    rect_h = (PANEL_TOP_PAD + (n - 1) * PANEL_ROW_H
              + PANEL_LAST_H + PANEL_BOTTOM_PAD) * s
    bg_w = float(r.panel_bg_w) * s
    pad = float(r.panel_bg_pad) * s
    w = bg_w + 2 * pad
    h = rect_h + 2 * pad

    surf = _surface(w, h)
    c = surf.getCanvas()
    a = int(round(max(0.0, min(100.0, r.panel_bg_alpha_pct)) * 255 / 100))
    _src_image(c, _panel_bg(w, h, max(2.0, 12 * s),
                            tuple(r.panel_bg_color), a))

    label_px = max(8, int(round(20 * s)))
    widths = [_text_w(row[0], label_px, True) for row in rows]
    layer, lm = _panel_labels(s, [row[0] for row in rows], widths)
    lx = pad + 16 * s - lm
    ly = pad + PANEL_TOP_PAD * s - lm

    cs = max(0.2, min(4.0, float(getattr(r, "panel_inner_scale", 100.0))
                      / 100.0))
    tx = float(getattr(r, "panel_inner_dx", 0.0)) * s
    ty = float(getattr(r, "panel_inner_dy", 0.0)) * s
    moved = tx or ty or abs(cs - 1.0) > 1e-6
    if moved:
        ax, ay = pad + bg_w / 2.0, pad + rect_h / 2.0
        c.save()
        c.translate(ax + tx, ay + ty)
        c.scale(cs, cs)
        c.translate(-ax, -ay)
    c.drawImage(layer, int(round(lx)), int(round(ly)))

    value_px = max(8, int(round(24 * s)))
    # 数值统一右对齐到同一列：右边缘按「整条时间轴可能出现的最宽数值」
    # 提前算好并钉死，位数变化时（59m59s → 1h00m00s 等）不会整体右移。
    label_x = pad + 16 * s
    gap = 10 * s
    peak = _panel_peak_values(r)
    val_ws = []
    for label, value, _color in rows:
        w = _text_w(value, value_px)
        for sample in peak.get(label, ()):
            w = max(w, _text_w(sample, value_px))
        val_ws.append(w)
    right_x = max(label_x + widths[i] + gap + val_ws[i]
                  for i in range(len(rows)))
    for i, (_label, value, color) in enumerate(rows):
        y = pad + PANEL_TOP_PAD * s + i * PANEL_ROW_H * s
        _dtext(c, value, right_x, y - 6 * s, value_px, _c(color),
               align="right")
    if moved:
        c.restore()
    return _to_pil(surf), int(round(pad))


# ═══════════════════════ 进度环 ═══════════════════════

_RING_BG_CACHE = {}      # (宽, 高, pad, 颜色) → skia.Image


def _ring_bg(w: float, h: float, pad: float):
    """胶囊深色底（静态）：逐帧画半透明大圆角矩形在 100ns/px 的慢路径上，
    缓存成位图后用 kSrc 直接拷贝。"""
    key = (int(round(w)), int(round(h)), round(pad, 2), tuple(RING_CAPSULE_BG))
    img = _RING_BG_CACHE.get(key)
    if img is None:
        surf = _surface(key[0] + 2 * int(round(pad)),
                        key[1] + 2 * int(round(pad)))
        surf.getCanvas().drawRoundRect(
            skia.Rect.MakeXYWH(pad, pad, w, h), h / 2, h / 2,
            _fill(_c(RING_CAPSULE_BG)))
        img = surf.makeImageSnapshot()
        if len(_RING_BG_CACHE) > 6:
            _RING_BG_CACHE.clear()
        _RING_BG_CACHE[key] = img
    return img


def _ring_progress(c, cx: float, cy: float, R: float, W: float,
                   frac: float, color: int, track_w: float):
    """轨道整圆 + 进度弧（顶部 12 点起顺时针）+ 圆头端帽。"""
    c.drawCircle(cx, cy, R, _stroke(_c(RING_TRACK), track_w))
    if frac <= 0:
        return
    rect = skia.Rect.MakeLTRB(cx - R, cy - R, cx + R, cy + R)
    end = -90.0 + 360.0 * frac
    c.drawArc(rect, -90.0, 360.0 * frac, False,
              _stroke(color, W, skia.Paint.kButt_Cap))
    for ang in (-90.0, end):
        px = cx + R * math.cos(math.radians(ang))
        py = cy + R * math.sin(math.radians(ang))
        c.drawCircle(px, py, W / 2.0, _fill(color))


def _inner_apply(c, r, key: str, ax: float, ay: float, k: float) -> bool:
    """应用组件「内部内容」偏移/缩放（围绕 (ax, ay)），返回是否需要 restore。

    偏移参数以该组件的设计基准保存，k = 当前绘制尺寸 / 设计尺寸。
    """
    cs = max(0.2, min(4.0,
                      float(getattr(r, key + "_inner_scale", 100.0)) / 100.0))
    tx = float(getattr(r, key + "_inner_dx", 0.0)) * k
    ty = float(getattr(r, key + "_inner_dy", 0.0)) * k
    if not (tx or ty or abs(cs - 1.0) > 1e-6):
        return False
    c.save()
    c.translate(ax + tx, ay + ty)
    c.scale(cs, cs)
    c.translate(-ax, -ay)
    return True


def _paint_ring_circle(c, r, s: float, cur_km: float, total_km: float,
                       frac: float, pad: float, scale: float, pc: int):
    L = ring_circle_layout(s)
    cx, cy, R, W = L["cx"] + pad, L["cy"] + pad, L["R"], L["W"]
    stroke = max(1.0, float(round(scale)))
    _ring_progress(c, cx, cy, R, W, frac, pc, W)

    moved = _inner_apply(c, r, "ring", cx, cy, s / 100.0)
    num_txt, unit_txt = f"{cur_km:.1f}", " km"
    ir = R - W / 2
    ratio = L["unit_ratio"]
    group_w = lambda fs: (_text_w(num_txt, fs, True)
                          + _text_w(unit_txt, max(8, int(round(fs * ratio))), True))
    num_dy = L["num_dy"]
    max_num_w = 2.0 * math.sqrt(max(ir * ir - num_dy * num_dy, 100.0))
    nfs = _fit_font_size(group_w, int(round(L["num_size"])), max_num_w)
    ufs = max(8, int(round(nfs * ratio)))
    nw, nh = _text_w(num_txt, nfs, True), _text_h(nfs, True)
    uw = _text_w(unit_txt, ufs, True)
    x0 = cx - (nw + uw) / 2.0
    # 数字与单位基线对齐（视觉底边一致）
    y_top = cy + num_dy - nh / 2.0
    black = skia.ColorSetARGB(255, 0, 0, 0)
    _dtext(c, num_txt, x0, y_top, nfs, skia.ColorSetARGB(255, 255, 255, 255),
           bold=True, outline=black, ow=stroke)
    _dtext(c, unit_txt, x0 + nw, y_top + _text_asc(nfs, True), ufs,
           skia.ColorSetARGB(230, 255, 255, 255), bold=True,
           outline=black, ow=stroke, valign="baseline")

    total_txt = f"全程 {total_km:.1f} km"
    total_dy = L["total_dy"]
    max_tw = 2.0 * math.sqrt(max(ir * ir - total_dy * total_dy, 100.0))
    tfs = _fit_font_size(lambda fs: _text_w(total_txt, fs),
                         int(round(L["total_size"])), max_tw)
    th = _text_h(tfs)
    _dtext(c, total_txt, cx, cy + total_dy - th / 2.0, tfs,
           skia.ColorSetARGB(220, 255, 255, 255),
           align="center", outline=black, ow=stroke)
    if moved:
        c.restore()


def _paint_ring_capsule(c, r, s: float, cur_km: float, total_km: float,
                        frac: float, pad: float, scale: float, pc: int):
    L = ring_capsule_layout(s)
    w, h = L["w"], L["h"]
    stroke = max(1.0, float(round(scale)))
    black = skia.ColorSetARGB(255, 0, 0, 0)

    _src_image(c, _ring_bg(w, h, pad))

    cx, cy = pad + L["ring_cx"], pad + L["ring_cy"]
    R, W = L["R"], L["W"]
    _ring_progress(c, cx, cy, R, W, frac, pc, W)

    # 文字以右侧数字区中心为锚点，缩放时向该区域收拢
    moved = _inner_apply(c, r, "ring",
                         pad + L["num_x"] + (w - L["num_x"]) / 2.0,
                         pad + h / 2.0, s / 100.0)
    pct_txt = f"{int(round(frac * 100))}%"
    ir = R - W / 2
    pfs = _fit_font_size(lambda fs: _text_w(pct_txt, fs, True),
                         int(round(L["pct_size"])), 1.7 * ir)
    _dtext(c, pct_txt, cx, cy, pfs, pc, bold=True, align="center",
           valign="center", outline=black, ow=stroke)

    num_txt, total_txt = f"{cur_km:.1f}", f"/ {total_km:.1f} km"
    gap = 0.03 * h
    nx = pad + L["num_x"]
    avail = (pad + w - 0.06 * w) - nx
    nfs = max(8, int(round(L["num_size"])))
    tfs = max(8, int(round(L["total_size"])))
    combined = _text_w(num_txt, nfs, True) + gap + _text_w(total_txt, tfs)
    if 0 < avail < combined:
        k = avail / combined
        nfs = max(8, int(round(L["num_size"] * k)))
        tfs = max(8, int(round(L["total_size"] * k)))
    nw, nh = _text_w(num_txt, nfs, True), _text_h(nfs, True)
    y_top = pad + h / 2.0 - nh / 2.0
    base = y_top + _text_asc(nfs, True)
    _dtext(c, num_txt, nx, y_top, nfs, skia.ColorSetARGB(255, 255, 255, 255),
           bold=True, outline=black, ow=stroke)
    _dtext(c, total_txt, nx + nw + gap, base, tfs,
           skia.ColorSetARGB(200, 255, 255, 255), outline=black, ow=stroke,
           valign="baseline")
    if moved:
        c.restore()


def render_ring_rgba(r, size: float, idx: float, scale: float = 1.0):
    """进度环 → (PIL RGBA 图层, 环帽外溢 pad)。"""
    s = float(size) * max(0.05, float(scale))
    fw, fh = ring_footprint(r.progress_ring_style, s)
    pad = max(2.0, round(0.06 * s))
    surf = _surface(fw + 2 * pad, fh + 2 * pad)
    c = surf.getCanvas()

    total_km = r.cum_dist[-1] / 1000.0
    cur_km = _interp_at(r.cum_dist, idx) / 1000.0
    frac = max(0.0, min(1.0, cur_km / total_km)) if total_km > 0 else 0.0

    pc = _c(tuple(r.ring_progress_color))
    if r.progress_ring_style == "capsule":
        _paint_ring_capsule(c, r, s, cur_km, total_km, frac, pad, scale, pc)
    else:
        _paint_ring_circle(c, r, s, cur_km, total_km, frac, pad, scale, pc)
    return _to_pil(surf), int(round(pad))


def _interp_at(seq, idx_f: float):
    from renderer import interp_at
    return interp_at(seq, idx_f)


# ═══════════════════════ 海拔剖面 ═══════════════════════

def _elev_base_key(r, ss: int):
    return (int(round(r.elev_profile_w * ss)),
            int(round(r.elev_profile_h * ss)), ss,
            len(r.points), round(float(r.elev_min), 3),
            round(float(r.elev_max), 3),
            round(float(r.cum_dist[-1]), 3) if r.cum_dist else 0.0,
            round(float(getattr(r, "elev_stat_scale", 1.0)), 3),
            round(float(getattr(r, "elev_axis_scale", 1.0)), 3),
            round(float(getattr(r, "elev_inner_dx", 0.0)), 2),
            round(float(getattr(r, "elev_inner_dy", 0.0)), 2),
            round(float(getattr(r, "elev_inner_scale", 100.0)), 2))


def _elev_base(r, ss: int):
    """静态底图（卡底 + 山形渐变 + 白曲线 + 刻度），按 ss 分档缓存。"""
    key = _elev_base_key(r, ss)
    cache = getattr(r, "_elev_cache", None)
    if isinstance(cache, dict):
        ent = cache.get(ss)
        if ent is not None and ent[0] == key:
            return ent[1], ent[2], ent[3], ent[4]

    pw = max(1, int(round(r.elev_profile_w * ss)))
    ph = max(1, int(round(r.elev_profile_h * ss)))
    L = elev_profile_layout(pw, ph)
    x0, x1, y0, y1 = L["x0"], L["x1"], L["y0"], L["y1"]
    stroke = max(1.0, float(round(ss)))
    surf = _surface(pw, ph)
    c = surf.getCanvas()

    rect = skia.Rect.MakeXYWH(0, 0, pw, ph)
    radius = max(2.0, float(round(L["radius"])))
    c.drawRoundRect(rect, radius, radius, _fill(_c(ELEV_BG)))
    c.drawRoundRect(rect, radius, radius,
                    _stroke(_c(ELEV_BORDER), stroke, skia.Paint.kRound_Cap))

    for t in (0.0, 0.5, 1.0):
        gy = y0 + (y1 - y0) * t
        c.drawLine(x0, gy, x1, gy, _stroke(_c(ELEV_GRID), stroke))

    elevs = [p[2] for p in r.points_smoothed]
    _lo, _hi, e_lo, e_hi = elev_profile_range(elevs)
    xs = [x0 + f * (x1 - x0) for f in r._elev_frac]
    ys = [y1 - (e - e_lo) / (e_hi - e_lo) * (y1 - y0) for e in elevs]

    area = skia.Path()
    area.moveTo(x0, y1)
    for px, py in zip(xs, ys):
        area.lineTo(px, py)
    area.lineTo(x1, y1)
    area.close()
    shader = skia.GradientShader.MakeLinear(
        [skia.Point(0.0, y0), skia.Point(0.0, y1)],
        [_c(ELEV_AREA_TOP, 168), _c(ELEV_AREA_BOTTOM, 28)], [0.0, 1.0])
    ap = _fill(skia.ColorSetARGB(255, 255, 255, 255))   # 基色 alpha=255，见 gauge_skia
    ap.setShader(shader)
    c.drawPath(area, ap)
    base_img = surf.makeImageSnapshot()

    # 「底图 + 整条路线进度面积」预合成一份：逐帧只需按 cur_x 竖向裁切后 kSrc 拷贝，
    # 避免每帧对几万像素做半透明多边形混合（~100ns/px 的慢路径）。
    csurf = _surface(pw, ph)
    cc = csurf.getCanvas()
    _src_image(cc, base_img)
    cc.drawPath(area, _fill(_c((255, 205, 80, 58))))
    combined = csurf.makeImageSnapshot()

    line = skia.Path()
    line.moveTo(xs[0], ys[0])
    for px, py in zip(xs[1:], ys[1:]):
        line.lineTo(px, py)
    c.drawPath(line, _stroke(_c(ELEV_LINE), max(1.0, L["line_w"])))

    # 内部数据文字（最高统计 / 刻度 / 里程）可整体偏移与缩放，曲线保持不动
    moved = _inner_apply(c, r, "elev", pw / 2.0, ph / 2.0, ss)

    # 右上「最高海拔」
    stat = f"最高 {r.elev_max:.0f} m"
    stat_px = max(8, int(round(L["stat_size"]
                               * getattr(r, "elev_stat_scale", 1.0))))
    _text(c, stat, x1, L["title_y"] + 2 * L["k"], stat_px,
          _c((255, 214, 150, 235)), align="right",
          outline=_c((0, 0, 0, 140)), ow=stroke)

    # 左侧最高/最低刻度
    axis_px = max(8, int(round(L["axis_size"]
                               * getattr(r, "elev_axis_scale", 1.0))))
    for value, yy in ((r.elev_max, y0), (r.elev_min, y1)):
        _text(c, f"{value:.0f}", x0 - 6 * L["k"], yy, axis_px,
              _c((255, 255, 255, 190)), align="right", valign="center",
              outline=_c((0, 0, 0, 180)), ow=stroke)

    # 底部里程：起点 0 / 终点总里程
    bottom_y = y1 + 5 * L["k"]
    _text(c, "0", x0, bottom_y, axis_px, _c((255, 255, 255, 160)),
          outline=_c((0, 0, 0, 160)), ow=stroke)
    _text(c, f"{r.cum_dist[-1] / 1000.0:.1f} km", x1, bottom_y, axis_px,
          _c((255, 255, 255, 160)), align="right",
          outline=_c((0, 0, 0, 160)), ow=stroke)
    if moved:
        c.restore()

    img = surf.makeImageSnapshot()
    if not isinstance(cache, dict):
        r._elev_cache = cache = {}
    cache[ss] = (key, img, combined, xs, ys)
    while len(cache) > 4:
        cache.pop(next(iter(cache)))
    return img, combined, xs, ys


def render_elev_rgba(r, idx_f: float, scale: float = 1.0):
    """海拔一览图（整条路线剖面 + 已行进度 + 当前位置标记）→ PIL RGBA。"""
    n = len(r.points)
    if n < 2:
        return None
    ss = max(1, int(round(scale)))
    base, combined, xs, ys = _elev_base(r, ss)
    pw, ph = base.width(), base.height()
    L = elev_profile_layout(pw, ph)
    x0, x1, y0, y1 = L["x0"], L["x1"], L["y0"], L["y1"]
    stroke = max(1.0, float(round(ss)))

    idx = max(0.0, min(float(n - 1), float(idx_f)))
    i = int(idx)
    f = idx - i
    if i < n - 1:
        frac = r._elev_frac[i] + (r._elev_frac[i + 1] - r._elev_frac[i]) * f
        e_cur = (r.points_smoothed[i][2]
                 + (r.points_smoothed[i + 1][2] - r.points_smoothed[i][2]) * f)
    else:
        frac = r._elev_frac[-1]
        e_cur = r.points_smoothed[-1][2]
    elevs = [p[2] for p in r.points_smoothed]
    _lo, _hi, e_lo, e_hi = elev_profile_range(elevs)
    cur_x = x0 + frac * (x1 - x0)
    cur_y = y1 - (e_cur - e_lo) / (e_hi - e_lo) * (y1 - y0)

    surf = _surface(pw, ph)
    c = surf.getCanvas()
    _src_image(c, base)

    # 已行进度面积：从预合成图按 cur_x 裁切后 kSrc 拷贝（见 _elev_base 注释）
    pts = list(zip(xs[:i + 1], ys[:i + 1]))
    if i < n - 1:
        pts.append((cur_x, cur_y))
    if len(pts) >= 2:
        c.save()
        c.clipRect(skia.Rect.MakeLTRB(x0, y0 - L["k"], cur_x, y1 + 1))
        _src_image(c, combined)
        c.restore()

        # 已行曲线
        line = skia.Path()
        line.moveTo(pts[0][0], pts[0][1])
        for px, py in pts[1:]:
            line.lineTo(px, py)
        c.drawPath(line, _stroke(_c(ELEV_PROGRESS),
                                 max(1.0, L["progress_w"])))

    # 当前位置竖向虚线引导
    step = max(3.0, 6.0 * L["k"])
    dp = _stroke(_c((255, 255, 255, 105)), stroke, skia.Paint.kButt_Cap)
    dp.setPathEffect(skia.DashPathEffect.Make([step, step], 0.0))
    c.drawLine(cur_x, cur_y + L["marker_r"] * 1.4, cur_x, y1, dp)

    # 当前位置圆点（白边 + 暖黄芯）
    c.drawCircle(cur_x, cur_y, L["marker_r"] * 1.3,
                 _fill(_c((255, 255, 255, 245))))
    c.drawCircle(cur_x, cur_y, L["marker_r"] * 0.82, _fill(_c(ELEV_PROGRESS)))

    # 左上当前海拔数值（宽度避开右上「最高」统计，高度限制在标题带）
    etxt = f"{e_cur:.0f} m"
    stat_w = _text_w(f"最高 {r.elev_max:.0f} m",
                     max(8, L["stat_size"] * getattr(r, "elev_stat_scale", 1.0)))
    max_tw = max(20.0, (x1 - stat_w - 10 * L["k"]) - L["pad_x"])
    title_px = int(round(L["title_size"]
                         * getattr(r, "elev_title_scale", 1.0)))
    efs = _fit_px(etxt, title_px, max_tw, bold=True)
    efs = min(efs, max(8, int(round(y0 - L["title_y"] - 4 * L["k"]))))
    moved = _inner_apply(c, r, "elev", pw / 2.0, ph / 2.0, ss)
    _dtext(c, etxt, L["pad_x"], L["title_y"], efs, _c(ELEV_PROGRESS),
           bold=True, outline=_c((0, 0, 0, 200)), ow=stroke)
    if moved:
        c.restore()

    return _to_pil(surf)


# ═══════════════════════ 时间海拔条 ═══════════════════════

def _time_bar_key(r, ss: int):
    marks = tuple((n, round(float(f), 5), round(float(e), 2))
                  for n, f, e in r._node_bar_marks())
    return (int(round(r.time_elev_bar_w * ss)),
            int(round(r.time_elev_bar_h * ss)), ss,
            str(getattr(r, "time_elev_bar_style", "strip")),
            tuple(r.time_bar_bg_color), round(float(r.time_bar_bg_alpha), 1),
            tuple(r.time_bar_border_color),
            round(float(r.time_bar_border_alpha), 1),
            tuple(r.time_bar_walk_color),
            round(float(r.time_bar_unwalk_alpha), 1),
            bool(r.time_bar_area), round(float(r.time_bar_area_alpha), 1),
            round(float(r.time_bar_line_w), 2),
            str(r.time_bar_node_style), round(float(r.time_bar_node_alpha), 1),
            round(float(r.time_bar_node_font_size), 1),
            round(float(r.time_bar_marker_size), 1),
            marks, len(r.points), round(float(r.when_span_s), 3),
            r.time_bar_cut_signature())


def time_bar_marker_head(r, ss: int) -> int:
    """时间海拔条顶部为走路驴预留的空白高度（设备像素）。"""
    pw = max(1, int(round(r.time_elev_bar_w * ss)))
    ph = max(1, int(round(r.time_elev_bar_h * ss)))
    L = time_elev_bar_layout(pw, ph)
    return max(0, int(round((float(r.time_bar_marker_size) + 6.0) * L["k"])))


def _time_bar_curve_points(xs, ys, plot_w: float):
    """重采样到像素列并做两轮滑动平均 → 平滑折线点，压掉锯齿。"""
    n = len(xs)
    if n < 2:
        return list(zip(xs, ys))
    x_start, x_end = xs[0], xs[-1]
    span = x_end - x_start
    if span <= 1e-6:
        return list(zip(xs, ys))
    cols = max(8, int(round(plot_w)))
    acc = [0.0] * cols
    cnt = [0] * cols
    for x, y in zip(xs, ys):
        ci = int(round((x - x_start) / span * (cols - 1)))
        ci = 0 if ci < 0 else (cols - 1 if ci >= cols else ci)
        acc[ci] += y
        cnt[ci] += 1
    vals = [0.0] * cols
    valid = []
    for i in range(cols):
        if cnt[i]:
            vals[i] = acc[i] / cnt[i]
            valid.append(i)
    if not valid:
        return list(zip(xs, ys))
    # 稀疏列线性插值，端点用最近有效值填充
    for i in range(0, valid[0]):
        vals[i] = vals[valid[0]]
    for i in range(valid[-1] + 1, cols):
        vals[i] = vals[valid[-1]]
    for a, b in zip(valid, valid[1:]):
        if b - a > 1:
            va, vb = vals[a], vals[b]
            for i in range(a + 1, b):
                vals[i] = va + (vb - va) * (i - a) / (b - a)

    def _smooth(src, win):
        half = max(1, win // 2)
        out = [0.0] * len(src)
        for i in range(len(src)):
            a = max(0, i - half)
            b = min(len(src), i + half + 1)
            out[i] = sum(src[a:b]) / (b - a)
        return out

    win = max(3, int(round(cols * 0.018)) | 1)
    vals = _smooth(vals, win)
    vals = _smooth(vals, max(3, (win // 2) | 1))

    step = 2 if cols > 600 else 1
    pts = [(x_start, vals[0])]
    for i in range(step, cols - 1, step):
        pts.append((x_start + span * i / (cols - 1), vals[i]))
    pts.append((x_end, vals[-1]))
    return pts


def _quad_path(pts) -> "skia.Path":
    """Catmull-Rom 曲线（转三次贝塞尔）→ 平滑且贴数据。"""
    path = skia.Path()
    if not pts:
        return path
    n = len(pts)
    path.moveTo(pts[0][0], pts[0][1])
    if n == 2:
        path.lineTo(pts[1][0], pts[1][1])
        return path
    for i in range(n - 1):
        x0, y0 = pts[max(0, i - 1)]
        x1, y1 = pts[i]
        x2, y2 = pts[i + 1]
        x3, y3 = pts[min(n - 1, i + 2)]
        c1x, c1y = x1 + (x2 - x0) / 6.0, y1 + (y2 - y0) / 6.0
        c2x, c2y = x2 - (x3 - x1) / 6.0, y2 - (y3 - y1) / 6.0
        path.cubicTo(c1x, c1y, c2x, c2y, x2, y2)
    return path


def _curve_y_at(pts, x: float) -> float:
    """平滑折线在 x 处的 y（二分插值）。"""
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    lo, hi = 0, len(pts) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if pts[mid][0] <= x:
            lo = mid
        else:
            hi = mid
    xa, ya = pts[lo]
    xb, yb = pts[hi]
    if xb <= xa:
        return ya
    return ya + (yb - ya) * (x - xa) / (xb - xa)


def _rotate_climber(img, angle_deg: float):
    """绕「底边中点」旋转贴图，返回 (旋转后图, 锚点x, 锚点y)。"""
    ax = img.width // 2
    ay = img.height - 1
    if abs(angle_deg) < 0.05:
        return img, float(ax), float(ay)
    probe = Image.new("L", img.size, 0)
    probe.putpixel((ax, ay), 255)
    pr = probe.rotate(angle_deg, resample=Image.NEAREST, expand=True)
    bb = pr.getbbox()
    if bb:
        nx = (bb[0] + bb[2]) / 2.0
        ny = (bb[1] + bb[3]) / 2.0
    else:
        nx, ny = pr.width / 2.0, pr.height / 2.0
    rot = img.rotate(angle_deg, resample=Image.BICUBIC, expand=True)
    return rot, nx, ny


def _time_bar_base(r, ss: int):
    """时间海拔条静态底图（底条 + 整条剖面 + 关键点竖线/名称）。"""
    key = _time_bar_key(r, ss)
    cache = getattr(r, "_time_bar_cache", None)
    if isinstance(cache, dict):
        ent = cache.get(ss)
        if ent is not None and ent[0] == key:
            return ent[1], ent[2], ent[3], ent[4]

    pw = max(1, int(round(r.time_elev_bar_w * ss)))
    ph = max(1, int(round(r.time_elev_bar_h * ss)))
    L = time_elev_bar_layout(pw, ph)
    k = L["k"]
    head = time_bar_marker_head(r, ss)
    x0, x1 = L["pad_x"], pw - L["pad_x"]
    y0, y1 = L["pad_top"], ph - L["pad_bottom"]
    stroke = max(1.0, float(round(ss)))

    surf = _surface(pw, ph + head)
    c = surf.getCanvas()
    c.translate(0, head)
    style = str(getattr(r, "time_elev_bar_style", "strip"))

    if style == "strip":
        rect = skia.Rect.MakeXYWH(0, 0, pw, ph)
        radius = max(2.0, float(round(L["radius"])))
        c.drawRoundRect(rect, radius, radius,
                        _fill(_c(tuple(r.time_bar_bg_color),
                                 _pct_alpha(r.time_bar_bg_alpha))))
        c.drawRoundRect(rect, radius, radius,
                        _stroke(_c(tuple(r.time_bar_border_color),
                                   _pct_alpha(r.time_bar_border_alpha)),
                                stroke, skia.Paint.kRound_Cap))

    # 基线
    c.drawLine(x0, y1, x1, y1,
               _stroke(_c((255, 255, 255, 26)), stroke))

    elevs = [p[2] for p in r.points_smoothed]
    _lo, _hi, e_lo, e_hi = elev_profile_range(elevs)
    fracs = r._time_bar_fracs()
    # 导入视频裁切后：横轴改用剪辑后时间轴（被剪掉的时间段压缩掉）
    xs = [x0 + r._time_bar_cut_map(f) * (x1 - x0) for f in fracs]
    ys = [y1 - (e - e_lo) / (e_hi - e_lo) * (y1 - y0) for e in elevs]
    pts = _time_bar_curve_points(xs, ys, x1 - x0)

    # 整条剖面面积（暖色山形，向下淡出）
    if r.time_bar_area and len(pts) >= 2:
        area = _quad_path(pts)
        area.lineTo(x1, y1)
        area.lineTo(x0, y1)
        area.close()
        a_alpha = _pct_alpha(r.time_bar_area_alpha)
        shader = skia.GradientShader.MakeLinear(
            [skia.Point(0.0, y0), skia.Point(0.0, y1)],
            [_c((255, 255, 255), a_alpha),
             _c((255, 255, 255), 0)], [0.0, 1.0])
        ap = _fill(skia.ColorSetARGB(255, 255, 255, 255))
        ap.setShader(shader)
        c.drawPath(area, ap)

    # 整条剖面曲线（未走：白，按不透明度）
    if len(pts) >= 2:
        uw = _pct_alpha(r.time_bar_unwalk_alpha)
        c.drawPath(_quad_path(pts),
                   _stroke(_c(TIME_BAR_LINE, uw),
                           max(1.0, r.time_bar_line_w * k),
                           skia.Paint.kRound_Cap))

    # 关键点：竖线贯穿绘图区 + 曲线上的圆点 + 顶部名称（端点强制展示）
    marks = sorted(r._node_bar_marks(), key=lambda m: m[1])
    node_a = _pct_alpha(r.time_bar_node_alpha)
    node_w = max(1.0, 1.6 * k)
    style_n = str(getattr(r, "time_bar_node_style", "dashed"))
    dash_step = max(3.0, 5.0 * k)
    font_px = max(8.0, float(r.time_bar_node_font_size) * k)
    line_h = font_px * 1.18
    row_top = [max(1.0, y0 - font_px - L["node_gap"]),
               max(1.0, y0 - font_px - L["node_gap"]) + line_h]
    last_right = [-1e9, -1e9]
    for name, frac, elev in marks:
        f = max(0.0, min(1.0, frac))
        nx = x0 + f * (x1 - x0)
        ny = _curve_y_at(pts, nx)
        npaint = _stroke(_c(TIME_BAR_NODE, node_a), node_w,
                         skia.Paint.kRound_Cap)
        if style_n == "dashed":
            npaint.setPathEffect(skia.DashPathEffect.Make(
                [dash_step, dash_step], 0.0))
        elif style_n == "dotted":
            npaint.setPathEffect(skia.DashPathEffect.Make(
                [max(1.0, dash_step * 0.35), dash_step], 0.0))
        c.drawLine(nx, y0, nx, y1, npaint)
        c.drawCircle(nx, ny, L["node_dot_r"], _fill(_c(TIME_BAR_NODE, 235)))

        tw = _text_w(name, font_px)
        # 文字整体限制在条内，端点名称自动往中间收，保证字显示完整
        tx = min(max(nx, x0 + tw / 2.0), x1 - tw / 2.0)
        left = tx - tw / 2.0
        fits = [left >= last_right[i] + L["node_gap"] for i in range(2)]
        at_end = f <= 1e-6 or f >= 1.0 - 1e-6
        if fits[0]:
            row = 0
        elif fits[1]:
            row = 1
        elif at_end:
            # 端点名称必须显示：放到剩余空间更大的那一行
            row = 0 if last_right[0] <= last_right[1] else 1
        else:
            continue                      # 中间名称两行都挤，跳过避免叠字
        last_right[row] = max(last_right[row], tx + tw / 2.0)
        _text(c, name, tx, row_top[row], font_px,
              _c((255, 255, 255, 240)), align="center",
              outline=_c((0, 0, 0, 180)), ow=stroke)

    img = surf.makeImageSnapshot()
    if not isinstance(cache, dict):
        r._time_bar_cache = cache = {}
    cache[ss] = (key, img, pts, L, head)
    while len(cache) > 4:
        cache.pop(next(iter(cache)))
    return img, pts, L, head


def render_time_elev_bar_rgba(r, idx_f: float, scale: float = 1.0):
    """时间海拔条（横轴=播放时间）→ PIL RGBA 图层。"""
    n = len(r.points)
    if n < 2:
        return None
    ss = max(1, int(round(scale)))
    base, pts, L, head = _time_bar_base(r, ss)
    pw, ph = base.width(), base.height() - head
    k = L["k"]
    x0, x1 = L["pad_x"], pw - L["pad_x"]
    y0, y1 = L["pad_top"], ph - L["pad_bottom"]

    cur_frac = r._time_bar_cut_map(r._time_bar_frac_at(idx_f))
    cur_x = x0 + max(0.0, min(1.0, cur_frac)) * (x1 - x0)
    cur_y = _curve_y_at(pts, cur_x)
    # 已走涂色可向下延伸超出条体（配置为画布像素，按超采样倍率换算）
    fill_extra = int(round(
        max(0.0, float(getattr(r, "time_bar_walk_fill_h", 0.0))) * ss))

    surf = _surface(pw, ph + head + fill_extra)
    c = surf.getCanvas()
    _src_image(c, base)
    c.translate(0, head)

    walked = [(px, py) for px, py in pts if px < cur_x]
    walked.append((cur_x, cur_y))
    if len(walked) >= 2:
        # 已走面积（走到哪里，下方涂满；高度/不透明度可配置）
        if r.time_bar_area:
            c.save()
            c.clipRect(skia.Rect.MakeLTRB(x0, y0 - k, cur_x,
                                          y1 + 1 + fill_extra))
            wa = _quad_path(walked)
            wa.lineTo(cur_x, y1 + fill_extra)
            wa.lineTo(x0, y1 + fill_extra)
            wa.close()
            alpha = _pct_alpha(
                float(getattr(r, "time_bar_walk_fill_alpha", 100.0)))
            c.drawPath(wa, _fill(_c(tuple(r.time_bar_walk_color), alpha)))
            c.restore()

        # 已走曲线
        c.drawPath(_quad_path(walked),
                   _stroke(_c(tuple(r.time_bar_walk_color)),
                           max(1.0, r.time_bar_line_w * k),
                           skia.Paint.kRound_Cap))

    img = _to_pil(surf)

    # 当前位置：走路驴 GIF，脚底踩在曲线上，并随曲线切线倾斜
    marker_h = int(round(float(r.time_bar_marker_size) * k))
    n_cum = len(r.cum_time)
    ti = max(0.0, min(float(n_cum - 1), float(idx_f)))
    ii = int(ti)
    ff = ti - ii
    if n_cum >= 2 and ii < n_cum - 1:
        t_sec = r.cum_time[ii] + (r.cum_time[ii + 1] - r.cum_time[ii]) * ff
    elif n_cum >= 1:
        t_sec = r.cum_time[min(ii, n_cum - 1)]
    else:
        t_sec = 0.0

    angle = 0.0
    d = max(3.0, (x1 - x0) / 220.0)
    xa, xb = max(x0, cur_x - d), min(x1, cur_x + d)
    if xb - xa > 1e-6:
        dy = _curve_y_at(pts, xb) - _curve_y_at(pts, xa)
        angle = -math.degrees(math.atan2(dy, xb - xa))

    mk = _climber_marker(marker_h, t_sec)
    if mk is not None:
        mk, ax, ay = _rotate_climber(mk, angle)
    else:
        mk = _donkey_marker(marker_h)     # 素材缺失时回退旧驴头
        ax = mk.width / 2.0 if mk is not None else 0.0
        ay = float(mk.height) if mk is not None else 0.0
    if mk is not None:
        mx = int(round(cur_x - ax))
        my = int(round(cur_y + head - ay))
        left, top = max(0, mx), max(0, my)
        right = min(img.width, mx + mk.width)
        bottom = min(img.height, my + mk.height)
        if right > left and bottom > top:
            img.alpha_composite(
                mk.crop((left - mx, top - my, right - mx, bottom - my)),
                (left, top))
    return img



# ═══════════════════════ 心率卡 ═══════════════════════

def _hr_card_fill(r):
    return _c(tuple(r.hr_card_bg_color), _pct_alpha(r.hr_card_bg_alpha))


def _hr_card_outline(r):
    return _c(tuple(r.hr_card_border_color),
              _pct_alpha(r.hr_card_border_alpha))


def _hr_radius_px(r, k: float) -> float:
    return max(0.0, float(r.hr_card_radius) * k)


def _hr_base(r, ss: int):
    """心率卡静态底图（卡底 + 网格/区间条），按 ss/样式缓存。"""
    pw = max(1, int(round(r.hr_card_w * ss)))
    ph = max(1, int(round(r.hr_card_h * ss)))
    style = getattr(r, "hr_card_style", "pulse")
    key = (pw, ph, ss, style,
           tuple(r.hr_card_bg_color), round(float(r.hr_card_bg_alpha), 1),
           tuple(r.hr_card_border_color), round(float(r.hr_card_border_alpha), 1),
           round(float(r.hr_card_radius), 1))
    cache = getattr(r, "_hr_cache", None)
    if cache is not None and cache[0] == key:
        return cache[1], cache[2]

    k = min(pw / 300.0, ph / 170.0)
    surf = _surface(pw, ph)
    c = surf.getCanvas()
    rect = skia.Rect.MakeXYWH(0, 0, pw, ph)
    radius = _hr_radius_px(r, k)
    c.drawRoundRect(rect, radius, radius, _fill(_hr_card_fill(r)))
    c.drawRoundRect(rect, radius, radius,
                    _stroke(_hr_card_outline(r), max(1.0, float(round(k)))))

    if style == "ecg":
        x0, x1 = 14.0 * k, pw - 14.0 * k
        L = {"w": pw, "h": ph, "k": k, "x0": x0, "x1": x1,
             "y0": 28.0 * k, "y1": 140.0 * k, "base_y": 104.0 * k,
             "grid": 20.0 * k}
        stroke = max(1.0, float(round(k)))
        grid = _stroke(_c((255, 255, 255, 11)), stroke)
        xx = x0
        while xx <= x1 + 0.5:
            c.drawLine(xx, L["y0"], xx, L["y1"], grid)
            xx += L["grid"]
        yy = L["y0"]
        while yy <= L["y1"] + 0.5:
            c.drawLine(x0, yy, x1, yy, grid)
            yy += L["grid"]
        c.drawLine(x0, L["base_y"], x1, L["base_y"],
                   _stroke(_c((255, 255, 255, 31)), stroke))
        # 底部五段区间色条（比例 60/10/10/10/10%）
        bx = x0
        for color, ratio in zip(HR_ZONE_COLORS, (0.60, 0.10, 0.10, 0.10, 0.10)):
            seg_w = (x1 - x0) * ratio
            c.drawRect(skia.Rect.MakeXYWH(bx, 147.0 * k, seg_w, 6.0 * k),
                       _fill(_c(color, 140)))
            bx += seg_w
    else:
        L = {"w": pw, "h": ph, "k": k, "cx": 84.0 * k, "cy": 86.0 * k,
             "r": 50.0 * k, "x1": pw - 14.0 * k}

    img = surf.makeImageSnapshot()
    r._hr_cache = (key, img, L)
    return img, L


def _hr_values(r, idx_f: float, hr_time):
    """(心率, 累计心跳拍数)：浮点插值 + hr_display 覆盖。"""
    n = len(r.points)
    idx = max(0.0, min(float(n - 1), float(idx_f)))
    i = int(idx)
    f = idx - i
    hr = r.hr_bpm[i]
    beats = r.hr_beats[i]
    if i < n - 1 and f > 0.0:
        hr += (r.hr_bpm[i + 1] - hr) * f
        beats += (r.hr_beats[i + 1] - beats) * f
    if getattr(r, "hr_display", None) is not None:
        hr = float(r.hr_display)
    else:
        ct = r.cum_time
        t_abs = (float(hr_time) if hr_time is not None else
                 ct[i] + ((ct[i + 1] - ct[i]) * f if i < n - 1 else 0.0))
        hr = r.hr_display_at(t_abs)
    return hr, beats


def _beat_phase(r, beats: float, hr: float, hr_time=None,
                offset_s: float = 0.0, beat_time=None) -> float:
    """心跳相位（0..1）：按固定节拍匀速前进，与心率/速度无关。

    beat_time 为平滑的「播放秒」（逐帧递增），优先使用，保证声呐扩散与
    心形搏动每帧匀速推进、不会卡住再跳变；拿不到时退回运动时间/累计拍数
    换算（GUI 静态预览）。offset_s 为相位回退的播放秒数（ECG 左侧历史）。
    """
    hz = float(getattr(r, "_hr_beat_hz", 1.2))
    if beat_time is not None:
        play_s = float(beat_time)
    else:
        comp = float(getattr(r, "_hr_compress", 1.0)) or 1.0
        if hr_time is not None:
            play_s = float(hr_time) / comp
        else:
            play_s = float(beats) / max(1e-6, float(hr) / 60.0 * comp)
    return ((play_s - float(offset_s)) * hz) % 1.0


def _beat_env(u: float) -> float:
    """一拍内的双峰包络（主搏 + 次搏），u 为心跳相位 0..1，峰值约 1。"""
    u = float(u) % 1.0

    def bump(center: float, width: float) -> float:
        d = (u - center) / width
        return math.exp(-d * d)

    return min(1.0, bump(0.06, 0.05) + 0.55 * bump(0.23, 0.06))


def _heart_path(cx: float, cy: float, s: float) -> skia.Path:
    """参数化心形（尖端朝下），s 为相对缩放。"""
    path = skia.Path()
    for deg in range(0, 360, 6):
        t = math.radians(deg)
        x = 16.0 * math.sin(t) ** 3
        y = (13.0 * math.cos(t) - 5.0 * math.cos(2 * t)
             - 2.0 * math.cos(3 * t) - math.cos(4 * t))
        if deg == 0:
            path.moveTo(cx + x * s, cy - y * s)
        else:
            path.lineTo(cx + x * s, cy - y * s)
    path.close()
    return path


# 子元素缩放参数与范围：两套预览界面共用，保证滚轮和配置面板一致。
HR_ELEMENT_SIZE = {
    "label": ("hr_label_size", 4.0, 40.0),
    "value": ("hr_value_size", 6.0, 100.0),
    "heart": ("hr_heart_scale", 20.0, 300.0),
}


def hr_element_layout(r, hr: float, beats: float, scale: float = 1.0,
                      beat_time=None):
    """心率卡子元素的绘制参数与包围盒（输出像素坐标）。

    视频绘制和 GUI 命中测试共用这里；偏移以 300×170 基准 px 保存，
    随卡片缩放系数 k 放大，整卡缩放不会改变子元素的相对位置。
    """
    ss = max(1, int(round(scale)))
    pw = max(1, int(round(r.hr_card_w * ss)))
    ph = max(1, int(round(r.hr_card_h * ss)))
    k = min(pw / 300.0, ph / 170.0)
    style = getattr(r, "hr_card_style", "pulse")
    label_size = float(r.hr_label_size)
    value_size = float(r.hr_value_size)
    parts = {}

    if style == "ecg":
        lx = (14.0 + float(r.hr_label_dx)) * k
        ly = (11.0 + float(r.hr_label_dy)) * k
        lpx = max(8, int(round(9.0 * k * label_size / 10.0)))
        lw = _text_w("模拟心电 · ECG", lpx)
        lh = _text_h(lpx)
        parts["label"] = {
            "text": "模拟心电 · ECG", "x": lx, "y": ly, "px": lpx,
            "rect": (lx, ly, lx + lw, ly + lh),
        }

        vx = pw - 14.0 * k + float(r.hr_value_dx) * k
        vy = 26.0 * k + float(r.hr_value_dy) * k
        vpx = max(8, int(round(value_size * k)))
        zpx = max(8, int(round(10.0 * k)))
        zy = 58.0 * k + float(r.hr_value_dy) * k
        vt = f"{hr:.0f}"
        vw = _text_w(vt, vpx, True)
        zw = _text_w(HR_ZONE_NAMES[hr_zone_index(hr, r.hr_max)], zpx, True)
        vh, zh = _text_h(vpx, True), _text_h(zpx, True)
        parts["value"] = {
            "text": vt, "x": vx, "y": vy, "px": vpx,
            "zone_y": zy, "zone_px": zpx,
            "rect": (min(vx - vw, vx - zw), vy,
                     vx, max(vy + vh, zy + zh)),
        }
        return k, parts

    rx = pw - 148.0 * k
    lx = rx + float(r.hr_label_dx) * k
    ly = (54.0 + float(r.hr_label_dy)) * k
    lpx = max(8, int(round(label_size * k)))
    lw = _text_w("实时心率", lpx)
    lh = _text_h(lpx)
    parts["label"] = {
        "text": "实时心率", "x": lx, "y": ly, "px": lpx,
        "rect": (lx, ly, lx + lw, ly + lh),
    }

    vx = rx + float(r.hr_value_dx) * k
    vy = (54.0 + label_size * 1.2 + float(r.hr_value_dy)) * k
    vpx = max(8, int(round(value_size * k)))
    vt = f"{hr:.0f}"
    vh = _text_h(vpx, True)
    # 数值右对齐到固定槽位（按三位数宽度），位数变化时右边缘不跳动
    slot = _text_w("888", vpx, True)
    parts["value"] = {
        "text": vt, "x": vx, "y": vy, "px": vpx, "slot": slot,
        "rect": (vx, vy, vx + slot, vy + vh),
    }

    # 心跳：固定节拍、固定幅度（不随心率/速度变化）
    u = _beat_phase(r, beats, hr, beat_time=beat_time)
    env = _beat_env(u)
    cx = (84.0 + float(r.hr_heart_dx)) * k
    cy = (86.0 + float(r.hr_heart_dy) - 1.8 * env) * k
    hs = (0.80 * k * float(r.hr_heart_scale) / 100.0
          * (1.0 + 0.11 * env))
    bounds = _heart_path(cx, cy, hs).getBounds()
    parts["heart"] = {
        "cx": cx, "cy": cy, "scale": hs,
        "rect": (bounds.left(), bounds.top(), bounds.right(), bounds.bottom()),
    }
    return k, parts


def hr_hit_regions(r, idx_f: float, hr_time=None):
    """GUI 用：各子元素在卡片逻辑像素坐标中的命中矩形。"""
    hr, beats = _hr_values(r, idx_f, hr_time)
    _k, parts = hr_element_layout(r, hr, beats)
    pad = 4.0
    return {name: (p["rect"][0] - pad, p["rect"][1] - pad,
                   p["rect"][2] + pad, p["rect"][3] + pad)
            for name, p in parts.items()}


def hr_move_element(r, part: str, dx: float, dy: float,
                    idx_f: float, hr_time=None) -> None:
    """按卡片逻辑像素移动子元素，并把包围盒限制在卡片内。"""
    if part not in ("label", "value", "heart"):
        return
    if part == "heart" and getattr(r, "hr_card_style", "pulse") != "pulse":
        return
    k = max(0.01, min(float(r.hr_card_w) / 300.0,
                      float(r.hr_card_h) / 170.0))
    ax, ay = f"hr_{part}_dx", f"hr_{part}_dy"
    setattr(r, ax, getattr(r, ax) + dx / k)
    setattr(r, ay, getattr(r, ay) + dy / k)

    hr, beats = _hr_values(r, idx_f, hr_time)
    _k, parts = hr_element_layout(r, hr, beats)
    x0, y0, x1, y1 = parts[part]["rect"]
    w, h, margin = float(r.hr_card_w), float(r.hr_card_h), 2.0
    if x1 - x0 > w - 2 * margin or x0 < margin:
        setattr(r, ax, getattr(r, ax) + (margin - x0) / k)
    elif x1 > w - margin:
        setattr(r, ax, getattr(r, ax) - (x1 - w + margin) / k)
    if y1 - y0 > h - 2 * margin or y0 < margin:
        setattr(r, ay, getattr(r, ay) + (margin - y0) / k)
    elif y1 > h - margin:
        setattr(r, ay, getattr(r, ay) - (y1 - h + margin) / k)


HR_SNAP_TOL = 5.0      # 子元素拖动吸附容差（卡片逻辑像素）


def hr_snap_guides(r, part: str, idx_f: float, tol: float = HR_SNAP_TOL,
                   hr_time=None):
    """拖动子元素时吸附到卡片中线或其它子元素的边/中线。

    返回 (dx, dy, guides)：dx/dy 为需追加的卡片逻辑像素位移；
    guides = [(方向, 坐标, 是否卡片中线)]，"v" 为垂直线（x 固定），
    "h" 为水平线（y 固定），坐标为卡片逻辑像素。
    """
    if part not in ("label", "value", "heart"):
        return 0.0, 0.0, []
    hr, beats = _hr_values(r, idx_f, hr_time)
    _k, parts = hr_element_layout(r, hr, beats)
    if part not in parts:
        return 0.0, 0.0, []
    pw, ph = float(r.hr_card_w), float(r.hr_card_h)
    x0, y0, x1, y1 = parts[part]["rect"]
    # 心形只吸附卡片中线；文字之间再按「左对左 / 中对中 / 右对右」互吸
    others = [] if part == "heart" else [
        p["rect"] for name, p in parts.items()
        if name not in (part, "heart")]

    def best(anchor, targets):
        hit = None
        for tv, is_center in targets:
            d = tv - anchor
            if abs(d) <= tol and (hit is None or abs(d) < abs(hit[0])):
                hit = (d, tv, is_center)
        return hit

    def pick(anchors, center, edge_index):
        hits = []
        for i, av in enumerate(anchors):
            targets = [(center, True)]
            for rect in others:
                targets.append((rect[edge_index[i]] if edge_index[i] is not None
                                else (rect[0] + rect[2]) / 2.0, False))
            hit = best(av, targets)
            if hit is not None:
                hits.append(hit)
        return min(hits, key=lambda h: abs(h[0])) if hits else None

    mv = pick((x0, (x0 + x1) / 2.0, x1), pw / 2.0, (0, None, 2))
    mh = pick((y0, (y0 + y1) / 2.0, y1), ph / 2.0, (1, None, 3))
    k = max(0.01, min(pw / 300.0, ph / 170.0))
    guides = []
    if mv is not None:
        setattr(r, f"hr_{part}_dx",
                getattr(r, f"hr_{part}_dx") + mv[0] / k)
        guides.append(("v", mv[1], mv[2]))
    if mh is not None:
        setattr(r, f"hr_{part}_dy",
                getattr(r, f"hr_{part}_dy") + mh[0] / k)
        guides.append(("h", mh[1], mh[2]))
    return (mv[0] if mv else 0.0), (mh[0] if mh else 0.0), guides


def hr_scale_element(r, part: str, factor: float) -> None:
    """滚轮缩放单个子元素，范围与外观配置面板一致。"""
    spec = HR_ELEMENT_SIZE.get(part)
    if spec is None:
        return
    if part == "heart" and getattr(r, "hr_card_style", "pulse") != "pulse":
        return
    attr, lo, hi = spec
    setattr(r, attr, max(lo, min(hi, float(getattr(r, attr)) * factor)))
    if part == "heart":
        # 心跳声呐：外围脉冲圈跟着心形同步缩放
        r.hr_pulse_scale = max(20.0, min(
            300.0, float(r.hr_pulse_scale) * factor))


def render_heart_rgba(r, idx_f: float, hr_time=None, scale: float = 1.0,
                      beat_time=None):
    """心率卡（pulse 心跳声呐 / ecg 模拟心电）→ PIL RGBA。"""
    n = len(r.points)
    if n < 2 or not r.hr_bpm:
        return None
    ss = max(1, int(round(scale)))
    base, L = _hr_base(r, ss)
    pw, ph = base.width(), base.height()
    hr, beats = _hr_values(r, idx_f, hr_time)
    zone = hr_zone_index(hr, r.hr_max)
    zc = hr_ramp_color(hr, r.hr_max)   # 心率越高越偏红，颜色连续过渡
    k, parts = hr_element_layout(r, hr, beats, ss, beat_time=beat_time)
    stroke = max(1.0, float(round(k)))
    black = _c((0, 0, 0, 190))

    surf = _surface(pw, ph)
    c = surf.getCanvas()
    _src_image(c, base)

    if getattr(r, "hr_card_style", "pulse") == "ecg":
        x0, x1, by = L["x0"], L["x1"], L["base_y"]
        # 1) ECG 波形：窗口 4s，相位由累计心跳拍数推导（确定性）
        samples = 260
        amp = 42.0 * k
        wave = skia.Path()
        for j in range(samples + 1):
            fr = j / samples
            x = x0 + (x1 - x0) * fr
            back = (1.0 - fr) * HR_WAVE_WINDOW_S
            u = _beat_phase(r, beats, hr, hr_time, back, beat_time=beat_time)
            y = by - amp * ecg_wave(u)
            wave.moveTo(x, y) if j == 0 else wave.lineTo(x, y)
        c.drawPath(wave, _stroke(_c(zc, 240), max(1.0, 1.7 * k)))

        # 2) 可独立布局的标题与右上数值组（bpm + 区间名）
        label = parts["label"]
        value = parts["value"]
        label_col = _c(tuple(r.hr_label_color), 235)
        _text(c, label["text"], label["x"], label["y"], label["px"],
              label_col)
        _dtext(c, value["text"], value["x"], value["y"], value["px"],
               _c(zc), bold=True, align="right", outline=black, ow=stroke)
        _text(c, HR_ZONE_NAMES[zone], value["x"], value["zone_y"],
              value["zone_px"], _c(zc), bold=True, align="right",
              outline=_c((0, 0, 0, 160)), ow=stroke)

        # 3) 区间条游标
        cxm = x0 + (hr / max(1.0, r.hr_max)) * (x1 - x0)
        cxm = max(x0, min(x1, cxm))
        c.drawLine(cxm, 144.0 * k, cxm, 156.0 * k,
                   _stroke(_c(zc), max(1.0, 2.0 * k)))
    else:
        heart = parts["heart"]
        label = parts["label"]
        value = parts["value"]
        cx, cy = heart["cx"], heart["cy"]
        u = _beat_phase(r, beats, hr, hr_time, beat_time=beat_time)
        # 1) 声呐脉冲：两圈错开半拍，匀速向外扩散（速度恒定，不随心率变化）
        ring_scale = float(r.hr_pulse_scale) / 100.0
        ring_w = max(1.0, float(r.hr_pulse_width) * k)
        peak = _pct_alpha(r.hr_pulse_alpha)
        for off in (0.0, 0.5):
            phs = (u + off) % 1.0
            rr = (32.0 + 44.0 * phs) * k * ring_scale
            alpha = int(peak * (1.0 - phs) ** 1.4)
            if alpha > 6:
                c.drawCircle(cx, cy, rr, _stroke(_c(zc, alpha), ring_w))

        # 2) 中心心形（固定幅度跳动）
        c.drawPath(_heart_path(cx, cy, heart["scale"]), _fill(_c(zc)))

        # 3) 可独立布局的「实时心率」+ 数值（右对齐，无单位）
        label_col = _c(tuple(r.hr_label_color), 235)
        _text(c, label["text"], label["x"], label["y"], label["px"],
              label_col)
        _dtext(c, value["text"], value["x"] + value["slot"], value["y"],
               value["px"], _c(zc), bold=True, align="right",
               outline=black, ow=stroke)

    return _to_pil(surf)
