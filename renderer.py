"""KML 轨迹数据层 + 视频渲染层

纯后端：解析 → 计算 → 渲染帧，GUI 和 CLI 都共用这里。
"""

from __future__ import annotations

import copy
import io
import math
import os
import random
import bisect
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont

Point = Tuple[float, float, float, float]  # lon, lat, elev, rel_time


def _ffmpeg_exe() -> str:
    """ffmpeg 可执行文件：打包版优先用内置 ffmpeg，否则回退 PATH 查找。"""
    if getattr(sys, "frozen", False):
        bundled = Path(getattr(sys, "_MEIPASS", "")) / "ffmpeg.exe"
        if bundled.exists():
            return str(bundled)
    return "ffmpeg"


# ─────────────────────── 瓦片地图工具 ───────────────────────

TILE_CACHE_DIR = (Path(os.environ.get("APPDATA", Path.home())) / "KmlPath" / "tiles")

# 卫星影像 + 注记层合成结果的进程内缓存（键 (z, x, y)），避免逐帧重复读盘/叠加
_SAT_LABEL_MEM: dict = {}

GAODE_TILE_URL = ("https://webrd0{s}.is.autonavi.com/appmaptile"
                  "?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}")
GAODE_SAT_TILE_URL = ("https://webst0{s}.is.autonavi.com/appmaptile"
                      "?style=6&x={x}&y={y}&z={z}")
# 卫星注记层：透明底 PNG，只有地名文字与路网（叠在卫星影像上）
GAODE_SAT_LABEL_URL = ("https://webst0{s}.is.autonavi.com/appmaptile"
                       "?style=8&x={x}&y={y}&z={z}")


def _lonlat_to_webmerc_px(lon: float, lat: float, z: int) -> Tuple[float, float]:
    """经纬度 → Web 墨卡托全局像素坐标（zoom=z）。"""
    n = 2 ** z
    x = (lon + 180.0) / 360.0 * n * 256.0
    lat_rad = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n * 256.0
    return x, y


def _webmerc_px_to_lonlat(x: float, y: float, z: int) -> Tuple[float, float]:
    """Web 墨卡托全局像素坐标 → 经纬度（zoom=z）。_lonlat_to_webmerc_px 的反函数。"""
    n = 2 ** z
    lon = x / (n * 256.0) * 360.0 - 180.0
    y_norm = y / (n * 256.0)   # 0..1（北=0，南=1）
    lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y_norm)))
    return lon, math.degrees(lat_rad)


# ── WGS-84 → GCJ-02（高德瓦片是火星坐标；KML 是 WGS-84，仅地图显示时转换）──

def _transform_lat(x: float, y: float) -> float:
    ret = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
           + 0.2 * math.sqrt(abs(x)))
    ret += (20.0 * math.sin(6.0 * x * math.pi)
            + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi)
            + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi)
            + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi)
            + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi)
            + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi)
            + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _wgs84_to_gcj02(lon: float, lat: float) -> Tuple[float, float]:
    """WGS-84 → GCJ-02。中国大陆以外区域不偏移，直接返回原坐标。"""
    if not (73.66 < lon < 135.05 and 3.86 < lat < 53.55):
        return lon, lat
    a = 6378245.0                    # 克拉索夫斯基椭球长半轴
    ee = 0.00669342162296594323      # 偏心率平方
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = math.radians(lat)
    magic = math.sin(radlat)
    magic = 1 - ee * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1 - ee)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
    return lon + dlon, lat + dlat


def _fetch_tile(z: int, x: int, y: int, style: int = 8):
    """下载一个地图瓦片，带磁盘缓存，按样式分桶。返回 PIL Image 或 None。

    style：8 标准地图（含地名）/ 6 卫星影像 / 7 卫星注记（透明底，只有地名与路网）
    """
    # 标准图沿用旧的平铺缓存目录，避免已缓存瓦片重新下载
    cache_dir = TILE_CACHE_DIR if style == 8 else TILE_CACHE_DIR / f"s{style}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{z}_{x}_{y}.png"
    if cache_file.exists():
        try:
            return Image.open(cache_file).convert("RGBA")
        except Exception:
            cache_file.unlink(missing_ok=True)

    s = (x + y) % 4 + 1
    if style == 8:
        tpl = GAODE_TILE_URL
    elif style == 7:
        tpl = GAODE_SAT_LABEL_URL
    else:
        tpl = GAODE_SAT_TILE_URL
    url = tpl.format(s=s, x=x, y=y, z=z)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
        cache_file.write_bytes(data)
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None


def _sat_label_zoomed(zl: int, z: int, x: int, y: int):
    """取与 (z, x, y) 同一地理范围、缩放级别为 zl 的注记层，缩放到 256×256。

    zl < z（文字图例调大）：取低级别注记瓦片里对应的一小块放大；
    zl > z（文字图例调小）：拼 2^k×2^k 块更细的注记瓦片再缩小。
    取不到（级别差过大 / 下载失败）时回退 z 级注记。
    """
    if zl == z:
        return _fetch_tile(z, x, y, 7)
    k = z - zl
    if k > 3 or k < -2:
        return _fetch_tile(z, x, y, 7)
    if k > 0:
        n = 1 << k
        lx, ly = x >> k, y >> k
        src = _fetch_tile(zl, lx, ly, 7)
        if src is None:
            return None
        s = 256.0 / n
        ox, oy = (x - (lx << k)) * s, (y - (ly << k)) * s
        part = src.crop((int(round(ox)), int(round(oy)),
                         int(round(ox + s)), int(round(oy + s))))
        return part.resize((256, 256), Image.LANCZOS)
    m = 1 << (-k)
    big = Image.new("RGBA", (256 * m, 256 * m), (0, 0, 0, 0))
    got = False
    for i in range(m):
        for j in range(m):
            t = _fetch_tile(zl, x * m + i, y * m + j, 7)
            if t is not None:
                big.paste(t, (i * 256, j * 256))
                got = True
    return big.resize((256, 256), Image.LANCZOS) if got else None

KML_NS = {"kml": "http://www.opengis.net/kml/2.2",
          "gx": "http://www.google.com/kml/ext/2.2"}


def _haversine(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    R = 6_371_000.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


# ─────────────────────── 数据计算 ───────────────────────

def parse_kml(kml_path: Path) -> tuple[List[Point], dict]:
    tree = ET.parse(kml_path)
    root = tree.getroot()
    raw = []
    for elem in root.findall(".//gx:coord", KML_NS):
        parts = elem.text.strip().split()
        if len(parts) >= 3:
            raw.append((float(parts[0]), float(parts[1]), float(parts[2])))
    meta = {}
    for data in root.findall(".//kml:ExtendedData/kml:Data", KML_NS):
        name = data.get("name")
        val_elem = data.find("kml:value", KML_NS)
        if name and val_elem is not None and val_elem.text:
            meta[name] = val_elem.text.strip()

    n = len(raw)
    # ── 逐点瞬时速度：GxTrackExtendedData 第一列（m/s，与 coord 一一对应）──
    # 两步路导出格式 "speed,0.0;speed,0.0;..."；第二列预留（心率/步频位，实测全 0）
    speeds: List[float] = []
    ext_raw = meta.pop("GxTrackExtendedData", "")
    if ext_raw:
        for item in ext_raw.split(";"):
            item = item.strip()
            if not item:
                continue
            try:
                speeds.append(max(0.0, float(item.split(",")[0])))
            except (ValueError, IndexError):
                speeds.append(0.0)
    if len(speeds) < n:
        speeds += [0.0] * (n - len(speeds))
    elif len(speeds) > n:
        speeds = speeds[:n]
    # ── 时间：优先用 <gx:Track> 下的 <when> 时间戳 ──
    # 两步路 KML 中 <when> 与 <gx:coord> 一一对应，
    # 总运动时长 = 最后一个 when - 第一个 when（含暂停，与两步路 UI 一致）
    whens = root.findall(".//gx:Track/kml:when", KML_NS)
    rel_times = None
    if len(whens) >= n:
        try:
            ts = [datetime.strptime(w.text.strip(), "%Y-%m-%dT%H:%M:%SZ")
                  for w in whens[:n]]
            t0 = ts[0]
            rel_times = [(t - t0).total_seconds() for t in ts]
        except (ValueError, TypeError):
            rel_times = None

    if rel_times is None:
        # 回退：用 Distance / SportAvgSpeed 反推
        dist_meta = float(meta.get("Distance", 0) or meta.get("Mileage", 0))
        avg_speed = float(meta.get("SportAvgSpeed", 0))
        if dist_meta > 0 and avg_speed > 0.1:
            total_active_s = dist_meta / avg_speed
        else:
            begin_ms = int(meta.get("BeginTime", 0))
            end_ms = int(meta.get("EndTime", 0))
            pause_s = float(meta.get("PauseTime", 0)) / 1000.0
            total_active_s = max(0, (end_ms - begin_ms) / 1000.0 - pause_s)
        rel_times = list(np.linspace(0, total_active_s, n)) if n > 1 else [0.0]

    # ── 时长口径 ──
    # 2026-11-12 用户要求：不再区分暂停，运动耗时与总耗时都按整条时间轴计
    #   PauseTime 不再从运动耗时中扣除（停留时段照样计入运动耗时）
    #   total_active_s = total_wall_s = 墙钟(EndTime-BeginTime)，缺墙钟时退回 when 跨度
    #   <when> = 墙钟轴，用于驱动轨迹节奏（标记停顿时真实停住）
    begin_ms = int(meta.get("BeginTime", 0))
    end_ms = int(meta.get("EndTime", 0))
    pause_s = 0.0
    wall_s = max(0.0, (end_ms - begin_ms) / 1000.0) if begin_ms and end_ms else 0.0
    when_span = rel_times[-1] if rel_times else 0.0
    total_wall_s = wall_s if wall_s > 0 else when_span
    total_active_s = total_wall_s

    # when 时间戳保留真实停顿节奏（标记在停顿时段真实地停在原地）
    points = [(lon, lat, elev, float(t)) for (lon, lat, elev), t in zip(raw, rel_times)]
    extra = {
        "begin_ms": begin_ms,
        "end_ms": end_ms,
        "pause_s": pause_s,
        "total_active_s": total_active_s,
        "total_wall_s": total_wall_s,
        "when_span_s": when_span,
        "distance_m": float(meta.get("Distance", 0)),
        "elev_gain_m": float(meta.get("ElevationGain", 0)),
        "elev_loss_m": float(meta.get("ElevationLoss", 0)),
        "name": meta.get("Name", ""),
        "sport": meta.get("SportTypeName", ""),
        "speeds": speeds,
    }
    return points, extra


def smooth_elevation(points: List[Point], window: int = 7) -> List[Point]:
    if window < 2 or len(points) < window:
        return points
    elevs = np.array([p[2] for p in points])
    # 边界按首尾值延拓后再做 valid 卷积：mode="same" 会在首尾按零补齐，
    # 使开头海拔被压到真实值的 1/7 左右，进而让视频起始坡度严重失真。
    left = (window - 1) // 2
    right = window - 1 - left
    padded = np.pad(elevs, (left, right), mode="edge")
    kernel = np.ones(window) / window
    smoothed = np.convolve(padded, kernel, mode="valid")
    return [(lon, lat, float(smoothed[i]), t) for i, (lon, lat, _, t) in enumerate(points)]


def compute_cumulative_ascent(points: List[Point]) -> List[float]:
    cum = [0.0]
    for i in range(1, len(points)):
        cum.append(cum[-1] + max(points[i][2] - points[i - 1][2], 0.0))
    return cum


def compute_cumulative_distance(points: List[Point]) -> List[float]:
    cum = [0.0]
    for i in range(1, len(points)):
        lon1, lat1, _, _ = points[i - 1]
        lon2, lat2, _, _ = points[i]
        cum.append(cum[-1] + _haversine(lon1, lat1, lon2, lat2))
    return cum


def find_current_idx(cum_time: List[float], target: float) -> int:
    lo, hi = 0, len(cum_time) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if cum_time[mid] <= target:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _find_idx_float(cum_time: List[float], target: float) -> float:
    """线性插值版的 find_current_idx：返回 lo 与 lo+1 之间的浮点 idx。

    用于地图导航面板中心点平滑滑动——地图中心是连续的墨卡托像素坐标，
    不像轨迹标记必须落在离散点上。整数版跳帧造成地图「一卡一卡」。
    """
    i = find_current_idx(cum_time, target)
    n = len(cum_time)
    if i >= n - 1:
        return float(i)
    t0, t1 = cum_time[i], cum_time[i + 1]
    if t1 <= t0:
        return float(i)
    return i + (target - t0) / (t1 - t0)


def interp_at(seq, idx_f: float):
    """浮点索引线性插值（数据面板/进度环数值逐帧平滑用）。

    两步路采样点常间隔数秒，按整数索引取值时 10fps 视频里数字会冻结
    几十帧再整点跳变；按浮点索引插值后每帧连续变化。
    None 值（如停顿点配速）向有效邻居退化；两端都无效时保持 None。
    """
    n = len(seq)
    if n == 0:
        return 0.0
    jf = max(0.0, min(n - 1, float(idx_f)))
    j = int(jf)
    if j >= n - 1:
        return seq[-1]
    f = jf - j
    a, b = seq[j], seq[j + 1]
    if a is None:
        return b
    if b is None:
        return a
    return a + (b - a) * f


# ─────────────────────── 坡度 / 配速 ───────────────────────

SLOPE_LIMIT_PCT = 60.0        # 坡度物理合理裁剪区间（±60%，覆盖野路台阶）
SLOPE_MIN_DIST_M = 5.0        # 窗口水平距离小于该值不计算坡度（防 GPS 噪声）
PACE_MIN_SPEED = 0.3          # m/s，低于此视为停顿/无效（约 18 分钟/公里）


def compute_slope_pct(points: List[Point], elevations: List[float],
                      half: int = 3) -> List[float]:
    """逐点坡度（百分比，单位 %）：对称窗口内 海拔差 ÷ 水平距离 × 100。

    - 使用平滑后的海拔，窗口 ±half 个点（徒步采样 1~6s → 跨度约 20~40m）
    - 距离 < 5m 时置 0（防除零与静止噪声）
    - 裁剪到 ±60%（保留负坡 = 下坡）
    """
    n = len(points)
    out = [0.0] * n
    for i in range(n):
        a = max(0, i - half)
        b = min(n - 1, i + half)
        dh = elevations[b] - elevations[a]
        dist = _haversine(points[a][0], points[a][1],
                          points[b][0], points[b][1])
        if dist < SLOPE_MIN_DIST_M:
            out[i] = 0.0
        else:
            out[i] = max(-SLOPE_LIMIT_PCT,
                         min(SLOPE_LIMIT_PCT, dh / dist * 100.0))
    return out


def compute_slope_mask(points: List[Point], half: int = 3) -> List[bool]:
    """逐点坡度是否有效：窗口水平距离 < 5m（静止）时坡度无意义，记为 False。"""
    n = len(points)
    out = [False] * n
    for i in range(n):
        a = max(0, i - half)
        b = min(n - 1, i + half)
        out[i] = _haversine(points[a][0], points[a][1],
                            points[b][0], points[b][1]) >= SLOPE_MIN_DIST_M
    return out


def compute_pace_s_per_km(points: List[Point], speeds: List[float],
                          half: int = 2) -> List[float | None]:
    """逐点配速（秒/公里）。

    优先用 KML 自带瞬时速度（窗口内有效速度取均值，天然平滑）；
    无速度数据时回退为「窗口水平距离 / 窗口真实时间差」。
    速度 < 0.3 m/s（停顿）→ None（面板显示 --'--）。
    """
    n = len(points)
    out: List[float | None] = [None] * n
    have_speeds = any(v > PACE_MIN_SPEED for v in speeds)
    for i in range(n):
        a = max(0, i - half)
        b = min(n - 1, i + half)
        v = 0.0
        if have_speeds:
            vals = [speeds[j] for j in range(a, b + 1)
                    if speeds[j] > PACE_MIN_SPEED]
            if vals:
                v = sum(vals) / len(vals)
        if v <= PACE_MIN_SPEED:
            # 回退：窗口距离 / 窗口时间（跳过 dt<=0）
            dt = points[b][3] - points[a][3]
            if dt > 0:
                dist = _haversine(points[a][0], points[a][1],
                                  points[b][0], points[b][1])
                v = dist / dt if dist >= SLOPE_MIN_DIST_M else 0.0
        out[i] = 1000.0 / v if v > PACE_MIN_SPEED else None
    return out


def format_pace(sec_per_km: float | None) -> str:
    """配速格式 m'ss"/km；停顿/无效 → --'--"/km。"""
    if sec_per_km is None or sec_per_km <= 0:
        return "--'--\"/km"
    s = int(round(sec_per_km))
    return f"{s // 60}'{s % 60:02d}\"/km"


# ─────────────── 心率模型（速度 + 坡度 → 模拟心率） ───────────────
# 徒步能耗近似（ACSM）+ 一阶惯性 + 9 点滑动均值，最终裁剪到 96% HRmax。
# 心电卡只显示心率波形/数值，不显示速度与坡度；但心率完全由二者推导。

def _pct_alpha(pct: float) -> int:
    """百分比不透明度（0..100）→ 0..255 alpha。"""
    return max(0, min(255, int(round(float(pct) * 255.0 / 100.0))))


HR_ZONE_COLORS = ((76, 141, 255), (53, 196, 107), (255, 201, 60),
                  (255, 138, 43), (255, 71, 87))
HR_ZONE_NAMES = ("Z1 热身", "Z2 有氧", "Z3 耐力", "Z4 阈值", "Z5 无氧")
HR_ZONE_THRESHOLDS = (0.60, 0.70, 0.80, 0.90)   # 占 HRmax 比例
HR_WAVE_WINDOW_S = 4.0        # 心电波形窗口长度（秒）
HR_INERTIA_TAU_UP = 40.0      # 心率上升时间常数（秒）
HR_INERTIA_TAU_DOWN = 100.0   # 心率下降时间常数（秒）


def hr_max_of(age: float) -> float:
    """最大心率估算（Tanaka 公式）：208 - 0.7 × 年龄。"""
    return max(120.0, 208.0 - 0.7 * float(age))


def compute_speed_mps(points: List[Point], speeds: List[float],
                      half: int = 3) -> List[float]:
    """逐点运动速度（m/s）：优先 KML 瞬时速度窗口均值，无效时回退距离/时间。"""
    n = len(points)
    out = [0.0] * n
    have_speeds = any(v > PACE_MIN_SPEED for v in speeds)
    for i in range(n):
        a = max(0, i - half)
        b = min(n - 1, i + half)
        v = 0.0
        if have_speeds:
            vals = [speeds[j] for j in range(a, b + 1)
                    if speeds[j] > PACE_MIN_SPEED]
            if vals:
                v = sum(vals) / len(vals)
        if v <= PACE_MIN_SPEED:
            dt = points[b][3] - points[a][3]
            if dt > 0:
                dist = _haversine(points[a][0], points[a][1],
                                  points[b][0], points[b][1])
                v = dist / dt if dist >= SLOPE_MIN_DIST_M else 0.0
        out[i] = v
    return out


def hr_zone_index(hr: float, hr_max: float) -> int:
    """心率所在区间（0=Z1 … 4=Z5），阈值 60/70/80/90% HRmax。"""
    r = float(hr) / float(hr_max) if hr_max > 0 else 0.0
    for i, th in enumerate(HR_ZONE_THRESHOLDS):
        if r < th:
            return i
    return 4


def _ecg_g(u: float, c: float, w: float, a: float) -> float:
    t = (u - c) / w
    return a * math.exp(-t * t)


def ecg_wave(u: float) -> float:
    """归一化心电波形（u = 心跳相位 mod 1）：P 波 + QRS 主峰 + T 波。"""
    u = float(u) % 1.0
    return (_ecg_g(u, 0.20, 0.045, -0.10) + _ecg_g(u, 0.325, 0.016, -0.30)
            + _ecg_g(u, 0.355, 0.017, 0.95) + _ecg_g(u, 0.385, 0.016, -0.28)
            + _ecg_g(u, 0.66, 0.07, 0.16))


def compute_heart_rate(points: List[Point], speeds: List[float],
                       slopes: List[float], elevations: List[float] | None = None,
                       age: float = 35.0, rest: float = 62.0,
                       vo2max: float = 42.0, tau_up: float = HR_INERTIA_TAU_UP,
                       tau_down: float = HR_INERTIA_TAU_DOWN,
                       alt_k: float = 0.0,
                       start_bpm: float = 70.0, warmup_s: float = 60.0):
    """速度 + 坡度 → 模拟心率序列。

    返回 (hr_bpm, cum_beats, hr_max)：
    - hr_bpm      逐点心率（bpm），已做一阶惯性与 9 点滑动均值
    - cum_beats   逐点累计心跳拍数（相位确定性，逐帧独立渲染可直接读取）
    - hr_max      最大心率（bpm）

    公式口径：
      S = 速度(m/min)；G = clamp(坡度%/100, -0.15, 0.35)
      VO₂ = 3.5 + 0.1S + 1.8S·G（下坡坡度项 ×0.6）
      %VO₂R = clamp((VO₂-3.5)/(VO₂max-3.5), 0, 1) ^ 0.85
      HR_ss = rest + %VO₂R × (HRmax - rest)
      HR_i = HR_{i-1} + (HR_ss - HR_{i-1})(1 - e^(-Δt/τ))，τ 上升/下降分开
      可选海拔项：HR_ss × (1 + alt_k × max(0, 海拔-1500)/1000)
      起步 warmup_s 秒内固定在 start_bpm 保持平稳，之后才按惯性响应速度/坡度
    """
    n = len(points)
    hrmax = hr_max_of(age)
    if n == 0:
        return [], [], hrmax
    v = compute_speed_mps(points, speeds)
    hr = [0.0] * n
    warm = max(0.0, float(warmup_s))
    hold = max(rest * 0.9, min(0.96 * hrmax, float(start_bpm)))
    cur = float(rest)
    for i in range(n):
        s_m_min = v[i] * 60.0
        grade = max(-0.15, min(0.35, slopes[i] / 100.0))
        vo2 = 3.5 + 0.1 * s_m_min + 1.8 * s_m_min * grade * (0.6 if grade < 0 else 1.0)
        frac = max(0.0, min(1.0, (vo2 - 3.5) / max(1e-6, vo2max - 3.5))) ** 0.85
        target = rest + frac * (hrmax - rest)
        if alt_k > 0 and elevations:
            target *= 1.0 + float(alt_k) * max(0.0, elevations[i] - 1500.0) / 1000.0
        if points[i][3] < warm:
            cur = hold            # 起步阶段心率保持平稳
        elif i == 0:
            cur = target          # 无起步平稳时沿用起手即稳态
        else:
            # 跨过起步边界的那一段只从边界开始积分，避免起步平稳被长期「吃掉」
            prev_t = points[i - 1][3]
            start_t = max(prev_t, warm)
            dt = max(0.0, points[i][3] - start_t)
            tau = tau_up if target > cur else tau_down
            cur += (target - cur) * (1.0 - math.exp(-dt / max(1.0, tau)))
        hr[i] = min(0.96 * hrmax, max(rest * 0.9, cur))

    # 9 点滑动均值：抹平逐点抖动，观感接近真实心率带
    if n >= 9:
        half = 4
        hr = [sum(hr[max(0, i - half):min(n, i + half + 1)])
              / (min(n, i + half + 1) - max(0, i - half)) for i in range(n)]
    # 起步平稳段不受滑动均值影响（点数稀时均值会把后面的高值带进来）
    if warm > 0:
        for i in range(n):
            if points[i][3] < warm:
                hr[i] = hold

    beats = [0.0] * n
    for i in range(1, n):
        dt = max(0.0, points[i][3] - points[i - 1][3])
        beats[i] = beats[i - 1] + hr[i - 1] * dt / 60.0
    return hr, beats, hrmax


# ─────────────── 坡度仪配色 / 布局（渲染端与 GUI 预览共用，保证 WYSIWYG） ───────────────

GAUGE_COLD_DEFAULT = (70, 130, 255)   # 冷端（陡下坡，蓝）
GAUGE_WARM_DEFAULT = (235, 70, 70)    # 暖端（陡上坡，红）
GAUGE_CYAN = (60, 200, 220)
GAUGE_GREEN = (50, 190, 110)
GAUGE_ORANGE = (255, 170, 40)
# 5 档色阶分界（%）：≤-25 冷端 / -25~-10 青 / -10~+10 绿 / +10~+25 橙 / ≥+25 暖端
# （分界值已内联在 gauge_value_color 中，仅保留注释说明）


def gauge_band_colors(cold, warm) -> List[tuple]:
    """5 档色阶颜色（冷端与暖端由用户配色，其余固定）。"""
    return [tuple(cold), GAUGE_CYAN, GAUGE_GREEN, GAUGE_ORANGE, tuple(warm)]


def gauge_value_color(pct: float, cold, warm) -> tuple:
    """数值文字颜色：跨 5 档的连续线性插值（档位切换时颜色平滑过渡，无突跳）。"""
    c0, c1, c2, c3, c4 = gauge_band_colors(cold, warm)
    stops = [(-SLOPE_LIMIT_PCT, c0), (-25.0, c1), (-10.0, c2),
             (10.0, c2), (25.0, c3), (SLOPE_LIMIT_PCT, c4)]
    p = max(-SLOPE_LIMIT_PCT, min(SLOPE_LIMIT_PCT, float(pct)))
    for i in range(len(stops) - 1):
        x0, a = stops[i]
        x1, b = stops[i + 1]
        if p <= x1:
            t = 0.0 if x1 <= x0 else (p - x0) / (x1 - x0)
            t = max(0.0, min(1.0, t))
            return tuple(int(round(a[k] + (b[k] - a[k]) * t)) for k in range(3))
    return c4


def gauge_format_pct(pct: float) -> str:
    """百分比文本：整数带符号（+23% / -8% / 0%）。"""
    v = int(round(pct))
    return "0%" if v == 0 else f"{v:+d}%"


def _fit_font_size(measure, base_size: int, max_w: float) -> int:
    """按可用宽度等比收缩字号（防文字越界；渲染端与 GUI 预览共用同一规则）。

    measure(font_px) → 该字号下的文本宽度。文字宽度与字号近似线性，
    故一次测量后按比例收缩即可，无需逐级试探。
    """
    base_size = max(8, int(base_size))
    w = measure(base_size)
    if w <= max_w or w <= 0:
        return base_size
    return max(8, int(base_size * max_w / w))


GAUGE_LABEL_RATIO = 0.80   # 「坡度」标签字号 = 标签字号 × 该比例（渲染端与 GUI 共用）


def gauge_gradient_stops(cold, warm) -> List[Tuple[float, tuple]]:
    """横向渐变锚点（0=冷端左 → 1=暖端右），渲染端逐列取色与 GUI QLinearGradient
    共用同一组锚点，保证两端渐变一致。"""
    return [(0.0, tuple(cold)), (0.2917, GAUGE_CYAN), (0.4167, GAUGE_GREEN),
            (0.5833, GAUGE_GREEN), (0.7083, GAUGE_ORANGE), (1.0, tuple(warm))]


def gauge_footprint(style: str, size: float) -> Tuple[float, float]:
    """坡度仪占位尺寸 (w, h)（渲染端与 GUI 预览共用同一规则）。"""
    if style == "card":
        return (1.2571 * size, 0.6286 * size)   # HUD 卡片：横宽竖矮
    if style == "profile":
        return (1.6 * size, 1.0 * size)          # 坡度剖面卡：与海拔计同宽高比
    return (size, size)                          # 半圆弧仪表：正方形


def gauge_arc_layout(size: float) -> dict:
    """方案B 半圆弧仪表布局（全部为 size 的比例值；渲染端与 GUI 预览共用）。"""
    return {
        "cx": 0.5 * size,          # 圆心 x
        "cy": 0.60 * size,         # 圆心 y
        "R": 0.3357 * size,        # 弧半径
        "W": 0.10 * size,          # 弧带厚度
        "value_cy": 0.750 * size,  # 数值行中心 y（半圆弧内部空白区，上宽下窄）
        "label_cy": 0.876 * size,  # 「坡度」标签中心 y（数值下方，仍在弧内）
        "glow_r": 0.0714 * size,   # 弧端光点晕圈半径
        "dot_r": 0.0371 * size,    # 弧端白色圆点半径
    }


def gauge_card_layout(size: float) -> dict:
    """方案D HUD 深色卡片布局（footprint = 1.2571s × 0.6286s，共用）。"""
    return {
        "w": 1.2571 * size,        # 卡片宽
        "h": 0.6286 * size,        # 卡片高
        "rx": 0.1286 * size,       # 圆角半径
        "pad": 0.1286 * size,      # 内边距
        "label_cy": 0.2357 * size, # 「坡度」标签中心 y
        "value_cy": 0.25 * size,   # 数值行中心 y
        "strip_cy": 0.4143 * size, # 渐变指示条中心 y
        "strip_h": 0.05 * size,    # 渐变指示条厚度
        "halo_r": 0.0443 * size,   # 游标深色晕圈半径
        "dot_r": 0.03 * size,      # 游标白色圆点半径
    }


def gauge_profile_layout(size: float) -> dict:
    """方案A 坡度剖面卡布局（footprint = 1.6s × 1.0s，与海拔一览图同宽高比，
    渲染端与 GUI 预览共用）。size = 卡片高度基准。"""
    return {
        "w": 1.6 * size,           # 卡片宽
        "h": 1.0 * size,           # 卡片高
        "rx": 0.0909 * size,       # 圆角半径（海拔计同款 10/110）
        "pad_x": 0.109 * size,     # 内边距 x
        "value_y": 0.055 * size,   # 左上数值顶部 y
        "label_cy": 0.20 * size,   # 右上「坡度」标签中心 y
        "plot_y0": 0.40 * size,    # 剖面区顶
        "plot_y1": 0.80 * size,    # 剖面区底
        "plot_x0": 0.109 * size,   # 剖面区左
        "plot_x1": 1.491 * size,   # 剖面区右（w - pad_x）
        "dot_r": 0.041 * size,     # 当前位置圆点半径
    }


# ─────────────── 进度环（当前里程 / 全程里程）布局与配色（渲染端与 GUI 预览共用） ───────────────

RING_PROGRESS_DEFAULT = (255, 200, 60)   # 进度弧默认暖黄（与海拔一览图进度同色）
RING_TRACK = (255, 255, 255, 46)         # 轨道整圆：白 18%
RING_CAPSULE_BG = (0, 0, 0, 115)         # 胶囊底：半透明黑（与关键节点标签一致）


def ring_footprint(style: str, size: float) -> Tuple[float, float]:
    """进度环占位尺寸 (w, h)（渲染端与 GUI 预览共用同一规则）。"""
    if style == "capsule":
        return (1.92 * size, 0.60 * size)   # 紧凑胶囊：横宽竖矮
    return (size, size)                      # 经典满环：正方形


def ring_circle_layout(size: float) -> dict:
    """经典满环布局（全部为 size 的比例值；渲染端与 GUI 预览共用）。"""
    return {
        "cx": 0.5 * size,
        "cy": 0.5 * size,
        "R": 0.36 * size,          # 环半径
        "W": 0.07 * size,          # 环带厚度
        "num_size": 0.20 * size,   # 当前里程字号
        "unit_ratio": 0.5,         # 「km」字号 = 当前里程字号 × 该比例
        "total_size": 0.095 * size,  # 全程行字号
        "num_dy": -0.06 * size,    # 当前里程中心相对圆心的偏移（上移）
        "total_dy": 0.21 * size,   # 全程行中心相对圆心的下移
    }


def ring_capsule_layout(size: float) -> dict:
    """紧凑胶囊布局（footprint = 1.92s × 0.60s，渲染端与 GUI 预览共用）。"""
    w, h = 1.92 * size, 0.60 * size
    return {
        "w": w, "h": h,
        "ring_cx": 0.18 * w,       # 小环圆心 x
        "ring_cy": 0.5 * h,
        "R": 0.32 * h,             # 小环半径
        "W": 0.085 * h,            # 小环带厚度
        "pct_size": 0.15 * h,      # 环心百分比字号
        "num_size": 0.38 * h,      # 当前里程字号
        "total_size": 0.19 * h,    # 「/ 23.4 km」字号
        "num_x": 0.34 * w,         # 当前里程左缘 x
    }


# ─────────────── 海拔一览图配色 / 布局（渲染端与 GUI 预览共用，保证 WYSIWYG） ───────────────

ELEV_BG = (14, 18, 26, 150)            # 面板半透明深色底
ELEV_BORDER = (255, 255, 255, 42)      # 细边框
ELEV_GRID = (255, 255, 255, 28)        # 水平参考线
ELEV_LINE = (255, 255, 255, 235)       # 全路线海拔曲线（白）
ELEV_PROGRESS = (255, 205, 80, 255)    # 已行进度（暖黄）
ELEV_AREA_TOP = (255, 176, 70)         # 山形面积渐变：高处暖色
ELEV_AREA_BOTTOM = (88, 66, 178)       # 山形面积渐变：低处紫蓝


def elev_profile_layout(w: float, h: float) -> dict:
    """海拔一览图布局（按面板宽高取比例；渲染端与 GUI 共用同一套常量）。"""
    k = max(0.45, min(w / 360.0, h / 190.0))
    return {
        "k": k,
        "radius": 12 * k,
        "pad_x": 14 * k,
        "title_y": 10 * k,
        "title_size": 15 * k,
        "stat_size": 11 * k,
        "axis_size": 10 * k,
        "value_size": 12 * k,
        "x0": 0.115 * w,          # 绘图区左界（左侧留出海拔刻度）
        "x1": 0.95 * w,           # 绘图区右界
        "y0": 0.22 * h,           # 绘图区上界（最高海拔）
        "y1": 0.82 * h,           # 绘图区下界（最低海拔）
        "marker_r": 5 * k,
        "line_w": max(1.0, 2.0 * k),
        "progress_w": max(1.0, 2.5 * k),
    }


def elev_profile_range(elevs: List[float]) -> Tuple[float, float, float, float]:
    """海拔序列 → (最低, 最高, 映射下界, 映射上界)，上下各留 10% 余量。"""
    lo = min(elevs)
    hi = max(elevs)
    span = max(1e-6, hi - lo)
    return lo, hi, lo - 0.10 * span, hi + 0.10 * span


# ─────────────────────── 坐标投影 ───────────────────────

def compute_projection(points: List[Point], width: int, height: int,
                       margin: int = 80):
    """返回 project(lon, lat) -> (x, y) 投影函数（含轨迹包围盒 + 边距计算）。"""
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    lon_min, lon_max = min(lons), max(lons)
    lat_min, lat_max = min(lats), max(lats)
    if lon_max == lon_min:
        lon_max += 1e-6
    if lat_max == lat_min:
        lat_max += 1e-6
    cw = width - 2 * margin
    ch = height - 2 * margin
    span_lon = lon_max - lon_min
    span_lat = lat_max - lat_min
    aspect_data = span_lon / span_lat if span_lat else 1.0
    aspect_canvas = cw / ch
    if aspect_data > aspect_canvas:
        px_scale = cw / span_lon
        py_scale = cw / span_lon
    else:
        px_scale = ch / span_lat
        py_scale = ch / span_lat
    drawn_w = span_lon * px_scale
    drawn_h = span_lat * py_scale
    offset_x = margin + (cw - drawn_w) / 2
    offset_y = margin + (ch - drawn_h) / 2

    def project(lon: float, lat: float) -> Tuple[float, float]:
        return (offset_x + (lon - lon_min) * px_scale,
                offset_y + (lat_max - lat) * py_scale)

    def inverse(x: float, y: float) -> Tuple[float, float]:
        """scene 像素 → WGS 经纬度（project 的反函数）。"""
        return ((x - offset_x) / px_scale + lon_min,
                lat_max - (y - offset_y) / py_scale)

    project.inverse = inverse   # 挂在闭包上，需要反投影的调用方可用
    return project


def project_points(points: List[Point], width: int, height: int,
                   margin: int = 80) -> List[Tuple[float, float]]:
    """经纬度 → 画布像素（浮点坐标）。"""
    project = compute_projection(points, width, height, margin)
    return [project(p[0], p[1]) for p in points]


# ─────────────────────── 格式化 ───────────────────────

def format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    cands = (["C:/Windows/Fonts/msyhbd.ttc",       # 雅黑 Bold
              "C:/Windows/Fonts/simhei.ttf"]
             if bold else
             ["C:/Windows/Fonts/msyh.ttc",
              "C:/Windows/Fonts/simhei.ttf",
              "C:/Windows/Fonts/simsun.ttc"])
    for p in cands:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


# ── 地图「驴头」位置标记素材 ──
DONKEY_AVATAR_PATH = Path(__file__).with_name("donkey_hiking_avatar_transparent.png")
_donkey_avatar_cache: dict = {}
_donkey_size_cache: dict = {}


def _load_donkey_avatar():
    """读取驴头素材（透明底，裁掉四周空白后缓存）。缺失时返回 None。"""
    if "img" in _donkey_avatar_cache:
        return _donkey_avatar_cache["img"]
    icon = None
    if DONKEY_AVATAR_PATH.exists():
        try:
            icon = Image.open(DONKEY_AVATAR_PATH).convert("RGBA")
            bbox = icon.getbbox()
            if bbox:
                icon = icon.crop(bbox)
        except OSError:
            icon = None
    _donkey_avatar_cache["img"] = icon
    return icon


def _donkey_marker(height: int):
    """按目标高度取缩放好的驴头贴图（按尺寸缓存，避免逐帧缩放原图）。"""
    icon = _load_donkey_avatar()
    if icon is None or height <= 0:
        return None
    w = max(1, int(round(icon.width * height / icon.height)))
    key = (w, int(height))
    got = _donkey_size_cache.get(key)
    if got is None:
        got = icon.resize(key, Image.LANCZOS)
        if len(_donkey_size_cache) > 64:
            _donkey_size_cache.clear()
        _donkey_size_cache[key] = got
    return got


# ─────────────────────── Renderer ───────────────────────

class Renderer:
    """持有所有轨迹数据 + 用户编辑过的布局，负责输出单帧和整个视频。"""

    def __init__(self, kml_path: Path, width: int = 1920, height: int = 1080):
        self.width = width
        self.height = height
        # 投影边距：超采样渲染时按倍率一起放大，保证排版比例不变
        self.proj_margin = 80
        self.render_scale = 1      # 输出倍率：1=原始尺寸；>1 超采样（像素数×N²，文字/线条更清晰）
        self._ss = 1               # 当前渲染的实时超采样因子（仅渲染期间由 render_video 设置）

        points, meta = parse_kml(kml_path)
        self.points = points
        self.meta = meta
        self.points_smoothed = smooth_elevation(points, 15)

        # 累计爬升：脚本计算逐点进度，最终值对齐到 KML 元数据 ElevationGain
        raw_ascent = compute_cumulative_ascent(self.points_smoothed)
        meta_ascent = float(meta.get("elev_gain_m", 0))
        if raw_ascent[-1] > 0 and meta_ascent > 0:
            scale = meta_ascent / raw_ascent[-1]
            self.cum_ascent = [v * scale for v in raw_ascent]
        else:
            self.cum_ascent = raw_ascent

        # 累计里程：脚本计算逐点进度，最终值对齐到 KML 元数据 Distance
        raw_dist = compute_cumulative_distance(points)
        meta_dist = float(meta.get("distance_m", 0))
        if raw_dist[-1] > 0 and meta_dist > 0:
            scale = meta_dist / raw_dist[-1]
            self.cum_dist = [v * scale for v in raw_dist]
        else:
            self.cum_dist = raw_dist

        # 海拔一览图：距离归一化横坐标 + 海拔范围（渲染端与 GUI 预览共用，
        # 逐帧只做 O(n) 折线绘制，无需重复计算）
        n_pts = len(points)
        total_dist = self.cum_dist[-1] if self.cum_dist else 0.0
        if total_dist > 0:
            self._elev_frac = [d / total_dist for d in self.cum_dist]
        else:
            self._elev_frac = ([i / (n_pts - 1) for i in range(n_pts)]
                               if n_pts > 1 else [0.0])
        elevs = [p[2] for p in self.points_smoothed]
        self.elev_min = min(elevs)
        self.elev_max = max(elevs)

        # 当前坡度（百分比 %，平滑海拔 + 对称窗口，物理裁剪 ±60%）
        self.slope_pct = compute_slope_pct(
            points, [p[2] for p in self.points_smoothed])
        # 静止段（窗口位移 <5m）坡度无意义：不参与坡度仪均值，避免起点被 0 拉平
        self.slope_mask = compute_slope_mask(points)
        # 当前配速（优先 KML 瞬时速度，停顿点为 None）
        self.pace_s = compute_pace_s_per_km(points, list(meta.get("speeds", [])))

        self.cum_time = [p[3] for p in points]
        # 时长口径（元数据优先，见 parse_kml 注释）：
        #   total_active_s = 运动耗时（墙钟 - PauseTime）
        #   total_wall_s   = 总耗时（墙钟）
        # cum_time(when) 只驱动节奏，动态显示值按比例映射到两个口径
        self.total_active_s = meta["total_active_s"]
        self.total_wall_s = float(meta.get("total_wall_s", 0.0)) or self.total_active_s
        self.pause_s = float(meta.get("pause_s", 0.0))
        self.when_span_s = float(meta.get("when_span_s", 0.0)) or max(self.cum_time[-1], 1e-9)

        # 投影（基于原始画布的默认布局）
        self._project = compute_projection(points, width, height, self.proj_margin)
        self.base_projected = [(self._project(lon, lat))
                               for lon, lat, _, _ in points]

        # 关键节点：用户通过 GUI 填入的 (名称, 经度, 纬度)
        self.key_nodes: List[Tuple[str, float, float]] = []

        # 用户可编辑状态（默认值）
        self.trajectory_offset = (0.0, 0.0)   # 画布坐标的平移
        self.trajectory_scale = 1.0            # 缩放（以中心为锚）
        self.trajectory_center = (width / 2, height / 2)
        self.trajectory_width: int = 16         # 轨迹基础线宽（未走段；已走段 = +1px）
        self.node_font_size: int = 41           # 关键节点名称字号（粗体）
        self.node_radius: float = 8.0           # 关键节点圆点半径（px，随轨迹缩放）
        # 轨迹上的实时位置标记：donkey 驴头（恒正立，最顶层）/ dot 红点光晕
        self.position_style: str = "donkey"
        self.position_size: float = 48.0        # 驴头高度（px，随轨迹缩放）
        self.node_color: Tuple[int, int, int] = (255, 200, 60)  # 标注点颜色（默认黄）
        # 轨迹与起终点颜色（用户可配）
        self.start_color: Tuple[int, int, int] = (100, 240, 120)      # 起点颜色（默认绿）
        self.end_color: Tuple[int, int, int] = (240, 80, 80)          # 终点颜色（默认红）
        self.unvisited_color: Tuple[int, int, int] = (180, 100, 255)  # 未走轨迹颜色（默认紫）
        self.visited_color: Tuple[int, int, int] = (255, 70, 70)      # 已走轨迹颜色（默认红）

        # 数据面板显示项（GUI 可勾选开关；空 = 不画面板）
        self.panel_fields: List[str] = ["当前海拔", "当前坡度", "累计爬升",
                                         "已行里程", "当前配速",
                                         "运动耗时", "总耗时"]

        self.panel_pos = (30.0, 30.0)          # 左上角
        self.panel_scale = 1.0
        # 面板背景（半透明圆角条）：宽度与字号缩放解耦，可独立收窄/拉宽
        self.panel_bg_w: float = 320.0           # 背景条宽度（基准 px，随 panel_scale 等比）
        self.panel_bg_pad: float = 0.0           # 四周外扩边距（基准 px，负值 = 内收）
        self.panel_bg_color: Tuple[int, int, int] = (128, 128, 128)
        self.panel_bg_alpha_pct: float = 45.0    # 不透明度 0-100%（45 ≈ 115/255）

        # 动态坡度仪：随坡度实时变化（可单独拖动/调大小；样式可在半圆弧/HUD卡片间切换）
        self.show_slope_gauge: bool = True
        self.gauge_style: str = "arc"            # "arc" 半圆弧 / "card" HUD卡片 / "profile" 坡度剖面卡
        self.slope_gauge_pos: Tuple[float, float] = (40.0, float(height) - 200.0)
        self.slope_gauge_size: float = 140.0     # 基准尺寸 px（arc=边长，card=基准单位）
        self.gauge_label_size: float = 20.0      # 「坡度」标签字号（px）
        self.gauge_value_size: float = 24.0      # 坡度数值字号（px）
        self.gauge_label_dy: float = 0.0         # 标签垂直偏移（px，正值下移）
        self.gauge_value_dy: float = 0.0         # 数值垂直偏移（px，正值下移）
        self.gauge_edge_top_color: Tuple[int, int, int] = GAUGE_WARM_DEFAULT  # 色阶暖端（上坡）
        self.gauge_edge_bottom_color: Tuple[int, int, int] = GAUGE_COLD_DEFAULT  # 色阶冷端（下坡）
        self.gauge_fill_alpha_pct: float = 85.0  # 色阶条不透明度 0-100%
        self.gauge_brightness_pct: float = 82.0  # 整体亮度 0-100%（100 = 原色）
        self._gauge_series: List[float] = []     # 帧密度自适应平滑后的百分比序列（懒构建）
        self.preview_idx: float = -1.0           # GUI 画布预览索引（-1 = 末点），渲染时不参与

        # 进度环：当前里程 / 全程里程（样式：circle 经典满环 / capsule 紧凑胶囊）
        self.show_progress_ring: bool = True
        self.progress_ring_style: str = "circle"
        self.progress_ring_pos: Tuple[float, float] = (200.0, float(height) - 190.0)
        self.progress_ring_size: float = 140.0   # 基准尺寸 px（满环=边长，胶囊=基准单位）
        self.ring_progress_color: Tuple[int, int, int] = RING_PROGRESS_DEFAULT

        # 地图导航面板：以当前位置为中心的小地图，始终北朝上
        self.show_map = False                    # 是否显示
        self.map_pos = (float(width - 350), 30.0)  # 左上角（默认右上）
        self.map_scale = 1.0
        self.map_size = 300                      # 基础边长（正方形）
        self.map_zoom = 15                       # 缩放级别 (3~18)，决定看到的范围
        self.map_shape = "rect"                  # "rect" 方形 / "circle" 圆形
        # 文字图例大小：在范围不变的前提下，取 z+delta 级瓦片再缩放到面板大小
        # delta=+1 文字更小(更多地名) / 0 标准 / -1 较大 / -2 特大
        self.map_text_delta = 0
        self.map_arrow_size = 14               # 位置箭头基础长度(px，scale=1时)
        # 位置标记样式：arrow 方向箭头（随运动方向转向）/ donkey 驴头（可选扭转）
        self.map_arrow_style = "arrow"
        # 驴头是否跟随运动方向扭转（heading_up 时地图已转，驴头恒正立即可）
        self.map_donkey_twist = True
        # 朝向模式：False=正北朝上（地图不转，箭头指运动方向）；
        #           True=运动方向朝上（地图旋转使行进方向朝屏幕上方，指北针指示真北）
        self.map_heading_up = False
        self.map_show_trajectory = False       # 是否在地图上叠加轨迹折线
        # 轨迹前视距离(米)：0 = 显示完整轨迹；>0 只显示当前位置前方该距离内的轨迹
        self.map_traj_ahead_m = 0.0
        # 底图样式：standard 标准矢量(含地名标注) / satellite 卫星影像(纯地形)
        #           satellite_labels 卫星影像 + 透明注记层(地名叠加)
        self.map_style = "standard"
        # 地图上轨迹样式：classic 紫红(同主画布配色) / contrast 白+红高对比
        self.map_traj_style = "contrast"

        # 海拔一览图：整条路线的海拔剖面 + 随视频位置移动的动态标记
        # 独立面板（可拖拽/缩放），与数据面板、坡度仪互不依赖
        self.show_elev_profile: bool = True
        self.elev_profile_w: float = 360.0
        self.elev_profile_h: float = 190.0
        # 各档文字字号倍率（1.0 = 跟随面板尺寸自动推导的基准值）
        self.elev_title_scale: float = 1.0   # 左上当前海拔数值
        self.elev_stat_scale: float = 1.0    # 右上「最高 xxx m」
        self.elev_axis_scale: float = 1.0    # 左侧海拔刻度 + 底部里程
        self.elev_profile_pos: Tuple[float, float] = (
            float(width - 384), float(height - 214))
        self._elev_cache = None              # 静态底图缓存（bg + 面积 + 曲线 + 刻度）

        # 心率卡：样式 pulse=心跳声呐 / ecg=心电波形；心率由速度 + 坡度模型推导
        self.show_heart_card: bool = True
        self.hr_card_style: str = "pulse"
        self.hr_card_w: float = 300.0
        self.hr_card_h: float = 170.0
        self.hr_card_pos: Tuple[float, float] = (float(width - 354), 350.0)
        self.hr_age: float = 35.0            # 年龄（决定 HRmax）
        self.hr_rest: float = 62.0           # 静息心率
        self.hr_vo2max: float = 42.0         # 最大摄氧量（ml/kg/min）
        self.hr_tau_up: float = HR_INERTIA_TAU_UP      # 心率上升时间常数（秒）
        self.hr_tau_down: float = HR_INERTIA_TAU_DOWN  # 心率下降时间常数（秒）
        self.hr_alt_k: float = 0.0           # 海拔修正系数（0 = 关闭）
        self.hr_start_bpm: float = 70.0      # 起步平稳心率（bpm）
        self.hr_warmup_s: float = 60.0       # 起步平稳时长（秒）
        # 心率卡外观（心跳声呐卡；ECG 样式共用卡底/边框/圆角）
        self.hr_card_bg_color: Tuple[int, int, int] = (14, 18, 26)
        self.hr_card_bg_alpha: float = 87.0          # 卡底不透明度（%）
        self.hr_card_border_color: Tuple[int, int, int] = (255, 255, 255)
        self.hr_card_border_alpha: float = 16.0      # 边框不透明度（%）
        self.hr_card_radius: float = 13.0            # 圆角半径（300×170 基准 px）
        self.hr_pulse_scale: float = 100.0           # 脉冲圈尺寸（%）
        self.hr_pulse_width: float = 1.8             # 脉冲圈线宽（基准 px）
        self.hr_pulse_alpha: float = 63.0            # 脉冲圈峰值不透明度（%）
        self.hr_heart_scale: float = 100.0           # 中心心形大小（%）
        self.hr_label_size: float = 10.0             # 「实时心率」字号（基准 px）
        self.hr_value_size: float = 28.0             # 心率数值字号（基准 px）
        self.hr_unit_size: float = 9.5               # 「bpm」字号（基准 px）
        self.hr_label_color: Tuple[int, int, int] = (147, 160, 180)
        self.hr_bpm: List[float] = []
        self.hr_beats: List[float] = []
        self.hr_max: float = hr_max_of(self.hr_age)
        # 短仪表盘逐秒抖动覆盖值（None = 用模型曲线 + 每秒抖动）
        self.hr_display: float | None = None
        self._hr_jit: List[float] | None = None   # 逐秒抖动序列（种子=运动开始时间）
        self._hr_cache = None                # 静态底图缓存（卡底 + 网格 + 标题 + 区间条）
        self.hr_recompute()

        # 分段视频：None = 未设置（按「时长」生成整段）；否则 (cut_points, durations)
        # cut_points = 轨迹进度分割点列表(0<c<1 升序)，durations = 各段视频秒数
        # 段数 = len(cut_points) + 1，总时长 = sum(durations)
        # cut_points 为空且 durations 只有一段 = 整段（在分段设置里不加分割点）
        self.segments = None

        # 字体
        self.font_big = load_font(24)
        self.font_small = load_font(16)
        self.font_title = load_font(22)

    def set_size(self, width: int, height: int):
        """改变画布尺寸时重新计算投影，保持预览与输出一致。"""
        self.width = width
        self.height = height
        self._project = compute_projection(self.points, width, height, self.proj_margin)
        self.base_projected = [(self._project(lon, lat))
                               for lon, lat, _, _ in self.points]
        # 重新对齐缩放中心到新投影的包围盒中心
        xs = [p[0] for p in self.base_projected]
        ys = [p[1] for p in self.base_projected]
        self.trajectory_center = ((min(xs) + max(xs)) / 2,
                                  (min(ys) + max(ys)) / 2)

    def hr_recompute(self) -> None:
        """按当前速度/坡度与人体参数重算心率序列（换轨迹或改参数后调用）。"""
        self.hr_bpm, self.hr_beats, self.hr_max = compute_heart_rate(
            self.points, list(self.meta.get("speeds", [])), self.slope_pct,
            [p[2] for p in self.points_smoothed],
            age=self.hr_age, rest=self.hr_rest, vo2max=self.hr_vo2max,
            tau_up=self.hr_tau_up, tau_down=self.hr_tau_down,
            alt_k=self.hr_alt_k, start_bpm=self.hr_start_bpm,
            warmup_s=self.hr_warmup_s)

    def _hr_jitter_seq(self) -> List[float]:
        """逐秒心率抖动序列（种子 = 运动开始时间，多进程/多次渲染结果一致）。

        模型在平路匀速时会长时间不变，叠加这层抖动后读数每秒都在动；
        幅度 ±2 bpm、相邻两秒至少差 1 bpm，保证成片里数值不会「定格」。
        """
        seq = getattr(self, "_hr_jit", None)
        if seq is not None:
            return seq
        seed = int(self.meta.get("begin_ms", 0) or 0)
        n = max(3600, int(math.ceil(self.total_wall_s)) + 60)
        rng = random.Random(seed)
        seq, prev = [], 0.0
        for _ in range(n):
            v = rng.uniform(-2.0, 2.0)
            if abs(v - prev) < 1.0:
                v = prev + (1.0 if v >= prev else -1.0)
                if v > 2.0:
                    v = prev - 1.0
                elif v < -2.0:
                    v = prev + 1.0
            seq.append(v)
            prev = v
        self._hr_jit = seq
        return seq

    def hr_display_at(self, t_abs: float) -> float:
        """当前秒的显示心率：模型曲线值 + 每秒抖动（秒内保持不变）。

        先把时间取整到秒再取值，模型插值与抖动都按秒冻结，读数每秒只跳一次；
        按时间（而非点序号）插值，采样点稀疏时观感才与真实时间一致；
        起步平稳段（t_abs < hr_warmup_s）严格保持配置的起步心率、不抖动。
        """
        hr = self.hr_bpm
        if not hr:
            return 0.0
        warm = max(0.0, float(self.hr_warmup_s))
        ct = self.cum_time
        t = float(int(math.floor(max(0.0, float(t_abs)))))   # 按秒冻结，秒内不变
        hold = float(self.hr_start_bpm)
        if warm > 0 and t < warm:
            return hold                 # 起步阶段完全平稳
        n = len(hr)
        idx = _find_idx_float(ct, t)
        i = max(0, min(int(idx), n - 1))
        f = max(0.0, idx - i)
        if i >= n - 1:
            base = float(hr[n - 1])
        elif warm > 0 and ct[i] < warm < ct[i + 1]:
            # 段内跨过起步边界：以 (warm, 起步心率) 作为左端插值
            span = max(1e-6, ct[i + 1] - warm)
            base = hold + (hr[i + 1] - hold) * min(1.0, (t - warm) / span)
        else:
            base = float(hr[i]) + (float(hr[i + 1]) - float(hr[i])) * f
        seq = self._hr_jitter_seq()
        tick = int(math.floor(t))
        return max(40.0, base + seq[tick % len(seq)])

    # ── 多进程 pickle 支持 ──
    # _project 是闭包（不可 pickle）、PIL 字体含 C 指针（不可 pickle）：
    # 快照时置 None，子进程反序列化后用同一输入参数重建（compute_projection 纯函数，毫秒级）。

    def __getstate__(self):
        state = self.__dict__.copy()
        state["_project"] = None
        state["font_big"] = None
        state["font_small"] = None
        state["font_title"] = None
        state["_elev_cache"] = None      # 静态底图缓存不随快照传输，子进程懒构建
        state["_hr_cache"] = None        # 心电卡静态底图同样不入快照
        state["_hr_jit"] = None          # 逐秒抖动序列子进程懒构建
        return state

    def __copy__(self):
        """浅拷贝（只复制属性字典，共享 points/投影闭包等只读数据）。

        GUI 预览绘制时需要临时改写 elev_profile_pos / map_pos / _ss（把面板摆到
        临时图片左上角），若直接改共享实例，渲染线程会读到 (1,1) 把面板偶发画到
        画布左上角。预览端改用本副本改写即可彻底隔离。
        """
        new = self.__class__.__new__(self.__class__)
        new.__dict__.update(self.__dict__)
        return new

    def __setstate__(self, state):
        self.__dict__.update(state)
        # 兼容旧快照：补齐超采样相关属性
        self.proj_margin = getattr(self, "proj_margin", 80)
        self.render_scale = getattr(self, "render_scale", 1)
        self._ss = getattr(self, "_ss", 1)
        # 兼容旧快照：补齐地图底图/轨迹样式属性
        self.map_style = getattr(self, "map_style", "standard")
        self.map_traj_style = getattr(self, "map_traj_style", "contrast")
        # 兼容旧快照：补齐坡度仪样式属性
        self.gauge_style = getattr(self, "gauge_style", "arc")
        self.gauge_label_dy = getattr(self, "gauge_label_dy", 0.0)
        self.gauge_value_dy = getattr(self, "gauge_value_dy", 0.0)
        self.gauge_brightness_pct = getattr(self, "gauge_brightness_pct", 82.0)
        # 兼容旧快照：补齐海拔一览图属性
        self.show_elev_profile = getattr(self, "show_elev_profile", True)
        self.elev_profile_w = getattr(self, "elev_profile_w", 360.0)
        self.elev_profile_h = getattr(self, "elev_profile_h", 190.0)
        for _k in ("elev_title_scale", "elev_stat_scale",
                   "elev_axis_scale"):
            setattr(self, _k, getattr(self, _k, 1.0))
        if not hasattr(self, "elev_profile_pos"):
            self.elev_profile_pos = (float(self.width - 384),
                                     float(self.height - 214))
        self._elev_cache = None
        # 兼容旧快照：补齐关键节点属性
        self.node_radius = getattr(self, "node_radius", 8.0)
        self.position_style = getattr(self, "position_style", "donkey")
        self.position_size = getattr(self, "position_size", 48.0)
        # 兼容旧快照：补齐心率卡属性
        self.show_heart_card = getattr(self, "show_heart_card", True)
        self.hr_card_style = getattr(self, "hr_card_style", "pulse")
        self.hr_card_w = getattr(self, "hr_card_w", 300.0)
        self.hr_card_h = getattr(self, "hr_card_h", 170.0)
        if not hasattr(self, "hr_card_pos"):
            self.hr_card_pos = (float(self.width - 354), 350.0)
        for _k, _d in (("hr_age", 35.0), ("hr_rest", 62.0), ("hr_vo2max", 42.0),
                       ("hr_tau_up", HR_INERTIA_TAU_UP),
                       ("hr_tau_down", HR_INERTIA_TAU_DOWN),
                       ("hr_alt_k", 0.0),
                       ("hr_start_bpm", 70.0), ("hr_warmup_s", 60.0)):
            setattr(self, _k, getattr(self, _k, _d))
        # 兼容旧快照：补齐心率卡外观属性
        for _k, _d in (("hr_card_bg_color", (14, 18, 26)),
                       ("hr_card_bg_alpha", 87.0),
                       ("hr_card_border_color", (255, 255, 255)),
                       ("hr_card_border_alpha", 16.0),
                       ("hr_card_radius", 13.0),
                       ("hr_pulse_scale", 100.0),
                       ("hr_pulse_width", 1.8),
                       ("hr_pulse_alpha", 63.0),
                       ("hr_heart_scale", 100.0),
                       ("hr_label_size", 10.0),
                       ("hr_value_size", 28.0),
                       ("hr_unit_size", 9.5),
                       ("hr_label_color", (147, 160, 180))):
            setattr(self, _k, getattr(self, _k, _d))
        self._hr_cache = None
        if not getattr(self, "hr_bpm", None):
            self.hr_recompute()
        # 兼容旧快照：补齐进度环属性
        self.show_progress_ring = getattr(self, "show_progress_ring", True)
        self.progress_ring_style = getattr(self, "progress_ring_style", "circle")
        self.progress_ring_size = getattr(self, "progress_ring_size", 140.0)
        self.ring_progress_color = getattr(self, "ring_progress_color",
                                           RING_PROGRESS_DEFAULT)
        if not hasattr(self, "progress_ring_pos"):
            self.progress_ring_pos = (200.0, float(self.height) - 190.0)
        self._project = compute_projection(self.points, self.width, self.height,
                                           self.proj_margin)
        self.font_big = load_font(24)
        self.font_small = load_font(16)
        self.font_title = load_font(22)

    # ── 应用用户变换到轨迹 ──

    def get_projected(self) -> List[Tuple[float, float]]:
        cx, cy = self.trajectory_center
        out = []
        for x, y in self.base_projected:
            nx = cx + (x - cx) * self.trajectory_scale + self.trajectory_offset[0]
            ny = cy + (y - cy) * self.trajectory_scale + self.trajectory_offset[1]
            out.append((nx, ny))
        return out

    def get_node_projected(self) -> List[Tuple[str, float, float]]:
        """关键节点（名称 + 画布坐标，已含用户轨迹变换）。"""
        cx, cy = self.trajectory_center
        out = []
        for name, lon, lat in self.key_nodes:
            x, y = self._project(lon, lat)
            nx = cx + (x - cx) * self.trajectory_scale + self.trajectory_offset[0]
            ny = cy + (y - cy) * self.trajectory_scale + self.trajectory_offset[1]
            out.append((name, nx, ny))
        return out

    def get_bounds(self) -> Tuple[float, float, float, float]:
        """当前用户变换下轨迹的包围盒（画布坐标），用于越界检测。"""
        if not self.base_projected:
            return 0.0, 0.0, 0.0, 0.0
        xs = [p[0] for p in self.base_projected]
        ys = [p[1] for p in self.base_projected]
        cx, cy = self.trajectory_center
        s = self.trajectory_scale
        ox, oy = self.trajectory_offset
        x0 = cx + (min(xs) - cx) * s + ox
        x1 = cx + (max(xs) - cx) * s + ox
        y0 = cy + (min(ys) - cy) * s + oy
        y1 = cy + (max(ys) - cy) * s + oy
        return x0, y0, x1, y1

    # ── 渲染单帧 ──

    def render_frame(self, idx: int, hr_time: float | None = None) -> Image.Image:
        """渲染第 idx 个轨迹点对应的帧。

        idx 由 _build_frame_plan 预计算（浮点，用于地图中心平滑）：
        - 均匀模式：按真实墙钟时间节奏分配（标记按真实速度走，停顿点停住）
        - 分段模式：段端点严格命中 cut 物理位置（点索引归一化），
          段内通过 cum_time 真实时间在段范围内插值找 idx，保留真实节奏。

        轨迹切片/标记用 int(idx)（离散点折线，本就该跳）；
        数据面板数值、进度环、坡度仪、地图导航中心均用浮点 idx 插值
        （每帧连续变化，不再整点跳变）。
        """
        n = len(self.points)
        idx_f = max(0.0, min(n - 1, float(idx)))

        img = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        # 1~2c) 轨迹图层（未走/已走折线、起终点、关键节点、当前位置）
        self._draw_track_layer(img, d, idx_f)

        # 3) 数据面板（数值按浮点索引插值 → 帧间连续变化，不再整点跳变）
        ascent = interp_at(self.cum_ascent, idx_f)
        dist_km = interp_at(self.cum_dist, idx_f) / 1000.0
        elapsed = interp_at(self.cum_time, idx_f)
        elev = self._interp_elev(idx_f)
        slope = interp_at(self.slope_pct, idx_f)
        pace = interp_at(self.pace_s, idx_f)
        self._draw_panel(d, ascent, dist_km, elapsed, elev, slope, pace)

        # 3b) 动态坡度仪（独立于数据面板，可单独拖动/调大小）
        self._draw_slope_gauge(img, idx_f)

        # 3c) 进度环（当前里程 / 全程里程，独立于数据面板）
        self._draw_progress_ring(img, idx_f)

        # 4) 地图导航面板（以当前位置为中心，始终北朝上）
        if self.show_map:
            self._draw_map(img, d, idx_f)   # 传浮点 idx：地图中心平滑插值

        # 5) 海拔一览图（整条路线的海拔剖面 + 跟随当前位置的动态标记）
        if getattr(self, "show_elev_profile", False):
            self._draw_elev_profile(img, d, idx_f)

        # 6) 模拟心电卡（心率由速度/坡度推导；卡片内不显示速度与坡度）
        if getattr(self, "show_heart_card", False):
            self._draw_heart_card(img, idx_f, hr_time)

        return img

    def _draw_track_layer(self, img: Image.Image, d: ImageDraw.ImageDraw,
                          idx_f: float) -> None:
        """轨迹图层：未走/已走折线、起终点、关键节点、当前位置标记。

        HUD 叠加层与完整视频共用同一套绘制，保证所见即所得。
        """
        idx = int(max(0.0, idx_f))
        projected = self.get_projected()
        ss = int(getattr(self, "_ss", 1) or 1)

        # 线宽/标记随用户缩放同步（GUI 画笔随 item 缩放，视频需一致才是所见即所得）
        # 轨迹粗细可由用户设置：紫 = trajectory_width，红 = +1px 强调
        ts = max(0.25, self.trajectory_scale)
        w_purple = max(2, int(round(self.trajectory_width * ts * ss)))
        w_red = max(2, int(round((self.trajectory_width + 1) * ts * ss)))

        # 1) 完整轨迹 — 未走（颜色由用户配置，默认紫）
        if len(projected) >= 2:
            pts_rounded = [(int(x), int(y)) for x, y in projected]
            d.line(pts_rounded, fill=self.unvisited_color + (200,), width=w_purple)

        # 1b) 已走部分 — 颜色由用户配置（默认红），叠加
        if idx > 0 and len(projected) >= 2:
            traveled = [(int(x), int(y)) for x, y in projected[:idx + 1]]
            if len(traveled) >= 2:
                d.line(traveled, fill=self.visited_color + (230,), width=w_red)

        # 2) 起点/终点标记（大圆点，带白边；半径随缩放，颜色由用户配置）
        if len(projected) >= 2:
            r = max(5, int(round(14 * ts * ss)))
            for (px, py), color in [(projected[0], self.start_color),
                                     (projected[-1], self.end_color)]:
                d.ellipse([px - r, py - r, px + r, py + r],
                          outline=(255, 255, 255, 220), width=max(1, int(2 * ss)),
                          fill=color + (255,))

        # 2b) 关键节点（彩色圆点 + 半透明黑底条白字标签，随轨迹缩放）
        if self.key_nodes:
            node_r = max(1, int(round(self.node_radius * ts * ss)))
            node_font = load_font(max(9, int(round(self.node_font_size * ts * ss))))
            node_rgb = self.node_color + (255,)
            for name, nx, ny in self.get_node_projected():
                d.ellipse([nx - node_r, ny - node_r, nx + node_r, ny + node_r],
                          outline=(255, 255, 255, 220), width=max(1, int(2 * ss)),
                          fill=node_rgb)
                # 标签：半透明黑底条(胶囊) + 白字，任何背景下高对比
                tx = nx + (self.node_radius + 4) * ts * ss   # 标签让开圆点
                ty = ny - 22 * ts * ss
                tb = d.textbbox((0, 0), name, font=node_font)
                pad_x, pad_y = 6 * ts * ss, 4 * ts * ss
                x0, y0 = tx + tb[0] - pad_x, ty + tb[1] - pad_y
                x1, y1 = tx + tb[2] + pad_x, ty + tb[3] + pad_y
                bar_h = y1 - y0
                d.rounded_rectangle([x0, y0, x1, y1],
                                    radius=bar_h / 2,   # 胶囊形
                                    fill=(0, 0, 0, 115))
                d.text((tx, ty), name, fill=(255, 255, 255, 255),
                       font=node_font)

        # 2c) 当前位置标记（最后绘制 = 层级最高：盖住轨迹、关键节点标签与起终点，
        #     运动到任何位置时实时位置始终可见；驴头恒正立，不随运动方向旋转）
        if 0 <= idx < len(projected):
            cx, cy = projected[idx]
            donkey = None
            if getattr(self, "position_style", "donkey") == "donkey":
                donkey = _donkey_marker(
                    max(8, int(round(self.position_size * ts * ss))))
            if donkey is not None:
                # paste 支持负坐标自动裁剪，轨迹贴到画布边缘也不会越界报错
                img.paste(donkey, (int(round(cx)) - donkey.width // 2,
                                   int(round(cy)) - donkey.height // 2), donkey)
            else:
                for r, a in [(22 * ss, 60), (16 * ss, 120), (10 * ss, 180)]:
                    d.ellipse([cx - r, cy - r, cx + r, cy + r],
                              fill=(255, 80, 80, a))
                d.ellipse([cx - 6 * ss, cy - 6 * ss, cx + 6 * ss, cy + 6 * ss],
                          fill=(255, 255, 255, 255))
                d.ellipse([cx - 4 * ss, cy - 4 * ss, cx + 4 * ss, cy + 4 * ss],
                          fill=(255, 60, 60, 255))

    def _interp_elev(self, idx_f: float) -> float:
        """平滑后的海拔按浮点索引插值（避免逐帧重建海拔列表）。"""
        pts = self.points_smoothed
        n = len(pts)
        jf = max(0.0, min(n - 1, float(idx_f)))
        j = int(jf)
        if j >= n - 1:
            return pts[-1][2]
        return pts[j][2] + (pts[j + 1][2] - pts[j][2]) * (jf - j)

    def _draw_panel(self, d: ImageDraw.ImageDraw, ascent: float,
                    dist_km: float, elapsed: float, elev: float,
                    slope: float = 0.0, pace: float | None = None) -> None:
        px, py = self.panel_pos

        # 未勾选任何数据项时不绘制面板
        if not self.panel_fields:
            return

        big_font = load_font(int(24 * self.panel_scale))
        small_font = load_font(int(20 * self.panel_scale), bold=True)

        # 面板背景：宽度 / 外扩边距 / 颜色 / 不透明度 四项互相独立（pad 负值 = 向内收）
        n = len(self.panel_fields)
        panel_h = (18 + (n - 1) * 32 + 26 + 30) * self.panel_scale
        bg_w = self.panel_bg_w * self.panel_scale
        pad = self.panel_bg_pad * self.panel_scale
        r, g, b = self.panel_bg_color
        a = int(round(max(0.0, min(100.0, self.panel_bg_alpha_pct)) * 255 / 100))
        d.rounded_rectangle(
            (px - pad, py - pad, px + bg_w + pad, py + panel_h + pad),
            radius=max(2, int(round(12 * self.panel_scale))),
            fill=(r, g, b, a))

        row_h = int(32 * self.panel_scale)
        line_start_y = py + 18 * self.panel_scale
        # when 时间轴 → 两个时长口径的线性映射（首 0、末值锚定元数据）
        #   pig(when=压缩运动轴): 比例≈1，运动耗时≈elapsed；总耗时按墙钟放大
        #   cat(when=墙钟):       总耗时≈elapsed；运动耗时按运动/墙钟比例缩小
        k = (elapsed / self.when_span_s) if self.when_span_s > 0 else 0.0
        active_elapsed = self.total_active_s * k
        wall_elapsed = self.total_wall_s * k
        all_rows = [
            ("当前海拔", f"{elev:.0f} m",          (200, 160, 255, 255)),
            ("当前坡度", f"{slope:+.0f}%",         (255, 170, 200, 255)),
            ("累计爬升", f"{ascent:.1f} m",         (80, 220, 120, 255)),
            ("已行里程", f"{dist_km:.2f} km",        (255, 210,  90, 255)),
            ("当前配速", format_pace(pace),          (140, 255, 220, 255)),
            ("运动耗时", format_duration(active_elapsed), (120, 200, 255, 255)),
            ("总耗时",   format_duration(wall_elapsed),  (255, 150, 80, 255)),
        ]
        fields = set(self.panel_fields)
        rows = [r for r in all_rows if r[0] in fields]
        for i, (label, value, color) in enumerate(rows):
            y = line_start_y + i * row_h
            # 数据标题：粗体黑边白字（stroke 随面板缩放）
            d.text((px + 16 * self.panel_scale, y), label,
                   fill=(255, 255, 255, 255), font=small_font,
                   stroke_width=max(1, int(round(self.panel_scale))),
                   stroke_fill=(0, 0, 0, 255))
            lb = d.textbbox((0, 0), label, font=small_font)
            label_w = lb[2] - lb[0]
            # 数值紧跟标签右侧，间距 10*scale
            d.text((px + 16 * self.panel_scale + label_w + 10 * self.panel_scale,
                    y - int(6 * self.panel_scale)),
                   value, fill=color, font=big_font)

    # ── 动态坡度仪 ──

    def _build_gauge_series(self, half: int = 4) -> None:
        """预计算坡度仪的平滑百分比序列（±half 个点的滑动平均）。

        视频帧在多进程中独立渲染，坡度必须是 idx 的纯函数（不能靠帧间状态
        做缓动），因此对逐点坡度预先做滑动平均，帧序列自然连续无跳变。
        注：窗口按点数而非时间——两步路采样间隔约 4~6s/点，时间窗常只含 1 个点。
        静止段（slope_mask=False，位移<5m）不参与均值：否则录表后先站着的
        前若干点会被当作 0% 拉低，导致视频刚开始坡度显示 0%。
        """
        n = len(self.points)
        if n == 0:
            self._gauge_series = []
            return
        half = max(1, int(half))
        s = self.slope_pct
        mask = getattr(self, "slope_mask", None)
        if not mask or len(mask) != n:
            mask = [True] * n
        # 前缀和（仅累计有效点）O(n)
        pref = [0.0] * (n + 1)
        cnt = [0] * (n + 1)
        for i, v in enumerate(s):
            ok = mask[i]
            pref[i + 1] = pref[i] + (v if ok else 0.0)
            cnt[i + 1] = cnt[i] + (1 if ok else 0)
        out = [None] * n
        for i in range(n):
            lo = max(0, i - half)
            hi = min(n, i + half + 1)
            c = cnt[hi] - cnt[lo]
            if c > 0:
                out[i] = (pref[hi] - pref[lo]) / c
        # 整窗都是静止点：取最近的已知坡度（首帧/长停顿后不显示 0%）
        valid_idx = [i for i in range(n) if out[i] is not None]
        if valid_idx:
            for i in range(n):
                if out[i] is None:
                    pos = bisect.bisect_left(valid_idx, i)
                    cands = []
                    if pos < len(valid_idx):
                        cands.append(valid_idx[pos])
                    if pos > 0:
                        cands.append(valid_idx[pos - 1])
                    j = min(cands, key=lambda k: abs(k - i))
                    out[i] = out[j]
        else:
            # 全程静止（无有效坡度）：保持 0
            out = [0.0] * n
        self._gauge_series = out

    def prepare_gauge_smoothing(self, total_frames: int) -> None:
        """按本次渲染的总帧数重建坡度平滑序列（渲染入口调用）。

        窗口半宽 ≈ 1.5×每帧跨越的点数：相邻帧窗口重叠 ≥50%，
        坡度逐帧渐变（滑标与颜色平滑移动，不会瞬间跳转）。
        """
        n = len(self.points)
        if n < 2 or total_frames < 1:
            return
        step = (n - 1) / total_frames
        self._build_gauge_series(half=max(4, int(math.ceil(step * 1.5))))

    def gauge_pct(self, idx: float) -> float:
        """坡度仪显示坡度（%，平滑后；上坡正 / 下坡负）。

        idx 可为浮点（GUI 预览按帧推进），做线性插值保证连续。
        """
        if not self._gauge_series:
            self._build_gauge_series()
        if not self._gauge_series:
            return 0.0
        idx = max(0.0, min(float(len(self._gauge_series) - 1), float(idx)))
        j = int(idx)
        f = idx - j
        if j < len(self._gauge_series) - 1:
            return self._gauge_series[j] + (self._gauge_series[j + 1]
                                            - self._gauge_series[j]) * f
        return self._gauge_series[j]

    def preview_index(self) -> float:
        """GUI 画布预览用的轨迹索引（-1 或越界 → 末点）。"""
        n = len(self.points)
        if n <= 0:
            return 0.0
        p = float(getattr(self, "preview_idx", -1.0))
        return p if 0.0 <= p <= n - 1 else float(n - 1)

    def _draw_slope_gauge(self, img: Image.Image, idx: int) -> None:
        """动态坡度仪：与 GUI 预览共用 gauge_paint 的 QPainter 绘制代码（WYSIWYG），
        在离屏 QImage 上绘制后转 PIL RGBA 图层整体 alpha 合成到帧（保证半透明
        元素正确叠加）。样式三选一：
        - "arc"  方案B 半圆弧仪表：暗色轨道 + 渐变刻度弧 + 当前进度弧 + 光点 + 数值
        - "card" 方案D HUD 深色卡片：圆角卡片 + 大号数值 + 渐变指示条 + 白色游标
        - "profile" 方案A 坡度剖面卡：海拔计同款底 + 大字 + 全程坡度剖面迷你曲线
        坡度以百分比表达（±60% 裁剪），数值颜色沿 5 档连续线性插值；
        布局常量来自模块级 gauge_*_layout，QPainter 需要 QGuiApplication
        （GUI 进程已有；worker/CLI 进程由 ensure_qapp 懒创建 offscreen 实例）。
        """
        if not self.show_slope_gauge:
            return
        from gauge_paint import ensure_qapp, render_gauge_layer
        ensure_qapp()
        ss = int(getattr(self, "_ss", 1) or 1)
        gx = int(round(self.slope_gauge_pos[0] * ss))
        gy = int(round(self.slope_gauge_pos[1] * ss))
        s = self.slope_gauge_size * ss
        pct = self.gauge_pct(idx)

        layer = render_gauge_layer(self, s, pct, idx, ss)
        if gx < 0 or gy < 0 or gx + layer.width > img.width \
                or gy + layer.height > img.height:
            img.paste(layer, (gx, gy), layer)     # 越界时退化为带掩膜 paste
        else:
            img.alpha_composite(layer, (gx, gy))

    # ── 进度环 ──

    def _draw_progress_ring(self, img: Image.Image, idx: float) -> None:
        """进度环：当前里程 / 全程里程。样式二选一：
        - "circle"  经典满环：360° 圆环 + 中心大号当前里程 + 下方全程
        - "capsule" 紧凑胶囊：深色胶囊底 + 左侧小环(含百分比) + 右侧里程数字
        数据 = cum_dist（沿轨迹累计里程），布局常量见 ring_*_layout（GUI 预览共用）。
        """
        if not getattr(self, "show_progress_ring", False):
            return
        if not self.cum_dist:
            return
        ss = int(getattr(self, "_ss", 1) or 1)
        gx = int(round(self.progress_ring_pos[0] * ss))
        gy = int(round(self.progress_ring_pos[1] * ss))
        s = self.progress_ring_size * ss
        total_km = self.cum_dist[-1] / 1000.0
        cur_km = interp_at(self.cum_dist, idx) / 1000.0   # 浮点插值：逐帧连续
        frac = max(0.0, min(1.0, cur_km / total_km)) if total_km > 0 else 0.0

        fw, fh = ring_footprint(self.progress_ring_style, s)
        pad = max(2, int(round(0.06 * s)))   # 环带圆头端帽的外溢余量
        layer = Image.new("RGBA", (int(round(fw)) + 2 * pad,
                                   int(round(fh)) + 2 * pad), (0, 0, 0, 0))
        if self.progress_ring_style == "capsule":
            self._paint_ring_capsule(layer, s, cur_km, total_km, frac, pad, ss)
        else:
            self._paint_ring_circle(layer, s, cur_km, total_km, frac, pad, ss)
        if gx < pad or gy < pad or gx - pad + layer.width > img.width \
                or gy - pad + layer.height > img.height:
            img.paste(layer, (gx - pad, gy - pad), layer)   # 越界退化为带掩膜 paste
        else:
            img.alpha_composite(layer, (gx - pad, gy - pad))

    @staticmethod
    def _ring_caps(ld, cx: float, cy: float, R: float,
                   w_i: int, end_deg: float, color) -> None:
        """进度弧圆头端帽：起点（顶部 12 点）与末端各补一个直径=线宽的圆。"""
        r_cap = w_i / 2
        for ang in (-90.0, end_deg):
            px = cx + R * math.cos(math.radians(ang))
            py = cy + R * math.sin(math.radians(ang))
            ld.ellipse([px - r_cap, py - r_cap, px + r_cap, py + r_cap],
                       fill=color)

    def _paint_ring_circle(self, layer: Image.Image, s: float,
                           cur_km: float, total_km: float, frac: float,
                           pad: int, ss: int) -> None:
        """经典满环（绘制到 size×size + 2*pad 图层，内容原点 = (pad, pad)）。"""
        ld = ImageDraw.Draw(layer)
        L = ring_circle_layout(s)
        cx, cy, R, W = L["cx"] + pad, L["cy"] + pad, L["R"], L["W"]
        w_i = max(1, int(round(W)))
        stroke = max(1, int(round(ss)))
        pc = tuple(self.ring_progress_color)
        bbox = [cx - R, cy - R, cx + R, cy + R]

        # 1) 轨道（整圆）+ 进度弧（顶部 12 点起顺时针，圆头端点）
        ld.arc(bbox, start=0, end=360, fill=RING_TRACK, width=w_i)
        if frac > 0:
            end = -90.0 + 360.0 * frac
            ld.arc(bbox, start=-90, end=end, fill=pc + (255,), width=w_i)
            self._ring_caps(ld, cx, cy, R, w_i, end, pc + (255,))

        # 2) 中心文字：当前里程（大号粗体白 + 小号 km），下方「全程 xx.x km」
        num_txt = f"{cur_km:.1f}"
        unit_txt = " km"
        ir = R - W / 2     # 环内半径（文字可用范围）

        def _group_w(fs: int) -> float:
            nb = ld.textbbox((0, 0), num_txt, font=load_font(fs, bold=True))
            ub = ld.textbbox((0, 0), unit_txt,
                             font=load_font(max(8, int(fs * L["unit_ratio"])),
                                            bold=True))
            return (nb[2] - nb[0]) + (ub[2] - ub[0])

        num_dy = L["num_dy"]
        max_num_w = 2.0 * math.sqrt(max(ir * ir - num_dy * num_dy, 100.0))
        nfs = _fit_font_size(_group_w, int(round(L["num_size"])), max_num_w)
        nf = load_font(nfs, bold=True)
        uf = load_font(max(8, int(round(nfs * L["unit_ratio"]))), bold=True)
        nb = ld.textbbox((0, 0), num_txt, font=nf)
        ub = ld.textbbox((0, 0), unit_txt, font=uf)
        nw = (nb[2] - nb[0]) + (ub[2] - ub[0])
        nh = nb[3] - nb[1]
        x_num = cx - nw / 2 - nb[0]
        y_num = cy + num_dy - nh / 2 - nb[1]
        ld.text((x_num, y_num), num_txt, fill=(255, 255, 255, 255), font=nf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        # 单位与数字底部对齐
        ld.text((x_num + nb[2] - ub[0], y_num + nb[3] - ub[3]),
                unit_txt, fill=(255, 255, 255, 230), font=uf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))

        total_txt = f"全程 {total_km:.1f} km"
        total_dy = L["total_dy"]
        max_tw = 2.0 * math.sqrt(max(ir * ir - total_dy * total_dy, 100.0))
        tfs = _fit_font_size(
            lambda fs: ld.textbbox((0, 0), total_txt, font=load_font(fs))[2],
            int(round(L["total_size"])), max_tw)
        tf = load_font(tfs)
        tb = ld.textbbox((0, 0), total_txt, font=tf)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        ld.text((cx - tw / 2 - tb[0], cy + total_dy - th / 2 - tb[1]),
                total_txt, fill=(255, 255, 255, 220), font=tf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))

    def _paint_ring_capsule(self, layer: Image.Image, s: float,
                            cur_km: float, total_km: float, frac: float,
                            pad: int, ss: int) -> None:
        """紧凑胶囊（footprint = 1.92s × 0.60s，内容原点 = (pad, pad)）。"""
        ld = ImageDraw.Draw(layer)
        L = ring_capsule_layout(s)
        w, h = L["w"], L["h"]
        stroke = max(1, int(round(ss)))
        pc = tuple(self.ring_progress_color)

        # 1) 胶囊底（半透明黑，与关键节点标签一致）
        ld.rounded_rectangle([pad, pad, pad + w, pad + h],
                             radius=h / 2, fill=RING_CAPSULE_BG)

        # 2) 左侧小环：轨道 + 进度弧（圆头）+ 环心百分比
        cx, cy = pad + L["ring_cx"], pad + L["ring_cy"]
        R, W = L["R"], L["W"]
        w_i = max(1, int(round(W)))
        bbox = [cx - R, cy - R, cx + R, cy + R]
        ld.arc(bbox, start=0, end=360, fill=RING_TRACK, width=w_i)
        if frac > 0:
            end = -90.0 + 360.0 * frac
            ld.arc(bbox, start=-90, end=end, fill=pc + (255,), width=w_i)
            self._ring_caps(ld, cx, cy, R, w_i, end, pc + (255,))
        pct_txt = f"{int(round(frac * 100))}%"
        ir = R - W / 2
        pfs = _fit_font_size(
            lambda fs: ld.textbbox((0, 0), pct_txt,
                                   font=load_font(fs, bold=True))[2],
            int(round(L["pct_size"])), 1.7 * ir)
        pf = load_font(pfs, bold=True)
        pb = ld.textbbox((0, 0), pct_txt, font=pf)
        pw, ph = pb[2] - pb[0], pb[3] - pb[1]
        ld.text((cx - pw / 2 - pb[0], cy - ph / 2 - pb[1]),
                pct_txt, fill=pc + (255,), font=pf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))

        # 3) 里程数字：当前大号粗体白 + 「/ 全程」小号灰白（底部对齐）；
        #    超出胶囊右缘时整体等比收缩
        num_txt = f"{cur_km:.1f}"
        total_txt = f"/ {total_km:.1f} km"
        gap = 0.03 * h

        def _load_pair(k: float):
            return (load_font(max(8, int(round(L["num_size"] * k))), bold=True),
                    load_font(max(8, int(round(L["total_size"] * k)))))

        nf, tf = _load_pair(1.0)
        nx = pad + L["num_x"]
        avail = (pad + w - 0.06 * w) - nx    # 右侧留 6% w 边距
        nb = ld.textbbox((0, 0), num_txt, font=nf)
        tb = ld.textbbox((0, 0), total_txt, font=tf)
        combined = (nb[2] - nb[0]) + gap + (tb[2] - tb[0])
        if 0 < avail < combined:
            nf, tf = _load_pair(avail / combined)
            nb = ld.textbbox((0, 0), num_txt, font=nf)
            tb = ld.textbbox((0, 0), total_txt, font=tf)
        nh = nb[3] - nb[1]
        x_num = nx - nb[0]
        y_num = pad + h / 2 - nh / 2 - nb[1]
        ld.text((x_num, y_num), num_txt, fill=(255, 255, 255, 255), font=nf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        ld.text((x_num + nb[2] + gap - tb[0], y_num + nb[3] - tb[3]),
                total_txt, fill=(255, 255, 255, 200), font=tf,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 255))

    # ── 海拔一览图 ──

    def _elev_profile_cache_key(self, ss: int):
        return (int(round(self.elev_profile_w * ss)),
                int(round(self.elev_profile_h * ss)), ss,
                len(self.points), round(float(self.elev_min), 3),
                round(float(self.elev_max), 3),
                round(float(self.cum_dist[-1]), 3) if self.cum_dist else 0.0,
                round(float(getattr(self, "elev_stat_scale", 1.0)), 3),
                round(float(getattr(self, "elev_axis_scale", 1.0)), 3))

    def _elev_profile_base(self, ss: int):
        """构建 / 复用海拔一览图的静态底图（背景 + 山形渐变 + 白色曲线 + 刻度）。

        返回 (底图, xs, ys)；底图与数据/尺寸绑定，逐帧只复制后叠加动态标记，
        避免每帧重画上百行渐变。多进程快照中该缓存被丢弃，子进程懒构建一次。
        """
        key = self._elev_profile_cache_key(ss)
        cache = getattr(self, "_elev_cache", None)
        # 缓存按 ss 分档（dict）：内部超采样会用 ss×aa 另建一份高倍底图，
        # 两档同时保留，避免每帧在 1× / 3× 之间来回重建
        if isinstance(cache, dict):
            ent = cache.get(ss)
            if ent is not None and ent[0] == key:
                return ent[1], ent[2], ent[3]

        pw = max(1, int(round(self.elev_profile_w * ss)))
        ph = max(1, int(round(self.elev_profile_h * ss)))
        L = elev_profile_layout(pw, ph)
        x0, x1, y0, y1 = L["x0"], L["x1"], L["y0"], L["y1"]
        stroke = max(1, int(round(ss)))

        layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.rounded_rectangle([0, 0, pw - 1, ph - 1],
                             radius=max(2, int(round(L["radius"]))),
                             fill=ELEV_BG)
        ld.rounded_rectangle([0, 0, pw - 1, ph - 1],
                             radius=max(2, int(round(L["radius"]))),
                             outline=ELEV_BORDER, width=stroke)

        # 水平参考线（上/中/下三档，弱化到几乎只是氛围）
        for t in (0.0, 0.5, 1.0):
            gy = y0 + (y1 - y0) * t
            ld.line((x0, gy, x1, gy), fill=ELEV_GRID, width=stroke)

        elevs = [p[2] for p in self.points_smoothed]
        _lo, _hi, e_lo, e_hi = elev_profile_range(elevs)
        xs = [x0 + f * (x1 - x0) for f in self._elev_frac]
        ys = [y1 - (e - e_lo) / (e_hi - e_lo) * (y1 - y0) for e in elevs]
        pts = list(zip(xs, ys))

        # 山形面积：垂直渐变（高处暖橙 → 低处紫蓝），用多边形遮罩裁切
        mask = Image.new("L", (pw, ph), 0)
        ImageDraw.Draw(mask).polygon([(x0, y1)] + pts + [(x1, y1)], fill=255)
        grad = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        plot_h = max(1.0, y1 - y0)
        top, bottom = ELEV_AREA_TOP, ELEV_AREA_BOTTOM
        for yy in range(ph):
            t = max(0.0, min(1.0, (yy - y0) / plot_h))
            rgb = tuple(int(round(top[i] + (bottom[i] - top[i]) * t))
                        for i in range(3))
            a = int(round(168 + (28 - 168) * t))
            gd.line((0, yy, pw, yy), fill=rgb + (a,))
        grad.putalpha(ImageChops.multiply(grad.getchannel("A"), mask))
        layer.alpha_composite(grad)

        # 全路线海拔曲线
        if len(pts) >= 2:
            ld.line(pts, fill=ELEV_LINE, width=max(1, int(round(L["line_w"]))))

        # 右上「最高海拔」统计（左上标题改为每帧绘制的当前海拔数值）
        sscl = getattr(self, "elev_stat_scale", 1.0)
        stat_font = load_font(max(8, int(round(L["stat_size"] * sscl))))
        t_stroke = max(1, int(round(ss)))
        stat = f"最高 {self.elev_max:.0f} m"
        sb = ld.textbbox((0, 0), stat, font=stat_font)
        ld.text((x1 - (sb[2] - sb[0]), L["title_y"] + 2 * L["k"]), stat,
                fill=(255, 214, 150, 235), font=stat_font,
                stroke_width=t_stroke, stroke_fill=(0, 0, 0, 140))

        # 左侧海拔刻度：最高 / 最低（右对齐到绘图区左侧）
        axis_font = load_font(max(8, int(round(
            L["axis_size"] * getattr(self, "elev_axis_scale", 1.0)))))
        ast = max(1, int(round(ss)))
        for value, yy in ((self.elev_max, y0), (self.elev_min, y1)):
            txt = f"{value:.0f}"
            tb = ld.textbbox((0, 0), txt, font=axis_font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            ld.text((x0 - 6 * L["k"] - tw, yy - th / 2), txt,
                    fill=(255, 255, 255, 190), font=axis_font,
                    stroke_width=ast, stroke_fill=(0, 0, 0, 180))

        # 底部里程：起点 0 / 终点总里程
        bottom_y = y1 + 5 * L["k"]
        ld.text((x0, bottom_y), "0", fill=(255, 255, 255, 160),
                font=axis_font, stroke_width=ast, stroke_fill=(0, 0, 0, 160))
        total_txt = f"{self.cum_dist[-1] / 1000.0:.1f} km"
        tb = ld.textbbox((0, 0), total_txt, font=axis_font)
        ld.text((x1 - (tb[2] - tb[0]), bottom_y), total_txt,
                fill=(255, 255, 255, 160), font=axis_font,
                stroke_width=ast, stroke_fill=(0, 0, 0, 160))

        if not isinstance(cache, dict):
            self._elev_cache = cache = {}
        cache[ss] = (key, layer, xs, ys)
        while len(cache) > 4:                 # 最多保 4 档，防止缓存无限增长
            cache.pop(next(iter(cache)))
        return layer, xs, ys

    @staticmethod
    def _blit_clipped(img: Image.Image, layer: Image.Image,
                      pos: Tuple[float, float], ss: int) -> None:
        """把图层按 1× 坐标 pos（内部 ×ss）叠到 img 上，越界部分自动裁剪。"""
        px = int(round(pos[0] * ss))
        py = int(round(pos[1] * ss))
        left, top = max(0, px), max(0, py)
        right = min(img.width, px + layer.width)
        bottom = min(img.height, py + layer.height)
        if right > left and bottom > top:
            img.alpha_composite(
                layer.crop((left - px, top - py, right - px, bottom - py)),
                (left, top))

    def _elev_aa_layer(self, idx_f: float, ss: int, aa: int) -> Image.Image:
        """在 ss×aa 倍画布上绘制海拔图，再 LANCZOS 缩回 ss 倍（抗锯齿）。

        PIL 的 ImageDraw 没有抗锯齿，1× 输出时曲线/圆点/文字/边框全是硬边；
        放大 aa 倍绘制后平滑缩小即可消除（不改变面板尺寸与布局比例）。
        """
        wi = max(2, int(round(self.elev_profile_w * ss * aa)))
        hi = max(2, int(round(self.elev_profile_h * ss * aa)))
        # 底图缓存与浅拷贝共享：高倍底图只建一次，后续帧直接复用
        if not isinstance(getattr(self, "_elev_cache", None), dict):
            self._elev_cache = {}
        prev = copy.copy(self)
        prev._ss = ss * aa
        prev.elev_profile_pos = (0.0, 0.0)
        prev._elev_aa = True
        layer = Image.new("RGBA", (wi, hi), (0, 0, 0, 0))
        prev._draw_elev_profile(layer, ImageDraw.Draw(layer), idx_f)
        # 用面积平均（reduce）而不是 LANCZOS resize：aa 倍整数缩小下两者效果相当，
        # reduce 快一个数量级；按 aa 整除取目标尺寸，分数尺寸也不会错位
        return layer.reduce(aa)

    def _draw_elev_profile(self, img: Image.Image, d: ImageDraw.ImageDraw,
                           idx_f: float) -> None:
        """绘制海拔一览图：整条路线海拔剖面 + 已行进度 + 跟随当前位置的动态标记。"""
        n = len(self.points)
        if n < 2:
            return
        ss = int(getattr(self, "_ss", 1) or 1)

        # 内部超采样：aa 倍画布绘制后平滑缩回（_elev_aa 防递归）。
        # 面板很大时跳过：超采样耗时随面积增长，此时 1px 锯齿的视觉占比也很小
        aa = 3 if ss <= 1 else (2 if ss == 2 else 1)
        if aa > 1 and not getattr(self, "_elev_aa", False):
            if (self.elev_profile_w * ss * aa
                    * self.elev_profile_h * ss * aa) <= 1_800_000:
                self._blit_clipped(img, self._elev_aa_layer(idx_f, ss, aa),
                                   self.elev_profile_pos, ss)
                return

        base, xs, ys = self._elev_profile_base(ss)
        pw, ph = base.size
        L = elev_profile_layout(pw, ph)
        x0, x1, y0, y1 = L["x0"], L["x1"], L["y0"], L["y1"]

        idx = max(0.0, min(float(n - 1), float(idx_f)))
        i = int(idx)
        f = idx - i
        if i < n - 1:
            frac = self._elev_frac[i] + (self._elev_frac[i + 1]
                                         - self._elev_frac[i]) * f
            e_cur = (self.points_smoothed[i][2]
                     + (self.points_smoothed[i + 1][2]
                        - self.points_smoothed[i][2]) * f)
        else:
            frac = self._elev_frac[-1]
            e_cur = self.points_smoothed[-1][2]
        elevs = [p[2] for p in self.points_smoothed]
        _lo, _hi, e_lo, e_hi = elev_profile_range(elevs)
        cur_x = x0 + frac * (x1 - x0)
        cur_y = y1 - (e_cur - e_lo) / (e_hi - e_lo) * (y1 - y0)

        layer = base.copy()
        ld = ImageDraw.Draw(layer)
        stroke = max(1, int(round(ss)))

        # 1) 已行进度面积（暖黄半透明，叠在渐变之上）
        pts = list(zip(xs[:i + 1], ys[:i + 1]))
        if i < n - 1:
            pts.append((cur_x, cur_y))
        if len(pts) >= 2:
            prog = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
            ImageDraw.Draw(prog).polygon(
                [(x0, y1)] + pts + [(cur_x, y1)],
                fill=(255, 205, 80, 58))
            layer.alpha_composite(prog)

        # 2) 已行曲线（暖黄粗线 + 当前位置竖向虚线引导）
        if len(pts) >= 2:
            ld.line(pts, fill=ELEV_PROGRESS,
                    width=max(1, int(round(L["progress_w"]))))
        step = max(3, int(round(6 * L["k"])))
        yy = int(round(cur_y + L["marker_r"] * 1.4))
        while yy < int(y1):
            ld.line((cur_x, yy, cur_x, min(yy + step, y1)),
                    fill=(255, 255, 255, 105), width=stroke)
            yy += step * 2

        # 3) 当前位置圆点（白边 + 暖黄芯）
        ro = L["marker_r"] * 1.3
        ri = L["marker_r"] * 0.82
        ld.ellipse([cur_x - ro, cur_y - ro, cur_x + ro, cur_y + ro],
                   fill=(255, 255, 255, 245))
        ld.ellipse([cur_x - ri, cur_y - ri, cur_x + ri, cur_y + ri],
                   fill=ELEV_PROGRESS)

        # 4) 左上：当前海拔数值（替代原「海拔一览」标题，随视频实时变化）
        etxt = f"{e_cur:.0f} m"
        stat = f"最高 {self.elev_max:.0f} m"
        sfont = load_font(max(8, int(round(
            L["stat_size"] * getattr(self, "elev_stat_scale", 1.0)))))
        sb = ld.textbbox((0, 0), stat, font=sfont)
        # 可用宽度 = 到右上「最高」统计左侧留白，超宽时等比收缩防越界
        max_tw = max(20.0, (x1 - (sb[2] - sb[0]) - 10 * L["k"]) - L["pad_x"])
        efs = _fit_font_size(
            lambda fs: ld.textbbox((0, 0), etxt,
                                   font=load_font(fs, bold=True))[2],
            int(round(L["title_size"] * getattr(self, "elev_title_scale", 1.0))),
            max_tw)
        # 高度上限：限制在标题带内，避免压到绘图区顶部刻度
        efs = min(efs, max(8, int(round(y0 - L["title_y"] - 4 * L["k"]))))
        efont = load_font(efs, bold=True)
        eb = ld.textbbox((0, 0), etxt, font=efont)
        ld.text((L["pad_x"] - eb[0], L["title_y"] - eb[1]), etxt,
                fill=ELEV_PROGRESS, font=efont,
                stroke_width=stroke, stroke_fill=(0, 0, 0, 200))

        # 5) 叠到输出画布（裁剪到画布内，允许面板拖出边界一部分）
        self._blit_clipped(img, layer, self.elev_profile_pos, ss)

    # ── 模拟心电卡 ──

    def _hr_card_style_cfg(self):
        """卡底外观配置（颜色/透明度/圆角），用于静态底图缓存键与绘制。"""
        return (tuple(self.hr_card_bg_color),
                round(float(self.hr_card_bg_alpha), 1),
                tuple(self.hr_card_border_color),
                round(float(self.hr_card_border_alpha), 1),
                round(float(self.hr_card_radius), 1))

    def _hr_card_fill(self):
        """卡底填充色 + alpha（PIL 元组）。"""
        return tuple(self.hr_card_bg_color) + (
            _pct_alpha(self.hr_card_bg_alpha),)

    def _hr_card_outline(self):
        """卡底边框色 + alpha（PIL 元组）。"""
        return tuple(self.hr_card_border_color) + (
            _pct_alpha(self.hr_card_border_alpha),)

    def _hr_card_radius_px(self, k: float) -> int:
        """圆角半径像素（0 = 直角）。"""
        return max(0, int(round(float(self.hr_card_radius) * k)))

    def _hr_base(self, ss: int):
        """按样式构建 / 复用心率卡静态底图（缓存键包含样式，切换样式自动重建）。"""
        pw = max(1, int(round(self.hr_card_w * ss)))
        ph = max(1, int(round(self.hr_card_h * ss)))
        style = getattr(self, "hr_card_style", "pulse")
        key = (pw, ph, ss, style, self._hr_card_style_cfg())
        cache = getattr(self, "_hr_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1], cache[2]

        k = min(pw / 300.0, ph / 170.0)     # 与设计稿 300×170 的等比基准
        if style == "ecg":
            layer, L = self._hr_base_ecg(pw, ph, k)
        else:
            layer, L = self._hr_base_pulse(pw, ph, k)
        self._hr_cache = (key, layer, L)
        return layer, L

    def _hr_base_ecg(self, pw: int, ph: int, k: float):
        """心电样式底图：卡底 + 网格 + 基线 + 标题 + 底部区间条。"""
        x0, x1 = 14.0 * k, pw - 14.0 * k
        L = {"w": pw, "h": ph, "k": k, "x0": x0, "x1": x1,
             "y0": 28.0 * k, "y1": 140.0 * k, "base_y": 104.0 * k,
             "grid": 20.0 * k}
        stroke = max(1, int(round(k)))
        layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.rounded_rectangle([0, 0, pw - 1, ph - 1],
                             radius=self._hr_card_radius_px(k),
                             fill=self._hr_card_fill(),
                             outline=self._hr_card_outline(), width=stroke)

        # 心电网格（纵向 + 横向，每 20px 一条，极弱白）
        grid_col = (255, 255, 255, 11)
        xx = x0
        while xx <= x1 + 0.5:
            ld.line((xx, L["y0"], xx, L["y1"]), fill=grid_col, width=stroke)
            xx += L["grid"]
        yy = L["y0"]
        while yy <= L["y1"] + 0.5:
            ld.line((x0, yy, x1, yy), fill=grid_col, width=stroke)
            yy += L["grid"]

        # 基线（走纸中心线）
        ld.line((x0, L["base_y"], x1, L["base_y"]),
                fill=(255, 255, 255, 31), width=stroke)

        # 标题
        ld.text((14.0 * k, 11.0 * k), "模拟心电 · ECG",
                fill=(147, 160, 180, 235),
                font=load_font(max(8, int(round(9.0 * k)))))
        # 底部五段区间色条（Z1..Z5，比例 60/10/10/10/10%，半透明）
        bar_y = 147.0 * k
        bar_h = 6.0 * k
        bx = x0
        for color, ratio in zip(HR_ZONE_COLORS, (0.60, 0.10, 0.10, 0.10, 0.10)):
            seg_w = (x1 - x0) * ratio
            ld.rectangle([bx, bar_y, bx + seg_w, bar_y + bar_h],
                         fill=color + (140,))
            bx += seg_w

        return layer, L

    def _hr_base_pulse(self, pw: int, ph: int, k: float):
        """心跳声呐样式底图：仅卡底（脉冲圈/文字全部逐帧绘制）。"""
        cx, cy, r = 84.0 * k, 86.0 * k, 50.0 * k
        L = {"w": pw, "h": ph, "k": k, "cx": cx, "cy": cy, "r": r,
             "x1": pw - 14.0 * k}
        layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.rounded_rectangle([0, 0, pw - 1, ph - 1],
                             radius=self._hr_card_radius_px(k),
                             fill=self._hr_card_fill(),
                             outline=self._hr_card_outline(),
                             width=max(1, int(round(k))))
        return layer, L

    @staticmethod
    def _heart_polygon(cx: float, cy: float, s: float):
        """参数化心形（尖端朝下），s 为相对缩放。"""
        pts = []
        for deg in range(0, 360, 6):
            t = math.radians(deg)
            x = 16.0 * math.sin(t) ** 3
            y = (13.0 * math.cos(t) - 5.0 * math.cos(2 * t)
                 - 2.0 * math.cos(3 * t) - math.cos(4 * t))
            pts.append((cx + x * s, cy - y * s))
        return pts

    @staticmethod
    def _aa_ring(layer: Image.Image, cx: float, cy: float, r: float,
                 width: float, color: tuple, alpha: int) -> None:
        """距离场（SDF）抗锯齿圆环：按最终像素解析计算覆盖率。

        比「放大绘制再降采样」更可靠：1px 细环、低透明度时不会断成虚线。
        """
        half = max(0.5, width / 2.0)
        x0 = max(0, int(math.floor(cx - r - half - 1.0)))
        x1 = min(layer.width, int(math.ceil(cx + r + half + 1.0)))
        y0 = max(0, int(math.floor(cy - r - half - 1.0)))
        y1 = min(layer.height, int(math.ceil(cy + r + half + 1.0)))
        if x1 <= x0 or y1 <= y0:
            return
        yy, xx = np.mgrid[y0:y1, x0:x1]
        d = np.sqrt((xx + 0.5 - cx) ** 2 + (yy + 0.5 - cy) ** 2)
        cov = np.clip(half + 0.5 - np.abs(d - r), 0.0, 1.0)
        a = np.ascontiguousarray((cov * alpha).astype(np.uint8))
        tile = Image.new("RGBA", (x1 - x0, y1 - y0), color + (0,))
        tile.putalpha(Image.fromarray(a, "L"))
        layer.alpha_composite(tile, (x0, y0))

    def _draw_heart_card(self, img: Image.Image, idx_f: float,
                         hr_time: float | None = None) -> None:
        """心率卡分发：pulse=心跳声呐（默认）/ ecg=心电波形。"""
        if getattr(self, "hr_card_style", "pulse") == "ecg":
            self._draw_heart_ecg(img, idx_f, hr_time)
        else:
            self._draw_heart_pulse(img, idx_f, hr_time)

    def _draw_heart_ecg(self, img: Image.Image, idx_f: float,
                        hr_time: float | None = None) -> None:
        """模拟心电卡：逐帧绘制 ECG 波形 + 大号 bpm + 区间名 + 区间游标。

        波形相位来自预计算的累计心跳拍数（cum_beats），逐帧独立、无跨帧状态，
        多进程渲染结果一致。卡片内不显示速度与坡度。
        """
        n = len(self.points)
        if n < 2 or not self.hr_bpm:
            return
        ss = int(getattr(self, "_ss", 1) or 1)
        base, L = self._hr_base(ss)
        pw, ph = base.size
        idx = max(0.0, min(float(n - 1), float(idx_f)))
        i = int(idx)
        f = idx - i
        hr = self.hr_bpm[i]
        beats = self.hr_beats[i]
        if i < n - 1 and f > 0.0:
            hr += (self.hr_bpm[i + 1] - hr) * f
            beats += (self.hr_beats[i + 1] - beats) * f
        if getattr(self, "hr_display", None) is not None:
            hr = float(self.hr_display)
        else:
            ct = self.cum_time
            t_abs = (float(hr_time) if hr_time is not None else
                     ct[i] + ((ct[i + 1] - ct[i]) * f if i < n - 1 else 0.0))
            hr = self.hr_display_at(t_abs)

        zone = hr_zone_index(hr, self.hr_max)
        zc = HR_ZONE_COLORS[zone]
        k = L["k"]
        x0, x1, by = L["x0"], L["x1"], L["base_y"]
        layer = base.copy()
        ld = ImageDraw.Draw(layer)

        # 1) ECG 波形：窗口 4s，相位由累计心跳拍数推导（确定性）
        samples = 260
        amp = 42.0 * k
        pts = []
        for j in range(samples + 1):
            fr = j / samples
            x = x0 + (x1 - x0) * fr
            back = (1.0 - fr) * HR_WAVE_WINDOW_S
            u = (beats - back * hr / 60.0) % 1.0
            pts.append((x, by - amp * ecg_wave(u)))
        ld.line(pts, fill=zc + (240,), width=max(1, int(round(1.7 * k))))

        # 2) 右上数值区：大号 bpm（右对齐）+ 单位 + 当前区间名
        stroke = max(1, int(round(k)))
        bold_f = load_font(max(8, int(round(28.0 * k))), bold=True)
        unit_f = load_font(max(8, int(round(9.5 * k))))
        zone_f = load_font(max(8, int(round(10.0 * k))), bold=True)
        ld.text((x1, 26.0 * k), f"{hr:.0f}", fill=zc + (255,), font=bold_f,
                anchor="ra", stroke_width=stroke, stroke_fill=(0, 0, 0, 190))
        ld.text((x1, 56.0 * k), "bpm", fill=(147, 160, 180, 235), font=unit_f,
                anchor="ra")
        ld.text((x1, 68.0 * k), HR_ZONE_NAMES[zone], fill=zc + (255,),
                font=zone_f, anchor="ra",
                stroke_width=stroke, stroke_fill=(0, 0, 0, 160))

        # 3) 当前心率在区间条上的游标
        cx = x0 + (hr / max(1.0, self.hr_max)) * (x1 - x0)
        cx = max(x0, min(x1, cx))
        ld.line((cx, 144.0 * k, cx, 156.0 * k), fill=zc + (255,),
                width=max(1, int(round(2.0 * k))))

        # 4) 叠到输出画布（裁剪到画布内，允许拖出边界一部分）
        px = int(round(self.hr_card_pos[0] * ss))
        py = int(round(self.hr_card_pos[1] * ss))
        left, top = max(0, px), max(0, py)
        right = min(img.width, px + pw)
        bottom = min(img.height, py + ph)
        if right > left and bottom > top:
            img.alpha_composite(
                layer.crop((left - px, top - py, right - px, bottom - py)),
                (left, top))

    def _draw_heart_pulse(self, img: Image.Image, idx_f: float,
                          hr_time: float | None = None) -> None:
        """心跳声呐卡：脉冲圈 + 「实时心率」+ 大号数值。

        有 Qt 应用时走 QPainter 矢量绘制（等同 HTML 抗锯齿质量）；
        无 Qt 的纯后端环境回退到下方 PIL/SDF 路径。
        """
        n = len(self.points)
        if n < 2 or not self.hr_bpm:
            return
        ss = int(getattr(self, "_ss", 1) or 1)
        # PIL 的 arc/ellipse 无抗锯齿：卡片内部按超采样绘制，最后降采样合成，
        # 否则 1× 输出时圆环会出现明显锯齿与断点。
        aa = 3 if ss <= 1 else (2 if ss == 2 else 1)
        idx = max(0.0, min(float(n - 1), float(idx_f)))
        i = int(idx)
        f = idx - i
        hr = self.hr_bpm[i]
        beats = self.hr_beats[i]
        if i < n - 1 and f > 0.0:
            hr += (self.hr_bpm[i + 1] - hr) * f
            beats += (self.hr_beats[i + 1] - beats) * f
        if getattr(self, "hr_display", None) is not None:
            hr = float(self.hr_display)
        else:
            ct = self.cum_time
            t_abs = (float(hr_time) if hr_time is not None else
                     ct[i] + ((ct[i + 1] - ct[i]) * f if i < n - 1 else 0.0))
            hr = self.hr_display_at(t_abs)

        zc = HR_ZONE_COLORS[hr_zone_index(hr, self.hr_max)]

        if self._qt_ready():
            self._draw_heart_pulse_qt(img, hr, zc, beats, ss)
            return

        base, L = self._hr_base(ss * aa)
        out_w = max(1, int(round(self.hr_card_w * ss)))
        out_h = max(1, int(round(self.hr_card_h * ss)))
        pw, ph = base.size
        k = L["k"]
        cx, cy = L["cx"], L["cy"]
        x1 = L["x1"]
        layer = base.copy()
        ld = ImageDraw.Draw(layer)
        stroke = max(1, int(round(k)))

        # 1) 中心心形（高分辨率绘制，随后随整卡降采样）
        u = beats % 1.0
        env = max(0.0, 1.0 - abs(u - 0.08) / 0.20)
        heart_scale = float(self.hr_heart_scale) / 100.0
        ld.polygon(self._heart_polygon(
            cx, cy, 0.80 * k * heart_scale * (1.0 + 0.09 * env)),
            fill=zc + (255,))

        # 2) 右侧只保留「实时心率」标签 + 实时数值（字号/颜色可配）
        label_size = float(self.hr_label_size)
        value_size = float(self.hr_value_size)
        unit_size = float(self.hr_unit_size)
        label_y = 54.0 * k
        value_y = label_y + label_size * 1.2 * k
        unit_y = value_y + value_size * 0.72 * k
        label_col = tuple(self.hr_label_color) + (235,)
        rx = x1 - 134.0 * k
        cap_f = load_font(max(8, int(round(label_size * k))))
        bold_f = load_font(max(8, int(round(value_size * k))), bold=True)
        unit_f = load_font(max(8, int(round(unit_size * k))))
        ld.text((rx, label_y), "实时心率", fill=label_col, font=cap_f)
        txt = f"{hr:.0f}"
        ld.text((rx, value_y), txt, fill=zc + (255,), font=bold_f,
                anchor="la", stroke_width=stroke, stroke_fill=(0, 0, 0, 190))
        tw = ld.textlength(txt, font=bold_f)
        ld.text((rx + tw + 5.0 * k, unit_y), "bpm",
                fill=label_col, font=unit_f, anchor="la")

        # 6) 超采样层降采样回输出尺寸；圆环改用 SDF 在最终分辨率解析绘制
        if aa > 1:
            layer = layer.resize((out_w, out_h), Image.LANCZOS)
            pw, ph = out_w, out_h
        kk = min(pw / 300.0, ph / 170.0)
        ccx, ccy = 84.0 * kk, 86.0 * kk
        ring_scale = float(self.hr_pulse_scale) / 100.0
        ring_w = max(1.0, float(self.hr_pulse_width) * kk)
        peak = _pct_alpha(self.hr_pulse_alpha)
        for off in (0.0, 0.5):
            phs = (u + off) % 1.0
            rr = (34.0 + 24.0 * phs) * kk * ring_scale
            alpha = int(peak * (1.0 - phs))
            if alpha > 6:
                self._aa_ring(layer, ccx, ccy, rr, ring_w, zc, alpha)
        px = int(round(self.hr_card_pos[0] * ss))
        py = int(round(self.hr_card_pos[1] * ss))
        left, top = max(0, px), max(0, py)
        right = min(img.width, px + pw)
        bottom = min(img.height, py + ph)
        if right > left and bottom > top:
            img.alpha_composite(
                layer.crop((left - px, top - py, right - px, bottom - py)),
                (left, top))

    @staticmethod
    def _qt_ready() -> bool:
        """Qt 矢量绘制是否可用（GUI/视频渲染进程内有 QApplication 时可用）。"""
        try:
            from PyQt5.QtWidgets import QApplication
            return QApplication.instance() is not None
        except Exception:
            return False

    def _draw_heart_pulse_qt(self, img: Image.Image, hr: float, zc: tuple,
                             beats: float, ss: int) -> None:
        """用 Qt QPainter 矢量绘制心跳声呐卡（等同 HTML 的抗锯齿质量）。

        仅在有 QApplication 时调用；无 Qt 环境回退到 PIL/SDF 路径。
        渲染按 S=2~4 倍超采样后平滑缩小，保证 1× 输出也细腻。
        """
        from PyQt5.QtCore import QPointF, QRectF, Qt
        from PyQt5.QtGui import (QColor, QFont, QImage, QPainter, QPen,
                                 QPolygonF)

        out_w = max(1, int(round(self.hr_card_w * ss)))
        out_h = max(1, int(round(self.hr_card_h * ss)))
        s = max(2, min(4, ss * 2))
        w, h = self.hr_card_w * s, self.hr_card_h * s
        k = min(w / 300.0, h / 170.0)

        qimg = QImage(int(round(w)), int(round(h)), QImage.Format_RGBA8888)
        qimg.fill(Qt.transparent)
        p = QPainter(qimg)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        # 卡底（颜色 / 不透明度 / 圆角可配）
        bg_a = _pct_alpha(self.hr_card_bg_alpha)
        border_a = _pct_alpha(self.hr_card_border_alpha)
        radius = max(0.0, float(self.hr_card_radius) * k)
        p.setPen(QPen(QColor(*self.hr_card_border_color, border_a), max(1.0, k)))
        p.setBrush(QColor(*self.hr_card_bg_color, bg_a))
        p.drawRoundedRect(QRectF(0, 0, qimg.width() - 1,
                                 qimg.height() - 1), radius, radius)

        cx, cy = 84.0 * k, 86.0 * k
        u = beats % 1.0
        # 两圈脉冲（相位错开半拍；尺寸/线宽/不透明度可配）
        p.setBrush(Qt.NoBrush)
        ring_scale = float(self.hr_pulse_scale) / 100.0
        ring_w = max(1.0, float(self.hr_pulse_width) * k)
        peak = _pct_alpha(self.hr_pulse_alpha)
        for off in (0.0, 0.5):
            phs = (u + off) % 1.0
            rr = (34.0 + 24.0 * phs) * k * ring_scale
            alpha = int(peak * (1.0 - phs))
            if alpha > 6:
                p.setPen(QPen(QColor(zc[0], zc[1], zc[2], alpha), ring_w))
                p.drawEllipse(QPointF(cx, cy), rr, rr)

        # 中心心形（每拍轻微放大）
        env = max(0.0, 1.0 - abs(u - 0.08) / 0.20)
        heart_scale = float(self.hr_heart_scale) / 100.0
        pts = self._heart_polygon(
            cx, cy, 0.80 * k * heart_scale * (1.0 + 0.09 * env))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(*zc))
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in pts]))

        # 文案（字号/颜色可配；位置随字号自动下移，右对齐到卡内边距）
        from PyQt5.QtGui import QFontMetricsF
        label_size = float(self.hr_label_size)
        value_size = float(self.hr_value_size)
        unit_size = float(self.hr_unit_size)
        label_y = 54.0 * k
        value_y = label_y + label_size * 1.2 * k
        unit_y = value_y + value_size * 0.72 * k
        label_col = QColor(*self.hr_label_color, 235)
        rx = max(0.0, w - 148.0 * k)

        cap_f = QFont("Microsoft YaHei")
        cap_f.setPixelSize(max(8, int(round(label_size * k))))
        bold_f = QFont("Arial")
        bold_f.setPixelSize(max(8, int(round(value_size * k))))
        bold_f.setWeight(QFont.Bold)
        unit_f = QFont("Arial")
        unit_f.setPixelSize(max(8, int(round(unit_size * k))))

        p.setFont(cap_f)
        p.setPen(label_col)
        p.drawText(QPointF(rx, label_y + QFontMetricsF(cap_f).ascent()),
                   "实时心率")

        txt = f"{hr:.0f}"
        p.setFont(bold_f)
        p.setPen(QColor(*zc))
        p.drawText(QPointF(rx, value_y + QFontMetricsF(bold_f).ascent()), txt)
        tw = QFontMetricsF(bold_f).width(txt)
        p.setFont(unit_f)
        p.setPen(label_col)
        p.drawText(QPointF(rx + tw + 5.0 * k,
                           unit_y + QFontMetricsF(unit_f).ascent()), "bpm")
        p.end()

        if (out_w, out_h) != (qimg.width(), qimg.height()):
            qimg = qimg.scaled(out_w, out_h, Qt.IgnoreAspectRatio,
                               Qt.SmoothTransformation)
        # scaled() 返回的新图是 Format_ARGB32_Premultiplied（小端字节序 BGRA），
        # 而下面按 RGBA 读字节；不显式转换会导致红蓝通道交换（蓝 ↔ 橙）。
        qimg = qimg.convertToFormat(QImage.Format_RGBA8888)
        buf = qimg.constBits()
        buf.setsize(qimg.byteCount())
        card = Image.frombuffer("RGBA", (out_w, out_h),
                                buf.asstring(qimg.byteCount()),
                                "raw", "RGBA", 0, 1)

        # 叠到输出画布（裁剪，允许拖出边界一部分）
        px = int(round(self.hr_card_pos[0] * ss))
        py = int(round(self.hr_card_pos[1] * ss))
        left, top = max(0, px), max(0, py)
        right = min(img.width, px + out_w)
        bottom = min(img.height, py + out_h)
        if right > left and bottom > top:
            img.alpha_composite(
                card.crop((left - px, top - py,
                           right - px, bottom - py)), (left, top))

    def _get_tile(self, z: int, x: int, y: int):
        """获取瓦片（带磁盘缓存；样式跟随 map_style），返回 PIL Image 或 None。"""
        style = getattr(self, "map_style", "standard")
        if style == "satellite_labels":
            tile = self._get_sat_label_tile(z, x, y)
            if tile is not None:
                return tile
            style = "satellite"          # 注记层取不到时退回纯卫星影像
        if style == "satellite":
            return _fetch_tile(z, x, y, 6)
        return _fetch_tile(z, x, y, 8)

    def _get_sat_label_tile(self, z: int, x: int, y: int):
        """卫星影像 + 透明注记层合成（内存缓存，避免逐帧重复读盘与叠加）。

        影像固定取 z 级原生分辨率（放大重采样只会变糊）；注记层按「文字图例」
        map_text_delta 取 z+delta 级再缩放到 z 级，使地名大小与标准底图一致。
        """
        delta = int(getattr(self, "map_text_delta", 0) or 0)
        zl = max(3, min(18, z + delta))
        key = (z, x, y, zl)
        cached = _SAT_LABEL_MEM.get(key)
        if cached is not None:
            return cached
        base = _fetch_tile(z, x, y, 6)
        if base is None:
            return None
        label = _sat_label_zoomed(zl, z, x, y)
        out = base if label is None else Image.alpha_composite(base, label)
        if len(_SAT_LABEL_MEM) >= 64:    # 控制多进程下的常驻内存
            _SAT_LABEL_MEM.clear()
        _SAT_LABEL_MEM[key] = out
        return out

    def _map_render_params(self):
        """返回 (显示 zoom z, 取瓦片的 zoom zf, zf 下需裁剪边长 span, 面板像素边长 panel)。

        文字图例缩放原理：取 zf=z+delta 级瓦片，裁剪 span=panel*2^(zf-z) 像素，
        再缩放回 panel —— 显示范围与 zoom=z 完全一致，但文字图例大小改变。

        超采样（输出倍率 ss>1）：只把面板像素边长 panel×ss，z/zf/span 保持不变。
        这样地图的缩放级别与地理范围、文字图例大小都与 1× 完全一致，
        仅中间画布更大（随后视频按同比例显示时观感不变），避免超采样
        意外改变用户已调好的地图外观。
        """
        ss = int(getattr(self, "_ss", 1) or 1)
        panel_base = int(self.map_size * self.map_scale)
        z = max(3, min(18, int(self.map_zoom)))
        # 卫星影像放大后只会发虚/发块，因此卫星样式固定取 z 级瓦片保持 1:1；
        # satellite_labels 的「文字图例」改由注记层单独取 z+delta 级实现
        # （见 _get_sat_label_tile / _sat_label_zoomed），影像仍是原生分辨率
        if getattr(self, "map_style", "standard") in ("satellite",
                                                     "satellite_labels"):
            zf = z
        else:
            zf = max(3, min(18, z + int(self.map_text_delta)))
        span = panel_base * (2.0 ** (zf - z))
        panel = panel_base * ss
        return z, zf, span, panel

    def _interp_lonlat(self, idx_f: float) -> Tuple[float, float]:
        """浮点轨迹索引 → 插值经纬度（与 _draw_map 中心同一套插值）。"""
        n = len(self.points)
        jf = max(0.0, min(n - 1, float(idx_f)))
        j = int(jf)
        f = jf - j
        plon, plat = self.points[j][0], self.points[j][1]
        if j < n - 1 and f > 0.0:
            nxt = self.points[j + 1]
            plon += (nxt[0] - plon) * f
            plat += (nxt[1] - plat) * f
        return plon, plat

    def _map_movement_vec(self, idx_f: float, zf: int,
                          cx_g: float, cy_g: float, look: float = 2.0):
        """计算当前位置的运动方向向量（zf 墨卡托像素，屏幕坐标）。

        idx_f 为浮点：取插值位置 idx_f±look 两点之差，方向随帧连续变化，
        不会再在跨过整数点时台阶式突跳（30fps 下箭头朝向/地图旋转因此丝滑）。
        look 为前后各跨的点数，对称窗口抑制 GPS 抖动；
        返回 (dx, dy, length)，length≈0 表示静止。
        """
        lon0, lat0 = self._interp_lonlat(idx_f - look)
        lon1, lat1 = self._interp_lonlat(idx_f + look)
        x0, y0 = _lonlat_to_webmerc_px(*_wgs84_to_gcj02(lon0, lat0), zf)
        x1, y1 = _lonlat_to_webmerc_px(*_wgs84_to_gcj02(lon1, lat1), zf)
        dx, dy = x1 - x0, y1 - y0
        return dx, dy, math.sqrt(dx * dx + dy * dy)

    def _map_traj_px(self, zf: int):
        """轨迹全部点在 zf 级墨卡托像素坐标（已做 WGS-84→GCJ-02 校正）。

        懒构建并缓存：WGS→GCJ 与瓦片 zoom 无关只算一次；像素坐标随 zf 变化，
        zf 改变时重建。逐帧复用，避免对每个点重复三角运算。
        """
        cache = getattr(self, "_map_traj_cache", None)
        n = len(self.points)
        if cache is not None and cache[0] == zf and cache[2] == n:
            return cache[1]
        gcj = getattr(self, "_map_traj_gcj", None)
        if gcj is None or len(gcj) != n:
            gcj = [_wgs84_to_gcj02(p[0], p[1]) for p in self.points]
            self._map_traj_gcj = gcj
        px = [_lonlat_to_webmerc_px(glon, glat, zf) for glon, glat in gcj]
        self._map_traj_cache = (zf, px, n)
        return px

    def _prefetch_map_tiles(self, idx_list: list):
        """预取视频所需的所有地图瓦片，避免逐帧网络请求。"""
        n = len(self.points)
        z, zf, span, _panel = self._map_render_params()
        self._map_zoom = z
        self._map_zf = zf
        # 运动方向朝上时地图要旋转，需覆盖旋转外接正方形（×√2）
        expand = math.sqrt(2.0) if self.map_heading_up else 1.0

        tiles_needed = set()
        # idx_list 是浮点（地图中心插值用）；预取瓦片用 floor 去重，
        # 集合大小≈离散点数，不会因浮点精度膨胀
        for idx in set(int(i) for i in idx_list):
            idx = max(0, min(n - 1, int(idx)))
            lon0, lat0 = _wgs84_to_gcj02(self.points[idx][0], self.points[idx][1])
            cx_g, cy_g = _lonlat_to_webmerc_px(lon0, lat0, zf)
            half = span / 2 * expand
            tx0 = int((cx_g - half) // 256)
            tx1 = int((cx_g + half) // 256)
            ty0 = int((cy_g - half) // 256)
            ty1 = int((cy_g + half) // 256)
            for tx in range(tx0, tx1 + 1):
                for ty in range(ty0, ty1 + 1):
                    tiles_needed.add((zf, tx, ty))

        total = len(tiles_needed)
        print(f"[地图] 预取 {total} 个高德地图瓦片 (zoom={zf})...",
              file=sys.stderr)
        for i, (zz, tx, ty) in enumerate(sorted(tiles_needed)):
            self._get_tile(zz, tx, ty)
            if (i + 1) % 20 == 0 or i + 1 == total:
                print(f"  瓦片 {i+1}/{total}", file=sys.stderr)

    def _draw_map(self, img: Image.Image, d: ImageDraw.ImageDraw, idx) -> None:
        """绘制高德瓦片地图导航面板：实时位置为中心。

        - 高德标准地图瓦片（含路名/村庄名等地理标注，WGS-84→GCJ-02 校正）
        - 方形 / 圆形两种外形（圆形用 alpha 遮罩裁剪）
        - 两种朝向：正北朝上（地图不转，箭头指运动方向）；
                    运动方向朝上（地图旋转使行进方向朝屏幕上方，指北针指示真北）
        - 文字图例大小可在范围不变时调整（取不同 zoom 瓦片再缩放）
        - idx 接受浮点：相邻两点之间线性插值 lon/lat，地图中心平滑滑动
        """
        n = len(self.points)
        idx_f = max(0.0, min(n - 1, float(idx)))
        # 浮点 idx → lon/lat 线性插值（地图中心平滑，不跳整点）
        lon0, lat0 = self._interp_lonlat(idx_f)
        ss = int(getattr(self, "_ss", 1) or 1)

        # 内部抗锯齿：瓦片圆遮罩、轨迹折线、箭头、边框、指北针都是 ImageDraw
        # 硬边绘制，需要超采样后面积平均缩小（_map_aa 防递归）。
        # 只对「覆盖层」超采样、瓦片底图保持 1× 原分辨率：
        #   - 卫星/标准瓦片放大再缩小只会变糊，放大画面得不到任何清晰度收益
        #   - 覆盖层像素总量小，aa 倍绘制 + reduce 面积的代价远低于整幅放大
        # 面板本身就很大（放大过）时跳过：耗时随面积增长，锯齿占比已很小
        aa = 3 if ss <= 1 else (2 if ss == 2 else 1)
        if aa > 1 and not getattr(self, "_map_aa", False):
            _z, _zf, _span, panel = self._map_render_params()
            if panel * aa <= 1400:
                # 轨迹投影缓存先算在主对象上：浅拷贝共享属性，覆盖层那一趟
                # 直接命中缓存，避免每帧把几千个点重算一遍墨卡托投影
                if getattr(self, "map_show_trajectory", False):
                    self._map_traj_px(_zf)
                # 1) 覆盖层：aa 倍透明画布上绘制 → 面积平均缩小到 1×
                prev = copy.copy(self)
                prev._ss = ss * aa
                prev.map_pos = (0.0, 0.0)
                prev._map_aa = True
                prev._map_overlay_only = True
                _z2, _zf2, _span2, inner = prev._map_render_params()
                # 右/下各多留 1 个输出像素：面板边框描在 panel 边上，不能裁掉
                layer = Image.new("RGBA", (inner + aa, inner + aa),
                                  (0, 0, 0, 0))
                prev._draw_map(layer, ImageDraw.Draw(layer), idx)
                overlays = layer.reduce(aa)
                # 2) 瓦片底图：1× 面板尺寸直接绘制（不放大，保持原始清晰度）
                base = copy.copy(self)
                base._map_aa = True          # 防递归：底图这一路不再进超采样分支
                base._map_skip_overlays = True
                base._draw_map(img, ImageDraw.Draw(img), idx)
                # 3) 覆盖层叠到瓦片底图之上
                self._blit_clipped(img, overlays, self.map_pos, ss)
                return

        # z/zf/span/panel 统一由 _map_render_params 给出（已含超采样调整）
        z, zf, span, panel = self._map_render_params()
        mx, my = int(self.map_pos[0] * ss), int(self.map_pos[1] * ss)

        # 当前位置在 zf 全局像素坐标（KML 是 WGS-84，先转 GCJ-02 再投影）
        cx_g, cy_g = _lonlat_to_webmerc_px(*_wgs84_to_gcj02(lon0, lat0), zf)

        # 运动方向向量（浮点 idx 对称窗口，方向随帧连续）；航向朝上时裁剪旋转外接正方形
        mvx, mvy, mlen = self._map_movement_vec(idx_f, zf, cx_g, cy_g)
        heading_up = bool(self.map_heading_up) and mlen > 0.001
        expand = math.sqrt(2.0) if heading_up else 1.0
        half = span / 2 * expand
        # 航向角：真北顺时针（0=北，90=东）；PIL rotate 正角=逆时针，
        # 东行时把地图逆时针转 90° → 东到屏幕上方，即航向朝上
        bearing = math.degrees(math.atan2(mvx, -mvy))
        big = max(panel, int(round(panel * math.sqrt(2.0))))

        # 圆形容器遮罩（底图裁圆 + 轨迹层裁圆都要用，先建好）
        circle = self.map_shape == "circle"
        mask = None
        if circle:
            mask = Image.new("L", (panel, panel), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, panel - 1, panel - 1], fill=255)
        # 需要取样的地理范围（zf 像素）；轨迹投影缩放也用它，故放在底图段之外
        crop_span = span * expand

        # 瓦片底图：覆盖层单独超采样的那一路会跳过本段（_map_overlay_only）
        if not getattr(self, "_map_overlay_only", False):
            # 需要的瓦片范围
            tx0 = int((cx_g - half) // 256)
            tx1 = int((cx_g + half) // 256)
            ty0 = int((cy_g - half) // 256)
            ty1 = int((cy_g + half) // 256)

            # 合成瓦片（RGB：瓦片本身不透明，且 PIL 的 RGBA 仿射变换走慢速
            # 实现，比 RGB 慢 3~4 倍；最后贴图层时再转回 RGBA）
            cw = (tx1 - tx0 + 1) * 256
            ch = (ty1 - ty0 + 1) * 256
            composite = Image.new("RGB", (cw, ch), (240, 240, 240))
            for tx in range(tx0, tx1 + 1):
                for ty in range(ty0, ty1 + 1):
                    tile = self._get_tile(zf, tx, ty)
                    if tile is not None:
                        composite.paste(tile.convert("RGB"),
                                        ((tx - tx0) * 256, (ty - ty0) * 256))

            # 裁剪到显示范围（以当前位置为中心）：裁切原点保留浮点，用仿射变换
            # 做亚像素平移 + 缩放。旧实现把原点 round 到整数像素，高 zoom 下
            # 每帧的亚像素位移被吃掉，表现为「每几帧才挪 1px」的一卡一卡
            ox_f = cx_g - tx0 * 256 - half
            oy_f = cy_g - ty0 * 256 - half
            target = big if heading_up else panel
            scale = crop_span / max(1.0, float(target))
            cropped = composite.transform(
                (target, target), Image.AFFINE,
                (scale, 0.0, ox_f, 0.0, scale, oy_f),
                resample=Image.BICUBIC,
                fillcolor=(240, 240, 240))   # 边缘采样外溢 = 瓦片底色

            if heading_up:
                rotated = cropped.rotate(bearing, resample=Image.BICUBIC)
                # 从旋转后的外接正方形中心裁出面板大小
                bx = (big - panel) // 2
                cropped = rotated.crop((bx, bx, bx + panel, bx + panel))

            # 贴到视频帧上（圆形用 alpha 遮罩，保持圆外区域透明）
            if circle:
                img.paste(cropped.convert("RGBA"), (mx, my), mask)
            else:
                img.paste(cropped.convert("RGBA"), (mx, my))

        # 只画底图的这一路到此结束，覆盖层由超采样那一路单独合成
        if getattr(self, "_map_skip_overlays", False):
            return

        # 轨迹叠加（可选）：与瓦片同一套投影/裁剪/旋转，保证与地图像素级对齐。
        # 紫色=未走 / 红色=已走，配色与主画布轨迹一致。
        # map_traj_ahead_m>0 时只绘制当前位置前方该距离内的轨迹（前视窗口）
        if getattr(self, "map_show_trajectory", False) and len(self.points) >= 2:
            k = (panel if not heading_up else big) / max(1.0, float(crop_span))
            ca, sa = 0.0, 0.0
            if heading_up:
                ca, sa = math.cos(math.radians(bearing)), math.sin(
                    math.radians(bearing))
            ox_c, oy_c = mx + panel / 2.0, my + panel / 2.0
            traj_px = self._map_traj_px(zf)
            n_px = len(traj_px)
            cut = int(idx_f)
            ahead_m = float(getattr(self, "map_traj_ahead_m", 0.0) or 0.0)
            i0, i1 = 0, n_px - 1
            if ahead_m > 0.0:
                # 从当前位置起，取累计里程差 ≤ ahead_m 的连续点；至少保留一段
                i0 = max(0, min(n_px - 1, cut))
                d0 = self.cum_dist[i0]
                i1 = i0
                while i1 + 1 < n_px and self.cum_dist[i1 + 1] - d0 <= ahead_m:
                    i1 += 1
                if i1 == i0 and i0 + 1 < n_px:
                    i1 = i0 + 1
            line_pts = []
            for i in range(i0, i1 + 1):
                gx, gy = traj_px[i]
                dx = (gx - cx_g) * k
                dy = (gy - cy_g) * k
                if heading_up:      # 与地图同向旋转，纬度轴仍向下
                    dx, dy = dx * ca + dy * sa, -dx * sa + dy * ca
                line_pts.append((int(round(ox_c + dx - mx)),
                                 int(round(oy_c + dy - my))))
            layer = Image.new("RGBA", (panel, panel), (0, 0, 0, 0))
            ld = ImageDraw.Draw(layer)
            w_p = max(3, int(round(6 * self.map_scale * ss)))
            w_r = w_p + max(1, int(round(1 * ss)))
            # 深色描边提升浅色地图上的可读性（轨迹较短时尤其重要）。
            # 全部用不透明色：半透明色会经 paste 混色把地图区域的 alpha 拉低，
            # 在带透明通道的成片里留下半透明斑块
            # 轨迹样式：contrast = 白(未走)+主色(已走) 高对比行进语义；
            #           classic  = 与主画布一致的未走/已走配色
            unvis_rgb = ((245, 246, 250)
                         if getattr(self, "map_traj_style", "classic") == "contrast"
                         else self.unvisited_color)
            if len(line_pts) >= 2:
                ld.line(line_pts, fill=(45, 45, 55, 255),
                        width=w_p + max(2, int(round(2 * ss))))
                ld.line(line_pts, fill=unvis_rgb + (255,), width=w_p)
                # 前视窗口模式全部是未走轨迹，无需再叠已走色
                if ahead_m <= 0.0 and cut > i0:
                    ld.line(line_pts[:cut + 1 - i0],
                            fill=self.visited_color + (255,), width=w_r)
            # 圆形容器：把图层 alpha 裁到圆内再用作 mask。
            # 不能直接把椭圆 L 遮罩当 paste 的 mask —— 那样 PIL 会用源像素整体
            # 覆盖目标，把圆内已贴好的地图底图一并盖成透明
            la = layer.getchannel("A")
            if circle:
                la = ImageChops.multiply(la, mask)
            img.paste(layer, (mx, my), la)

        # 当前位置标记（方向箭头 / 驴头图标）
        cx_panel = mx + panel // 2
        cy_panel = my + panel // 2
        al = max(4, int(self.map_arrow_size * self.map_scale * ss))  # 箭头长度
        aw = max(2, int(al * 0.5))                              # 箭头半宽

        donkey = None
        if getattr(self, "map_arrow_style", "arrow") == "donkey":
            donkey = _donkey_marker(max(8, int(al * 2)))

        if donkey is not None:
            # 驴头朝运动方向扭转：素材正立朝屏幕下方，逆时针旋转 bearing-90° 后与 dir 同向；
            # heading_up 时地图已转使运动方向朝上，驴头恒正立即可
            twist = (getattr(self, "map_donkey_twist", True)
                     and not heading_up and mlen > 0.001)
            if twist:
                dir_x, dir_y = mvx / mlen, mvy / mlen
                # 屏幕坐标 atan2：+x=0°, +y=90°；驴脸默认朝 +y(90°)，故减去 90°
                bearing_dg = math.degrees(math.atan2(dir_y, dir_x)) - 90.0
                donkey = donkey.rotate(bearing_dg, resample=Image.BICUBIC, expand=False)
            px = cx_panel - donkey.width // 2
            py = cy_panel - donkey.height // 2
            if img.mode == "RGBA":
                img.alpha_composite(donkey, (px, py))
            else:
                img.paste(donkey, (px, py), donkey)
        elif heading_up:
            # 地图已转向，箭头恒指屏幕上方
            tip = (cx_panel, cy_panel - al)
            base1 = (cx_panel - aw, cy_panel + al * 0.4)
            base2 = (cx_panel + aw, cy_panel + al * 0.4)
            d.polygon([tip, base1, base2],
                      outline=(255, 255, 255, 255),
                      fill=(100, 240, 120, 255))
            cr = max(2, int(al * 0.2))
            d.ellipse([cx_panel - cr, cy_panel - cr, cx_panel + cr, cy_panel + cr],
                      fill=(255, 255, 255, 255))
        elif mlen > 0.001:
            # 正北朝上：箭头按真实运动方向绘制
            dir_x = mvx / mlen
            dir_y = mvy / mlen
            tip = (cx_panel + dir_x * al, cy_panel + dir_y * al)
            perp_x, perp_y = -dir_y, dir_x
            bx = cx_panel - dir_x * al * 0.4
            by = cy_panel - dir_y * al * 0.4
            base1 = (bx + perp_x * aw, by + perp_y * aw)
            base2 = (bx - perp_x * aw, by - perp_y * aw)
            d.polygon([tip, base1, base2],
                      outline=(255, 255, 255, 255),
                      fill=(100, 240, 120, 255))
            # 中心小白点（精确定位，随箭头大小缩放）
            cr = max(2, int(al * 0.2))
            d.ellipse([cx_panel - cr, cy_panel - cr, cx_panel + cr, cy_panel + cr],
                      fill=(255, 255, 255, 255))
        else:
            # 仅1个点或静止 → 画圆点（大小随箭头设置）
            mr = max(3, int(self.map_arrow_size * self.map_scale * ss * 0.55))
            d.ellipse([cx_panel - mr, cy_panel - mr, cx_panel + mr, cy_panel + mr],
                      outline=(255, 255, 255, 255), width=max(1, int(2 * ss)),
                      fill=(100, 240, 120, 255))

        # 边框（方形=矩形描边，圆形=圆环描边）
        bw = max(1, int(2 * ss))
        if circle:
            d.ellipse([mx, my, mx + panel - 1, my + panel - 1],
                      outline=(80, 160, 255, 220), width=bw)
        else:
            d.rectangle([mx, my, mx + panel, my + panel],
                        outline=(80, 160, 255, 220), width=bw)

        # 指北针：位置固定在面板右上区域；
        # 正北朝上时指针朝上；运动方向朝上时指针反向旋转，始终指向真北
        na = max(14, int(22 * self.map_scale * ss))
        bg_r = max(10, int(12 * self.map_scale * ss))
        if circle:
            # 圆形时沿 45° 方向收进圆内（0.72×半径处）
            off = 0.72 * panel / 2 * math.sqrt(2) / 2
            ccx = cx_panel + off
            ccy = cy_panel - off
        else:
            ccx = mx + panel - bg_r - 6 * self.map_scale * ss
            ccy = my + bg_r + 6 * self.map_scale * ss
        # 指针屏幕角（自屏幕上方顺时针为正）：航向朝上时 = -bearing
        needle_ang = math.radians(-bearing) if heading_up else 0.0
        tip = (ccx + math.sin(needle_ang) * na / 2,
               ccy - math.cos(needle_ang) * na / 2)
        tail = (ccx - math.sin(needle_ang) * na / 2,
                ccy + math.cos(needle_ang) * na / 2)
        # 半透明背景圆（让指北针在浅色地图上可见）
        d.ellipse([ccx - bg_r, ccy - bg_r, ccx + bg_r, ccy + bg_r],
                  fill=(0, 0, 0, 130))
        d.line([tail, tip], fill=(255, 255, 255, 255),
               width=max(2, int(2 * self.map_scale * ss)))
        head = max(4, int(6 * self.map_scale * ss))
        # 箭头两翼：针尖沿指针方向回退 head，垂直展开
        ux, uy = (tip[0] - tail[0]) / max(1e-6, na / 2), (tip[1] - tail[1]) / max(1e-6, na / 2)
        bx = tip[0] - ux * head
        by = tip[1] - uy * head
        d.polygon([tip,
                   (bx - uy * head * 0.6, by + ux * head * 0.6),
                   (bx + uy * head * 0.6, by - ux * head * 0.6)],
                  fill=(255, 255, 255, 255))
        # N 字保持正立，放在针尖外侧
        nf = load_font(max(10, int(14 * self.map_scale * ss)), bold=True)
        d.text((tip[0] + ux * (head + 2 * ss) - 4 * ss,
                tip[1] + uy * (head + 2 * ss) - 6 * ss),
               "N", fill=(255, 255, 255, 255), font=nf)

    # ── 视频生成 ──

    def _build_frame_plan(self, fps: int, duration_s: int):
        """计算每帧对应的轨迹点索引（idx_list）。

        无分段数据：按「时长」均匀分配 idx（标记按真实速度走，停顿点停住）。
        有分段数据（含不加分割点的整段）：段端点严格命中 cut 物理位置
                  （按点索引归一化），段内通过 cum_time 在段范围内线性插值找 idx，
                  保留真实节奏；总时长 = 各段时长之和。
        """
        cuts, durations = self.segments if self.segments else ([], [])
        if not durations:
            return self._build_uniform(fps, duration_s)
        return self._build_segmented(fps, cuts, durations)

    def _build_uniform(self, fps: int, duration_s: int):
        """均匀模式：u=f/(N-1) 线性映射到真实时间，_find_idx_float 算浮点 idx。

        浮点 idx 仅用于地图导航中心平滑；轨迹切片/标记/数据面板仍用 int(idx)。
        """
        n = len(self.points)
        total_frames = max(1, fps * duration_s)
        if total_frames == 1:
            return 1, [float(n - 1)]
        when_span = self.when_span_s
        idx_list = []
        for f in range(total_frames):
            u = f / (total_frames - 1)
            t = u * when_span
            idx_list.append(_find_idx_float(self.cum_time, t))
        idx_list[-1] = float(n - 1)   # 兜底：末帧必到终点
        return total_frames, idx_list

    def _build_segmented(self, fps: int, cuts: list, durations: list):
        """分段模式：段端点严格命中 cut 物理位置，段内按真实时间节奏走。"""
        n = len(self.points)
        bounds = [0.0] + [float(c) for c in cuts] + [1.0]
        if len(durations) != len(bounds) - 1:
            return self._build_uniform(fps, durations[0] if durations else 1)

        # 段端点物理索引 + 真实墙钟时间
        seg_end_idx = [max(0, min(n - 1, int(round(b * (n - 1))))) for b in bounds]
        seg_end_time = [self.cum_time[i] for i in seg_end_idx]

        idx_list = []
        for i, dur in enumerate(durations):
            nf = max(1, int(round(dur * fps)))
            idx_a, idx_b = seg_end_idx[i], seg_end_idx[i + 1]
            t_a, t_b = seg_end_time[i], seg_end_time[i + 1]
            for f in range(nf):
                # 段末帧强制到段终点物理位置（保证「段结束→cut」严格命中）
                if f == nf - 1:
                    idx_list.append(float(idx_b))
                    continue
                u = f / nf                       # 左闭右开 [0,1)
                t = t_a + u * (t_b - t_a)        # 段内 u 线性映射到真实时间
                idx = _find_idx_float(self.cum_time, t)
                # 约束到段物理范围（防 cum_time 非严格单调溢出）
                idx = max(float(idx_a), min(float(idx_b), idx))
                idx_list.append(idx)
        idx_list[-1] = float(n - 1)              # 兜底：视频最后一帧必到终点
        return len(idx_list), idx_list

    # ── 超采样（输出倍率）──
    # 思路：把画布/投影/布局整体按 ss 倍放大，所有写死的像素尺寸也随之 ×ss。
    # 构图比例完全不变（因为所有尺寸同比例放大），但像素数 ×ss²，
    # 播放器把 620 宽的视频放大到全屏时不再需要插值拉伸，文字/线条因此更清晰。

    def _apply_render_scale(self, ss: int) -> dict:
        """临时按 ss 倍放大画布与布局，返回原值快照（供 _restore_render_scale 恢复）。"""
        ss = max(1, int(ss or 1))
        saved = {
            "width": self.width,
            "height": self.height,
            "proj_margin": self.proj_margin,
            "panel_scale": self.panel_scale,
            "panel_pos": self.panel_pos,
            "trajectory_offset": self.trajectory_offset,
            "trajectory_center": self.trajectory_center,
            "_ss": self._ss,
        }
        self._ss = ss
        if ss == 1:
            return saved
        self.width = int(self.width * ss)
        self.height = int(self.height * ss)
        self.proj_margin = int(self.proj_margin * ss)
        self.panel_scale = self.panel_scale * ss
        self.panel_pos = (self.panel_pos[0] * ss, self.panel_pos[1] * ss)
        self.trajectory_offset = (self.trajectory_offset[0] * ss,
                                  self.trajectory_offset[1] * ss)
        # map_pos 不在此缩放：_draw_map 内部按 ss 显式换算
        self.set_size(self.width, self.height)
        return saved

    def _restore_render_scale(self, saved: dict) -> None:
        """从快照恢复画布与布局（渲染结束/失败/取消后调用）。"""
        if not saved:
            return
        self.width = saved["width"]
        self.height = saved["height"]
        self.proj_margin = saved["proj_margin"]
        self.panel_scale = saved["panel_scale"]
        self.panel_pos = saved["panel_pos"]
        self.trajectory_offset = saved["trajectory_offset"]
        self._ss = saved["_ss"]
        self.set_size(self.width, self.height)
        self.trajectory_center = saved["trajectory_center"]

    def render_video(self, out_path: Path, fps: int, duration_s: int,
                     progress_cb=None, workers: int = 0,
                     render_scale: int = 1) -> Path:
        """渲染视频。workers: 并行进程数，0=自动(CPU 核数)，1=单进程。

        render_scale: 输出倍率（超采样）。1=按画布原始尺寸；>1 时像素数 ×N²，
        构图不变但文字/线条更清晰（用于「窄画布」视频被放大播放时避免发虚）。
        """
        saved = self._apply_render_scale(render_scale)
        try:
            return self._render_video_inner(out_path, fps, duration_s,
                                            progress_cb, workers)
        finally:
            self._restore_render_scale(saved)

    def _render_video_inner(self, out_path: Path, fps: int, duration_s: int,
                            progress_cb=None, workers: int = 0) -> Path:
        # 越界预警：超出画布的轨迹在视频中会被裁剪，提前写入日志暴露问题
        x0, y0, x1, y1 = self.get_bounds()
        if x0 < 0 or y0 < 0 or x1 > self.width or y1 > self.height:
            print(f"[警告] 轨迹包围盒 ({x0:.0f},{y0:.0f})~({x1:.0f},{y1:.0f}) "
                  f"超出画布 {self.width}x{self.height}，超出部分将被裁剪",
                  file=sys.stderr)
        total_frames, idx_list = self._build_frame_plan(fps, duration_s)
        # 心率读数按「播放秒」冻结：同一播放秒内的所有帧共用该秒起始帧的运动时间。
        # 视频倍速压缩时（1 秒播放 = 数十秒运动），读数也只每秒跳一次，不随帧连变。
        hr_times = None
        if getattr(self, "show_heart_card", False) and self.hr_bpm:
            hr_times = [interp_at(self.cum_time,
                                  idx_list[min(total_frames - 1, (f // fps) * fps)])
                        for f in range(total_frames)]
        # 坡度仪：按本次渲染帧密度重建平滑序列（保证逐帧角度渐变，随后 pickle 到子进程）
        if self.show_slope_gauge:
            self.prepare_gauge_smoothing(total_frames)
        # 预取地图瓦片（避免逐帧网络请求）；磁盘缓存共享，子进程直接读缓存
        if self.show_map:
            self._prefetch_map_tiles(idx_list)
        if workers <= 0:
            workers = os.cpu_count() or 2
        workers = max(1, min(workers, total_frames))
        with tempfile.TemporaryDirectory() as tmpdir:
            frames_dir = Path(tmpdir) / "frames"
            frames_dir.mkdir()

            # spawn 子进程有固定启动开销(~2-3s)，帧太少时并行反而更慢（实测阈值约 60 帧）
            if workers == 1 or total_frames <= 64:
                for f in range(total_frames):
                    frame = self.render_frame(
                        idx_list[f], hr_time=hr_times[f] if hr_times else None)
                    # 中间帧用完即删，低压缩级别（1）大幅加快 PNG 保存
                    frame.save(frames_dir / f"frame_{f:05d}.png", compress_level=1)
                    if progress_cb is not None:
                        progress_cb(f + 1, total_frames)
            else:
                self._render_frames_parallel(
                    idx_list, frames_dir, total_frames, workers, progress_cb,
                    hr_times=hr_times)

            cmd = [
                _ffmpeg_exe(), "-y",
                "-framerate", str(fps),
                "-i", str(frames_dir / "frame_%05d.png"),
                "-r", str(fps),          # 强制输出帧率，避免剪映/Pr 用默认 24fps 重读
                "-c:v", "png",
                "-compression_level", "1",   # 默认 zlib 级别封装过慢；1 级体积略增、封装耗时约减半
                "-pix_fmt", "rgba",
                str(out_path),
            ]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                print(result.stderr, file=sys.stderr)
                raise RuntimeError("ffmpeg failed")
        return out_path

    def _render_frames_parallel(self, idx_list, frames_dir: Path,
                                total_frames: int, workers: int,
                                progress_cb=None, hr_times=None):
        """多进程并行渲染帧。子进程通过 pickle 快照重建 Renderer（无 GIL 争抢）。

        帧先落盘 PNG、再统一由 ffmpeg 封装：两条流水线可互相重叠
        （worker 写盘时 ffmpeg 无需空等）。进度按完成数递增（imap 保序，
        进度条平滑）；取消时抛异常，finally 中 terminate 兜底回收所有子进程。
        """
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        pool = None
        try:
            pool = ctx.Pool(workers, initializer=_worker_init,
                            initargs=(self, frames_dir))
            tasks = [(f, idx_list[f], hr_times[f] if hr_times else None)
                     for f in range(total_frames)]
            done = 0
            for _ in pool.imap(_worker_render_one, tasks, chunksize=4):
                done += 1
                if progress_cb is not None:
                    progress_cb(done, total_frames)
            pool.close()
            pool.join()
        finally:
            if pool is not None:
                pool.terminate()   # 正常结束后无害；异常/取消时回收子进程


# ── 多进程 worker（模块级，spawn 可 pickle；子进程只 import 本模块）──

_WORKER_RENDERER: Renderer | None = None
_WORKER_FRAMES_DIR: Path | None = None


def _worker_init(renderer: Renderer, frames_dir: Path):
    global _WORKER_RENDERER, _WORKER_FRAMES_DIR
    _WORKER_RENDERER = renderer
    _WORKER_FRAMES_DIR = frames_dir
    # 坡度仪走 QPainter 绘制：worker 进程懒创建 offscreen QGuiApplication（QFont 依赖）
    from gauge_paint import ensure_qapp
    ensure_qapp()


def _worker_render_one(task) -> int:
    f, idx, hr_time = task
    frame = _WORKER_RENDERER.render_frame(idx, hr_time=hr_time)
    # 中间帧用完即删，低压缩级别（1）大幅加快 PNG 保存
    frame.save(_WORKER_FRAMES_DIR / f"frame_{f:05d}.png", compress_level=1)
    return f
