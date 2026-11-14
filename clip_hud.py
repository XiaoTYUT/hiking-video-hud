"""短视频实时仪表盘 HUD 叠加层生成器（demo）

把目录里每个短视频按容器内的 creation_time 对齐到 KML 轨迹，
逐帧渲染透明背景的仪表盘，输出 PNG alpha 编码的 MOV，供剪辑软件叠加。
"""

from __future__ import annotations

import argparse
import json
import math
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

CST = timezone(timedelta(hours=8))
VIDEO_EXT = {".mov", ".mp4", ".m4v"}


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
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})

    # 时长以视频流为准（DJI_0020 音视频长度不一致，音轨不可信）
    duration = 0.0
    try:
        duration = float(video.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        num, _, den = str(video.get("avg_frame_rate", "0/1")).partition("/")
        fps_ = float(num) / float(den) if den and float(den) else 0.0
        nb = float(video.get("nb_frames") or 0)
        if fps_ > 0 and nb > 0:
            duration = nb / fps_
    if duration <= 0:
        duration = float(fmt.get("duration") or 0)

    fps = 0.0
    num, _, den = str(video.get("avg_frame_rate", "0/1")).partition("/")
    if den and float(den):
        fps = float(num) / float(den)

    # 录制开始时刻：优先容器 creation_time（相机写入），缺失时用 mtime - 时长兜底
    tags = fmt.get("tags", {})
    start = _parse_utc(tags.get("creation_time", "")) or _parse_utc(video.get("tags", {}).get("creation_time", ""))
    source = "creation_time"
    if start is None:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
        start = mtime - timedelta(seconds=duration)
        source = "mtime"

    return ClipInfo(
        path=path,
        start=start,
        duration=duration,
        width=int(video.get("width") or 1920),
        height=int(video.get("height") or 1080),
        fps=fps,
        start_source=source,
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
            speed = max(float(speeds[i]), 0.3)
            raw_t.append(raw_t[-1] + seg / speed)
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
        elev = self.elev[i] + frac * (self.elev[i + 1] - self.elev[i])
        dist = self.dist[i] + frac * (self.dist[i + 1] - self.dist[i])
        return i + frac, float(dist), float(elev)


# ─────────────────────── HUD 绘制 ───────────────────────

CARD_W = 620
CARD_H = 292
MARGIN = 72
PAD = 32


def _clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


class HudRenderer:
    def __init__(self, clock: TrackClock, width: int = 1920, height: int = 1080):
        self.clock = clock
        self.width = width
        self.height = height
        self.x0 = MARGIN
        self.y0 = height - MARGIN - CARD_H
        self.chart = (self.x0 + PAD, self.y0 + 178, CARD_W - 2 * PAD, 86)

        self.f_label = R.load_font(22)
        self.f_value = R.load_font(50, bold=True)
        self.f_unit = R.load_font(20)
        self.f_small = R.load_font(20)

        self.accent = (86, 196, 255, 255)
        self.label_color = (150, 163, 180, 255)
        self.value_color = (245, 248, 252, 255)

        # 海拔剖面：横轴按累计里程铺满整个轨迹
        total = max(float(clock.dist[-1]), 1.0)
        cx, cy, cw, ch = self.chart
        lo, hi = float(clock.elev.min()), float(clock.elev.max())
        if hi - lo < 5.0:
            mid = (hi + lo) / 2
            lo, hi = mid - 2.5, mid + 2.5
        pad_y = (hi - lo) * 0.15
        lo, hi = lo - pad_y, hi + pad_y
        self.elev_lo, self.elev_hi = lo, hi
        self.profile = [
            (cx + (float(d) / total) * cw, cy + ch - ((float(e) - lo) / (hi - lo)) * ch)
            for d, e in zip(clock.dist, clock.elev)
        ]
        self.chart_total = total

    def _metric(self, d: ImageDraw.ImageDraw, x: int, y: int, label: str,
                value: str, unit: str, right: bool) -> None:
        if right:
            d.text((x, y), label, fill=self.label_color, font=self.f_label, anchor="ra")
            d.text((x, y + 82), value, fill=self.value_color,
                   font=self.f_value, anchor="rb")
            return
        d.text((x, y), label, fill=self.label_color, font=self.f_label, anchor="la")
        vb = d.textbbox((0, 0), value, font=self.f_value, anchor="lb")
        vw = vb[2] - vb[0]
        d.text((x, y + 82), value, fill=self.value_color, font=self.f_value, anchor="lb")
        if unit:
            d.text((x + vw + 8, y + 82), unit, fill=self.label_color,
                   font=self.f_unit, anchor="lb")

    def frame(self, t_since_begin: float) -> Image.Image:
        img = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        idx_f, dist_m, elev = self.clock.sample(t_since_begin)
        elapsed = min(max(t_since_begin, 0.0), self.clock.wall_s)

        # 卡片
        d.rounded_rectangle(
            [self.x0, self.y0, self.x0 + CARD_W, self.y0 + CARD_H],
            radius=26, fill=(12, 16, 24, 168),
            outline=(255, 255, 255, 38), width=2,
        )

        # 两列指标
        self._metric(d, self.x0 + PAD, self.y0 + 26, "累计里程",
                     f"{dist_m / 1000.0:.2f}", "km", right=False)
        self._metric(d, self.x0 + CARD_W - PAD, self.y0 + 26, "运动用时",
                     _clock(elapsed), "", right=True)

        # 轨迹进度条
        bar_x, bar_y = self.x0 + PAD, self.y0 + 132
        bar_w = CARD_W - 2 * PAD
        prog = min(max(dist_m / self.chart_total, 0.0), 1.0)
        d.rounded_rectangle([bar_x, bar_y, bar_x + bar_w, bar_y + 6],
                            radius=3, fill=(255, 255, 255, 26))
        if prog > 0:
            d.rounded_rectangle([bar_x, bar_y, bar_x + max(bar_w * prog, 6), bar_y + 6],
                                radius=3, fill=self.accent)

        # 海拔剖面
        cx, cy, cw, ch = self.chart
        d.text((cx, cy - 26), "海拔剖面", fill=self.label_color, font=self.f_small, anchor="la")
        d.text((cx + cw, cy - 26), f"当前 {elev:.0f} m",
               fill=self.value_color, font=self.f_small, anchor="ra")

        n = len(self.profile)
        cur = min(max(idx_f, 0.0), n - 1.0)
        k = int(math.floor(cur))
        frac = cur - k
        k2 = min(k + 1, n - 1)
        px = self.profile[k][0] + frac * (self.profile[k2][0] - self.profile[k][0])
        py = self.profile[k][1] + frac * (self.profile[k2][1] - self.profile[k][1])

        # 未走部分 + 已走部分
        d.line(self.profile, fill=(255, 255, 255, 70), width=3, joint="curve")
        walked = self.profile[: k + 1] + [(px, py)]
        if len(walked) >= 2:
            d.line(walked, fill=self.accent, width=3, joint="curve")
            d.polygon([(cx, cy + ch)] + walked + [(px, cy + ch)], fill=(86, 196, 255, 46))
        d.line([(cx, cy + ch), (cx + cw, cy + ch)], fill=(255, 255, 255, 34), width=1)

        # 游标
        d.ellipse([px - 10, py - 10, px + 10, py + 10], fill=(86, 196, 255, 60))
        d.ellipse([px - 5, py - 5, px + 5, py + 5], fill=(255, 255, 255, 255))
        d.ellipse([px - 3, py - 3, px + 3, py + 3], fill=self.accent)

        return img


# ─────────────────────── 视频输出 ───────────────────────

def _ffmpeg() -> str:
    return R._ffmpeg_exe()


_WORKER: dict = {}


def _init_worker(kml_path: str, start_iso: str, width: int, height: int,
                 frames_dir: str) -> None:
    clock = TrackClock(Path(kml_path))
    _WORKER["hud"] = HudRenderer(clock, width, height)
    _WORKER["offset"] = (datetime.fromisoformat(start_iso) - clock.begin).total_seconds()
    _WORKER["dir"] = Path(frames_dir)


def _render_one(task: Tuple[int, int]) -> int:
    f, fps = task
    _WORKER["hud"].frame(_WORKER["offset"] + f / fps).save(
        _WORKER["dir"] / f"{f:05d}.png")
    return f


def render_clip(clip: ClipInfo, clock: TrackClock, out_path: Path,
                fps: int = 30, width: int = 1920, height: int = 1080,
                jobs: int = 1) -> Path:
    offset = (clip.start - clock.begin).total_seconds()
    total = max(1, int(round(clip.duration * fps)))

    with tempfile.TemporaryDirectory() as td:
        frames_dir = Path(td)
        if jobs > 1:
            count = 0
            with ProcessPoolExecutor(max_workers=jobs, initializer=_init_worker,
                                     initargs=(str(clock.kml_path), clip.start.isoformat(),
                                               width, height, str(frames_dir))) as ex:
                for _ in ex.map(_render_one, [(f, fps) for f in range(total)],
                                chunksize=12):
                    count += 1
                    if count % 200 == 0:
                        print(f"  {clip.path.name} {count}/{total}", flush=True)
        else:
            hud = HudRenderer(clock, width, height)
            for f in range(total):
                hud.frame(offset + f / fps).save(frames_dir / f"{f:05d}.png")
                if (f + 1) % 60 == 0:
                    print(f"  {clip.path.name} {f + 1}/{total}", flush=True)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            _ffmpeg(), "-y",
            "-framerate", str(fps),
            "-i", str(frames_dir / "%05d.png"),
            "-c:v", "png",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="ignore")
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg 合成失败: {out_path.name}\n{res.stderr[-2000:]}")
    return out_path


def export_previews(clip: ClipInfo, clock: TrackClock, out_dir: Path,
                    fps: int = 30, width: int = 1920, height: int = 1080,
                    count: int = 3) -> List[Path]:
    """把 HUD 叠到原视频的真实画面上，导出 JPG 预览。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    hud = HudRenderer(clock, width, height)
    offset = (clip.start - clock.begin).total_seconds()
    paths: List[Path] = []
    for i in range(count):
        t = clip.duration * (i + 1) / (count + 1)
        frame_path = out_dir / f"_tmp_{clip.path.stem}_{i}.png"
        subprocess.run(
            [_ffmpeg(), "-y", "-ss", f"{t:.3f}", "-i", str(clip.path),
             "-frames:v", "1", "-vf", f"scale={width}:{height}",
             str(frame_path)],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
        base = Image.open(frame_path).convert("RGBA")
        overlay = hud.frame(offset + t)
        preview = Image.alpha_composite(base, overlay).convert("RGB")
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
    ap = argparse.ArgumentParser(description="短视频实时仪表盘 HUD 叠加层生成器")
    ap.add_argument("--folder", required=True, help="素材目录（含 KML 与短视频）")
    ap.add_argument("--kml", default="", help="KML 路径，默认取目录内第一个 .kml")
    ap.add_argument("--only", default="", help="只处理指定文件名，逗号分隔")
    ap.add_argument("--out-dir", default="", help="输出目录，默认 <folder>/_hud")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--jobs", type=int, default=0,
                    help="并行渲染进程数，默认 CPU 核数一半（最多 8）")
    ap.add_argument("--skip-existing", action="store_true", help="跳过已生成的输出")
    ap.add_argument("--list", action="store_true", help="只打印同步清单，不渲染")
    ap.add_argument("--preview-dir", default="", help="预览 JPG 输出目录（默认不导出）")
    args = ap.parse_args()

    jobs = args.jobs or max(1, min(8, (os.cpu_count() or 4) // 2))

    folder = Path(args.folder)
    kml = Path(args.kml) if args.kml else next(folder.glob("*.kml"))
    out_dir = Path(args.out_dir) if args.out_dir else folder / "_hud"
    preview_dir = Path(args.preview_dir) if args.preview_dir else None

    clock = TrackClock(kml)
    print(f"KML: {kml.name}")
    print(f"  起点: {clock.begin:%Y-%m-%d %H:%M:%S}  墙钟时长: {R.format_duration(clock.wall_s)}")
    print(f"  轨迹点: {len(clock.points)}  里程: {clock.dist[-1] / 1000:.2f} km")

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
        in_range = end > clock.begin and clip.start < clock.begin + timedelta(seconds=clock.wall_s)
        head = (f"\n{clip.path.name}  {clip.start:%H:%M:%S} → {end:%H:%M:%S}  "
                f"{clip.duration:.1f}s  ({clip.start_source})")
        if args.list:
            mid = (clip.start - clock.begin).total_seconds() + clip.duration / 2
            _, dist_m, elev = clock.sample(mid)
            print(f"{clip.path.name:14s} {clip.start:%H:%M:%S}  {clip.duration:6.1f}s  "
                  f"{dist_m / 1000:5.2f} km  {elev:6.0f} m"
                  f"{'' if in_range else '  [超出轨迹范围]'}")
            continue
        print(head + ("" if in_range else "  [超出轨迹时间范围]"))

        out = out_dir / f"{clip.path.stem}_hud.mov"
        if args.skip_existing and out.exists() and out.stat().st_size > 0:
            print(f"  跳过（已存在）: {out.name}")
            continue
        try:
            out = render_clip(clip, clock, out, args.fps, args.width, args.height, jobs)
        except Exception as exc:  # 单段失败不影响其余片段
            failures.append((clip.path.name, str(exc)))
            print(f"  ！渲染失败: {exc}")
            continue
        print(f"  → {out}  ({out.stat().st_size / 1024 / 1024:.1f} MB)")
        if preview_dir:
            for p in export_previews(clip, clock, preview_dir, args.fps,
                                     args.width, args.height):
                print(f"  预览: {p}")

    if failures:
        print(f"\n完成（{len(failures)} 段失败）:")
        for name, err in failures:
            print(f"  ✗ {name}: {err.splitlines()[0]}")
    elif not args.list:
        print(f"\n全部完成: {len(clips)} 段")


if __name__ == "__main__":
    sys.exit(main())
