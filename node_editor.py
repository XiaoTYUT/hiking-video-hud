"""关键节点编辑器：完整仪表盘与短视频仪表盘共用的唯一实现。

两个宿主都用同一个 NodeEditorDialog 在地图上选点增删关键节点：

    dlg = NodeEditorDialog(renderer, parent)
    if dlg.exec_() == QDialog.Accepted:
        renderer.key_nodes = dlg.result_nodes()

编辑方式：滚轮缩放 · 方向键平移 · 右键点击轨迹添加节点 · 左键点击节点删除，
下方 JSON 框可直接编辑。
"""

from __future__ import annotations

import json
import math
from io import BytesIO

from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt5.QtGui import (QBrush, QColor, QFont, QFontMetrics, QPainter,
                         QPainterPath, QPen, QPixmap, QPolygonF, QTransform)
from PyQt5.QtWidgets import (QApplication, QComboBox, QDialog,
                             QDialogButtonBox, QGraphicsEllipseItem,
                             QGraphicsPathItem, QGraphicsPixmapItem,
                             QGraphicsPolygonItem, QGraphicsScene,
                             QGraphicsTextItem, QGraphicsView, QGroupBox,
                             QHBoxLayout, QInputDialog, QLabel, QMessageBox,
                             QPushButton, QTextEdit, QVBoxLayout)

from renderer import (Renderer, _fetch_tile, _lonlat_to_webmerc_px,
                      _webmerc_px_to_lonlat, _wgs84_to_gcj02,
                      NODE_SIDE_LEFT, NODE_SIDE_RIGHT,
                      NODE_KIND_TRACK, NODE_KIND_TIMEBAR,
                      node_side, node_kind, normalize_key_nodes)


# ─────────────────────── 关键节点编辑对话框 ───────────────────────

class NodeView(QGraphicsView):
    """关键节点编辑器视图：滚轮缩放、方向键平移、右键添加节点、
    左键删除节点、双击节点切换标签左右。"""

    def __init__(self, scene, dlg):
        super().__init__(scene)
        self.dlg = dlg
        self.setFocusPolicy(Qt.StrongFocus)
        self.setRenderHint(QPainter.Antialiasing)
        self.setBackgroundBrush(QBrush(QColor(0x10, 0x10, 0x18)))
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        # 左键删除要等过双击间隔：双击是「切换标签方向」，不能被第一次点击误删
        self._pending_del = -1
        self._del_timer = QTimer(self)
        self._del_timer.setSingleShot(True)
        self._del_timer.timeout.connect(self._delete_pending)

    def wheelEvent(self, ev):
        f = 1.15 if ev.angleDelta().y() > 0 else 1 / 1.15
        self.scale(f, f)
        self.dlg._update_marker_scale()
        self.dlg._tile_timer.start(150)
        ev.accept()

    def keyPressEvent(self, ev):
        step = max(40, int(self.viewport().width() * 0.08))
        vstep = max(40, int(self.viewport().height() * 0.08))
        hb, vb = self.horizontalScrollBar(), self.verticalScrollBar()
        key = ev.key()
        if key == Qt.Key_Left:
            hb.setValue(hb.value() - step)
        elif key == Qt.Key_Right:
            hb.setValue(hb.value() + step)
        elif key == Qt.Key_Up:
            vb.setValue(vb.value() - vstep)
        elif key == Qt.Key_Down:
            vb.setValue(vb.value() + vstep)
        else:
            super().keyPressEvent(ev)
            return
        self.dlg._tile_timer.start(150)
        ev.accept()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.dlg._tile_timer.start(150)

    def mousePressEvent(self, ev):
        sp = self.mapToScene(ev.pos())
        if ev.button() == Qt.RightButton:
            self.dlg.try_add_node_at(sp)
            ev.accept()
        elif ev.button() == Qt.LeftButton:
            idx = self.dlg.node_index_at(sp)
            if idx < 0:
                super().mousePressEvent(ev)
                return
            # 延迟删除：若紧接着是双击，则改为切换标签方向
            self._pending_del = idx
            self._del_timer.start(QApplication.doubleClickInterval())
            ev.accept()
        else:
            super().mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            sp = self.mapToScene(ev.pos())
            idx = self.dlg.node_index_at(sp)
            if idx >= 0:
                self._del_timer.stop()
                self._pending_del = -1
                self.dlg.toggle_node_side(idx)
                ev.accept()
                return
        super().mouseDoubleClickEvent(ev)

    def _delete_pending(self):
        """双击窗口内没有第二次点击 → 按左键删除处理。"""
        idx, self._pending_del = self._pending_del, -1
        if idx >= 0:
            self.dlg.remove_node_index(idx)


class NodeMarkItem(QGraphicsEllipseItem):
    """关键节点标记（带名称标签）：双击切换标签左右，左键删除。

    仅时间条节点用蓝色标记区分（不在轨迹画布显示）。
    """

    def __init__(self, name: str, x: float, y: float, dlg,
                 side: str = NODE_SIDE_RIGHT, kind: str = NODE_KIND_TRACK):
        r = 10
        super().__init__(x - r, y - r, 2 * r, 2 * r)
        self._name = name
        self._cx, self._cy = x, y
        self._side = side
        self._kind = kind
        self.dlg = dlg
        self.setTransformOriginPoint(x, y)
        if kind == NODE_KIND_TIMEBAR:
            self.setBrush(QBrush(QColor(80, 170, 255, 235)))
        else:
            c = dlg._node_color
            self.setBrush(QBrush(QColor(c.red(), c.green(), c.blue(), 235)))
        self.setPen(QPen(QColor(255, 255, 255, 235), 2))
        self.setZValue(10)
        # 名称标签：半透明黑底胶囊 + 白字（方向与视频端一致）
        f = QFont("Microsoft YaHei")
        f.setPixelSize(14)
        label = QGraphicsTextItem(name, self)
        label.setDefaultTextColor(QColor(255, 255, 255))
        label.setFont(f)
        fm = QFontMetrics(f)
        adv = fm.horizontalAdvance(name)
        if side == NODE_SIDE_LEFT:
            bx = x - 18 - adv          # 胶囊右边缘让开圆点
        else:
            bx = x + 12 - 6
        by = y - 22 - 4
        # 黑底胶囊
        bg_path = QPainterPath()
        bg_path.addRoundedRect(QRectF(bx, by, adv + 12, fm.height() + 8),
                               (fm.height() + 8) / 2, (fm.height() + 8) / 2)
        bg = QGraphicsPathItem(bg_path, self)
        bg.setPen(QPen(Qt.NoPen))
        bg.setBrush(QBrush(QColor(0, 0, 0, 180)))
        bg.setAcceptedMouseButtons(Qt.NoButton)
        # 白字
        tp = QPainterPath()
        tp.addText(0, 0, f, name)
        tp_item = QGraphicsPathItem(tp, self)
        tp_item.setPen(QPen(Qt.NoPen))
        tp_item.setBrush(QBrush(QColor(255, 255, 255, 255)))
        tp_item.setPos(bx + 6, by + 4 + fm.ascent())
        tp_item.setAcceptedMouseButtons(Qt.NoButton)
        side_txt = "靠左" if side == NODE_SIDE_LEFT else "靠右"
        kind_txt = ("仅时间条（不在轨迹画布显示）"
                    if kind == NODE_KIND_TIMEBAR else "轨迹节点")
        self.setToolTip(f"节点「{name}」· {kind_txt}（标签{side_txt}）\n"
                        "双击：切换标签左右\n左键单击：删除")


class _MapLayerMixin:
    """瓦片底图：把高德瓦片按投影坐标铺到 scene 里（节点编辑器 / 子轨迹选区共用）。"""

    def _init_map_layer(self):
        self._map_tiles = {}
        self._map_base_z = None
        self._map_zoom_current = None
        self._map_gcj_offset = (0.0, 0.0)
        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.timeout.connect(self._refresh_map_tiles)

    # ── 地图层（复用 SegmentDialog 逻辑）──

    def _build_map_layer(self):
        r = self.renderer
        pts = r.points
        if not pts:
            return
        lons = [p[0] for p in pts]
        lats = [p[1] for p in pts]
        lon_min, lon_max = min(lons), max(lons)
        lat_min, lat_max = min(lats), max(lats)
        glons, glats = [], []
        for lo, la in ((lon_min, lat_min), (lon_min, lat_max),
                       (lon_max, lat_min), (lon_max, lat_max)):
            glo, gla = _wgs84_to_gcj02(lo, la)
            glons.append(glo)
            glats.append(gla)
        glon0, glon1 = min(glons), max(glons)
        span_lon = max(1e-6, glon1 - glon0)
        z = int(math.log2(2048.0 * 360.0 / (256.0 * span_lon)))
        self._map_base_z = max(3, min(17, z))
        c_lon = (lon_min + lon_max) / 2
        c_lat = (lat_min + lat_max) / 2
        g_lon, g_lat = _wgs84_to_gcj02(c_lon, c_lat)
        self._map_gcj_offset = (g_lon - c_lon, g_lat - c_lat)
        self._refresh_map_tiles()

    def _refresh_map_tiles(self):
        if self._map_base_z is None or self.renderer is None:
            return
        m = self.view.transform().m11()
        if m <= 0:
            return
        z_target = self._map_base_z + max(0, int(math.floor(math.log2(max(m, 1e-6)))))
        z_target = max(self._map_base_z, min(18, z_target))
        vis_poly = self.view.mapToScene(self.view.viewport().rect())
        vis = vis_poly.boundingRect()
        inv = getattr(self.renderer._project, "inverse", None)
        if inv is None:
            return
        corners = [(vis.left(), vis.top()), (vis.right(), vis.top()),
                   (vis.left(), vis.bottom()), (vis.right(), vis.bottom())]
        wgs_pts = [inv(x, y) for x, y in corners]
        w_lons = [p[0] for p in wgs_pts]
        w_lats = [p[1] for p in wgs_pts]
        glons, glats = [], []
        for lo, la in ((min(w_lons), min(w_lats)), (min(w_lons), max(w_lats)),
                       (max(w_lons), min(w_lats)), (max(w_lons), max(w_lats))):
            glo, gla = _wgs84_to_gcj02(lo, la)
            glons.append(glo)
            glats.append(gla)
        glon0, glon1 = min(glons), max(glons)
        glat0, glat1 = min(glats), max(glats)
        # 该 z 下覆盖可见 GCJ bbox 的瓦片范围
        def _tile_range(zz):
            tx_a, ty_a = _lonlat_to_webmerc_px(glon0, glat1, zz)
            tx_b, ty_b = _lonlat_to_webmerc_px(glon1, glat0, zz)
            return (int(tx_a // 256), int(tx_b // 256),
                    int(ty_a // 256), int(ty_b // 256))

        tx0, tx1, ty0, ty1 = _tile_range(z_target)
        # 瓦片预算保护：逐级降低 zoom 直到瓦片数在预算内，避免底图整块消失
        while (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 64 and z_target > 3:
            z_target -= 1
            tx0, tx1, ty0, ty1 = _tile_range(z_target)
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 64:
            return
        for key, it in list(self._map_tiles.items()):
            if key[0] != z_target:
                self.scene.removeItem(it)
                del self._map_tiles[key]
        self._map_zoom_current = z_target
        off_lon, off_lat = self._map_gcj_offset
        r = self.renderer
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                key = (z_target, tx, ty)
                if key in self._map_tiles:
                    continue
                t = _fetch_tile(z_target, tx, ty)
                if t is None:
                    continue
                pix = QPixmap()
                buf = BytesIO()
                t.save(buf, format="PNG")
                pix.loadFromData(buf.getvalue(), "PNG")
                gcj_lon_l, gcj_lat_t = _webmerc_px_to_lonlat(tx * 256, ty * 256, z_target)
                gcj_lon_r, gcj_lat_b = _webmerc_px_to_lonlat((tx + 1) * 256, (ty + 1) * 256, z_target)
                w_lon_l = gcj_lon_l - off_lon
                w_lon_r = gcj_lon_r - off_lon
                w_lat_t = gcj_lat_t - off_lat
                w_lat_b = gcj_lat_b - off_lat
                sx0, sy0 = r._project(w_lon_l, w_lat_t)
                sx1, sy1 = r._project(w_lon_r, w_lat_b)
                item = QGraphicsPixmapItem(pix)
                item.setPos(sx0, sy0)
                # 非均匀缩放（同 SegmentDialog）：纵向按投影后高度缩放，
                # 否则瓦片纵向拉高 1/cos(lat) 倍导致相邻瓦片对不齐
                tr = QTransform()
                tr.scale(max(sx1 - sx0, 1e-6) / 256.0,
                         max(sy1 - sy0, 1e-6) / 256.0)
                item.setTransform(tr)
                item.setZValue(-1)
                self.scene.addItem(item)
                self._map_tiles[key] = item


class NodeEditorDialog(QDialog, _MapLayerMixin):
    """关键节点编辑器：JSON 输入 + 右键点击轨迹添加 + 地图背景。

    - 数据模型：nodes = [(name, lon, lat, side, kind), ...]，
      side = "left"/"right"，kind = "track"（轨迹+时间条）/ "timebar"（仅时间条）
    - 右键点击轨迹附近 → 吸附最近轨迹点 → 弹窗命名 → 添加（种类按顶部下拉框）
    - 左键点击已有节点 → 删除；双击节点 → 切换标签靠左/靠右
    - JSON 输入框：实时解析并刷新预览
    - 确定：写回 renderer.key_nodes
    """

    def __init__(self, renderer: Renderer, parent=None):
        super().__init__(parent)
        self.setWindowTitle("关键节点编辑器")
        self.resize(1100, 780)
        self.renderer = renderer
        # 节点数据（编辑副本，确定时写回）；统一成带方向的四元组
        self.nodes = normalize_key_nodes(renderer.key_nodes)
        # 节点颜色（与主窗口一致）
        nc = getattr(renderer, "node_color", (255, 200, 60))
        self._node_color = QColor(int(nc[0]), int(nc[1]), int(nc[2]))

        # 动态瓦片地图状态（复用 SegmentDialog 逻辑）
        self._init_map_layer()

        lay = QVBoxLayout(self)
        tip = QLabel("滚轮缩放 · 方向键平移 · **右键点击轨迹添加节点** · "
                     "左键点击节点删除 · **双击节点切换标签靠左/靠右**\n"
                     "下方 JSON 框可直接编辑（修改后点「应用 JSON」刷新预览）")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        # 新增节点种类：轨迹节点（画布+时间条）/ 仅时间条节点（不在轨迹画布显示）
        row_kind = QHBoxLayout()
        row_kind.addWidget(QLabel("新增节点种类："))
        self.combo_kind = QComboBox()
        self.combo_kind.addItem("轨迹节点（轨迹画布+时间海拔条）", NODE_KIND_TRACK)
        self.combo_kind.addItem("仅时间条节点（不在轨迹画布显示）",
                                NODE_KIND_TIMEBAR)
        row_kind.addWidget(self.combo_kind)
        row_kind.addStretch()
        lay.addLayout(row_kind)

        # 轨迹预览（带地图）
        self.scene = QGraphicsScene()
        self.view = NodeView(self.scene, self)
        lay.addWidget(self.view, 1)

        # JSON 编辑
        jg = QGroupBox("节点 JSON")
        jl = QVBoxLayout(jg)
        self.txt_json = QTextEdit()
        self.txt_json.setPlaceholderText(
            '[{"name": "山脚", "lon": 113.05, "lat": 22.55},\n'
            ' {"name": "垭口", "lon": 113.08, "lat": 22.58}]')
        self.txt_json.setFixedHeight(120)
        jl.addWidget(self.txt_json)
        row_j = QHBoxLayout()
        btn_apply_json = QPushButton("应用 JSON → 刷新预览")
        btn_apply_json.clicked.connect(self._apply_json_to_preview)
        row_j.addWidget(btn_apply_json)
        row_j.addStretch()
        self.lbl_count = QLabel()
        row_j.addWidget(self.lbl_count)
        jl.addLayout(row_j)
        lay.addWidget(jg)

        # 底部
        row2 = QHBoxLayout()
        row2.addStretch()
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        row2.addWidget(bb)
        lay.addLayout(row2)

        self._node_items = []
        self._build_scene()
        self._sync_json_from_nodes()

    # ── 预览场景 ──

    def _build_scene(self):
        r = self.renderer
        self.scene.setSceneRect(0, 0, r.width, r.height)
        # 轨迹
        path = QPainterPath()
        for i, (x, y) in enumerate(r.base_projected):
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        pi = QGraphicsPathItem(path)
        uc = r.unvisited_color
        pen = QPen(QColor(uc[0], uc[1], uc[2], 220), 3)
        pen.setCosmetic(True)
        pi.setPen(pen)
        self.scene.addItem(pi)
        # 方向小箭头：沿轨迹等弧长分布，指示行进方向（仅编辑器预览）
        self._arrow_items = []
        pts = r.base_projected
        if len(pts) >= 2:
            seg_len = []
            total = 0.0
            for i in range(1, len(pts)):
                d = math.hypot(pts[i][0] - pts[i - 1][0],
                               pts[i][1] - pts[i - 1][1])
                seg_len.append(d)
                total += d
            if total > 0:
                interval = max(50.0, total / 120)  # 等弧长间隔，最多约120个
                tri = QPolygonF([QPointF(6.0, 0.0), QPointF(-4.0, 3.8),
                                 QPointF(-4.0, -3.8)])
                target, acc = interval, 0.0
                for i in range(1, len(pts)):
                    x0, y0 = pts[i - 1]
                    x1, y1 = pts[i]
                    d = seg_len[i - 1]
                    if d <= 0:
                        continue
                    while target <= acc + d and target < total - 1e-6:
                        t = (target - acc) / d
                        ar = QGraphicsPolygonItem(tri)
                        ar.setPos(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
                        ar.setRotation(math.degrees(math.atan2(y1 - y0, x1 - x0)))
                        ar.setBrush(QBrush(QColor(255, 255, 255, 235)))
                        ap = QPen(QColor(0, 0, 0, 130), 1)
                        ap.setCosmetic(True)
                        ar.setPen(ap)
                        ar.setZValue(5)
                        ar.setAcceptedMouseButtons(Qt.NoButton)
                        self.scene.addItem(ar)
                        self._arrow_items.append(ar)
                        target += interval
                    acc += d
        # 起终点
        self._end_items = []
        if len(r.base_projected) >= 2:
            for (px, py), color in [(r.base_projected[0], r.start_color),
                                     (r.base_projected[-1], r.end_color)]:
                it = QGraphicsEllipseItem(px - 10, py - 10, 20, 20)
                it.setTransformOriginPoint(px, py)
                it.setBrush(QBrush(QColor(*color)))
                it.setPen(QPen(QColor(255, 255, 255, 220), 2))
                self.scene.addItem(it)
                self._end_items.append(it)
        # 节点
        self._node_items = []
        self._rebuild_node_items()
        # fitInView 必须先于地图瓦片初始化
        self.view.fitInView(self.scene.sceneRect().adjusted(-40, -40, 40, 40),
                            Qt.KeepAspectRatio)
        self._update_marker_scale()
        self._build_map_layer()

    def _update_marker_scale(self):
        """视图缩放时反向补偿标记（节点/起终点），保持屏幕尺寸不变。"""
        m = self.view.transform().m11()
        inv = 1.0 / m if m > 0 else 1.0
        for it in (self._node_items + getattr(self, "_end_items", [])
                   + getattr(self, "_arrow_items", [])):
            it.setScale(inv)

    # ── 节点编辑 ──

    def _rebuild_node_items(self):
        """重建节点图形标记。"""
        for it in self._node_items:
            self.scene.removeItem(it)
        self._node_items = []
        r = self.renderer
        for node in self.nodes:
            name, lon, lat = node[0], node[1], node[2]
            x, y = r._project(lon, lat)
            item = NodeMarkItem(name, x, y, self, node_side(node),
                                node_kind(node))
            self.scene.addItem(item)
            self._node_items.append(item)
        self._update_marker_scale()
        if hasattr(self, "lbl_count"):
            n_bar = sum(1 for n in self.nodes
                        if node_kind(n) == NODE_KIND_TIMEBAR)
            extra = f"（其中仅时间条 {n_bar} 个）" if n_bar else ""
            self.lbl_count.setText(f"共 {len(self.nodes)} 个节点{extra}")

    def try_add_node_at(self, scene_pos) -> bool:
        """右键：吸附最近轨迹点 → 弹窗命名 → 添加节点。"""
        r = self.renderer
        projected = r.base_projected
        if not projected:
            return False
        m = self.view.transform().m11()
        thr2 = (60.0 / m if m > 0 else 60.0) ** 2
        best, bd = -1, float("inf")
        for i, (x, y) in enumerate(projected):
            d2 = (x - scene_pos.x()) ** 2 + (y - scene_pos.y()) ** 2
            if d2 < bd:
                bd, best = d2, i
        if best < 0 or bd > thr2:
            return False
        sx, sy = projected[best]
        inv = getattr(r._project, "inverse", None)
        if inv is None:
            return False
        lon, lat = inv(sx, sy)
        default_name = f"节点{len(self.nodes) + 1}"
        name, ok = QInputDialog.getText(
            self, "新增关键节点", "节点名称：", text=default_name)
        if not ok:
            return False
        name = name.strip() or default_name
        kind = self.combo_kind.currentData() or NODE_KIND_TRACK
        self.nodes.append((name, lon, lat, NODE_SIDE_RIGHT, kind))
        self._rebuild_node_items()
        self._sync_json_from_nodes()
        return True

    def node_index_at(self, scene_pos) -> int:
        """命中测试：返回点击位置附近节点的下标（无则 -1）。"""
        m = self.view.transform().m11()
        thr2 = (25.0 / m if m > 0 else 25.0) ** 2
        for i, it in enumerate(self._node_items):
            d2 = (it._cx - scene_pos.x()) ** 2 + (it._cy - scene_pos.y()) ** 2
            if d2 <= thr2:
                return i
        return -1

    def remove_node_index(self, idx: int) -> bool:
        """删除指定下标的节点。"""
        if 0 <= idx < len(self.nodes):
            del self.nodes[idx]
            self._rebuild_node_items()
            self._sync_json_from_nodes()
            return True
        return False

    def toggle_node_side(self, idx: int) -> bool:
        """切换该节点标签的靠左/靠右。"""
        if not (0 <= idx < len(self.nodes)):
            return False
        node = self.nodes[idx]
        name, lon, lat = node[0], node[1], node[2]
        new_side = (NODE_SIDE_RIGHT if node_side(node) == NODE_SIDE_LEFT
                    else NODE_SIDE_LEFT)
        self.nodes[idx] = (name, lon, lat, new_side, node_kind(node))
        self._rebuild_node_items()
        self._sync_json_from_nodes()
        return True

    def try_remove_node_at(self, scene_pos) -> bool:
        """左键：删除点击位置附近的节点。"""
        idx = self.node_index_at(scene_pos)
        return self.remove_node_index(idx) if idx >= 0 else False

    # ── JSON 同步 ──

    def _sync_json_from_nodes(self):
        """nodes → JSON 文本框（带 side / kind，缺省即靠右、轨迹节点）。"""
        self.txt_json.setPlainText(json.dumps(
            [{"name": n[0], "lon": n[1], "lat": n[2],
              "side": node_side(n), "kind": node_kind(n)}
             for n in self.nodes],
            ensure_ascii=False, indent=1))

    def _apply_json_to_preview(self):
        """JSON 文本框 → nodes → 刷新预览。"""
        text = self.txt_json.toPlainText().strip()
        if not text:
            self.nodes = []
            self._rebuild_node_items()
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            QMessageBox.warning(self, "JSON 解析失败", str(e))
            return
        if not isinstance(data, list):
            QMessageBox.warning(self, "格式错误", "请输入 JSON 数组")
            return
        def _pick(d, keys):
            for k in keys:
                if k in d and d[k] is not None:
                    return d[k]
            return None
        nodes = []
        for i, item in enumerate(data):
            if not isinstance(item, dict):
                QMessageBox.warning(self, "格式错误", f"第 {i+1} 项不是 JSON 对象")
                return
            lon_v = _pick(item, ["lon", "lng", "longitude", "经度"])
            lat_v = _pick(item, ["lat", "latitude", "纬度"])
            name_v = _pick(item, ["name", "名称"])
            if lon_v is None or lat_v is None:
                QMessageBox.warning(self, "格式错误",
                                    f"第 {i+1} 项缺少有效的 lon/lat")
                return
            try:
                lon, lat = float(lon_v), float(lat_v)
            except (TypeError, ValueError):
                QMessageBox.warning(self, "格式错误",
                                    f"第 {i+1} 项 lon/lat 不是数字")
                return
            name = str(name_v) if name_v is not None else f"节点{i+1}"
            side_v = _pick(item, ["side", "direction", "方向"])
            side = (NODE_SIDE_LEFT
                    if side_v is not None and str(side_v).strip().lower()
                    in ("left", "l", "左") else NODE_SIDE_RIGHT)
            kind_v = _pick(item, ["kind", "type", "种类"])
            kind = node_kind((name, lon, lat, side, kind_v))
            nodes.append((name, lon, lat, side, kind))
        self.nodes = nodes
        self._rebuild_node_items()

    def result_nodes(self):
        """确定时调用：返回编辑后的节点列表（含标签方向）。"""
        return list(self.nodes)


# ─────────────────────── 子轨迹选区对话框 ───────────────────────

def _fmt_km(m: float) -> str:
    return f"{m / 1000.0:.2f} km"


def _fmt_secs(s: float) -> str:
    s = max(0, int(round(s)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


class SegmentPickView(QGraphicsView):
    """选区视图：滚轮缩放、方向键平移、左键点轨迹设起点/终点、右键清除。"""

    def __init__(self, scene, dlg):
        super().__init__(scene)
        self.dlg = dlg
        self.setFocusPolicy(Qt.StrongFocus)
        self.setRenderHint(QPainter.Antialiasing)
        self.setBackgroundBrush(QBrush(QColor(0x10, 0x10, 0x18)))
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)

    def wheelEvent(self, ev):
        f = 1.15 if ev.angleDelta().y() > 0 else 1 / 1.15
        self.scale(f, f)
        self.dlg._update_marker_scale()
        self.dlg._tile_timer.start(150)
        ev.accept()

    def keyPressEvent(self, ev):
        step = max(40, int(self.viewport().width() * 0.08))
        vstep = max(40, int(self.viewport().height() * 0.08))
        hb, vb = self.horizontalScrollBar(), self.verticalScrollBar()
        key = ev.key()
        if key == Qt.Key_Left:
            hb.setValue(hb.value() - step)
        elif key == Qt.Key_Right:
            hb.setValue(hb.value() + step)
        elif key == Qt.Key_Up:
            vb.setValue(vb.value() - vstep)
        elif key == Qt.Key_Down:
            vb.setValue(vb.value() + vstep)
        else:
            super().keyPressEvent(ev)
            return
        self.dlg._tile_timer.start(150)
        ev.accept()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.dlg._tile_timer.start(150)

    def mousePressEvent(self, ev):
        sp = self.mapToScene(ev.pos())
        if ev.button() == Qt.LeftButton:
            self.dlg.handle_click(sp)
            ev.accept()
        elif ev.button() == Qt.RightButton:
            self.dlg.clear_selection()
            ev.accept()
        else:
            super().mousePressEvent(ev)


class TrackSegmentDialog(QDialog, _MapLayerMixin):
    """在地图上圈出要单独出片的轨迹片段。

    交互：左键点轨迹 → 设起点；再点一次 → 设终点（自动按先后排序）；
    已有完整选区时再点一次 = 重新开始圈。右键 / 「清除」按钮清空选区。
    滚轮缩放、方向键平移。
    """

    def __init__(self, renderer: Renderer, parent=None):
        super().__init__(parent)
        self.setWindowTitle("子轨迹选区 — 只导出选中的轨迹片段")
        self.resize(1100, 800)
        self.renderer = renderer
        self.start_idx: int | None = None
        self.end_idx: int | None = None
        self._init_map_layer()

        lay = QVBoxLayout(self)
        self.lbl_tip = QLabel(
            "左键点击轨迹 → 设起点，再点一次 → 设终点；右键清除选区。"
            "滚轮缩放 / 方向键平移。")
        self.lbl_tip.setWordWrap(True)
        lay.addWidget(self.lbl_tip)

        self.scene = QGraphicsScene()
        self.view = SegmentPickView(self.scene, self)
        lay.addWidget(self.view, 1)

        self.lbl_info = QLabel()
        self.lbl_info.setWordWrap(True)
        lay.addWidget(self.lbl_info)

        row = QHBoxLayout()
        btn_clear = QPushButton("清除选区")
        btn_clear.clicked.connect(self.clear_selection)
        row.addWidget(btn_clear)
        row.addStretch()
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        row.addWidget(bb)
        lay.addLayout(row)

        self._marker_items = []
        self._build_scene()
        self._update_info()

    # ── 场景 ──

    def _build_scene(self):
        r = self.renderer
        self.scene.setSceneRect(0, 0, r.width, r.height)
        path = QPainterPath()
        for i, (x, y) in enumerate(r.base_projected):
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        outline = QGraphicsPathItem(path)
        op = QPen(QColor(0, 0, 0, 120), 6)
        op.setCosmetic(True)
        outline.setPen(op)
        self.scene.addItem(outline)
        line = QGraphicsPathItem(path)
        uc = r.unvisited_color
        pen = QPen(QColor(uc[0], uc[1], uc[2], 220), 3)
        pen.setCosmetic(True)
        line.setPen(pen)
        line.setZValue(3)
        self.scene.addItem(line)
        # 选区高亮（默认空路径）
        self._hl_item = QGraphicsPathItem(QPainterPath())
        hpen = QPen(QColor(255, 90, 90, 240), 6)
        hpen.setCosmetic(True)
        self._hl_item.setPen(hpen)
        self._hl_item.setZValue(6)
        self.scene.addItem(self._hl_item)
        # 整条轨迹起终点
        if len(r.base_projected) >= 2:
            for (px, py), color in ((r.base_projected[0], r.start_color),
                                    (r.base_projected[-1], r.end_color)):
                dot = QGraphicsEllipseItem(px - 5, py - 5, 10, 10)
                dot.setBrush(QBrush(QColor(*color)))
                dot.setPen(QPen(QColor(255, 255, 255, 220), 2))
                dot.setZValue(4)
                self.scene.addItem(dot)
        self.view.fitInView(self.scene.sceneRect().adjusted(-40, -40, 40, 40),
                            Qt.KeepAspectRatio)
        self._update_marker_scale()
        self._build_map_layer()

    def _update_marker_scale(self):
        m = self.view.transform().m11()
        inv = 1.0 / m if m > 0 else 1.0
        for it in self._marker_items:
            it.setScale(inv)

    # ── 选区 ──

    def _snap_index(self, scene_pos) -> int:
        """吸附最近的轨迹点（屏幕 60px 内），无则 -1。"""
        r = self.renderer
        m = self.view.transform().m11()
        thr2 = (60.0 / m if m > 0 else 60.0) ** 2
        best, bd = -1, float("inf")
        for i, (x, y) in enumerate(r.base_projected):
            d2 = (x - scene_pos.x()) ** 2 + (y - scene_pos.y()) ** 2
            if d2 < bd:
                bd, best = d2, i
        return best if (best >= 0 and bd <= thr2) else -1

    def handle_click(self, scene_pos) -> None:
        idx = self._snap_index(scene_pos)
        if idx < 0:
            self.lbl_tip.setText("没点中轨迹 — 请点击轨迹线附近（60 像素内）。")
            return
        if self.start_idx is None or self.end_idx is not None:
            # 空选区 / 已完整 → 重新开始
            self.start_idx, self.end_idx = idx, None
        else:
            if idx == self.start_idx:
                self.lbl_tip.setText("终点不能和起点是同一个点，请再点远一些。")
                return
            a, b = self.start_idx, idx
            self.start_idx, self.end_idx = (a, b) if a < b else (b, a)
        self._refresh_selection()
        self._update_info()

    def clear_selection(self) -> None:
        self.start_idx = self.end_idx = None
        self._refresh_selection()
        self._update_info()

    def _refresh_selection(self) -> None:
        r = self.renderer
        for it in self._marker_items:
            self.scene.removeItem(it)
        self._marker_items = []
        path = QPainterPath()
        if self.start_idx is not None:
            i0 = self.start_idx
            i1 = self.end_idx if self.end_idx is not None else i0
            pts = r.base_projected[i0:i1 + 1]
            for k, (x, y) in enumerate(pts):
                if k == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            # 起点 / 终点标记 + 标签
            for i, color, text in ((i0, (60, 220, 120), "起点"),
                                   (i1, (255, 80, 80), "终点")):
                if self.end_idx is None and text == "终点":
                    continue
                x, y = r.base_projected[i]
                dot = QGraphicsEllipseItem(x - 7, y - 7, 14, 14)
                dot.setBrush(QBrush(QColor(*color)))
                dot.setPen(QPen(QColor(255, 255, 255, 235), 2))
                dot.setZValue(12)
                self.scene.addItem(dot)
                self._marker_items.append(dot)
                tag = QGraphicsTextItem()
                tag.setHtml(
                    f'<span style="background:rgba(0,0,0,185);color:#fff;'
                    f'font-size:9pt;">&nbsp;{text} {_fmt_km(r.cum_dist[i])}'
                    f'&nbsp;</span>')
                tag.setPos(x + 10, y - 26)
                tag.setZValue(13)
                self.scene.addItem(tag)
                self._marker_items.append(tag)
        self._hl_item.setPath(path)
        self._update_marker_scale()

    def _update_info(self) -> None:
        r = self.renderer
        if self.start_idx is None:
            self.lbl_info.setText("尚未选择轨迹片段。")
            return
        i0 = self.start_idx
        i1 = self.end_idx if self.end_idx is not None else i0
        dist = r.cum_dist[i1] - r.cum_dist[i0]
        ascent = max(0.0, r.cum_ascent[i1] - r.cum_ascent[i0])
        dur = r.cum_time[i1] - r.cum_time[i0]
        self.lbl_info.setText(
            f"起点 {_fmt_km(r.cum_dist[i0])}（T+{_fmt_secs(r.cum_time[i0])}） → "
            f"终点 {_fmt_km(r.cum_dist[i1])}（T+{_fmt_secs(r.cum_time[i1])}）　|　"
            f"片段：{_fmt_km(dist)} · 爬升 {ascent:.0f} m · 时长 {_fmt_secs(dur)}")

    def _on_ok(self) -> None:
        if self.start_idx is None or self.end_idx is None:
            QMessageBox.information(self, "提示", "请先在轨迹上点出起点和终点。")
            return
        self.accept()

    def result_range(self) -> tuple[int, int] | None:
        """确定时调用：返回 (起点下标, 终点下标)；未选完返回 None。"""
        if self.start_idx is None or self.end_idx is None:
            return None
        return (self.start_idx, self.end_idx)

