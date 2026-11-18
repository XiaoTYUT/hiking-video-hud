"""短视频实时仪表盘叠加层生成器

复用 renderer.Renderer 现有的仪表盘绘制（数据面板 / 坡度仪 /
海拔剖面 / 心率卡），按每段短视频的 creation_time 对齐 KML 轨迹，
输出透明背景的 PNG alpha MOV，供剪辑软件叠加到原片。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Tuple

import numpy as np
from PIL import Image, ImageDraw

import renderer as R
import hud_style as HS

CST = timezone(timedelta(hours=8))
VIDEO_EXT = {".mov", ".mp4", ".m4v"}
SETTINGS_PATH = Path(os.environ.get("APPDATA", "")) / "KmlPath" / "settings.json"

# 画幅预设：9:16 只服务短视频叠加，完整轨迹视频仍走 16:9
RATIOS = {"16:9": (1920, 1080), "9:16": (1080, 1920)}

# 9:16 竖屏布局：只覆盖位置/尺寸/字号，配色与数据项沿用 16:9 样式
LAYOUT_9X16 = {
    # 数据面板：左上
    "panel_pos": (40.0, 120.0),
    "panel_scale": 1.15,
    # 坡度仪：右上（半圆弧顶部按 16:9 习惯略微出血）
    "show_slope_gauge": True,
    "slope_gauge_pos": (760.0, 10.0),
    "slope_gauge_size": 300.0,
    "gauge_label_size": 28.0,
    "gauge_value_size": 27.0,
    "gauge_label_dy": -60.0,
    "gauge_value_dy": -57.0,
    # 心率卡：左中下
    "show_heart_card": True,
    "hr_card_pos": (40.0, 1230.0),
    "hr_card_w": 300.0,
    "hr_card_h": 165.0,
    # 海拔剖面：底部整幅（下方留 160px 给字幕）
    "show_elev_profile": True,
    "elev_profile_pos": (60.0, 1460.0),
    "elev_profile_w": 960.0,
    "elev_profile_h": 270.0,
    "elev_title_scale": 1.35,
    "elev_stat_scale": 1.35,
    "elev_axis_scale": 1.10,
    # 轨迹（不画地图，只画路线本身）：居中偏上，大小可调
    "trajectory_scale": 0.55,
    "trajectory_offset": (0.0, -20.0),
    "node_font_size": 36,
    # 进度环在竖屏默认关闭（与 16:9 样式一致）
    "show_progress_ring": False,
}


# ─────────────────────── 视频探测 ───────────────────────

@dataclass
class ClipInfo:
    path: Path
    start: datetime          # 本地墙钟（naive）
    duration: float          # 秒
    width: int
    height: int
    fps: float
    start_source: str        # creation_time / mtime


def _ffprobe_json(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore",
    )
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {path.name}\n{out.stderr}")
    return json.loads(out.stdout or "{}")


def _parse_utc(text: str) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CST).replace(tzinfo=None)


def probe_clip(path: Path) -> ClipInfo:
    info = _ffprobe_json(path)
    fmt = info.get("format", {})
    video = next((s for s in info.get("streams", [])
                  if s.get("codec_type") == "video"), {})

    # 时长以视频流为准（个别文件音视频长度不一致，音轨不可信）
    duration = 0.0
    try:
        duration = float(video.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    fps = 0.0
    num, _, den = str(video.get("avg_frame_rate", "0/1")).partition("/")
    if den and float(den):
        fps = float(num) / float(den)
    if duration <= 0 and fps > 0:
        duration = float(video.get("nb_frames") or 0) / fps
    if duration <= 0:
        duration = float(fmt.get("duration") or 0)

    # 录制开始时刻：优先容器 creation_time（相机写入），缺失时用 mtime - 时长兜底
    start = _parse_utc(fmt.get("tags", {}).get("creation_time", "")) or \
        _parse_utc(video.get("tags", {}).get("creation_time", ""))
    source = "creation_time"
    if start is None:
        start = datetime.fromtimestamp(path.stat().st_mtime) - timedelta(seconds=duration)
        source = "mtime"

    return ClipInfo(
        path=path, start=start, duration=duration,
        width=int(video.get("width") or 1920),
        height=int(video.get("height") or 1080),
        fps=fps, start_source=source,
    )


# ─────────────────────── 轨迹时间轴 ───────────────────────

class TrackClock:
    """KML 轨迹的绝对时间轴。

    该 KML 没有 <gx:when>，用逐点瞬时速度积分出相对时间，再按
    EndTime-BeginTime 归一化，保证首尾与真实墙钟对齐。
    """

    def __init__(self, kml_path: Path):
        self.kml_path = Path(kml_path)
        points, meta = R.parse_kml(self.kml_path)
        self.points = points
        self.begin = datetime.fromtimestamp(meta["begin_ms"] / 1000.0, CST).replace(tzinfo=None)
        self.wall_s = max(0.0, (meta["end_ms"] - meta["begin_ms"]) / 1000.0)
        self.distance_m = meta["distance_m"]

        speeds = meta.get("speeds") or [0.0] * len(points)
        self.dist = np.array(R.compute_cumulative_distance(points), dtype=float)
        self.elev = np.array([p[2] for p in R.smooth_elevation(points, 7)], dtype=float)

        raw_t = [0.0]
        for i in range(1, len(points)):
            seg = max(self.dist[i] - self.dist[i - 1], 0.0)
            raw_t.append(raw_t[-1] + seg / max(float(speeds[i]), 0.3))
        span = raw_t[-1]
        scale = self.wall_s / span if span > 1e-6 else 0.0
        self.cum_t = np.array([t * scale for t in raw_t], dtype=float)
        if len(self.cum_t) and self.cum_t[-1] <= 0:
            self.cum_t = np.linspace(0.0, self.wall_s, len(points))

    def sample(self, t_since_begin: float) -> Tuple[float, float, float]:
        """返回 (浮点索引, 累计里程 m, 平滑海拔 m)。"""
        n = len(self.cum_t)
        if n == 1:
            return 0.0, float(self.dist[0]), float(self.elev[0])
        t = min(max(t_since_begin, 0.0), float(self.cum_t[-1]))
        i = int(np.searchsorted(self.cum_t, t, side="right") - 1)
        i = min(max(i, 0), n - 2)
        dt = self.cum_t[i + 1] - self.cum_t[i]
        frac = (t - self.cum_t[i]) / dt if dt > 1e-9 else 0.0
        return (i + frac,
                float(self.dist[i] + frac * (self.dist[i + 1] - self.dist[i])),
                float(self.elev[i] + frac * (self.elev[i + 1] - self.elev[i])))


# ─────────────────────── 现有仪表盘复用 ───────────────────────

def clip_range_note(clip: ClipInfo, clock: TrackClock,
                    shift_s: float = 0.0) -> str:
    """片段相对轨迹时间范围的说明；空串表示完全落在范围内。

    越界片段不会报错：frame() 会把时间夹到端点，整段或边界外部分
    冻结在起点 / 终点数据（里程、海拔、耗时、轨迹位置、进度一致冻结）。
    shift_s 为设备时钟校准值（秒），与渲染时使用同一个偏移。
    """
    start = (clip.start - clock.begin).total_seconds() + shift_s
    end = start + clip.duration
    if end <= 0:
        return "早于轨迹起点：整段按起点数据冻结"
    if start >= clock.wall_s:
        return "晚于轨迹终点：整段按终点数据冻结"
    if start < 0:
        return "跨越轨迹起点：起点前按起点数据冻结"
    if end > clock.wall_s:
        return "跨越轨迹终点：终点后按终点数据冻结"
    return ""


def find_style_source(explicit: str = "") -> Path | None:
    """定位仪表盘样式：显式指定优先，否则取上次工程的设置。"""
    if explicit:
        return Path(explicit)
    try:
        cfg = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        last = cfg.get("last_project", "")
        if last and Path(last).exists():
            return Path(last)
    except (OSError, json.JSONDecodeError):
        pass
    return None


def apply_style(r: R.Renderer, cfg: dict, key_nodes: bool = False) -> None:
    """把工程文件里的仪表盘参数套到 Renderer 上（与 GUI 所见一致）。"""
    HS.apply_style(r, cfg, key_nodes=key_nodes)


class DashboardHud:
    """只复用 Renderer 的仪表盘组件（轨迹层/地图导航按开关绘制）。"""

    def __init__(self, kml_path: Path, width: int, height: int,
                 style_source: Path | None = None,
                 layout: dict | None = None):
        self.r = R.Renderer(kml_path, width, height)
        self.clock = TrackClock(kml_path)
        # 先套基础外观（上次工程），再把显式样式与画幅布局叠加在上面，
        # 这样 9:16 布局只改位置/尺寸、仍沿用 16:9 调好的配色与数据项。
        base = find_style_source()
        if base and base.exists():
            apply_style(self.r, json.loads(base.read_text(encoding="utf-8")))
        if style_source and style_source.exists():
            if not base or style_source.resolve() != base.resolve():
                apply_style(self.r, json.loads(style_source.read_text(encoding="utf-8")))
        # 共享样式先铺底，仅用于补齐工程里没存到的项；
        # 显式传了 style_source（命令行 --style）时以它为准，不覆盖。
        if style_source is None:
            shared = HS.load_style()
            if shared:
                nodes = HS.key_nodes_for(kml_path, shared)
                cfg = dict(shared)
                if nodes is not None:
                    # 用按 KML 解析出的节点覆盖文件里的“最近一份”，避免串项目
                    cfg["key_nodes"] = nodes
                HS.apply_style(self.r, cfg, overlay=True,
                               key_nodes=nodes is not None)
        if layout:
            # 工程保存的外观与布局最后生效：打开工程严格还原当时的样子，
            # 完整仪表盘后续改的共享样式不会改掉已有工程。
            apply_style(self.r, layout, key_nodes=True)
        # 轨迹图层：只画路线，不画地图
        self.show_trajectory = True
        if layout and "show_trajectory" in layout:
            self.show_trajectory = bool(layout["show_trajectory"])
        # 短仪表盘专用：心率每秒刷新一次（与完整仪表盘共用渲染层的实现，
        # 抖动种子取运动开始时间，保证同一 KML 每次渲染结果一致、多进程也一致）

    def _hr_display(self, play_s: float, idx_f: float) -> float | None:
        """当前播放秒对应的显示心率：每秒换一个抖动值，秒内保持不变。"""
        hr = self.r.hr_display_at(play_s)
        return hr if hr and hr > 0 else None

    def frame(self, t_since_begin: float) -> Image.Image:
        r = self.r
        # 越界时间一律夹到轨迹时间范围：
        #   片头早于起点 → 冻结起点数据；片尾晚于终点 → 冻结终点数据；
        #   跨边界的片段在边界内仍按真实时间正常推进。
        t = min(max(t_since_begin, 0.0), self.clock.wall_s)
        idx_f, _, _ = self.clock.sample(t)
        idx_f = max(0.0, min(len(r.points) - 1, idx_f))
        elapsed = t

        img = Image.new("RGBA", (r.width, r.height), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        if self.show_trajectory:
            r._draw_track_layer(img, d, idx_f)
        r._draw_panel(
            d,
            R.interp_at(r.cum_ascent, idx_f),
            R.interp_at(r.cum_dist, idx_f) / 1000.0,
            elapsed,                      # 运动耗时按真实墙钟，保证与视频同步
            r._interp_elev(idx_f),
            R.interp_at(r.slope_pct, idx_f),
            R.interp_at(r.pace_s, idx_f),
        )
        if getattr(r, "show_slope_gauge", False):
            r._draw_slope_gauge(img, idx_f)
        if getattr(r, "show_progress_ring", False):
            r._draw_progress_ring(img, idx_f)
        # 实时地图导航（勾选后与完整仪表盘同一套绘制，含瓦片与轨迹叠加）
        if getattr(r, "show_map", False):
            r._draw_map(img, d, idx_f)
        if getattr(r, "show_elev_profile", False):
            r._draw_elev_profile(img, d, idx_f)
        if getattr(r, "show_heart_card", False):
            r.hr_display = self._hr_display(t_since_begin, idx_f)
            r._draw_heart_card(img, idx_f)
            r.hr_display = None
        return img


# ─────────────────────── 视频输出 ───────────────────────

class RenderCancelled(Exception):
    """用户在批量输出过程中点了取消。"""


def _ffmpeg() -> str:
    return R._ffmpeg_exe()


def auto_jobs() -> int:
    """逐帧渲染的并行进程数：按物理核数估算。

    HUD 是 Pillow 在 Python 层逐帧绘制，受 GIL 限制只能用多进程；
    超线程对这类负载收益很小，因此取逻辑核数的一半并封顶，
    避免进程过多时内存与磁盘写入互相拖慢。
    """
    return max(1, min((os.cpu_count() or 4) // 2, 12))


# 中间帧只是喂给 ffmpeg 的临时文件，低压缩级别换取更快的落盘速度
FRAME_PNG_LEVEL = 1

_ENCODERS: dict[str, bool] = {}


def has_nvenc() -> bool:
    """当前 ffmpeg 是否带 NVIDIA 硬件编码器（结果缓存，只探测一次）。"""
    if "nvenc" not in _ENCODERS:
        try:
            out = subprocess.run(
                [_ffmpeg(), "-hide_banner", "-encoders"],
                capture_output=True, text=True, encoding="utf-8",
                errors="ignore", timeout=20)
            _ENCODERS["nvenc"] = "h264_nvenc" in (out.stdout or "")
        except (OSError, subprocess.SubprocessError):
            _ENCODERS["nvenc"] = False
    return _ENCODERS["nvenc"]


def _use_nvenc(encoder: str) -> bool:
    return encoder != "cpu" and has_nvenc()


def _video_encode_args(encoder: str, crf: int, preset: str) -> list[str]:
    """H.264 编码参数：显卡可用时走 NVENC，否则回到 libx264。"""
    if _use_nvenc(encoder):
        # NVENC 用 -cq 恒定质量；preset 是 p1(最快)~p7(最慢)。
        # NVENC 的 cq 刻度比 x264 的 crf 偏松，加 6 让文件体积接近 CPU 编码
        cq = min(32, int(crf) + 6)
        return ["-c:v", "h264_nvenc",
                "-preset", {"veryfast": "p1", "medium": "p4",
                            "slow": "p6"}.get(preset, "p4"),
                "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-crf", str(int(crf)), "-preset", preset,
            "-pix_fmt", "yuv420p"]


def _run_ffmpeg(argv: list[str], should_stop=None) -> tuple[int, str]:
    """运行 ffmpeg，支持中途取消；返回 (退出码, stderr)。"""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=err)
        try:
            while True:
                try:
                    code = proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if should_stop and should_stop():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        raise RenderCancelled
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        err.seek(0)
        return code, err.read().decode("utf-8", errors="ignore")


def fit_chain(width: int, height: int, fit: str = "crop",
              crop_x: float = 0.5, rotate: int = 0) -> str:
    """画面适配滤镜链（单输入 → 单输出，不含 [0:v] 前缀）。

    crop：等比放大铺满后按位置裁切（默认居中，会裁掉两侧）；
    blur：完整画面缩到画幅内，空余用同画面模糊放大填充（不丢画面内容）；
    rotate：先旋转画面（90/180/270），横屏素材转 90° 可完整放进竖屏。
    """
    pre = {90: "transpose=1,", 180: "hflip,vflip,", 270: "transpose=2,"}.get(
        int(rotate) % 360, "")
    if fit == "blur":
        return (f"{pre}split=2[bgs][fgs];"
                f"[bgs]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.06[bg];"
                f"[fgs]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    x = min(max(float(crop_x), 0.0), 1.0)
    return (f"{pre}scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}:(iw-ow)*{x:.4f}:0,setsar=1")


_WORKER: dict = {}


def _init_worker(kml_path: str, start_iso: str, width: int, height: int,
                 frames_dir: str, style_path: str, layout: dict | None,
                 shift_s: float = 0.0) -> None:
    hud = DashboardHud(Path(kml_path), width, height,
                       Path(style_path) if style_path else None, layout)
    _WORKER["hud"] = hud
    _WORKER["offset"] = ((datetime.fromisoformat(start_iso)
                          - hud.clock.begin).total_seconds() + shift_s)
    _WORKER["dir"] = Path(frames_dir)


def _render_one(task: Tuple[int, int]) -> int:
    f, fps = task
    _WORKER["hud"].frame(_WORKER["offset"] + f / fps).save(
        _WORKER["dir"] / f"{f:05d}.png", compress_level=FRAME_PNG_LEVEL)
    return f


def render_frames(clip: ClipInfo, clock: TrackClock, frames_dir: Path,
                  fps: int, width: int, height: int, jobs: int,
                  style_path: Path | None, layout: dict | None = None,
                  shift_s: float = 0.0, progress=None,
                  should_stop=None) -> int:
    """把整段视频的 HUD 逐帧渲染成透明 PNG，返回帧数。

    shift_s：录像设备时钟校准值（秒），正数表示整体向后（更晚）平移。
    progress：进度回调 progress(已渲染帧数, 总帧数)，用于界面进度条。
    should_stop：返回 True 时中断渲染并抛出 RenderCancelled。
    """
    offset = (clip.start - clock.begin).total_seconds() + shift_s
    total = max(1, int(round(clip.duration * fps)))
    frames_dir.mkdir(parents=True, exist_ok=True)

    if jobs > 1:
        count = 0
        ex = ProcessPoolExecutor(
            max_workers=jobs, initializer=_init_worker,
            initargs=(str(clock.kml_path), clip.start.isoformat(), width, height,
                      str(frames_dir), str(style_path) if style_path else "",
                      layout, shift_s),
        )
        try:
            for _ in ex.map(_render_one, [(f, fps) for f in range(total)],
                            chunksize=8):
                count += 1
                if progress and (count % 10 == 0 or count == total):
                    progress(count, total)
                if should_stop and should_stop():
                    raise RenderCancelled
        finally:
            ex.shutdown(wait=True, cancel_futures=True)
    else:
        hud = DashboardHud(clock.kml_path, width, height, style_path, layout)
        for f in range(total):
            hud.frame(offset + f / fps).save(frames_dir / f"{f:05d}.png",
                                             compress_level=FRAME_PNG_LEVEL)
            if progress and ((f + 1) % 10 == 0 or f + 1 == total):
                progress(f + 1, total)
            if should_stop and should_stop():
                raise RenderCancelled
    return total


def encode_mov(frames_dir: Path, out_path: Path, fps: int,
               should_stop=None, fmt: str = "mov") -> Path:
    """把透明 PNG 序列合成透明视频（只有编码，不负责渲染）。

    fmt="mov"  → PNG alpha，兼容性最好，体积最大；
    fmt="webm" → VP9 alpha，体积约为 MOV 的四分之一，少数软件可能不认透明。
    """
    if fmt == "webm":
        codec = ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                 "-crf", "32", "-b:v", "0", "-deadline", "realtime",
                 "-cpu-used", "8", "-row-mt", "1",
                 "-threads", str(auto_jobs())]
    else:
        codec = ["-c:v", "png"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    code, err = _run_ffmpeg(
        [_ffmpeg(), "-y", "-framerate", str(fps),
         "-i", str(Path(frames_dir) / "%05d.png"), *codec,
         "-r", str(fps), str(out_path)], should_stop)
    if code != 0:
        raise RuntimeError(f"ffmpeg 合成失败: {out_path.name}\n{err[-2000:]}")
    return out_path


def _bake_argv(clip: ClipInfo, frames_dir: Path, out_path: Path, fps: int,
               width: int, height: int, fit: str, crop_x: float, rotate: int,
               crf: int, preset: str, audio_kbps: int,
               encoder: str) -> list[str]:
    # 画面适配：裁切（默认居中）或完整画面 + 模糊底
    base = (f"[0:v]{fit_chain(width, height, fit, crop_x, rotate)}[b];"
            f"[b][1:v]overlay=0:0:format=auto[v]")
    return [_ffmpeg(), "-y", "-i", str(clip.path),
            "-framerate", str(fps), "-i", str(Path(frames_dir) / "%05d.png"),
            "-filter_complex", base,
            "-map", "[v]", "-map", "0:a?",
            *_video_encode_args(encoder, crf, preset),
            "-r", str(fps),
            "-c:a", "aac", "-b:a", f"{int(audio_kbps)}k",
            "-t", f"{clip.duration:.3f}",
            "-movflags", "+faststart", str(out_path)]


def encode_bake(clip: ClipInfo, frames_dir: Path, out_path: Path,
                fps: int, width: int, height: int,
                fit: str = "crop", crop_x: float = 0.5, rotate: int = 0,
                crf: int = 18, preset: str = "veryfast", audio_kbps: int = 192,
                encoder: str = "auto", should_stop=None) -> Path:
    """把 HUD 帧序列烧录进原片（只有编码，不负责渲染）。

    显卡编码在个别驱动上可能初始化失败：出错时自动回退 CPU 编码，
    避免整段输出失败。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    argv = _bake_argv(clip, frames_dir, out_path, fps, width, height,
                      fit, crop_x, rotate, crf, preset, audio_kbps, encoder)
    code, err = _run_ffmpeg(argv, should_stop)
    if code != 0 and _use_nvenc(encoder):
        argv = _bake_argv(clip, frames_dir, out_path, fps, width, height,
                          fit, crop_x, rotate, crf, preset, audio_kbps, "cpu")
        code, err = _run_ffmpeg(argv, should_stop)
    if code != 0:
        raise RuntimeError(f"ffmpeg 烧录失败: {out_path.name}\n{err[-2000:]}")
    return out_path


def render_clip(clip: ClipInfo, clock: TrackClock, out_path: Path,
                fps: int, width: int, height: int, jobs: int,
                style_path: Path | None,
                layout: dict | None = None,
                shift_s: float = 0.0, progress=None,
                should_stop=None) -> Path:
    """输出透明背景的 PNG alpha MOV 叠加层。"""
    with tempfile.TemporaryDirectory() as td:
        frames_dir = Path(td)
        render_frames(clip, clock, frames_dir, fps, width, height, jobs,
                      style_path, layout, shift_s, progress, should_stop)
        return encode_mov(frames_dir, out_path, fps, should_stop)


def bake_clip(clip: ClipInfo, clock: TrackClock, out_path: Path,
              fps: int, width: int, height: int, jobs: int,
              style_path: Path | None, layout: dict | None = None,
              fit: str = "crop", crop_x: float = 0.5,
              rotate: int = 0, shift_s: float = 0.0,
              crf: int = 18, preset: str = "veryfast",
              audio_kbps: int = 192, progress=None,
              should_stop=None, encoder: str = "auto") -> Path:
    """把 HUD 直接烧录进原片，输出带声音的完整新视频（H.264/AAC）。"""
    with tempfile.TemporaryDirectory() as td:
        frames_dir = Path(td)
        render_frames(clip, clock, frames_dir, fps, width, height, jobs,
                      style_path, layout, shift_s, progress, should_stop)
        return encode_bake(clip, frames_dir, out_path, fps, width, height,
                           fit, crop_x, rotate, crf, preset, audio_kbps,
                           encoder, should_stop)


def export_previews(clip: ClipInfo, clock: TrackClock, out_dir: Path,
                    width: int, height: int, style_path: Path | None,
                    count: int = 3, layout: dict | None = None,
                    fit: str = "crop", crop_x: float = 0.5,
                    rotate: int = 0, shift_s: float = 0.0) -> List[Path]:
    """把仪表盘叠到原视频真实画面上，导出 JPG 预览。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    hud = DashboardHud(clock.kml_path, width, height, style_path, layout)
    offset = (clip.start - clock.begin).total_seconds() + shift_s
    vf = fit_chain(width, height, fit, crop_x, rotate)
    paths: List[Path] = []
    for i in range(count):
        t = clip.duration * (i + 1) / (count + 1)
        frame_path = out_dir / f"_tmp_{clip.path.stem}_{i}.png"
        subprocess.run(
            [_ffmpeg(), "-y", "-ss", f"{t:.3f}", "-i", str(clip.path),
             "-frames:v", "1", "-vf", vf, str(frame_path)],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
        base = Image.open(frame_path).convert("RGBA")
        preview = Image.alpha_composite(base, hud.frame(offset + t)).convert("RGB")
        jpg = out_dir / f"hud_preview_{clip.path.stem}_{i + 1}.jpg"
        preview.save(jpg, quality=90)
        frame_path.unlink(missing_ok=True)
        paths.append(jpg)
    return paths


# ─────────────────────── CLI ───────────────────────

def scan_clips(folder: Path) -> List[ClipInfo]:
    clips = [probe_clip(p) for p in sorted(folder.iterdir())
             if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    clips.sort(key=lambda c: c.start)
    return clips


def main() -> None:
    ap = argparse.ArgumentParser(description="短视频实时仪表盘叠加层生成器")
    ap.add_argument("--folder", required=True, help="素材目录（含 KML 与短视频）")
    ap.add_argument("--kml", default="", help="KML 路径，默认取目录内第一个 .kml")
    ap.add_argument("--only", default="", help="只处理指定文件名，逗号分隔")
    ap.add_argument("--out-dir", default="", help="输出目录，默认 <folder>/_hud")
    ap.add_argument("--style", default="",
                    help="仪表盘样式来源（.kmlproj / 样式 json），默认取上次工程")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--ratio", default="16:9", choices=list(RATIOS),
                    help="画幅：16:9 横屏 / 9:16 竖屏（仅短视频叠加）")
    ap.add_argument("--width", type=int, default=0, help="覆盖画幅宽度")
    ap.add_argument("--height", type=int, default=0, help="覆盖画幅高度")
    ap.add_argument("--bake", action="store_true",
                    help="把仪表盘烧录进原片，输出完整新视频（带声音），而不是透明叠加层")
    ap.add_argument("--fit", default="crop", choices=["crop", "blur"],
                    help="竖屏画面适配：crop 铺满裁切（默认）/ blur 完整画面+模糊底")
    ap.add_argument("--crop-x", type=float, default=0.5,
                    help="裁切时的水平位置 0=最左 0.5=居中 1=最右")
    ap.add_argument("--rotate", type=int, default=None,
                    choices=[0, 90, 180, 270],
                    help="画面旋转角度；默认 9:16 转 90°（竖拍横存素材），16:9 不转")
    ap.add_argument("--shift", type=float, default=0.0,
                    help="设备时钟校准（秒）：正数整体向后平移，负数向前平移")
    ap.add_argument("--jobs", type=int, default=0,
                    help="并行渲染进程数，默认按 CPU 物理核数自动分配（最多 12）")
    ap.add_argument("--skip-existing", action="store_true", help="跳过已生成的输出")
    ap.add_argument("--list", action="store_true", help="只打印同步清单，不渲染")
    ap.add_argument("--preview-dir", default="", help="预览 JPG 输出目录（默认不导出）")
    ap.add_argument("--preview-count", type=int, default=3,
                    help="每段导出几张预览帧（1 = 只取中间一帧）")
    ap.add_argument("--preview-only", action="store_true",
                    help="只导出叠加后的预览 JPG，不渲染视频")
    args = ap.parse_args()

    folder = Path(args.folder)
    kml = Path(args.kml) if args.kml else next(folder.glob("*.kml"))
    out_dir = Path(args.out_dir) if args.out_dir else folder / "_hud"
    preview_dir = Path(args.preview_dir) if args.preview_dir else None
    if args.preview_only and preview_dir is None:
        preview_dir = folder / "_hud_preview"
    style_path = find_style_source(args.style)
    jobs = args.jobs or auto_jobs()
    width, height = RATIOS[args.ratio]
    width = args.width or width
    height = args.height or height
    layout = LAYOUT_9X16 if args.ratio == "9:16" else None
    rotate = args.rotate if args.rotate is not None else (
        90 if args.ratio == "9:16" else 0)

    clock = TrackClock(kml)
    print(f"KML: {kml.name}")
    print(f"  起点: {clock.begin:%Y-%m-%d %H:%M:%S}  墙钟时长: {R.format_duration(clock.wall_s)}")
    print(f"  轨迹点: {len(clock.points)}  里程: {clock.dist[-1] / 1000:.2f} km")
    print(f"  画幅: {args.ratio} {width}×{height}"
          f"{'（烧录完整视频）' if args.bake else '（透明叠加层）'}"
          f"  旋转 {rotate}°  适配 {args.fit}")
    print(f"  仪表盘样式: {style_path if style_path else 'Renderer 默认'}"
          f"{' + 9:16 布局' if layout else ''}")
    if args.shift:
        print(f"  时钟校准: {args.shift:+.1f} 秒")

    clips = scan_clips(folder)
    if args.only:
        wanted = {s.strip().lower() for s in args.only.split(",") if s.strip()}
        clips = [c for c in clips if c.path.name.lower() in wanted]
    if not clips:
        print("没有匹配的视频")
        return

    failures: List[Tuple[str, str]] = []
    for clip in clips:
        end = clip.start + timedelta(seconds=clip.duration)
        note = clip_range_note(clip, clock, args.shift)
        if args.list:
            mid = ((clip.start - clock.begin).total_seconds() + args.shift
                   + clip.duration / 2)
            _, dist_m, elev = clock.sample(mid)
            print(f"{clip.path.name:14s} {clip.start:%H:%M:%S}  {clip.duration:6.1f}s  "
                  f"{dist_m / 1000:5.2f} km  {elev:6.0f} m"
                  f"{'  [' + note + ']' if note else ''}")
            continue
        print(f"\n{clip.path.name}  {clip.start:%H:%M:%S} → {end:%H:%M:%S}  "
              f"{clip.duration:.1f}s  ({clip.start_source})"
              f"{'  [' + note + ']' if note else ''}")

        suffix = (f"_hud_{args.ratio.replace(':', 'x')}.mp4" if args.bake
                  else "_hud.mov")
        out = out_dir / f"{clip.path.stem}{suffix}"
        if args.preview_only:
            for p in export_previews(clip, clock, preview_dir, width,
                                     height, style_path,
                                     count=args.preview_count, layout=layout,
                                     fit=args.fit, crop_x=args.crop_x,
                                     rotate=rotate, shift_s=args.shift):
                print(f"  预览: {p}")
            continue
        if args.skip_existing and out.exists() and out.stat().st_size > 0:
            print(f"  跳过（已存在）: {out.name}")
            continue
        try:
            renderer_fn = bake_clip if args.bake else render_clip
            if args.bake:
                out = renderer_fn(clip, clock, out, args.fps, width, height,
                                  jobs, style_path, layout, args.fit,
                                  args.crop_x, rotate, args.shift)
            else:
                out = renderer_fn(clip, clock, out, args.fps, width, height,
                                  jobs, style_path, layout, args.shift)
        except Exception as exc:  # 单段失败不影响其余片段
            failures.append((clip.path.name, str(exc)))
            print(f"  ！渲染失败: {exc}")
            continue
        print(f"  → {out}  ({out.stat().st_size / 1024 / 1024:.1f} MB)")
        if preview_dir:
            for p in export_previews(clip, clock, preview_dir, width,
                                     height, style_path, layout=layout,
                                     shift_s=args.shift):
                print(f"  预览: {p}")

    if failures:
        print(f"\n完成（{len(failures)} 段失败）:")
        for name, err in failures:
            print(f"  ✗ {name}: {err.splitlines()[0]}")
    elif not args.list:
        print(f"\n全部完成: {len(clips)} 段")


if __name__ == "__main__":
    sys.exit(main())
