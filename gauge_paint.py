"""坡度仪绘制入口：GUI 预览与视频输出共用 gauge_skia 的 Skia 渲染（WYSIWYG）。

- app.py 的 SlopeGaugeItem.paint → paint_gauge：按画布缩放/DPR 光栅化后贴回，
  放大预览时仍按实际屏幕像素渲染，不会出现位图放大发糊。
- renderer.Renderer._draw_slope_gauge → render_gauge_layer：按输出超采样倍率
  渲染成 PIL RGBA 图层，再与整帧 alpha 合成（半透明元素正确叠加）。

绘制实现见 gauge_skia.py（圆弧/圆角/文字均为解析抗锯齿）。
"""

from __future__ import annotations

import math
import os

from PIL import Image

_QAPP = None     # 懒创建的 QGuiApplication（心跳声呐卡等 QPainter 绘制用）


def ensure_qapp():
    """保证当前进程存在 Qt 应用实例（QFont/QFontMetrics 依赖 QGuiApplication）。

    GUI 进程已有 QApplication → 直接返回；多进程 worker / CLI 进程没有 →
    懒创建一个。注意不能用 offscreen 平台：其字体数据库为空（实测 Qt5/Windows
    families()=0），drawText 静默失败画不出文字；Windows 上改用 windows 平台
    创建 QGuiApplication（不创建窗口即不弹窗，离屏绘制与字体光栅化正常），
    其他平台回退 offscreen（Linux 下 offscreen 走 fontconfig 字体正常）。
    """
    global _QAPP
    import sys
    from PyQt5.QtGui import QGuiApplication
    if QGuiApplication.instance() is not None:
        return
    if _QAPP is None:
        default = "windows" if sys.platform == "win32" else "offscreen"
        os.environ.setdefault("QT_QPA_PLATFORM", default)
        _QAPP = QGuiApplication([])


def _device_scale(painter) -> float:
    """painter 的 item→设备像素缩放（世界变换 × 设备变换，含 DPR）。"""
    try:
        tr = painter.combinedTransform()
    except Exception:
        tr = painter.transform()
    det = abs(tr.m11() * tr.m22() - tr.m12() * tr.m21())
    scale = math.sqrt(det) if det > 0 else 1.0
    return max(0.5, min(6.0, scale))


_LAST = None     # GUI 预览单帧缓存：(key, QImage)


def _cache_key(r, size: float, pct: float, idx: float, scale: float):
    """缓存键：覆盖 gauge_skia 用到的全部外观参数，任一变化即重绘。"""
    def rd(v):
        return round(float(v), 2)
    return (r.gauge_style, rd(size), round(float(pct), 3), round(float(idx), 3),
            round(scale, 2), rd(r.gauge_fill_alpha_pct),
            rd(getattr(r, "gauge_brightness_pct", 100.0)),
            tuple(r.gauge_edge_top_color), tuple(r.gauge_edge_bottom_color),
            rd(r.gauge_value_size), rd(r.gauge_label_size),
            rd(r.gauge_value_dy), rd(r.gauge_label_dy))


def paint_gauge(painter, r, size: float, pct: float, idx: float) -> None:
    """GUI 预览：按画面当前缩放渲染 Skia 位图，再 1:1 贴回设备像素。

    拖动/选中造成的重复重绘走单帧缓存（参数不变直接复用上次位图），
    避免每次 paint 都重新光栅化文字与半透明面板。
    """
    global _LAST
    from PyQt5.QtCore import QRectF
    from PyQt5.QtGui import QImage, QPainter

    scale = _device_scale(painter)
    key = _cache_key(r, size, pct, idx, scale)
    if _LAST is not None and _LAST[0] == key:
        qimg = _LAST[1]
    else:
        from gauge_skia import render_gauge_rgba
        pil = render_gauge_rgba(r, size, pct, idx, scale)
        qimg = QImage(pil.tobytes(), pil.width, pil.height,
                      QImage.Format_RGBA8888).copy()
        _LAST = (key, qimg)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.drawImage(QRectF(0, 0, qimg.width() / scale, qimg.height() / scale),
                      qimg)


def render_gauge_layer(r, size: float, pct: float, idx: float,
                       scale: float = 1.0) -> Image.Image:
    """视频端用：按超采样倍率渲染坡度仪，返回 PIL RGBA 图层。"""
    from gauge_skia import render_gauge_rgba
    return render_gauge_rgba(r, size, pct, idx, max(1.0, float(scale)))
