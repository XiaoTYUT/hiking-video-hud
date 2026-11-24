"""坡度仪 Skia 渲染实现（GUI 预览与视频输出共用同一份几何/配色）。

为什么改成 Skia：
- PIL ImageDraw 的圆弧、圆角矩形、文字没有几何抗锯齿，细弧边缘锯齿明显；
- QPainter 版需要 QGuiApplication（worker 进程要额外建平台实例），
  文字描边只能用路径近似；
- Skia 是 Chrome / Android 的 2D 引擎，圆弧、圆角、文字全部解析抗锯齿，
  观感与 HTML 原型（浏览器 Canvas 渲染）一致。

坐标约定：
- size   = 坡度仪逻辑尺寸（renderer.slope_gauge_size）
- scale  = 光栅化倍率（视频端 = 输出超采样倍率；GUI 端 = 画布缩放 × DPR）
几何布局函数 gauge_*_layout(size * scale) 直接接收已放大的像素尺寸，
字号 / 线宽 / 偏移等「写死的像素值」统一乘 scale，与旧实现语义一致。
"""

from __future__ import annotations

import math

import skia
from PIL import Image

from renderer import (
    GAUGE_LABEL_RATIO, SLOPE_LIMIT_PCT,
    ELEV_BG, ELEV_BORDER, ELEV_PROGRESS, ELEV_LINE,
    ELEV_AREA_TOP, ELEV_AREA_BOTTOM,
    gauge_footprint, gauge_arc_layout, gauge_card_layout,
    gauge_profile_layout, gauge_gradient_stops,
    gauge_value_color, gauge_format_pct, _fit_font_size,
)

_TF = {}          # 字体文件缓存：{False: 常规, True: 粗体}


def _typeface(bold: bool = False):
    """微软雅黑 Typeface（与旧 PIL / QPainter 端同一字体，中文度量一致）。"""
    tf = _TF.get(bold)
    if tf is not None:
        return tf
    name = "msyhbd.ttc" if bold else "msyh.ttc"
    for path in (r"C:\Windows\Fonts\\" + name, r"C:\Windows\Fonts\msyh.ttc"):
        try:
            tf = skia.Typeface.MakeFromFile(path)
        except Exception:
            tf = None
        if tf is not None:
            break
    if tf is None:
        tf = skia.Typeface.MakeDefault()
    _TF[bold] = tf
    return tf


def _font(px: float, bold: bool = False) -> skia.Font:
    f = skia.Font(_typeface(bold), max(1.0, float(px)))
    f.setSubpixel(True)
    f.setHinting(skia.FontHinting.kNone)
    f.setEdging(skia.Font.Edging.kAntiAlias)
    return f


def _brightness(r) -> float:
    return max(0.0, min(100.0, getattr(r, "gauge_brightness_pct", 100.0))) / 100.0


def _argb(r, rgb, alpha=None) -> int:
    """按整体亮度缩放 RGB 后返回 Skia ARGB 颜色。"""
    b = _brightness(r)
    a = alpha if alpha is not None else (rgb[3] if len(rgb) > 3 else 255)
    return skia.ColorSetARGB(
        int(max(0, min(255, a))),
        int(round(rgb[0] * b)), int(round(rgb[1] * b)), int(round(rgb[2] * b)))


def _fill(color: int) -> skia.Paint:
    return skia.Paint(AntiAlias=True, Color=color)


def _stroke(color: int, width: float, cap=skia.Paint.kRound_Cap,
            join=skia.Paint.kRound_Join) -> skia.Paint:
    return skia.Paint(AntiAlias=True, Style=skia.Paint.kStroke_Style,
                      StrokeWidth=float(width), StrokeCap=cap, StrokeJoin=join,
                      Color=color)


def _text_metrics(text: str, font: skia.Font):
    """返回 (文本宽, 文本框高)；高 = |ascent| + descent。"""
    m = font.getMetrics()
    return font.measureText(text), (-m.fAscent) + m.fDescent


_TEXT_CACHE = {}   # 文字位图缓存：(text, px, bold, color, outline, w) → (Image, pad, w)


def _text_bitmap(text: str, px: float, bold: bool, color: int,
                 outline: int, outline_w: float):
    """把一段文字（含描边）光栅化成小位图并缓存。

    实测 skia-python 的 drawString 每帧都会重新光栅化字形（无跨帧字形缓存），
    大字号 CJK 一次 3~4ms；坡度文字内容只有「坡度」「+23%」等极少数取值，
    缓存位图后每帧只剩一次 alpha blit（~0.1ms）。
    """
    key = (text, round(px, 1), bool(bold), color, outline, round(outline_w, 2))
    hit = _TEXT_CACHE.get(key)
    if hit is not None:
        return hit
    font = _font(px, bold)
    m = font.getMetrics()
    w = font.measureText(text)
    asc, desc = -m.fAscent, m.fDescent
    pad = int(math.ceil(outline_w)) + 1
    iw = max(1, int(math.ceil(w)) + 2 * pad)
    ih = max(1, int(math.ceil(asc + desc)) + 2 * pad)
    surf = skia.Surface.MakeRaster(skia.ImageInfo.Make(
        iw, ih, skia.kRGBA_8888_ColorType, skia.kPremul_AlphaType))
    c = surf.getCanvas()
    c.clear(0)
    base = pad + asc
    if outline is not None and outline_w > 0:
        c.drawString(text, pad, base, font,
                     _stroke(outline, outline_w * 2.0, skia.Paint.kRound_Cap))
    c.drawString(text, pad, base, font, _fill(color))
    hit = (surf.makeImageSnapshot(), pad, w, asc, desc)
    if len(_TEXT_CACHE) > 96:
        _TEXT_CACHE.clear()
    _TEXT_CACHE[key] = hit
    return hit


def _fit_px(value: str, base: int, max_w: float, bold: bool = False) -> int:
    """按可用宽度收缩字号（measureText 只取度量，不触发字形光栅化）。"""
    return _fit_font_size(lambda fs: _font(fs, bold).measureText(value), base, max_w)


def _draw_text(canvas, text: str, x: float, cy: float, px: float,
               color: int, align: str = "center", outline: int = None,
               outline_w: float = 0.0, bold: bool = False):
    """描边 + 填充文字。x 为水平锚点（align=left/center/right），cy 为视觉行中心。

    垂直定位与旧 QPainter 版一致：文本框 [baseline-ascent, baseline+descent]
    的几何中心对齐 cy → baseline = cy + (|ascent| - descent) / 2。
    """
    img, pad, w, asc, desc = _text_bitmap(text, px, bold, color, outline, outline_w)
    if align == "center":
        x0 = x - w / 2.0
    elif align == "right":
        x0 = x - w
    else:
        x0 = x
    y0 = cy + (asc - desc) / 2.0 - asc
    canvas.drawImage(img, int(round(x0)) - pad, int(round(y0)) - pad)


# ─────────────────────── 入口 ───────────────────────

def render_gauge_rgba(r, size: float, pct: float, idx: float,
                      scale: float = 1.0) -> Image.Image:
    """离屏渲染坡度仪，返回 PIL RGBA 图（边界留 1px 抗锯齿余量）。

    图层比占位尺寸大 pad 像素：卡片边框以 w/h 为路径中心线，右/下缘有
    半个笔宽的抗锯齿溢出，不留余量会被图层边界裁掉（预览不裁剪 → 两端不一致）。
    """
    scale = max(0.05, float(scale))
    s = float(size) * scale
    fw, fh = gauge_footprint(r.gauge_style, s)
    pad = 1 + int(math.ceil(max(1.0, scale) / 2.0))
    w = max(2, int(round(fw))) + pad
    h = max(2, int(round(fh))) + pad

    # 预乘表面（Skia 原生合成格式，绘制最快）；出口用 PIL "RGBa"
    # （预乘 RGBA）一次 convert 反预乘，比 numpy 逐像素除法快一个量级。
    info = skia.ImageInfo.Make(w, h, skia.kRGBA_8888_ColorType,
                               skia.kPremul_AlphaType)
    surface = skia.Surface.MakeRaster(info)
    canvas = surface.getCanvas()
    canvas.clear(skia.ColorSetARGB(0, 0, 0, 0))

    if r.gauge_style == "card":
        _paint_card(canvas, r, s, pct, scale)
    elif r.gauge_style == "profile":
        _paint_profile(canvas, r, s, pct, idx, scale)
    else:
        _paint_arc(canvas, r, s, pct, scale)

    raw = surface.makeImageSnapshot().tobytes()
    return Image.frombytes("RGBa", (w, h), raw).convert("RGBA")


def _gauge_inner(canvas, r, s: float, ax: float, ay: float) -> bool:
    """坡度仪内部内容偏移/缩放（数值 + 标签），围绕组件中心。"""
    cs = max(0.2, min(4.0,
                      float(getattr(r, "gauge_inner_scale", 100.0)) / 100.0))
    tx = float(getattr(r, "gauge_inner_dx", 0.0)) * s / 100.0
    ty = float(getattr(r, "gauge_inner_dy", 0.0)) * s / 100.0
    if not (tx or ty or abs(cs - 1.0) > 1e-6):
        return False
    canvas.save()
    canvas.translate(ax + tx, ay + ty)
    canvas.scale(cs, cs)
    canvas.translate(-ax, -ay)
    return True


# ─────────────────────── 方案B 半圆弧仪表 ───────────────────────

def _paint_arc(canvas: skia.Canvas, r, s: float, pct: float, scale: float):
    cold, warm = r.gauge_edge_bottom_color, r.gauge_edge_top_color
    vc = gauge_value_color(pct, cold, warm)
    value = gauge_format_pct(pct)
    a = max(0.0, min(100.0, r.gauge_fill_alpha_pct)) / 100.0
    o = max(1.0, float(round(scale)))        # 文字描边宽
    L = gauge_arc_layout(s)
    cx, cy, R, W = L["cx"], L["cy"], L["R"], L["W"]
    rect = skia.Rect.MakeLTRB(cx - R, cy - R, cx + R, cy + R)

    # 1) 暗色轨道（左→顶→右半圆）。Skia drawArc：0°=3点钟、正角顺时针
    #    → 上半圆 = start -180°（左）扫 180°（经 -90°=顶 到 0°=右）。
    canvas.drawArc(rect, -180, 180, False,
                   _stroke(_argb(r, (16, 22, 35), int(round(0.55 * a * 255))), W))

    # 2) 彩色刻度弧：水平线性渐变 shader。弧上任意点的颜色只取决于其 x
    #    （旧实现用 (1+cos)/2 逐段取色），与渐变锚点 (0=左端冷→1=右端暖) 等价，
    #    但由 Skia 连续插值，无分段接缝。
    stops = gauge_gradient_stops(cold, warm)
    shader = skia.GradientShader.MakeLinear(
        [skia.Point(cx - R, 0.0), skia.Point(cx + R, 0.0)],
        [_argb(r, c, int(round(0.35 * a * 255))) for _, c in stops],
        [float(f) for f, _ in stops])
    # 注意：SkPaint 的颜色 alpha 会与 shader 输出相乘，基色必须是不透明白，
    # 否则整条渐变弧被乘成透明（曾因此导致刻度弧完全不显示）。
    gp = _stroke(skia.ColorSetARGB(255, 255, 255, 255), W)
    gp.setShader(shader)
    canvas.drawArc(rect, -180, 180, False, gp)

    # 3) 当前进度弧：从顶部 0% 展开到当前坡度（平头笔 + 手动圆帽）。
    #    mdeg 为「PIL 角」（90=顶、0=右、180=左），Skia 角 = -mdeg。
    if pct >= 0.75:
        mdeg = 90.0 * (1 - pct / 60.0)
        start, sweep = -90.0, 90.0 - mdeg
    elif pct <= -0.75:
        mdeg = 90.0 * (1 + abs(pct) / 60.0)
        start, sweep = -90.0, -(mdeg - 90.0)
    else:
        mdeg, start, sweep = 90.0, -90.0, 0.0
    if abs(sweep) > 0.01:
        canvas.drawArc(rect, start, sweep, False,
                       _stroke(_argb(r, vc), W, skia.Paint.kButt_Cap))
    tipx = cx + R * math.cos(math.radians(mdeg))
    tipy = cy - R * math.sin(math.radians(mdeg))
    canvas.drawCircle(cx, cy - R, W / 2.0, _fill(_argb(r, vc)))   # 顶部 0% 圆帽
    canvas.drawCircle(tipx, tipy, W / 2.0, _fill(_argb(r, vc)))   # 弧端圆帽

    # 4) 弧端光点：彩色晕圈 + 白点（带深色描边）
    canvas.drawCircle(tipx, tipy, L["glow_r"], _fill(_argb(r, vc, 90)))
    canvas.drawCircle(tipx, tipy, L["dot_r"], _stroke(skia.ColorSetARGB(110, 0, 0, 0),
                                                      max(1.0, scale)))
    canvas.drawCircle(tipx, tipy, L["dot_r"], _fill(_argb(r, (255, 255, 255))))

    # 5) 数值 + 「坡度」标签（居中，均在弧内空白区）
    fw, fh = gauge_footprint(r.gauge_style, s)
    moved = _gauge_inner(canvas, r, s, fw / 2.0, fh / 2.0)
    vfs = _fit_px(value, int(round(r.gauge_value_size * scale)), 0.56 * s)
    _draw_text(canvas, value, cx, L["value_cy"] + r.gauge_value_dy * scale,
               vfs, _argb(r, vc), "center", skia.ColorSetARGB(255, 0, 0, 0), o)
    lfs = max(8, int(round(r.gauge_label_size * GAUGE_LABEL_RATIO * scale)))
    _draw_text(canvas, "坡度", cx, L["label_cy"] + r.gauge_label_dy * scale,
               lfs, _argb(r, (230, 236, 244), 210), "center",
               skia.ColorSetARGB(255, 0, 0, 0), o)
    if moved:
        canvas.restore()


# ─────────────────────── 方案D HUD 深色卡片 ───────────────────────

def _paint_card(canvas: skia.Canvas, r, s: float, pct: float, scale: float):
    cold, warm = r.gauge_edge_bottom_color, r.gauge_edge_top_color
    vc = gauge_value_color(pct, cold, warm)
    value = gauge_format_pct(pct)
    a = max(0.0, min(100.0, r.gauge_fill_alpha_pct)) / 100.0
    o = max(1.0, float(round(scale)))
    L = gauge_card_layout(s)
    w, h, pad, rx = L["w"], L["h"], L["pad"], L["rx"]

    # 1) 卡片底：深色半透明圆角矩形 + 细白边
    rrect = skia.Rect.MakeXYWH(0, 0, w, h)
    canvas.drawRoundRect(rrect, rx, rx,
                         _fill(_argb(r, (13, 17, 26), int(round(0.62 * a * 255)))))
    canvas.drawRoundRect(rrect, rx, rx,
                         _stroke(_argb(r, (255, 255, 255), 46),
                                 max(1.0, scale), skia.Paint.kRound_Cap))

    # 2) 渐变指示条：横向胶囊（左=冷端 → 中=绿 → 右=暖端）
    strip_h = L["strip_h"]
    sy0 = L["strip_cy"] - strip_h / 2
    sx0, sx1 = pad, w - pad
    stops = gauge_gradient_stops(cold, warm)
    gshader = skia.GradientShader.MakeLinear(
        [skia.Point(sx0, 0.0), skia.Point(sx1, 0.0)],
        [_argb(r, c, int(round(a * 255))) for _, c in stops],
        [float(f) for f, _ in stops])
    strip_rect = skia.Rect.MakeXYWH(sx0, sy0, sx1 - sx0, strip_h)
    sp = _fill(skia.ColorSetARGB(255, 255, 255, 255))   # 基色 alpha=255，见上
    sp.setShader(gshader)
    canvas.drawRoundRect(strip_rect, strip_h / 2, strip_h / 2, sp)

    # 3) 游标：深色晕圈 + 白色圆点（位置 = 当前坡度映射到条上）
    mx = sx0 + (max(-SLOPE_LIMIT_PCT, min(SLOPE_LIMIT_PCT, pct)) + 60) \
        / 120.0 * (sx1 - sx0)
    my = L["strip_cy"]
    canvas.drawCircle(mx, my, L["halo_r"], _fill(skia.ColorSetARGB(115, 0, 0, 0)))
    canvas.drawCircle(mx, my, L["dot_r"], _fill(_argb(r, (255, 255, 255))))

    # 4) 文本：左侧灰色「坡度」标签 + 右对齐大号彩色数值
    fw, fh = gauge_footprint(r.gauge_style, s)
    moved = _gauge_inner(canvas, r, s, fw / 2.0, fh / 2.0)
    lfs = max(8, int(round(r.gauge_label_size * GAUGE_LABEL_RATIO * scale)))
    lw = _text_metrics("坡度", _font(lfs))[0]
    _draw_text(canvas, "坡度", pad, L["label_cy"] + r.gauge_label_dy * scale,
               lfs, _argb(r, (169, 180, 196)), "left",
               skia.ColorSetARGB(160, 0, 0, 0), o)
    max_w = max(20.0, (w - 2 * pad) - lw - 8 * scale)
    vfs = _fit_px(value, int(round(r.gauge_value_size * scale)), max_w)
    _draw_text(canvas, value, w - pad, L["value_cy"] + r.gauge_value_dy * scale,
               vfs, _argb(r, vc), "right", skia.ColorSetARGB(255, 0, 0, 0), o)
    if moved:
        canvas.restore()


# ─────────────────────── 方案A 坡度剖面卡 ───────────────────────

def _paint_profile(canvas: skia.Canvas, r, s: float, pct: float, idx: float,
                   scale: float):
    a = max(0.0, min(100.0, r.gauge_fill_alpha_pct)) / 100.0
    value = gauge_format_pct(pct)
    o = max(1.0, float(round(scale)))
    L = gauge_profile_layout(s)
    w, h, rx = L["w"], L["h"], L["rx"]

    # 1) 卡片底（海拔计同款：半透明深色 + 细白边框）
    rrect = skia.Rect.MakeXYWH(0, 0, w, h)
    canvas.drawRoundRect(rrect, rx, rx,
                         _fill(_argb(r, ELEV_BG[:3], int(round(ELEV_BG[3] * a)))))
    canvas.drawRoundRect(rrect, rx, rx,
                         _stroke(_argb(r, ELEV_BORDER[:3],
                                       int(round(ELEV_BORDER[3] * a))),
                                 max(1.0, scale), skia.Paint.kRound_Cap))

    # 2) 右上「坡度」标签
    fw, fh = gauge_footprint(r.gauge_style, s)
    moved = _gauge_inner(canvas, r, s, fw / 2.0, fh / 2.0)
    lfs = max(8, int(round(r.gauge_label_size * GAUGE_LABEL_RATIO * scale)))
    lw = _text_metrics("坡度", _font(lfs))[0]
    _draw_text(canvas, "坡度", w - L["pad_x"],
               L["label_cy"] + r.gauge_label_dy * scale,
               lfs, _argb(r, (230, 236, 244), 184), "right",
               skia.ColorSetARGB(160, 0, 0, 0), o)

    # 3) 左上大字数值（粗体暖黄；超宽时收缩避开右上标签，高度不压剖面区）
    max_tw = max(20.0, w - 2 * L["pad_x"] - lw - 8 * scale)
    vfs = _fit_px(value, int(round(r.gauge_value_size * scale)), max_tw, bold=True)
    vfs = min(vfs, max(8, int(round((L["plot_y0"] - L["value_y"]) * 1.1))))
    _draw_text(canvas, value, L["pad_x"], L["value_y"] + r.gauge_value_dy * scale,
               vfs, _argb(r, ELEV_PROGRESS[:3]), "left",
               skia.ColorSetARGB(200, 0, 0, 0), o, bold=True)
    if moved:
        canvas.restore()

    # 4) 全程坡度剖面迷你曲线
    series = getattr(r, "_gauge_series", None) or []
    if len(series) < 2:
        return
    x0, x1 = L["plot_x0"], L["plot_x1"]
    y0, y1 = L["plot_y0"], L["plot_y1"]
    mid = (y0 + y1) / 2.0
    amp = (y1 - y0) / 2.0
    n = len(series)
    # 显示降采样：序列常达数千点，直接画会在 ~200px 内糊成噪声。
    # 按 x 像素桶取均值，目标 ~每 2 个布局像素一个显示点，与 scale 无关。
    buckets = max(24, int(round((x1 - x0) / (2.0 * scale))))
    pts = []
    for b in range(buckets):
        i0 = int(b * n / buckets)
        i1 = max(i0 + 1, int((b + 1) * n / buckets))
        seg = series[i0:i1]
        vv = max(-60.0, min(60.0, sum(seg) / len(seg)))
        pts.append((x0 + (x1 - x0) * (b + 0.5) / buckets,
                    mid - vv / 60.0 * amp))

    # 4a) 渐变面积（曲线与 0% 基线围成区域，暖橙→紫蓝，海拔计同款）
    area = skia.Path()
    area.moveTo(pts[0][0], pts[0][1])
    for px, py in pts[1:]:
        area.lineTo(px, py)
    area.lineTo(x1, mid)
    area.lineTo(x0, mid)
    area.close()
    ga = int(round(0.88 * a * 255))
    ashader = skia.GradientShader.MakeLinear(
        [skia.Point(0.0, y0), skia.Point(0.0, y1)],
        [_argb(r, ELEV_AREA_TOP[:3], ga), _argb(r, ELEV_AREA_BOTTOM[:3], ga)],
        [0.0, 1.0])
    ap = _fill(skia.ColorSetARGB(255, 255, 255, 255))   # 基色 alpha=255，见上
    ap.setShader(ashader)
    canvas.drawPath(area, ap)

    # 4b) 0% 基线（虚线）
    dw = max(1.0, scale)
    bp = _stroke(_argb(r, (255, 255, 255), 46), dw, skia.Paint.kButt_Cap)
    bp.setPathEffect(skia.DashPathEffect.Make([4.0 * dw, 2.0 * dw], 0.0))
    canvas.drawLine(x0, mid, x1, mid, bp)

    # 4c) 白色曲线
    line = skia.Path()
    line.moveTo(pts[0][0], pts[0][1])
    for px, py in pts[1:]:
        line.lineTo(px, py)
    canvas.drawPath(line, _stroke(_argb(r, ELEV_LINE[:3], ELEV_LINE[3]),
                                 max(1.0, 1.6 * scale)))

    # 4d) 当前位置圆点（白圈 + 暖黄芯，随进度在剖面上移动）
    frac = max(0.0, min(1.0, idx / max(1, n - 1)))
    cur_x = x0 + (x1 - x0) * frac
    cur_y = mid - max(-60.0, min(60.0, pct)) / 60.0 * amp
    canvas.drawCircle(cur_x, cur_y, L["dot_r"] * 1.5,
                      _fill(_argb(r, (255, 255, 255), 245)))
    canvas.drawCircle(cur_x, cur_y, L["dot_r"] * 0.82,
                      _fill(_argb(r, ELEV_PROGRESS[:3])))
