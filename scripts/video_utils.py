"""Animations as video: the master MP4 kept in a project, and frames read back from it.

Every animation the builder receives (an MP4, or an animated GIF, WebP or PNG)
is stored as one master MP4: H.264 in 8-bit 4:2:0, Rec. 709 colours (the video
counterpart of sRGB), no sound, at most UPLOAD_MAX_DIMENSION on its longest
side. generate_image_variants.py then makes the light WebM and MP4 copies and
the poster the site shows, as it does for GIFs. ffmpeg comes with imageio-ffmpeg,
so neither the builder nor CI needs it installed.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction
from functools import reduce
from io import BytesIO
from math import gcd
from pathlib import Path
import re
import subprocess
import tempfile

import imageio_ffmpeg
from PIL import Image, ImageCms

from scripts.image_utils import SRGB_PROFILE, SRGB_PROFILE_BYTES


# What a project keeps: the master MP4.
VIDEO_SUFFIXES = {".mp4"}
# What the builder accepts and turns into a master: anything ffmpeg reads that
# phones, cameras and editors save. The first bytes tell the containers apart.
QUICKTIME_ATOMS = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
VIDEO_SIGNATURES = {
    ".mp4": "quicktime", ".m4v": "quicktime", ".mov": "quicktime",
    ".webm": "matroska", ".mkv": "matroska",
    ".avi": "avi",
}
VIDEO_UPLOAD_SUFFIXES = set(VIDEO_SIGNATURES)
# How an animation plays: over and over (the default), there and back,
# backwards, or once, stopping on its last frame. The site plays "pingpong" and
# "reverse" from copies made at build time: a browser cannot play video backwards.
LOOP_MODES = ("repeat", "pingpong", "reverse", "once")
BAKED_LOOPS = ("pingpong", "reverse")
# Rec. 709 primaries match sRGB, so a frame converted to sRGB keeps its colours.
# ffmpeg 7 writes the colour tags carried by the frames, so the filter sets them.
REC709_TAGS = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
# Scaling to the size limit never enlarges: the box is the smaller of the limit and the source.
RGB_TO_REC709 = "out_color_matrix=bt709:out_range=tv"
# HDR (iPhone HLG, PQ) mapped down to ordinary colours, or it looks washed out on the site.
HDR_TO_SDR = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)
HDR_TRANSFERS = ("arib-std-b67", "smpte2084")
# Browsers show a GIF frame of 0-10 ms for 100 ms; do the same.
SHORTEST_FRAME_MS = 20
DEFAULT_FRAME_MS = 100
# Frames of uneven length are laid on a steady beat of at most 50 frames a
# second: a repeated frame costs next to nothing in H.264, and players, looping
# and turning a video round all work best with a steady rate.
SHORTEST_PERIOD = Fraction(1, 50)
# Turning a video round holds the frames in memory, so it goes a piece at a time.
CHUNK_FRAMES = 60
# Near-lossless working copies, between the master and the site's videos.
WORKING_COPY = ["-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-pix_fmt", "yuv420p"]
TIMEOUT_SECONDS = 900


class VideoError(ValueError):
    """A video that cannot be used, with a message for the site's owner (in Russian)."""


@dataclass(frozen=True)
class VideoInfo:
    width: int
    height: int
    duration: float
    hdr: bool


def ffmpeg() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def run_ffmpeg(arguments: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        [ffmpeg(), "-hide_banner", "-nostdin", "-y", "-v", "error", *arguments],
        check=True, capture_output=True, timeout=TIMEOUT_SECONDS, **kwargs,
    )


def probe(path: Path) -> VideoInfo:
    """Size, length and HDR of the first video stream, read from ffmpeg's own report."""
    result = subprocess.run(
        [ffmpeg(), "-hide_banner", "-nostdin", "-i", str(path)],
        capture_output=True, text=True, errors="replace", timeout=60, check=False,
    )
    report = result.stderr
    stream = re.search(r"Stream #\d+:\d+.*?: Video: (?P<line>.*)", report)
    size = re.search(r", (\d+)x(\d+)\b", stream.group("line")) if stream else None
    if not stream or not size:
        raise VideoError("В файле не нашлось видео — возможно, он повреждён.")
    duration = re.search(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)", report)
    seconds = (int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])) if duration else 0.0
    width, height = int(size[1]), int(size[2])
    # Phones store portrait video lying down with a rotation flag; ffmpeg turns it upright.
    rotation = re.search(r"rotation of (-?\d+(?:\.\d+)?) degrees", report)
    if rotation and round(abs(float(rotation[1]))) % 180 == 90:
        width, height = height, width
    return VideoInfo(width, height, seconds, any(name in stream.group("line") for name in HDR_TRANSFERS))


def looks_like_video(suffix: str, content: bytes) -> bool:
    """Whether the file's first bytes are those of the container its extension names."""
    kind = VIDEO_SIGNATURES.get(suffix.lower())
    if kind == "quicktime":
        return content[4:8] in QUICKTIME_ATOMS
    if kind == "matroska":
        return content[:4] == b"\x1aE\xdf\xa3"
    if kind == "avi":
        return content[:4] == b"RIFF" and content[8:12] == b"AVI "
    return False


def scale_filter(max_dimension: int) -> str:
    return (
        f"scale=w='min({max_dimension},iw)':h='min({max_dimension},ih)'"
        f":force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos:{RGB_TO_REC709}"
    )


def master_arguments(
    max_dimension: int, crf: int, max_kbps: int, hdr: bool = False, rate: Fraction | None = None,
) -> list[str]:
    filters = (
        ([HDR_TO_SDR] if hdr else []) + ([f"fps={rate}"] if rate else [])
        + [scale_filter(max_dimension), "format=yuv420p", REC709_TAGS]
    )
    return [
        "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1",
        "-vf", ",".join(filters),
        "-c:v", "libx264", "-preset", "slow", "-crf", str(crf),
        # A ceiling for noisy footage, so a master stays far below GitHub's 100 MB file limit.
        "-maxrate", f"{max_kbps}k", "-bufsize", f"{max_kbps * 2}k",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ]


def encode_video_master(
    source: Path, output: Path, *, max_dimension: int, crf: int, max_kbps: int, max_seconds: float,
) -> VideoInfo:
    """Re-encode an uploaded video as the master MP4. Raises VideoError for unusable files."""
    info = probe(source)
    if info.duration > max_seconds:
        raise VideoError(
            f"Видео длится {round(info.duration)} с, а анимация может быть не длиннее {round(max_seconds)} с. "
            "Укоротите её и загрузите снова."
        )
    try:
        run_ffmpeg(["-i", str(source), *master_arguments(max_dimension, crf, max_kbps, info.hdr), str(output)])
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip().splitlines()[-1:] or [""]
        raise VideoError(f"Не получилось обработать видео ({detail[0]}).") from error
    except subprocess.TimeoutExpired as error:
        raise VideoError("Видео обрабатывается слишком долго — попробуйте файл покороче или поменьше.") from error
    return probe(output)


def to_srgb(frame: Image.Image) -> Image.Image:
    """A colour-managed frame (see image_utils.color_manage_image) in sRGB, flattened onto white."""
    profile = frame.info.get("icc_profile")
    if frame.mode != "RGBA":
        frame = frame.convert("RGBA")
    if profile and profile != SRGB_PROFILE_BYTES:
        alpha = frame.getchannel("A")
        frame = ImageCms.profileToProfile(
            frame.convert("RGB"), ImageCms.ImageCmsProfile(BytesIO(profile)), SRGB_PROFILE, outputMode="RGB",
        )
        frame.putalpha(alpha)
    # Video has no transparency; the site's pages are white.
    flat = Image.new("RGBA", frame.size, (255, 255, 255, 255))
    flat.alpha_composite(frame)
    return flat.convert("RGB")


def encode_frames_master(
    frames: Iterable[tuple[Image.Image, int]], output: Path, *, max_dimension: int, crf: int, max_kbps: int,
) -> VideoInfo:
    """The master MP4 of an animated image, from (sRGB frame, duration in ms) pairs.

    Frames go to disk one at a time, so a long animation never sits in memory
    whole. The video gets a steady frame rate (see SHORTEST_PERIOD): frames of
    uneven length in an MP4 come out with a wrong total length.
    """
    with tempfile.TemporaryDirectory(prefix="animation-") as directory:
        folder = Path(directory)
        lines = ["ffconcat version 1.0"]
        name = ""
        lengths = []
        for index, (frame, duration) in enumerate(frames):
            name = f"{index:05d}.png"
            frame.save(folder / name, "PNG", compress_level=1)
            milliseconds = round(duration) if duration and duration >= SHORTEST_FRAME_MS else DEFAULT_FRAME_MS
            lengths.append(milliseconds)
            lines += [f"file {name}", f"duration {milliseconds / 1000:.3f}"]
        if not name:
            raise VideoError("В анимации нет ни одного кадра.")
        # The concat reader ignores the last duration unless the file comes once more;
        # -t then ends the video where that last frame ends.
        lines.append(f"file {name}")
        (folder / "frames.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        rate = 1 / max(Fraction(reduce(gcd, lengths), 1000), SHORTEST_PERIOD)
        try:
            run_ffmpeg([
                "-f", "concat", "-safe", "0", "-i", str(folder / "frames.txt"),
                *master_arguments(max_dimension, crf, max_kbps, rate=rate),
                "-t", f"{sum(lengths) / 1000:.3f}", str(output),
            ])
        except subprocess.CalledProcessError as error:
            detail = error.stderr.decode(errors="replace").strip().splitlines()[-1:] or [""]
            raise VideoError(f"Не получилось превратить анимацию в видео ({detail[0]}).") from error
    return probe(output)


def first_frame(path: Path) -> Image.Image:
    """The video's first frame as an sRGB image (tagged, like color_manage_image's output)."""
    try:
        result = run_ffmpeg([
            "-i", str(path), "-frames:v", "1", "-vf", "scale=in_color_matrix=auto,format=rgb24",
            "-f", "image2pipe", "-c:v", "png", "-",
        ])
    except subprocess.CalledProcessError as error:
        raise VideoError("Видео повреждено: из него не читается первый кадр.") from error
    frame = Image.open(BytesIO(result.stdout))
    frame.load()
    frame = frame.convert("RGB")
    frame.info["icc_profile"] = SRGB_PROFILE_BYTES
    return frame


def frame_times(path: Path) -> tuple[list[Fraction], Fraction]:
    """When each frame of the first video stream starts, and when the last one ends, in seconds.

    Read from the packets without decoding, so it takes a moment even for a long video.
    """
    try:
        report = run_ffmpeg(["-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "framecrc", "-"], text=True).stdout
    except subprocess.CalledProcessError as error:
        raise VideoError("Видео повреждено: не читаются его кадры.") from error
    timebase = re.search(r"^#tb 0: (\d+)/(\d+)$", report, re.MULTILINE)
    packets = [line.split(",") for line in report.splitlines() if line and not line.startswith("#")]
    if not timebase or not packets:
        raise VideoError("В файле не нашлось видео — возможно, он повреждён.")
    unit = Fraction(int(timebase[1]), int(timebase[2]))
    starts = sorted((int(packet[2]), int(packet[3])) for packet in packets)
    times = [pts * unit for pts, _ in starts]
    last_start, last_length = starts[-1]
    return times, (last_start + max(last_length, 1)) * unit


def steady_rate(times: list[Fraction], end: Fraction) -> Fraction:
    """A frame rate that keeps every frame's moment: the video's own when its
    frames are even, else a beat that divides their lengths (at most 50 a second)."""
    lengths = [later - earlier for earlier, later in zip(times, [*times[1:], end])]
    # The last frame's length is the least reliable figure in a video file.
    body = [length for length in lengths[:-1] if length > 0] or [length for length in lengths if length > 0]
    if not body:
        return Fraction(10)
    if max(body) <= min(body) * Fraction(105, 100):
        return (1 / (sum(body) / len(body))).limit_denominator(1001)
    milliseconds = [max(1, round(length * 1000)) for length in lengths if length > 0]
    return 1 / max(Fraction(reduce(gcd, milliseconds), 1000), SHORTEST_PERIOD)


def bake_loop(source: Path, mode: str, output: Path, max_width: int) -> None:
    """The animation played backwards ("reverse") or there and back ("pingpong"),
    as a working copy (Matroska) that the site's videos are then made from.

    ffmpeg's reverse filter holds every frame in memory and keeps the frames'
    times in their old order, so the video is first laid on a steady beat, then
    cut at keyframes every CHUNK_FRAMES frames and turned round piece by piece.
    There and back leaves out the frame at each turn, which would show twice.
    """
    if mode not in BAKED_LOOPS:
        raise ValueError(f"Unknown baked loop: {mode}")
    rate = steady_rate(*frame_times(source))
    with tempfile.TemporaryDirectory(prefix="loop-") as directory:
        folder = Path(directory)
        forward = folder / "forward.mkv"
        run_ffmpeg([
            "-i", str(source), "-map", "0:v:0",
            "-vf", (
                f"fps={rate},scale=w='trunc(min({max_width},iw)/2)*2':h=-2:flags=lanczos:{RGB_TO_REC709},"
                f"format=yuv420p,{REC709_TAGS}"
            ),
            *WORKING_COPY, "-g", str(CHUNK_FRAMES), "-keyint_min", str(CHUNK_FRAMES), "-sc_threshold", "0",
            str(forward),
        ])
        frame_count = len(frame_times(forward)[0])
        # A tiny segment length cuts the copy at every keyframe.
        run_ffmpeg([
            "-i", str(forward), "-map", "0:v:0", "-c", "copy",
            "-f", "segment", "-segment_time", "0.001", "-reset_timestamps", "1", str(folder / "part-%05d.mkv"),
        ])
        backward = []
        for part in sorted(folder.glob("part-*.mkv"), reverse=True):
            turned = folder / f"backward-{part.name}"
            run_ffmpeg(["-i", str(part), "-vf", "reverse", *WORKING_COPY, str(turned)])
            backward.append(turned)
        order = ([forward] if mode == "pingpong" else []) + backward
        (folder / "order.txt").write_text(
            "ffconcat version 1.0\n" + "".join(f"file {path.name}\n" for path in order), encoding="utf-8",
        )
        if mode == "pingpong" and frame_count >= 3:
            keep = f"select='not(eq(n,{frame_count})+eq(n,{2 * frame_count - 1}))',"
        elif mode == "pingpong":
            keep = f"select='lt(n,{frame_count})',"
        else:
            keep = ""
        run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(folder / "order.txt"),
            "-vf", f"{keep}setpts=N/({rate}*TB)", "-fps_mode", "passthrough", *WORKING_COPY, str(output),
        ])
