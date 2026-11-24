"""仪表盘组件的 GUI 预览入口：与视频输出共用 dashboard_skia 的 Skia 渲染。

按画布当前缩放（含 DPR）光栅化后 1:1 贴回设备像素，放大预览不发糊；
拖动/选中造成的重复重绘走单帧缓存（参数不变直接复用上次位图）。
"""

from __future__ import annotations

from PyQt5.QtCore import QRectF
from PyQt5.QtGui import QImage, QPainter

from gauge_paint import _device_scale

_LAST_PANEL = None       # (key, QImage)


def _panel_key(r, ascent, dist_km, elapsed, elev, slope, pace, scale):
    def rd(v):
        return None if v is None else round(float(v), 3)
    return (round(scale, 2), round(float(r.panel_scale), 3),
            tuple(r.panel_fields), rd(ascent), rd(dist_km), rd(elapsed),
            rd(elev), rd(slope), rd(pace), round(float(r.panel_bg_w), 2),
            round(float(r.panel_bg_pad), 2), tuple(r.panel_bg_color),
            round(float(r.panel_bg_alpha_pct), 2),
            rd(getattr(r, "panel_inner_dx", 0.0)),
            rd(getattr(r, "panel_inner_dy", 0.0)),
            rd(getattr(r, "panel_inner_scale", 100.0)))


def paint_panel(painter, r, ascent, dist_km, elapsed, elev, slope, pace):
    """画布上绘制数据面板（与视频端 render_panel_rgba 同一份代码，WYSIWYG）。"""
    global _LAST_PANEL
    scale = _device_scale(painter)
    key = _panel_key(r, ascent, dist_km, elapsed, elev, slope, pace, scale)
    if _LAST_PANEL is not None and _LAST_PANEL[0] == key:
        qimg, pad = _LAST_PANEL[1], _LAST_PANEL[2]
    else:
        from dashboard_skia import render_panel_rgba
        layer, pad = render_panel_rgba(r, ascent, dist_km, elapsed,
                                       elev, slope, pace, scale)
        if layer is None:
            return
        qimg = QImage(layer.tobytes(), layer.width, layer.height,
                      QImage.Format_RGBA8888).copy()
        _LAST_PANEL = (key, qimg, pad)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.drawImage(QRectF(-pad / scale, -pad / scale,
                             qimg.width() / scale, qimg.height() / scale),
                      qimg)
