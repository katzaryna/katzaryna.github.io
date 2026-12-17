#!/usr/bin/env python3
"""Shared helpers for finding which project files are referenced by front matter."""
from __future__ import annotations

import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parent.parent
PROJECTS = ROOT / "projects"
FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
# Artwork files: images, and animations kept as MP4 (see video_utils.py).
IMAGE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".mp4", ".png", ".webp"}


def read_metadata(project_file: Path) -> object:
    match = FRONT_MATTER.match(project_file.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f"{project_file}: missing YAML front matter")
    return yaml.safe_load(match.group(1))


def referenced_files(metadata: object) -> set[str]:
    if not isinstance(metadata, dict) or not isinstance(metadata.get("images"), list):
        return set()
    return {
        image["file"]
        for image in metadata["images"]
        if isinstance(image, dict) and isinstance(image.get("file"), str)
    }


def animation_loops(project_directory: Path) -> dict[str, set[str]]:
    """How each file listed in a project's index.md is set to play (`loop`, see video_utils.LOOP_MODES)."""
    project_file = project_directory / "index.md"
    metadata = read_metadata(project_file) if project_file.is_file() else None
    loops: dict[str, set[str]] = {}
    if isinstance(metadata, dict) and isinstance(metadata.get("images"), list):
        for image in metadata["images"]:
            if isinstance(image, dict) and isinstance(image.get("file"), str) and isinstance(image.get("loop"), str):
                loops.setdefault(image["file"], set()).add(image["loop"])
    return loops


def unreferenced_images(project_directory: Path) -> list[Path]:
    """Image files in a project directory that its index.md does not list in `images`."""
    project_file = project_directory / "index.md"
    if not project_file.is_file():
        return []
    used = referenced_files(read_metadata(project_file))
    return sorted(
        path for path in project_directory.iterdir()
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES and path.name not in used
    )
