#!/usr/bin/env python3
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import faulthandler
import functools
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import mimetypes
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from types import TracebackType
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener
import tomli
import yaml

from scripts import fonts, site_health
from scripts.image_utils import color_manage_image
from scripts.project_files import referenced_files
from scripts.site_publisher import GitCommandError, PublishError, Publisher
from scripts.video_utils import (
    LOOP_MODES, VIDEO_SUFFIXES, VIDEO_UPLOAD_SUFFIXES, VideoError, encode_frames_master, encode_video_master,
    first_frame, looks_like_video, to_srgb,
)

# Photos from an iPhone come as HEIC.
register_heif_opener()


ROOT = Path(__file__).resolve().parent.parent
BUILDER_DIR = ROOT / "site-builder"
PROJECT_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
IMAGE_EXTENSIONS = {
    ".gif": "GIF",
    ".jpeg": "JPEG",
    ".jpg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
}
# Uploads are converted (see save_image), so they may come in more formats than a project keeps.
UPLOAD_IMAGE_FORMATS = {
    **IMAGE_EXTENSIONS,
    ".apng": "PNG",
    ".avif": "AVIF",
    ".bmp": "BMP",
    ".heic": "HEIF",
    ".heif": "HEIF",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}
UPLOAD_HINT = "Подходят картинки JPG, PNG, WebP, GIF, HEIC, AVIF, TIFF, BMP и видео MP4, MOV, WebM, MKV, AVI."
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 100 * 1024 * 1024
MAX_VIDEO_BYTES = 500 * 1024 * 1024
# What a project folder may hold: images, and animations kept as MP4 (see video_utils).
PROJECT_FILE_SUFFIXES = IMAGE_EXTENSIONS.keys() | VIDEO_SUFFIXES
MAX_IMAGE_PIXELS = 80_000_000
MAX_ANIMATED_FRAMES = 300
LEGACY_COVER_KEYS = ("size", "columns", "rows")
SITE_IMAGES_DIRECTORY = Path("assets") / "images"
TRASH_DIRECTORY = ".builder-trash"
FONT_CATALOG_CACHE = Path(".builder-cache") / "google-fonts.json"
TEXT_ALIGNMENTS = ("left", "center", "right")
# Text places that no longer exist; saved choices for them are dropped quietly.
# The About window now takes the cover viewer's styles.
RETIRED_TEXT_PLACES = {"about_name", "about_role", "about_text"}
COLORS_DATA = Path("_data") / "colors.yml"
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")
TEXT_SIZE_RANGE = (8, 200)
# Site-wide images uploaded from the settings: kind -> longest side in pixels.
SITE_IMAGE_KINDS = {"portrait": 2560, "wordmark": 1600, "client": 800, "about": 2560}
SITE_IMAGE_PATH = re.compile(r"/assets/images/[^/]+\Z")
TRASH_NAME = re.compile(r"(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)-(?P<stamp>\d{8}-\d{6})")
THUMBNAIL_DIRECTORY = Path(".builder-cache") / "thumbnails"
THUMBNAIL_WIDTHS = (160, 480, 1200)
SERVER_SOURCES = (Path(__file__), Path(__file__).with_name("image_utils.py"), Path(__file__).with_name("video_utils.py"))


def source_fingerprint() -> tuple[float, ...]:
    return tuple(path.stat().st_mtime if path.exists() else 0 for path in SERVER_SOURCES)


STARTED_FINGERPRINT = source_fingerprint()
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
LAYOUT_DECIMALS = 4
LAYOUT_EPSILON = 5e-4  # about 0.06 px on the site; absorbs rounding of touching edges
# Covers can be "parked" on the builder's pasteboard around the 12-column canvas.
# Parked covers are saved but not shown on the site, and may overlap.
PASTEBOARD_SIDE = 6
PASTEBOARD_TOP = 3
PASTEBOARD_BOTTOM_LIMIT = 160
IMAGE_SETTINGS = tomli.loads((ROOT / "config" / "image_optimization.toml").read_text())
UPLOAD_MAX_DIMENSION = int(IMAGE_SETTINGS["upload_max_dimension"])
UPLOAD_WEBP_QUALITY = int(IMAGE_SETTINGS["upload_webp_quality"])
UPLOAD_VIDEO = {
    "max_dimension": UPLOAD_MAX_DIMENSION,
    "crf": int(IMAGE_SETTINGS["upload_video_crf"]),
    "max_kbps": int(IMAGE_SETTINGS["upload_video_max_kbps"]),
}
UPLOAD_VIDEO_MAX_SECONDS = float(IMAGE_SETTINGS["upload_video_max_seconds"])


class BuilderError(Exception):
    status = 400


class NotFoundError(BuilderError):
    status = 404


class ConflictError(BuilderError):
    status = 409


class BuildError(BuilderError):
    status = 500


class FoldedString(str):
    pass


class SiteConfigDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def preserve_config_styles(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: FoldedString(item) if key == "bio" and isinstance(item, str)
            else preserve_config_styles(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [preserve_config_styles(item) for item in value]
    return value


SiteConfigDumper.add_representer(
    FoldedString,
    lambda dumper, value: dumper.represent_scalar(
        "tag:yaml.org,2002:str",
        str(value),
        style=">",
    ),
)


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not PROJECT_SLUG.fullmatch(slug):
        raise ValueError("Project slug must use lowercase letters, numbers, and hyphens.")
    return slug


def plain_filename(filename: object, suffixes: set[str] | dict[str, str]) -> bool:
    return (
        isinstance(filename, str)
        and bool(filename)
        and filename not in {".", ".."}
        and Path(filename).name == filename
        and "/" not in filename
        and "\\" not in filename
        and not any(ord(character) < 32 for character in filename)
        and Path(filename).suffix.lower() in suffixes
    )


def validate_image_name(filename: str) -> str:
    if not plain_filename(filename, IMAGE_EXTENSIONS):
        raise ValueError("Use a plain image filename ending in JPG, PNG, WebP, or GIF.")
    return filename


def validate_media_name(filename: str) -> str:
    """A project file: an image, or an animation (kept as MP4)."""
    if not plain_filename(filename, PROJECT_FILE_SUFFIXES):
        raise ValueError("Подходят только картинки JPG, PNG, WebP, GIF и видео MP4.")
    return filename


def validate_upload_name(filename: str, videos: bool = True) -> str:
    """The name of an uploaded file, which is converted before it is kept."""
    if not plain_filename(filename, UPLOAD_IMAGE_FORMATS.keys() | (VIDEO_UPLOAD_SUFFIXES if videos else set())):
        raise ValueError(UPLOAD_HINT if videos else UPLOAD_HINT.split(" и видео")[0] + ".")
    return filename


def validate_loop(image: dict, filename: str) -> None:
    """How an animation plays (video_utils.LOOP_MODES); over and over, the default, is not written."""
    loop = image.get("loop")
    if loop is None:
        return
    if loop not in LOOP_MODES:
        raise ValueError(f"Неизвестный режим повтора анимации {filename}: {loop}.")
    if loop == "repeat":
        del image["loop"]


CYRILLIC_TO_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya", "і": "i", "ў": "u",
})


def normalize_upload_stem(filename: str) -> str:
    ascii_stem = (
        unicodedata.normalize("NFKD", Path(filename).stem.lower().translate(CYRILLIC_TO_LATIN))
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    return re.sub(r"[^a-z0-9]+", "-", ascii_stem).strip("-") or "image"


def parse_project(text: str) -> tuple[dict, str]:
    match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", text, re.DOTALL)
    if not match:
        raise ValueError("Project file must start with YAML front matter.")
    metadata = yaml.safe_load(match.group(1)) or {}
    if not isinstance(metadata, dict):
        raise ValueError("Project front matter must contain a YAML object.")
    images = metadata.get("images", [])
    if not isinstance(images, list) or any(not isinstance(image, dict) for image in images):
        raise ValueError("Project images must be a list of image objects.")
    return metadata, match.group(2)


def serialize_project(metadata: dict, content: str) -> str:
    front_matter = yaml.safe_dump(
        metadata,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    )
    return f"---\n{front_matter}---\n{content}"


def validate_home_gallery(config: dict) -> None:
    home_gallery = config.get("home_gallery")
    if not isinstance(home_gallery, dict):
        raise ValueError("home_gallery must be a settings object.")
    for setting in ("compact", "single_page"):
        if setting in home_gallery and not isinstance(home_gallery[setting], bool):
            raise ValueError(f"home_gallery.{setting} must be enabled or disabled.")
    gap = home_gallery.get("gap", "5px")
    if not isinstance(gap, str) or not gap.strip() or len(gap) > 40 or any(
        character in gap for character in "<>{};"
    ):
        raise ValueError("Home gallery gap must be a simple CSS length.")
    covers = home_gallery.get("covers")
    if not isinstance(covers, list):
        raise ValueError("home_gallery.covers must be a list.")
    seen_covers = set()
    layouts = []
    for cover in covers:
        if not isinstance(cover, dict):
            raise ValueError("Each home gallery cover must be an object.")
        project = validate_slug(cover.get("project", ""))
        filename = validate_media_name(cover.get("file", ""))
        legacy_keys = [key for key in LEGACY_COVER_KEYS if key in cover]
        if legacy_keys:
            raise ValueError(
                f"Home gallery cover {project}/{filename} uses removed keys {legacy_keys}; "
                "use x, y, width, and height."
            )
        layout = home_cover_layout(cover)
        parked = cover.get("parked", False)
        if not isinstance(parked, bool):
            raise ValueError("Home gallery cover parked must be enabled or disabled.")
        if parked:
            validate_parked_layout(layout)
        for coordinate in ("x", "y", "width", "height") if not parked else ():
            value = layout[coordinate]
            minimum = 0 if coordinate in {"x", "y"} else 0.5
            maximum = 12 if coordinate in {"x", "width", "height"} else 120
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not minimum <= value <= maximum
            ):
                raise ValueError(
                    f"Home gallery cover {coordinate} must be between {minimum} and {maximum}."
                )
        if not parked and layout["x"] + layout["width"] > 12:
            raise ValueError("Home gallery cover must stay within the 12-column canvas.")
        if not parked and layout["y"] + layout["height"] > 120:
            raise ValueError("Home gallery cover must stay within the 120-row canvas.")
        overlapping = None if parked else next((
            other for other in layouts
            if layout["x"] < other["x"] + other["width"] - LAYOUT_EPSILON
            and layout["x"] + layout["width"] > other["x"] + LAYOUT_EPSILON
            and layout["y"] < other["y"] + other["height"] - LAYOUT_EPSILON
            and layout["y"] + layout["height"] > other["y"] + LAYOUT_EPSILON
        ), None)
        if overlapping:
            raise ValueError(
                f"Home gallery covers must not overlap: {project}/{filename} and {overlapping['id']}."
            )
        if not parked:
            layouts.append({**layout, "id": f"{project}/{filename}"})
        if "crop" in cover and not isinstance(cover["crop"], bool):
            raise ValueError("Home gallery cover crop must be enabled or disabled.")
        for axis in ("crop_x", "crop_y"):
            coordinate = cover.get(axis, 50)
            if (
                isinstance(coordinate, bool)
                or not isinstance(coordinate, (int, float))
                or not 0 <= coordinate <= 100
            ):
                raise ValueError(f"Home gallery cover {axis} must be between 0 and 100.")
        identifier = (project, filename)
        if identifier in seen_covers:
            raise ValueError(f"Duplicate home gallery cover: {project}/{filename}.")
        seen_covers.add(identifier)
    excluded = config.get("exclude")
    if (
        not isinstance(excluded, list)
        or any(not isinstance(item, str) for item in excluded)
        or "site-builder" not in excluded
    ):
        raise ValueError("Keep site-builder in the Jekyll exclude list so the local editor is not published.")


def validate_parked_layout(layout: dict) -> None:
    for coordinate, value in layout.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Home gallery cover {coordinate} must be a number.")
    if not 0.5 <= layout["width"] <= 12 or not 0.5 <= layout["height"] <= 12:
        raise ValueError("Home gallery cover width and height must be between 0.5 and 12.")
    if layout["x"] < -PASTEBOARD_SIDE or layout["x"] + layout["width"] > 12 + PASTEBOARD_SIDE:
        raise ValueError("A parked cover must stay on the pasteboard beside the canvas.")
    if layout["y"] < -PASTEBOARD_TOP or layout["y"] + layout["height"] > PASTEBOARD_BOTTOM_LIMIT:
        raise ValueError("A parked cover must stay on the pasteboard.")


def round_cover_layout(cover: object) -> object:
    """Round layout numbers by edges, so touching covers stay touching and never overlap."""
    if not isinstance(cover, dict):
        return cover
    rounded = dict(cover)

    def is_number(value: object) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    for start, size in (("x", "width"), ("y", "height")):
        if is_number(cover.get(start)) and is_number(cover.get(size)):
            low = round(cover[start], LAYOUT_DECIMALS)
            high = round(cover[start] + cover[size], LAYOUT_DECIMALS)
            rounded[start] = low
            rounded[size] = round(high - low, LAYOUT_DECIMALS)
    for axis in ("crop_x", "crop_y"):
        if is_number(cover.get(axis)):
            rounded[axis] = round(cover[axis], LAYOUT_DECIMALS)
    return rounded


def locked(method):
    """Serialize repository writes so concurrent builder requests cannot interleave."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


SEARCH_CONSOLE_CODE = re.compile(r"[A-Za-z0-9_-]{20,100}")


def normalize_search_console(config: dict) -> None:
    """Keep only the Google Search Console verification code; the whole
    <meta name="google-site-verification" content="..."> tag may be pasted."""
    settings = config.get("search_console")
    if settings is None:
        return
    if not isinstance(settings, dict):
        raise ValueError("search_console must be a settings object.")
    value = settings.get("verification")
    if value is not None and not isinstance(value, str):
        raise ValueError("The Google Search Console code must be text.")
    if not value or not value.strip():
        config.pop("search_console", None)
        return
    match = re.search(r"""content\s*=\s*["']([^"']*)["']""", value)
    code = (match.group(1) if match else value).strip()
    if not SEARCH_CONSOLE_CODE.fullmatch(code):
        raise ValueError("The Google Search Console code should be the content of the google-site-verification tag.")
    config["search_console"] = {"verification": code}


def normalize_header_settings(config: dict) -> None:
    """Check the header wordmark, the Clients tab switch and the client list; drop empty or default values."""
    artist = config.get("artist")
    if isinstance(artist, dict):
        wordmark = artist.get("wordmark_image")
        if wordmark in (None, ""):
            artist.pop("wordmark_image", None)
        elif not isinstance(wordmark, str) or not SITE_IMAGE_PATH.match(wordmark):
            raise ValueError("The header wordmark must be an image under /assets/images.")
        photo = artist.get("about_photo")
        if photo in (None, ""):
            artist.pop("about_photo", None)
        elif not isinstance(photo, str) or not SITE_IMAGE_PATH.match(photo):
            raise ValueError("The About photo must be an image under /assets/images.")
        alt = artist.get("about_photo_alt")
        if alt is not None and not isinstance(alt, str):
            raise ValueError("The About photo description must be text.")
        if not (alt or "").strip():
            artist.pop("about_photo_alt", None)
        else:
            artist["about_photo_alt"] = alt.strip()
    # The Clients tab is on by default; only switching it off is stored.
    clients_tab = config.get("clients_tab", True)
    if not isinstance(clients_tab, bool):
        raise ValueError("clients_tab must be true or false.")
    if clients_tab:
        config.pop("clients_tab", None)
    clients = config.get("clients")
    if clients is None:
        return
    if not isinstance(clients, list):
        raise ValueError("Clients must be a list.")
    normalized = []
    for client in clients:
        if not isinstance(client, dict) or not isinstance(client.get("logo"), str) or not SITE_IMAGE_PATH.match(client["logo"]):
            raise ValueError("Each client needs a logo image under /assets/images.")
        name = client.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("A client caption must be text.")
        entry = {"logo": client["logo"]}
        if name and name.strip():
            entry["name"] = name.strip()
        normalized.append(entry)
    if normalized:
        config["clients"] = normalized
    else:
        config.pop("clients", None)


# Builder look settings (Оформление) in _config.yml appearance: name -> default.
APPEARANCE_DEFAULTS = {
    "header_transition": 0,    # px of fade from the header colour into the page
    "header_smoothness": 50,   # %: 0 an even fade, 100 soft at both ends
    "header_line": True,       # the thin line under the header
    "hover_height": 15,        # least height of the strip over a hovered cover
    "hover_height_unit": "%",  # of the cover's height, or px
}
APPEARANCE_RANGES = {"header_transition": (0, 400), "header_smoothness": (0, 100)}
HOVER_HEIGHT_RANGES = {"%": (0, 100), "px": (0, 600)}


def normalize_appearance(config: dict) -> None:
    """Check the header fade, header line and hover strip height; keep only values that differ
    from the defaults (a height in px is always kept with its unit)."""
    settings = config.get("appearance")
    if settings is None:
        return
    if not isinstance(settings, dict):
        raise ValueError("appearance must be a settings object.")
    unknown = set(settings) - set(APPEARANCE_DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown appearance setting: {sorted(unknown)[0]}.")
    unit = settings.get("hover_height_unit", "%")
    if unit not in HOVER_HEIGHT_RANGES:
        raise ValueError("The hover strip height is in % or px.")
    ranges = {**APPEARANCE_RANGES, "hover_height": HOVER_HEIGHT_RANGES[unit]}
    normalized = {}
    for name, default in APPEARANCE_DEFAULTS.items():
        value = settings.get(name)
        if value in (None, ""):
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false.")
        elif name in ranges:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number.")
            low, high = ranges[name]
            if not low <= value <= high:
                raise ValueError(f"Значение должно быть от {low} до {high}.")
            value = int(value) if float(value).is_integer() else round(float(value), 1)
        normalized[name] = value
    if normalized.get("hover_height_unit") == "px":
        normalized.setdefault("hover_height", 48)
    else:
        normalized.pop("hover_height_unit", None)
    normalized = {
        name: value for name, value in normalized.items()
        if value != APPEARANCE_DEFAULTS[name] or (name == "hover_height" and unit == "px")
    }
    if normalized:
        config["appearance"] = normalized
    else:
        config.pop("appearance", None)


# Where the photo and text sit in the About dialog (_config.yml about_layout): name -> default.
# photo_width is the photo's share of the window in %; absent means the default columns.
ABOUT_LAYOUT_CHOICES = {
    "photo_side": ("left", "right"),
    "photo_position": ("center", "top", "bottom"),
    "text_position": ("center", "top", "bottom"),
    "mobile_photo": ("above", "below"),
}
ABOUT_PHOTO_WIDTH_RANGE = (30, 70)


def normalize_about_layout(config: dict) -> None:
    """Check the About layout; keep only values that differ from the defaults."""
    layout = config.get("about_layout")
    if layout is None:
        return
    if not isinstance(layout, dict):
        raise ValueError("about_layout must be a settings object.")
    unknown = set(layout) - set(ABOUT_LAYOUT_CHOICES) - {"photo_width", "photo_fill"}
    if unknown:
        raise ValueError(f"Unknown About layout setting: {sorted(unknown)[0]}.")
    normalized = {}
    for name, choices in ABOUT_LAYOUT_CHOICES.items():
        value = layout.get(name)
        if value in (None, ""):
            continue
        if value not in choices:
            raise ValueError(f"{name} must be one of {', '.join(choices)}.")
        if value != choices[0]:
            normalized[name] = value
    width = layout.get("photo_width")
    if width not in (None, ""):
        low, high = ABOUT_PHOTO_WIDTH_RANGE
        if isinstance(width, bool) or not isinstance(width, (int, float)) or not low <= width <= high:
            raise ValueError(f"Ширина фото должна быть от {low} до {high}%.")
        normalized["photo_width"] = int(round(width))
    fill = layout.get("photo_fill")
    if fill not in (None, False):
        if fill is not True:
            raise ValueError("photo_fill must be true or false.")
        normalized["photo_fill"] = True
    if normalized:
        config["about_layout"] = normalized
    else:
        config.pop("about_layout", None)


def home_cover_layout(cover: dict) -> dict:
    return {key: cover.get(key) for key in ("x", "y", "width", "height")}


def validate_home_gallery_references(config: dict, projects: list[dict]) -> None:
    selected = {
        (project["slug"], image["file"])
        for project in projects
        for image in project["metadata"].get("images", [])
        if image.get("cover") is True
    }
    configured = {
        (cover["project"], cover["file"])
        for cover in config["home_gallery"]["covers"]
    }
    if configured != selected:
        missing = sorted(selected - configured)
        stale = sorted(configured - selected)
        details = []
        if missing:
            details.append(f"missing selected covers: {missing}")
        if stale:
            details.append(f"covers no longer selected: {stale}")
        raise ValueError("Home gallery cover list is out of sync (" + "; ".join(details) + ").")


def sync_project_covers(covers: list[dict], slug: str, images: list[dict]) -> list[dict]:
    """Keep home covers in step with a project's `cover: true` images; new covers go below the rest."""
    selected_files = {image["file"] for image in images if image.get("cover") is True}
    retained = [
        cover for cover in covers
        if cover["project"] != slug or cover["file"] in selected_files
    ]
    existing = {(cover["project"], cover["file"]) for cover in retained}
    for image in images:
        identifier = (slug, image["file"])
        if image.get("cover") is True and identifier not in existing:
            layout_y = max(
                (cover["y"] + cover["height"] for cover in retained if not cover.get("parked")),
                default=0,
            )
            retained.append({
                "project": slug,
                "file": image["file"],
                "x": 0,
                "y": layout_y,
                "width": 6,
                "height": 4,
                "crop": False,
                "crop_x": 50,
                "crop_y": 50,
            })
            existing.add(identifier)
    return [round_cover_layout(cover) for cover in retained]


def check_upload_image(filename: str, content: bytes) -> None:
    """Refuse an upload that is empty, too big, damaged or not what its name says."""
    filename = validate_upload_name(filename, videos=False)
    if not content or len(content) > MAX_IMAGE_BYTES:
        raise ValueError(f"Картинка пустая или больше {MAX_IMAGE_BYTES // 1024 // 1024} МБ.")

    expected_format = UPLOAD_IMAGE_FORMATS[Path(filename).suffix.lower()]
    try:
        with Image.open(BytesIO(content)) as probe_image:
            if probe_image.format != expected_format:
                raise ValueError("Содержимое картинки не совпадает с расширением файла.")
            if probe_image.width * probe_image.height > MAX_IMAGE_PIXELS:
                raise ValueError("Image dimensions exceed the 80-megapixel upload limit.")
            if getattr(probe_image, "n_frames", 1) > MAX_ANIMATED_FRAMES:
                raise ValueError(f"Animated images may contain at most {MAX_ANIMATED_FRAMES} frames.")
            probe_image.verify()
    except Image.DecompressionBombError as error:
        raise ValueError("Image dimensions exceed the upload limit.") from error
    except (OSError, SyntaxError) as error:
        raise ValueError("Картинка повреждена или в неизвестном формате.") from error


def upload_frames(filename: str, content: bytes, max_dimension: int):
    """Yield each checked, colour-managed frame of an uploaded image, scaled down, with its duration in ms."""
    check_upload_image(filename, content)
    try:
        with Image.open(BytesIO(content)) as image:
            for frame_index in range(getattr(image, "n_frames", 1)):
                image.seek(frame_index)
                duration = image.info.get("duration", 100)
                frame = color_manage_image(ImageOps.exif_transpose(image.copy()))
                frame.thumbnail(
                    (max_dimension, max_dimension),
                    Image.Resampling.LANCZOS,
                )
                yield frame, duration
    except Image.DecompressionBombError as error:
        raise ValueError("Image dimensions exceed the upload limit.") from error
    except ImageCms.PyCMSError as error:
        raise ValueError(f"Could not convert the embedded color profile: {error}") from error


def convert_upload(filename: str, content: bytes, max_dimension: int = UPLOAD_MAX_DIMENSION) -> bytes:
    """Validate an uploaded image and return it as color-managed WebP, keeping animation."""
    frames, durations = [], []
    for frame, duration in upload_frames(filename, content, max_dimension):
        frames.append(frame)
        durations.append(duration)
    with Image.open(BytesIO(content)) as image:
        loop = image.info.get("loop", 0)

    output = BytesIO()
    frames[0].save(
        output,
        "WEBP",
        save_all=len(frames) > 1,
        append_images=frames[1:],
        duration=durations if len(frames) > 1 else durations[0],
        loop=loop,
        quality=UPLOAD_WEBP_QUALITY,
        method=6,
        icc_profile=frames[0].info["icc_profile"],
    )
    return output.getvalue()


def is_animation_upload(filename: str, content: bytes) -> bool:
    """A video, or an image with more than one frame (animated GIF, WebP, PNG or AVIF)."""
    if Path(filename).suffix.lower() in VIDEO_UPLOAD_SUFFIXES:
        return True
    try:
        with Image.open(BytesIO(content)) as image:
            return getattr(image, "n_frames", 1) > 1
    except (OSError, ValueError, Image.DecompressionBombError):
        return False  # convert_upload explains what is wrong with it


def convert_animation_upload(filename: str, content: bytes) -> bytes:
    """Store an animation as the project's master MP4 (see video_utils), whatever it came as.

    The site gets its light WebM and MP4 copies from this file when it is built.
    Animated WebP cannot be read by ffmpeg, so animated images go in frame by frame.
    """
    with tempfile.TemporaryDirectory(prefix="builder-upload-") as directory:
        output = Path(directory) / "master.mp4"
        suffix = Path(filename).suffix.lower()
        if suffix in VIDEO_UPLOAD_SUFFIXES:
            if not content or len(content) > MAX_VIDEO_BYTES:
                raise VideoError(f"Видео пустое или больше {MAX_VIDEO_BYTES // 1024 // 1024} МБ.")
            if not looks_like_video(suffix, content):
                raise VideoError(f"Это не видео {suffix[1:].upper()}: содержимое файла не совпадает с расширением.")
            source = Path(directory) / f"upload{suffix}"
            source.write_bytes(content)
            encode_video_master(source, output, **UPLOAD_VIDEO, max_seconds=UPLOAD_VIDEO_MAX_SECONDS)
        else:
            frames = ((to_srgb(frame), duration) for frame, duration in upload_frames(filename, content, UPLOAD_MAX_DIMENSION))
            encode_frames_master(frames, output, **UPLOAD_VIDEO)
        return output.read_bytes()


def available_filename(directory: Path, stem: str, suffix: str) -> str:
    """Return `stem.suffix`, or `stem-2.suffix`, `stem-3.suffix`... if it is taken."""
    candidate = f"{stem}{suffix}"
    counter = 2
    while (directory / candidate).exists():
        candidate = f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def dump_config(config: dict) -> str:
    return yaml.dump(
        preserve_config_styles(config),
        Dumper=SiteConfigDumper,
        allow_unicode=True,
        sort_keys=False,
        width=100,
    )


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(text)
        temporary_path.replace(path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def atomic_write_bytes(path: Path, content: bytes) -> None:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".upload",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
        temporary_path.replace(path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


@dataclass
class SiteRepository:
    root: Path
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    @property
    def config_path(self) -> Path:
        return self.root / "_config.yml"

    @property
    def projects_path(self) -> Path:
        return self.root / "projects"

    def project_path(self, slug: str) -> Path:
        return self.projects_path / validate_slug(slug) / "index.md"

    def project_directory(self, slug: str) -> Path:
        root = self.root.resolve()
        projects = self.projects_path.resolve()
        if not projects.is_relative_to(root):
            raise ValueError("Projects directory must stay inside the repository.")
        directory = self.project_path(slug).parent.resolve()
        if not directory.is_relative_to(projects):
            raise ValueError("Project directory must stay inside the projects folder.")
        return directory

    def read_config(self) -> dict:
        if not self.config_path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("Site configuration must stay inside the repository.")
        config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("_config.yml must contain a YAML object.")
        return config

    def list_projects(self) -> list[dict]:
        projects = []
        for project_file in sorted(self.projects_path.glob("*/index.md")):
            slug = project_file.parent.name
            project_directory = self.project_directory(slug)
            project_file = project_directory / "index.md"
            if not project_file.resolve().is_relative_to(project_directory):
                raise ValueError(f"Project metadata must stay inside its directory: {slug}")
            metadata, content = parse_project(project_file.read_text(encoding="utf-8"))
            projects.append({
                "slug": slug,
                "metadata": metadata,
                "content": content,
                "files": sorted(
                    path.name for path in project_file.parent.iterdir()
                    if path.is_file() and path.name != "index.md"
                    and path.suffix.lower() in PROJECT_FILE_SUFFIXES
                ),
                "versions": {
                    path.name: path.stat().st_mtime_ns for path in project_file.parent.iterdir()
                    if path.is_file() and path.suffix.lower() in PROJECT_FILE_SUFFIXES
                },
            })
        return projects

    def state(self) -> dict:
        return {
            "config": self.read_config(),
            "projects": self.list_projects(),
            "text_places": fonts.load_places(self.root),
            "fonts": [font["family"] for font in fonts.load_fonts(self.root)],
            "color_settings": self.color_settings(),
        }

    def color_settings(self) -> list[dict]:
        path = self.root / COLORS_DATA
        return (yaml.safe_load(path.read_text(encoding="utf-8")) or []) if path.is_file() else []

    def _normalize_colors(self, config: dict) -> None:
        """Check builder colours: known ids, #rrggbb colours, opacity 0-100 where it applies."""
        colors = config.get("colors") or {}
        if not isinstance(colors, dict):
            raise ValueError("Colours must be an object.")
        settings = {setting["id"]: setting for setting in self.color_settings()}
        normalized = {}
        for color_id, value in colors.items():
            setting = settings.get(color_id)
            if setting is None or not isinstance(value, dict):
                raise ValueError(f"Unknown colour setting: {color_id}.")
            entry = {}
            color = value.get("color")
            if color not in (None, ""):
                if not isinstance(color, str) or not HEX_COLOR.match(color):
                    raise ValueError(f"Цвет должен быть в виде #rrggbb, а не {color!r}.")
                entry["color"] = color.lower()
            match = value.get("match_background")
            if match is not None:
                if "match_background" not in setting or not isinstance(match, bool):
                    raise ValueError(f"«Как фон сайта» is not available for {color_id}.")
                if match != setting["match_background"]:
                    entry["match_background"] = match
            opacity = value.get("opacity")
            if opacity not in (None, ""):
                if "opacity" not in setting:
                    raise ValueError(f"Opacity is not available for {color_id}.")
                if isinstance(opacity, bool) or not isinstance(opacity, (int, float)) or not 0 <= opacity <= 100:
                    raise ValueError("Прозрачность должна быть от 0 до 100%.")
                entry["opacity"] = int(round(opacity))
            if entry:
                normalized[color_id] = entry
        if normalized:
            config["colors"] = normalized
        else:
            config.pop("colors", None)

    # ------------------------------------------------------------------
    # Fonts and text styles
    # ------------------------------------------------------------------
    def font_catalog(self) -> list[dict]:
        return [
            {"family": item["family"], "category": item["category"]}
            for item in fonts.catalog(self.root / FONT_CATALOG_CACHE)
        ]

    @locked
    def install_font(self, family: str) -> dict:
        fonts.install(self.root, family, fonts.catalog(self.root / FONT_CATALOG_CACHE))
        return {"fonts": [font["family"] for font in fonts.load_fonts(self.root)]}

    def _normalize_text_styles(self, config: dict) -> None:
        """Check builder text styles, drop empty values, and download any newly chosen font."""
        styles = config.get("text_styles") or {}
        if not isinstance(styles, dict):
            raise ValueError("Text styles must be an object.")
        places = {place["id"]: place for place in fonts.load_places(self.root)}
        installed = {font["family"] for font in fonts.load_fonts(self.root)}
        normalized = {}
        for place_id, style in styles.items():
            if place_id in RETIRED_TEXT_PLACES:
                continue
            place = places.get(place_id)
            if place is None or not isinstance(style, dict):
                raise ValueError(f"Unknown text place: {place_id}.")
            entry = {}
            font = style.get("font")
            if font:
                if not isinstance(font, str):
                    raise ValueError("A font must be a family name.")
                entry["font"] = font
            size = style.get("font_size")
            if size not in (None, ""):
                if isinstance(size, bool) or not isinstance(size, (int, float)):
                    raise ValueError("A text size must be a number.")
                if not TEXT_SIZE_RANGE[0] <= size <= TEXT_SIZE_RANGE[1]:
                    raise ValueError(f"Размер текста должен быть от {TEXT_SIZE_RANGE[0]} до {TEXT_SIZE_RANGE[1]} px.")
                entry["font_size"] = int(size) if float(size).is_integer() else round(float(size), 1)
            align = style.get("align")
            if align:
                if align not in TEXT_ALIGNMENTS or not place.get("align"):
                    raise ValueError(f"Alignment {align!r} is not available for {place_id}.")
                entry["align"] = align
            if entry:
                normalized[place_id] = entry
        if normalized:
            config["text_styles"] = normalized
        else:
            config.pop("text_styles", None)
        # Every font the site shows must be downloaded, including a default that
        # was removed while no place used it.
        missing = fonts.used_families(list(places.values()), normalized) - installed
        for family in sorted(missing):
            fonts.install(self.root, family, fonts.catalog(self.root / FONT_CATALOG_CACHE))

    @locked
    def save_config(self, config: dict) -> None:
        if not isinstance(config, dict):
            raise ValueError("Site settings must be an object.")
        home_gallery = config.get("home_gallery")
        if isinstance(home_gallery, dict) and isinstance(home_gallery.get("covers"), list):
            home_gallery["covers"] = [round_cover_layout(cover) for cover in home_gallery["covers"]]
        validate_home_gallery(config)
        validate_home_gallery_references(config, self.list_projects())
        normalize_header_settings(config)
        normalize_search_console(config)
        normalize_appearance(config)
        normalize_about_layout(config)
        self._normalize_colors(config)
        self._normalize_text_styles(config)
        atomic_write(self.config_path, dump_config(config))
        fonts.prune(self.root, config.get("text_styles") or {})

    @locked
    def save_home_gallery(self, covers: list[dict]) -> list[dict]:
        config = self.read_config()
        config["home_gallery"]["covers"] = covers
        self.save_config(config)
        return config["home_gallery"]["covers"]

    @locked
    def create_project(self, slug: str, title: str) -> dict:
        slug = validate_slug(slug)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Project title is required.")
        project_directory = self.project_directory(slug)
        project_file = project_directory / "index.md"
        if project_file.exists():
            raise ConflictError("A project with this slug already exists.")
        project_directory.mkdir(parents=True, exist_ok=True)
        metadata = {
            "layout": "project",
            "title": title.strip(),
            "description": "",
            "permalink": f"/projects/{slug}/",
            "images": [],
        }
        atomic_write(project_file, serialize_project(metadata, ""))
        return {"slug": slug, "metadata": metadata, "content": "", "files": []}

    def _prepare_project(self, slug: str, metadata: dict, content: str) -> tuple[Path, str]:
        """Validate a project edit and return its file and serialized text."""
        project_directory = self.project_directory(slug)
        project_file = project_directory / "index.md"
        if not project_file.is_file():
            raise NotFoundError("Project does not exist.")
        if not project_file.resolve().is_relative_to(project_directory):
            raise ValueError("Project metadata must stay inside its directory.")
        if not isinstance(metadata, dict):
            raise ValueError("Project metadata must be an object.")
        if metadata.get("layout") != "project":
            raise ValueError("Project layout must remain 'project'.")
        if not isinstance(metadata.get("title"), str) or not metadata["title"].strip():
            raise ValueError("Project title is required.")
        if not isinstance(content, str):
            raise ValueError("Project description must be text.")

        images = metadata.get("images", [])
        if not isinstance(images, list):
            raise ValueError("Project images must be a list.")
        for image in images:
            if not isinstance(image, dict):
                raise ValueError("Each project image must be an object.")
            filename = validate_media_name(image.get("file", ""))
            validate_loop(image, filename)
            if not isinstance(image.get("alt"), str) or not image["alt"].strip():
                raise ValueError(f"Image {filename} needs non-empty alt text.")
            image_path = (project_directory / filename).resolve()
            if not image_path.is_relative_to(project_directory) or not image_path.is_file():
                raise ValueError(f"Image file does not exist: {filename}")
        metadata["title"] = metadata["title"].strip()
        return project_file, serialize_project(metadata, content)

    def _write_files(self, files: dict[Path, str]) -> None:
        """Write several text files, restoring every previous version if any write fails."""
        previous = {path: path.read_text(encoding="utf-8") for path in files if path.is_file()}
        written = []
        try:
            for path, text in files.items():
                atomic_write(path, text)
                written.append(path)
        except BaseException:
            for path in written:
                if path in previous:
                    atomic_write(path, previous[path])
                else:
                    path.unlink(missing_ok=True)
            raise

    @locked
    def save_project(self, slug: str, metadata: dict, content: str) -> list[dict]:
        project_file, project_text = self._prepare_project(slug, metadata, content)
        config = self.read_config()
        config["home_gallery"]["covers"] = sync_project_covers(
            config["home_gallery"]["covers"], slug, metadata.get("images", []),
        )
        validate_home_gallery(config)
        projects = [project for project in self.list_projects() if project["slug"] != slug]
        projects.append({"slug": slug, "metadata": metadata})
        validate_home_gallery_references(config, projects)
        self._write_files({project_file: project_text, self.config_path: dump_config(config)})
        return config["home_gallery"]["covers"]

    @locked
    def save_all(self, config: dict, projects: list[dict]) -> dict:
        """Save site settings and any edited projects together, all or nothing."""
        if not isinstance(config, dict):
            raise ValueError("Site settings must be an object.")
        if not isinstance(projects, list):
            raise ValueError("Projects must be a list.")
        files = {}
        edited = {}
        for project in projects:
            if not isinstance(project, dict):
                raise ValueError("Each project must be an object.")
            slug = validate_slug(project.get("slug", ""))
            metadata = project.get("metadata")
            project_file, project_text = self._prepare_project(slug, metadata, project.get("content", ""))
            files[project_file] = project_text
            edited[slug] = metadata
        home_gallery = config.get("home_gallery")
        if not isinstance(home_gallery, dict) or not isinstance(home_gallery.get("covers"), list):
            raise ValueError("home_gallery.covers must be a list.")
        covers = [round_cover_layout(cover) for cover in home_gallery["covers"]]
        for slug, metadata in edited.items():
            covers = sync_project_covers(covers, slug, metadata.get("images", []))
        home_gallery["covers"] = covers
        validate_home_gallery(config)
        all_projects = [
            {"slug": project["slug"], "metadata": edited.get(project["slug"], project["metadata"])}
            for project in self.list_projects()
        ]
        validate_home_gallery_references(config, all_projects)
        normalize_header_settings(config)
        normalize_search_console(config)
        normalize_appearance(config)
        normalize_about_layout(config)
        self._normalize_colors(config)
        self._normalize_text_styles(config)
        files[self.config_path] = dump_config(config)
        self._write_files(files)
        fonts.prune(self.root, config.get("text_styles") or {})
        return self.state()

    @locked
    def delete_project(self, slug: str) -> dict:
        """Move a project folder to the ignored trash and drop its home covers."""
        project_directory = self.project_directory(slug)
        if not (project_directory / "index.md").is_file():
            raise NotFoundError("Project does not exist.")
        config = self.read_config()
        config["home_gallery"]["covers"] = [
            cover for cover in config["home_gallery"]["covers"] if cover["project"] != slug
        ]
        trash = self.root / TRASH_DIRECTORY
        trash.mkdir(exist_ok=True)
        destination = trash / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.move(str(project_directory), str(destination))
        try:
            atomic_write(self.config_path, dump_config(config))
        except BaseException:
            shutil.move(str(destination), str(project_directory))
            raise
        return self.state()

    @locked
    def delete_unlisted_image(self, slug: str, filename: str) -> dict:
        """Move an image that the project does not list to the ignored trash.

        Only files that neither the saved project nor a home cover uses can go,
        so nothing on the site breaks. They stay recoverable in
        .builder-trash/files/<slug>/ (and, once published, in git history).
        """
        image_path = self._image_path(slug, filename)
        metadata, _ = parse_project(self.project_path(slug).read_text(encoding="utf-8"))
        if image_path.name in referenced_files(metadata):
            raise ConflictError("This image is still in the project. Save or undo your changes first.")
        covers = self.read_config()["home_gallery"].get("covers") or []
        if any(cover.get("project") == slug and cover.get("file") == image_path.name for cover in covers):
            raise ConflictError("This image is still a home page cover.")
        destination = self.root / TRASH_DIRECTORY / "files" / slug / f"{time.strftime('%Y%m%d-%H%M%S')}-{image_path.name}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(image_path), str(destination))
        return {"deleted": image_path.name}

    def check_content(self, changed: list[str]) -> list[str]:
        """Problems that would stop the site from building, in plain Russian; empty when all is well.

        The builder already validates each save; this catches what can still slip
        through (files edited by hand, damaged images, a gallery out of sync).
        """
        problems: list[str] = []
        try:
            config = self.read_config()
            validate_home_gallery(config)
        except (OSError, ValueError, yaml.YAMLError) as error:
            problems.append(f"Настройки сайта повреждены и не читаются ({error}).")
            config = None
        if config is not None:
            artist = config.get("artist") or {}
            referenced = [
                ("Портрет", artist.get("portrait")),
                ("Надпись в шапке", artist.get("wordmark_image")),
                ("Фото в окне About", artist.get("about_photo")),
            ]
            referenced += [
                (f"Логотип клиента {client.get('name') or index}", client.get("logo"))
                for index, client in enumerate(config.get("clients") or [], 1) if isinstance(client, dict)
            ]
            for label, site_path in referenced:
                if site_path and not (self.root / str(site_path).lstrip("/")).is_file():
                    problems.append(f"{label}: нет файла {site_path} — загрузите картинку заново.")
        if config is not None:
            try:
                fonts.prune(self.root, config.get("text_styles") or {})
                problems.extend(f"Шрифты: {problem}" for problem in fonts.check(self.root))
            except (OSError, ValueError, yaml.YAMLError) as error:
                problems.append(f"Шрифты: не удалось проверить ({error}).")
        projects = []
        for project_file in sorted(self.projects_path.glob("*/index.md")):
            slug = project_file.parent.name
            try:
                metadata, _ = parse_project(project_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError):
                problems.append(f"Проект «{slug}»: файл описания повреждён.")
                continue
            title = str(metadata.get("title") or slug).strip()
            projects.append({"slug": slug, "metadata": metadata})
            if not str(metadata.get("title") or "").strip():
                problems.append(f"Проект «{slug}»: нет названия.")
            for image in metadata.get("images") or []:
                filename = str(image.get("file", "")) if isinstance(image, dict) else ""
                if not filename or not (project_file.parent / filename).is_file():
                    problems.append(f"Проект «{title}»: нет файла картинки {filename or '(без имени)'}.")
                elif not str(image.get("alt") or "").strip():
                    problems.append(f"Проект «{title}»: у картинки {filename} нет описания (alt).")
        if config is not None:
            try:
                validate_home_gallery_references(config, projects)
            except (KeyError, TypeError, ValueError):
                problems.append("Главная страница: список обложек не совпадает с отмеченными ★. Откройте вкладку «Главная» и сохраните.")
        for path in changed:
            file = self.root / path
            if file.suffix.lower() not in PROJECT_FILE_SUFFIXES or not file.is_file():
                continue
            try:
                if file.suffix.lower() in VIDEO_SUFFIXES:
                    first_frame(file)
                    continue
                with Image.open(file) as image:
                    image.verify()
            except VideoError:
                problems.append(f"Анимация {path} повреждена — загрузите её заново.")
            except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                problems.append(f"Картинка {path} повреждена — загрузите её заново.")
        return problems

    def list_trash(self) -> list[dict]:
        """Deleted projects that can still be brought back, newest first."""
        trash = self.root / TRASH_DIRECTORY
        items = []
        for directory in sorted(trash.glob("*/index.md")) if trash.is_dir() else []:
            folder = directory.parent
            match = TRASH_NAME.fullmatch(folder.name)
            if not match:
                continue
            try:
                metadata, _ = parse_project(directory.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError):
                metadata = {}
            items.append({
                "name": folder.name,
                "slug": match.group("slug"),
                "title": str(metadata.get("title") or match.group("slug")),
                "deleted": time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.strptime(match.group("stamp"), "%Y%m%d-%H%M%S")
                ),
            })
        return sorted(items, key=lambda item: item["deleted"], reverse=True)

    @locked
    def restore_project(self, name: str) -> dict:
        """Move a deleted project back from the trash; its covers must be starred again."""
        match = TRASH_NAME.fullmatch(name or "")
        if not match:
            raise NotFoundError("Project is not in the trash.")
        source = (self.root / TRASH_DIRECTORY / name).resolve()
        if not source.is_relative_to((self.root / TRASH_DIRECTORY).resolve()) or not source.is_dir():
            raise NotFoundError("Project is not in the trash.")
        destination = self.project_directory(match.group("slug"))
        if destination.exists():
            raise ConflictError("Проект с таким адресом уже есть. Переименуйте или удалите его сначала.")
        shutil.move(str(source), str(destination))
        return self.state()

    def save_image(self, slug: str, filename: str, content: bytes) -> str:
        """Store an upload in the project folder: a still image as WebP, an animation as MP4.

        Converting a video can take a minute, so it happens before taking the lock.
        """
        if not self.project_directory(slug).is_dir():
            raise NotFoundError("Project does not exist.")
        validate_upload_name(filename)
        if is_animation_upload(filename, content):
            return self._store_upload(slug, filename, convert_animation_upload(filename, content), ".mp4")
        return self._store_upload(slug, filename, convert_upload(filename, content), ".webp")

    @locked
    def _store_upload(self, slug: str, filename: str, converted: bytes, suffix: str) -> str:
        project_directory = self.project_directory(slug)
        if not project_directory.is_dir():
            raise NotFoundError("Project does not exist.")
        stored_filename = available_filename(project_directory, normalize_upload_stem(filename), suffix)
        atomic_write_bytes(project_directory / stored_filename, converted)
        return stored_filename

    @locked
    def save_site_image(self, kind: str, filename: str, content: bytes) -> str:
        """Store a portrait, wordmark or client logo under assets/images and return its site path."""
        if kind not in SITE_IMAGE_KINDS:
            raise NotFoundError("Unknown kind of site image.")
        converted = convert_upload(filename, content, SITE_IMAGE_KINDS[kind])
        directory = self.root / SITE_IMAGES_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        stored = available_filename(directory, f"{kind}-{normalize_upload_stem(filename)}", ".webp")
        atomic_write_bytes(directory / stored, converted)
        return f"/{SITE_IMAGES_DIRECTORY.as_posix()}/{stored}"

    def save_portrait(self, filename: str, content: bytes) -> str:
        return self.save_site_image("portrait", filename, content)

    def read_site_image(self, site_path: str) -> tuple[bytes, str]:
        """Read an image under assets/images by its site path, e.g. /assets/images/avatar.png."""
        directory = (self.root / SITE_IMAGES_DIRECTORY).resolve()
        filename = validate_image_name(Path(site_path or "").name)
        if site_path.lstrip("/") != f"{SITE_IMAGES_DIRECTORY.as_posix()}/{filename}":
            raise NotFoundError("Only images under /assets/images can be shown.")
        path = (directory / filename).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            raise NotFoundError("Image file does not exist.")
        return path.read_bytes(), mimetypes.guess_type(filename)[0] or "application/octet-stream"

    def _image_path(self, slug: str, filename: str) -> Path:
        filename = validate_media_name(filename)
        directory = self.project_directory(slug)
        resolved_image = (directory / filename).resolve()
        if not resolved_image.is_relative_to(directory) or not resolved_image.is_file():
            raise NotFoundError("Image file does not exist.")
        return resolved_image

    def read_image(self, slug: str, filename: str) -> tuple[bytes, str]:
        image_path = self._image_path(slug, filename)
        return image_path.read_bytes(), mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"

    def read_thumbnail(self, slug: str, filename: str, width: int) -> tuple[bytes, str]:
        """A small color-managed WebP preview for the builder, cached on disk by file version."""
        if width not in THUMBNAIL_WIDTHS:
            raise ValueError(f"Preview width must be one of {THUMBNAIL_WIDTHS}.")
        image_path = self._image_path(slug, filename)
        version = image_path.stat().st_mtime_ns
        cached = self.root / THUMBNAIL_DIRECTORY / slug / f"{image_path.name}.{width}.{version}.webp"
        if not cached.is_file():
            if image_path.suffix.lower() in VIDEO_SUFFIXES:
                preview = first_frame(image_path)
            else:
                with Image.open(image_path) as image:
                    preview = color_manage_image(ImageOps.exif_transpose(image))
            preview.thumbnail((width, width), Image.Resampling.LANCZOS)
            output = BytesIO()
            preview.save(output, "WEBP", quality=82, method=4, icc_profile=preview.info.get("icc_profile"))
            cached.parent.mkdir(parents=True, exist_ok=True)
            for stale in cached.parent.glob(f"{image_path.name}.{width}.*.webp"):
                stale.unlink(missing_ok=True)
            atomic_write_bytes(cached, output.getvalue())
        return cached.read_bytes(), "image/webp"

    def build_site(self) -> str:
        commands = (
            [sys.executable, "-m", "scripts.generate_image_variants"],
            ["bundle", "exec", "jekyll", "build"],
            [sys.executable, "-m", "scripts.prune_unused_assets", "--site-dir", "_site"],
        )
        output = []
        for command in commands:
            try:
                result = subprocess.run(
                    command,
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
            except FileNotFoundError as error:
                raise BuildError(f"Build tool is unavailable: {error.filename}") from error
            except subprocess.TimeoutExpired as error:
                raise BuildError(f"Build timed out while running {' '.join(command)}.") from error
            command_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
            output.append(command_output)
            if result.returncode:
                detail = command_output[-3000:].strip()
                raise BuildError(f"{' '.join(command)} failed:\n{detail}")
        return "\n".join(output)[-3000:]


RUN_MARKER = Path(".builder-cache") / "builder.pid"
# Requests slower than this are logged even when they succeed.
SLOW_REQUEST_SECONDS = 5.0
# Browsers ask for these on their own; their absence is no problem.
UNLOGGED_MISSES = ("/favicon.ico", "/.well-known/")
CLIENT_LOG_LIMIT = 2000
INTERNAL_ERROR = (
    "Внутренняя ошибка конструктора, подробности записаны в журнал. Попробуйте ещё раз; если повторится — "
    "на вкладке «Публикация» нажмите «Скопировать отчёт» и отправьте его тому, кто помогает с сайтом."
)


def log(message: str, level: str = "") -> None:
    """Write one timestamped entry to the builder's log.

    The log is stderr, which the Mac launcher appends to .builder-cache/builder.log.
    Problems carry the level ERROR or WARN, so they can be found by searching for it.
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = message.strip().replace("\n", "\n    ")
    print(f"{stamp} {level} {text}" if level else f"{stamp} {text}", file=sys.stderr, flush=True)


def log_uncaught(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    if issubclass(kind, KeyboardInterrupt):
        return
    log("The builder stopped on an error:\n" + "".join(traceback.format_exception(kind, error, trace)), "ERROR")


def log_thread_error(arguments: threading.ExceptHookArgs) -> None:
    if arguments.exc_type is SystemExit:
        return
    trace = "".join(traceback.format_exception(arguments.exc_type, arguments.exc_value, arguments.exc_traceback))
    log(f"Error in background thread {arguments.thread.name if arguments.thread else '?'}:\n{trace}", "ERROR")


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def note_previous_run(root: Path) -> None:
    """Log when the previous builder vanished without stopping: killed by macOS, crashed, or the Mac lost power.

    A running builder keeps RUN_MARKER and removes it when it stops properly.
    """
    marker = root / RUN_MARKER
    try:
        previous = json.loads(marker.read_text(encoding="utf-8"))
        pid = int(previous["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if pid != os.getpid() and not process_alive(pid):
        log(
            f"The previous builder (pid {pid}, started {previous.get('started', '?')}) ended without stopping "
            "properly: it was killed (for example by macOS), crashed, or the Mac was switched off.",
            "WARN",
        )


def write_run_marker(root: Path) -> None:
    marker = root / RUN_MARKER
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S")}))
    except OSError as error:
        log(f"Could not write {marker}: {error}", "WARN")


def remove_run_marker(root: Path) -> None:
    (root / RUN_MARKER).unlink(missing_ok=True)


def code_version(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%h %cs"], cwd=root, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def stop_on_signal(number: int, _frame: object) -> None:
    log(f"Stopping: received {signal.Signals(number).name}.")
    raise SystemExit(0)


class BuilderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        repository: SiteRepository,
        preview_url: str = "http://127.0.0.1:8766/",
    ) -> None:
        self.repository = repository
        self.preview_url = preview_url
        self.publisher = Publisher(repository.root, lock=repository._lock, checker=repository.check_content)
        # One live site check at a time: Google PageSpeed limits how often it may be asked.
        self.health_lock = threading.Lock()
        super().__init__(address, BuilderHandler)


class PreviewServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], repository: SiteRepository) -> None:
        self.repository = repository
        super().__init__(address, PreviewHandler)


def requested_range(header: str, size: int) -> tuple[int, int] | None:
    """The first and last byte a Range header asks for, or None to send the whole
    file (forms this server does not serve, such as several ranges at once).
    Raises ValueError for a range outside the file."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or not (match[1] or match[2]):
        return None
    if match[1]:
        start = int(match[1])
        end = min(int(match[2]), size - 1) if match[2] else size - 1
    else:  # "bytes=-N": the last N bytes.
        start, end = max(0, size - int(match[2])), size - 1
    if start > end:
        raise ValueError("Range not satisfiable.")
    return start, end


class BuilderHandler(BaseHTTPRequestHandler):
    server: BuilderServer
    _status: int | None = None
    _problem = ""

    def handle_one_request(self) -> None:
        """Handle a request and log it when it matters: when it changed something, failed, or was slow.

        Successful reads are not logged; they would bury the problems. An unexpected error is logged with
        its traceback and answered with a message the builder can show.
        """
        self.command = None
        self._status = None
        self._problem = ""
        started = time.monotonic()
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            self._problem = "the browser closed the connection before the answer was sent"
        except Exception:  # noqa: BLE001 - anything unexpected must reach the log
            self.close_connection = True
            self._problem = "unexpected error:\n" + traceback.format_exc()
            if self._status is None:
                try:
                    self._send_json(500, {"error": INTERNAL_ERROR})
                except OSError:
                    pass
        self._log_request(time.monotonic() - started)

    def _log_request(self, seconds: float) -> None:
        if not self.command:
            return
        path = urlsplit(self.path).path
        if path == "/api/client-log":
            return
        status = self._status
        if status == 404 and path.startswith(UNLOGGED_MISSES):
            return
        failed = status is None or status >= 400 or bool(self._problem)
        slow = seconds >= SLOW_REQUEST_SECONDS
        if self.command == "GET" and not failed and not slow:
            return
        level = "ERROR" if status is None or status >= 500 else "WARN" if failed or slow else ""
        line = f"{self.command} {self.path} → {status or 'no answer'} in {seconds:.1f} s"
        log(f"{line}: {self._problem}" if self._problem else line, level)

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = code
        super().send_response(code, message)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Requests are logged once they are answered, by _log_request."""

    def do_GET(self) -> None:
        if not self._check_local_request():
            return
        url = urlsplit(self.path)
        path = unquote(url.path)
        try:
            image_match = re.fullmatch(r"/api/projects/([^/]+)/images/([^/]+)", path)
            query = parse_qs(url.query)
            # A versioned URL never changes its content, so the browser may keep it.
            cache = "private, max-age=31536000, immutable" if query.get("v") else "no-store"
            if image_match and query.get("w"):
                width = int(query["w"][0]) if query["w"][0].isdigit() else 0
                self._send_bytes(*self.server.repository.read_thumbnail(*image_match.groups(), width), cache=cache)
            elif image_match:
                content, content_type = self.server.repository.read_image(*image_match.groups())
                self._send_bytes(content, content_type, cache=cache, byte_range=self.headers.get("Range"))
            elif path == "/api/site-image":
                site_path = parse_qs(url.query).get("path", [""])[0]
                self._send_bytes(*self.server.repository.read_site_image(site_path))
            elif path == "/api/status":
                self._send_json(200, {"outdated": source_fingerprint() != STARTED_FINGERPRINT})
            elif path == "/api/state":
                self._send_json(200, self.server.repository.state())
            elif path == "/api/publish/status":
                fetch = query.get("fetch", ["0"])[0] == "1"
                self._send_json(200, self.server.publisher.status(fetch=fetch))
            elif path == "/api/publish/history":
                self._send_json(200, {
                    "history": self.server.publisher.history(),
                    "trash": self.server.repository.list_trash(),
                })
            elif path == "/api/trash":
                self._send_json(200, {"trash": self.server.repository.list_trash()})
            elif path == "/api/fonts/catalog":
                self._send_json(200, {"families": self.server.repository.font_catalog()})
            elif path == "/api/help-report":
                self._send_json(200, {"report": self.server.publisher.help_report()})
            elif path == "/api/health":
                root = self.server.repository.root
                self._send_json(200, {
                    "content": site_health.content_checks(root),
                    "live": site_health.last_live_checks(root),
                    "has_pagespeed_key": bool(site_health.read_pagespeed_key(root)),
                })
            elif path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                self._send_bytes((BUILDER_DIR / filename).read_bytes(), content_type)
            else:
                raise NotFoundError("Page not found.")
        except (BuilderError, PublishError) as error:
            self._send_error(error)
        except fonts.FontError as error:
            self._send_error(BuilderError(str(error)))
        except (OSError, ValueError, yaml.YAMLError, GitCommandError) as error:
            self._send_error(BuilderError(str(error)))

    def do_POST(self) -> None:
        if not self._check_local_request():
            return
        path = urlsplit(self.path).path
        try:
            payload = self._read_json()
            if path == "/api/save":
                state = self.server.repository.save_all(payload.get("config"), payload.get("projects", []))
                self._send_json(200, state)
            elif path == "/api/projects":
                project = self.server.repository.create_project(
                    payload.get("slug", ""),
                    payload.get("title", ""),
                )
                self._send_json(201, project)
            elif path == "/api/build":
                output = self.server.repository.build_site()
                self._send_json(
                    200,
                    {"ok": True, "preview_url": self.server.preview_url, "output": output},
                )
            elif path == "/api/publish":
                self._send_json(200, self.server.publisher.publish(str(payload.get("message", ""))[:200]))
            elif path == "/api/publish/sync":
                self._send_json(200, self.server.publisher.sync())
            elif path == "/api/publish/undo":
                self._send_json(200, self.server.publisher.undo(str(payload.get("sha", ""))))
            elif path == "/api/fonts/install":
                self._send_json(200, self.server.repository.install_font(str(payload.get("family", ""))))
            elif path == "/api/publish/token":
                self._send_json(200, self.server.publisher.set_token(str(payload.get("token", ""))))
            elif path == "/api/publish/discard":
                self._send_json(200, self.server.publisher.discard())
            elif path == "/api/trash/restore":
                self._send_json(200, self.server.repository.restore_project(str(payload.get("name", ""))))
            elif path == "/api/health/key":
                root = self.server.repository.root
                stored = site_health.save_pagespeed_key(root, str(payload.get("key", "")))
                self._send_json(200, {"has_pagespeed_key": stored})
            elif path == "/api/health/live":
                # About a minute: Google PageSpeed for phone and computer, and the site's key addresses.
                with self.server.health_lock:
                    self._send_json(200, site_health.live_checks(self.server.repository.root))
            elif path == "/api/client-log":
                # Errors the builder showed or met in the browser, so they reach the log too.
                kind = "ERROR" if payload.get("kind") == "error" else "WARN"
                where = "Browser error" if kind == "ERROR" else "Shown to the user"
                log(f"{where}: {str(payload.get('message', ''))[:CLIENT_LOG_LIMIT]}", kind)
                self._send_json(200, {"ok": True})
            elif path == "/api/restart":
                self._send_json(200, {"ok": True})
                threading.Thread(target=restart_process, daemon=True).start()
            else:
                raise NotFoundError("API endpoint not found.")
        except (BuilderError, PublishError) as error:
            self._send_error(error)
        except fonts.FontError as error:
            self._send_error(BuilderError(str(error)))
        except (OSError, ValueError, yaml.YAMLError, GitCommandError) as error:
            self._send_error(BuilderError(str(error)))

    def do_PUT(self) -> None:
        if not self._check_local_request():
            return
        path = unquote(urlsplit(self.path).path)
        try:
            image_match = re.fullmatch(r"/api/projects/([^/]+)/images/([^/]+)", path)
            portrait_match = re.fullmatch(r"/api/portrait/([^/]+)", path)
            site_image_match = re.fullmatch(r"/api/site-images/([a-z]+)/([^/]+)", path)
            if not image_match and not portrait_match and not site_image_match:
                raise NotFoundError("API endpoint not found.")
            is_video = bool(image_match) and Path(image_match.group(2)).suffix.lower() in VIDEO_UPLOAD_SUFFIXES
            length = self._content_length(MAX_VIDEO_BYTES if is_video else MAX_IMAGE_BYTES)
            content = self.rfile.read(length)
            if len(content) != length:
                raise ValueError("Incomplete image upload.")
            if image_match:
                filename = self.server.repository.save_image(*image_match.groups(), content)
                version = (self.server.repository.project_directory(image_match.group(1)) / filename).stat().st_mtime_ns
                self._send_json(201, {"ok": True, "file": filename, "version": version})
            elif site_image_match:
                site_path = self.server.repository.save_site_image(*site_image_match.groups(), content)
                self._send_json(201, {"ok": True, "path": site_path})
            else:
                portrait = self.server.repository.save_portrait(portrait_match.group(1), content)
                self._send_json(201, {"ok": True, "portrait": portrait})
        except (BuilderError, PublishError) as error:
            self._send_error(error)
        except fonts.FontError as error:
            self._send_error(BuilderError(str(error)))
        except (OSError, ValueError, yaml.YAMLError, GitCommandError) as error:
            self._send_error(BuilderError(str(error)))

    def do_DELETE(self) -> None:
        if not self._check_local_request():
            return
        path = unquote(urlsplit(self.path).path)
        try:
            project_match = re.fullmatch(r"/api/projects/([^/]+)", path)
            image_match = re.fullmatch(r"/api/projects/([^/]+)/images/([^/]+)", path)
            if project_match:
                self._send_json(200, self.server.repository.delete_project(project_match.group(1)))
            elif image_match:
                self._send_json(200, self.server.repository.delete_unlisted_image(*image_match.groups()))
            else:
                raise NotFoundError("API endpoint not found.")
        except (BuilderError, PublishError) as error:
            self._send_error(error)
        except fonts.FontError as error:
            self._send_error(BuilderError(str(error)))
        except (OSError, ValueError, yaml.YAMLError, GitCommandError) as error:
            self._send_error(BuilderError(str(error)))

    def _send_bytes(
        self, content: bytes, content_type: str, cache: str = "no-store", byte_range: str | None = None,
    ) -> None:
        """Send a file; with `byte_range` (a Range header) only the part it asks for.
        Safari plays a video only from a server that answers such requests."""
        size = len(content)
        try:
            span = requested_range(byte_range, size) if byte_range else None
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if span:
            start, end = span
            content = content[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        if byte_range is not None or content_type.startswith("video/"):
            self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _check_local_request(self) -> bool:
        host = self.headers.get("Host", "").split(":", 1)[0].strip("[]").lower()
        if host not in {"127.0.0.1", "localhost"}:
            self._send_error(BuilderError("The builder accepts requests from localhost only."))
            return False
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed_origin = urlsplit(origin)
                origin_host = parsed_origin.hostname
                origin_port = parsed_origin.port
            except ValueError:
                self._send_error(BuilderError("Invalid request origin."))
                return False
            if (
                origin_host not in {"127.0.0.1", "localhost"}
                or origin_port != self.server.server_port
            ):
                self._send_error(BuilderError("Cross-origin requests are not allowed."))
                return False
        return True

    def _content_length(self, maximum: int) -> int:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise ValueError("Content-Length header is required.") from error
        if length < 0 or length > maximum:
            raise ValueError("Request body is too large.")
        return length

    def _read_json(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Requests must use application/json.")
        length = self._content_length(MAX_JSON_BYTES)
        try:
            payload = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("Request body must contain valid JSON.") from error
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def _send_json(self, status: int, payload: dict) -> None:
        content = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _send_error(self, error: BuilderError | PublishError) -> None:
        self._problem = str(error)
        self._send_json(error.status, {"error": str(error)})

    def log_message(self, format_string: str, *args: object) -> None:
        log(format_string % args, "WARN")


class PreviewHandler(BaseHTTPRequestHandler):
    server: PreviewServer

    def do_GET(self) -> None:
        site_directory = (self.server.repository.root / "_site").resolve()
        if not site_directory.is_relative_to(self.server.repository.root.resolve()):
            self._send_not_found()
            return

        request_path = unquote(urlsplit(self.path).path)
        target = (site_directory / request_path.lstrip("/")).resolve()
        if not target.is_relative_to(site_directory):
            self._send_not_found()
            return
        if target.is_dir():
            if not request_path.endswith("/"):
                self.send_response(301)
                self.send_header("Location", f"{request_path}/")
                self.end_headers()
                return
            target = (target / "index.html").resolve()
        if not target.is_relative_to(site_directory) or not target.is_file():
            self._send_not_found()
            return

        try:
            content = target.read_bytes()
        except OSError as error:
            self._send_not_found()
            self.log_error("Could not read preview file %s: %s", target, error)
            return
        self.send_response(200)
        self.send_header(
            "Content-Type",
            mimetypes.guess_type(target.name)[0] or "application/octet-stream",
        )
        self.send_header("Content-Length", str(len(content)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _send_not_found(self) -> None:
        self.send_error(404, "Preview file not found.")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Only missing files are logged: the preview loads many, and a missing one is a broken link."""
        path = urlsplit(self.path).path
        if str(code).isdigit() and int(code) >= 400 and not path.startswith(UNLOGGED_MISSES):
            log(f"Preview: {self.command} {self.path} → {code}", "WARN")

    def log_message(self, format_string: str, *args: object) -> None:
        if format_string.startswith("code %d"):
            return  # send_error's own note about a request log_request has already logged
        log(f"Preview: {format_string % args}", "WARN")


def restart_process() -> None:
    """Replace this process with a fresh builder, e.g. after its code was updated."""
    time.sleep(0.5)  # let the response reach the browser
    log("Restarting with the updated code.")
    os.chdir(ROOT)
    os.execv(sys.executable, [sys.executable, "-m", "scripts.site_builder", *sys.argv[1:]])


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the local portfolio site builder.")
    parser.add_argument("--port", type=int, default=8765, help="Local port (default: 8765)")
    port = parser.parse_args().port
    if not 1 <= port <= 65535:
        parser.error("--port must be between 1 and 65535")

    sys.excepthook = log_uncaught
    threading.excepthook = log_thread_error
    # A crash inside a native library (images, video) leaves a traceback in the log instead of nothing.
    faulthandler.enable()
    note_previous_run(ROOT)

    repository = SiteRepository(ROOT)
    preview_server = PreviewServer(("127.0.0.1", 0), repository)
    preview_thread = threading.Thread(target=preview_server.serve_forever, daemon=True)
    preview_thread.start()
    preview_url = f"http://127.0.0.1:{preview_server.server_port}/"
    try:
        server = BuilderServer(("127.0.0.1", port), repository, preview_url)
    except OSError:
        preview_server.shutdown()
        preview_server.server_close()
        preview_thread.join(timeout=2)
        raise
    for number in (signal.SIGTERM, signal.SIGHUP):
        # Keep a signal ignored on purpose (as nohup does with SIGHUP) ignored.
        if signal.getsignal(number) is signal.SIG_DFL:
            signal.signal(number, stop_on_signal)
    write_run_marker(ROOT)
    mac_version = platform.mac_ver()[0]
    log(
        f"Builder started at http://127.0.0.1:{port}/ (Ctrl+C to stop): pid {os.getpid()}, code {code_version(ROOT)}, "
        f"Python {platform.python_version()}" + (f", macOS {mac_version}" if mac_version else "")
    )
    log(f"Built-site preview is served at {preview_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Stopping: Ctrl+C.")
    finally:
        remove_run_marker(ROOT)
        log("Builder stopped.")
        server.server_close()
        preview_server.shutdown()
        preview_server.server_close()
        preview_thread.join(timeout=2)


if __name__ == "__main__":
    main()
