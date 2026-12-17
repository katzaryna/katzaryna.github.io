from pathlib import Path

from PIL import Image

from scripts.video_utils import VIDEO_SUFFIXES, first_frame


ROOT = Path(__file__).resolve().parent.parent
IMAGE_DIRECTORIES = (ROOT / "assets" / "images", ROOT / "projects")
IMAGE_FORMATS = {".gif", ".png", ".webp"}


def main() -> int:
    files = sorted(
        path
        for directory in IMAGE_DIRECTORIES
        for path in directory.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_FORMATS | VIDEO_SUFFIXES
    )
    for path in files:
        if path.suffix.lower() in VIDEO_SUFFIXES:
            first_frame(path)  # raises if the animation cannot be decoded
            continue
        with Image.open(path) as image:
            image.verify()

    print(f"Validated {len(files)} image and animation files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
