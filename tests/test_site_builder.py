from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageCms
import pytest
import yaml

from scripts import site_builder
from scripts.video_utils import VideoError, ffmpeg, first_frame, probe, run_ffmpeg
from scripts.site_builder import (
    BuilderServer,
    ConflictError,
    NotFoundError,
    PreviewServer,
    SiteRepository,
    parse_project,
    round_cover_layout,
    serialize_project,
    validate_image_name,
    validate_home_gallery,
    validate_slug,
)


def create_site(root: Path) -> SiteRepository:
    (root / "projects").mkdir(parents=True)
    (root / "_config.yml").write_text(
        yaml.safe_dump({
            "exclude": ["site-builder"],
            "home_gallery": {
                "compact": True,
                "single_page": True,
                "gap": "5px",
                "covers": [],
            },
        }),
        encoding="utf-8",
    )
    return SiteRepository(root)


def image_bytes(image_format: str = "PNG") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (4, 3), color="blue").save(buffer, format=image_format)
    return buffer.getvalue()


def test_validate_project_slugs_and_image_names() -> None:
    assert validate_slug("summer-stories-2") == "summer-stories-2"
    assert validate_image_name("cover 01.webp") == "cover 01.webp"

    with pytest.raises(ValueError):
        validate_slug("../outside")
    with pytest.raises(ValueError):
        validate_image_name("../cover.png")
    with pytest.raises(ValueError):
        validate_image_name("cover.svg")


def test_parse_and_serialize_project_preserve_markdown_body() -> None:
    source = '---\nlayout: project\ntitle: "My project"\nimages: []\n---\nA **description**.\n'

    metadata, content = parse_project(source)
    restored, restored_content = parse_project(serialize_project(metadata, content))

    assert restored == metadata
    assert restored_content == content


def test_upload_normalizes_filename(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")

    assert repository.save_image("artwork", "Flower Large (Final).png", image_bytes()) == (
        "flower-large-final.webp"
    )
    assert repository.save_image("artwork", "Café_02.png", image_bytes()) == "cafe-02.webp"
    assert repository.save_image("artwork", "Обложка книги.png", image_bytes()) == "oblozhka-knigi.webp"
    assert repository.save_image("artwork", "日本.png", image_bytes()) == "image.webp"


def test_repository_creates_uploads_and_saves_project(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    project = repository.create_project("summer-stories", "Summer Stories")
    assert project["metadata"]["permalink"] == "/projects/summer-stories/"

    first_file = repository.save_image("summer-stories", "first.png", image_bytes())
    second_file = repository.save_image("summer-stories", "second.png", image_bytes())
    metadata = project["metadata"]
    metadata["images"] = [
        {"file": first_file, "alt": "First", "cover": True},
        {"file": second_file, "alt": "Second", "cover": True},
    ]
    covers = repository.save_project("summer-stories", metadata, "Description")
    assert [cover["file"] for cover in covers] == ["first.webp", "second.webp"]
    assert [(cover["x"], cover["y"], cover["width"], cover["height"]) for cover in covers] == [
        (0, 0, 6, 4),
        (0, 4, 6, 4),
    ]
    metadata["images"][0]["alt"] = ""
    with pytest.raises(ValueError, match="needs non-empty alt text"):
        repository.save_project("summer-stories", metadata, "Description")
    metadata["images"][0]["alt"] = "First"

    saved = repository.state()["projects"][0]
    assert saved["content"] == "Description"
    assert [image["file"] for image in saved["metadata"]["images"]] == ["first.webp", "second.webp"]
    assert saved["files"] == ["first.webp", "second.webp"]
    assert repository.state()["config"]["home_gallery"]["covers"] == covers


def test_upload_resizes_to_webp_and_preserves_wide_gamut_profile(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    image = Image.new("RGB", (3000, 1500), color=(227, 71, 48))
    # A fixture, not real artwork: deleting a project must never break the tests.
    image.info["icc_profile"] = (Path(__file__).parent / "fixtures" / "display-p3.icc").read_bytes()
    upload = BytesIO()
    image.save(upload, "JPEG", quality=95, icc_profile=image.info["icc_profile"])

    filename = repository.save_image("artwork", "large.jpg", upload.getvalue())

    assert filename == "large.webp"
    with Image.open(tmp_path / "projects" / "artwork" / filename) as result:
        assert result.size == (2560, 1280)
        profile = ImageCms.ImageCmsProfile(BytesIO(result.info["icc_profile"]))
        assert ImageCms.getProfileDescription(profile).strip() == "Display P3"
        with Image.open(BytesIO(upload.getvalue())) as original:
            original_pixel = original.getpixel((0, 0))
        converted_pixel = result.getpixel((0, 0))
        assert all(abs(source - output) < 10 for source, output in zip(original_pixel, converted_pixel))


def test_upload_preserves_transparency_and_animation(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")

    transparent = BytesIO()
    Image.new("RGBA", (12, 8), (230, 40, 90, 72)).save(transparent, "PNG")
    transparent_name = repository.save_image("artwork", "transparent.png", transparent.getvalue())
    with Image.open(tmp_path / "projects" / "artwork" / transparent_name) as result:
        assert result.mode == "RGBA"
        assert result.getpixel((0, 0))[3] == 72

    frames = [Image.new("RGBA", (12, 8), color) for color in ("red", "blue")]
    animated = BytesIO()
    frames[0].save(
        animated,
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[100, 150],
        loop=0,
    )
    # Animations are kept as MP4: ffmpeg, which makes the site's videos, cannot read animated WebP.
    animated_name = repository.save_image("artwork", "animated.gif", animated.getvalue())
    assert animated_name == "animated.mp4"
    info = probe(tmp_path / "projects" / "artwork" / animated_name)
    # 12x8 stays as it is (never enlarged); frames keep their own durations.
    assert (info.width, info.height) == (12, 8)
    assert info.duration == pytest.approx(0.25, abs=0.05)
    assert first_frame(tmp_path / "projects" / "artwork" / animated_name).getpixel((6, 4))[0] > 200


def make_video(path: Path, *, seconds: float = 1, size: str = "640x360", audio: bool = True) -> bytes:
    """A small test-pattern MP4, with a tone when `audio`."""
    inputs = ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={seconds}"]
    if audio:
        inputs += ["-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:a", "aac"]
    run_ffmpeg([*inputs, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)])
    return path.read_bytes()


def test_mp4_upload_becomes_a_silent_master_within_the_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    monkeypatch.setitem(site_builder.UPLOAD_VIDEO, "max_dimension", 320)
    content = make_video(tmp_path / "source.mp4")

    filename = repository.save_image("artwork", "Моя анимация.MP4", content)

    assert filename == "moya-animatsiya.mp4"
    master = tmp_path / "projects" / "artwork" / filename
    info = probe(master)
    assert (info.width, info.height) == (320, 180)
    assert info.duration == pytest.approx(1, abs=0.1)
    report = subprocess.run(
        [ffmpeg(), "-hide_banner", "-i", str(master)], capture_output=True, text=True, check=False,
    ).stderr
    assert "Video: h264" in report and "bt709" in report and "Audio:" not in report
    assert repository.list_projects()[0]["files"] == [filename]

    thumbnail, content_type = repository.read_thumbnail("artwork", filename, 160)
    with Image.open(BytesIO(thumbnail)) as preview:
        assert content_type == "image/webp" and preview.size == (160, 90)

    metadata = repository.list_projects()[0]["metadata"]
    metadata["images"] = [{"file": filename, "alt": "Test pattern", "cover": True}]
    repository.save_project("artwork", metadata, "")
    assert repository.check_content([f"projects/artwork/{filename}"]) == []
    master.write_bytes(b"not a video")
    assert repository.check_content([f"projects/artwork/{filename}"]) == [
        f"Анимация projects/artwork/{filename} повреждена — загрузите её заново."
    ]


def test_mp4_upload_rejects_other_files_and_long_videos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    with pytest.raises(VideoError, match="не видео MP4"):
        repository.save_image("artwork", "fake.mp4", image_bytes())
    monkeypatch.setattr(site_builder, "UPLOAD_VIDEO_MAX_SECONDS", 1)
    with pytest.raises(VideoError, match="не длиннее 1 с"):
        repository.save_image("artwork", "long.mp4", make_video(tmp_path / "long.mp4", seconds=2, audio=False))
    with pytest.raises(VideoError, match="не видео MOV"):
        repository.save_image("artwork", "clip.mov", b"x" * 64)
    with pytest.raises(ValueError, match="MP4, MOV, WebM"):
        repository.save_image("artwork", "clip.flv", b"x")
    assert list((tmp_path / "projects" / "artwork").iterdir()) == [tmp_path / "projects" / "artwork" / "index.md"]


@pytest.mark.parametrize(("name", "codec"), [("clip.mov", "libx264"), ("clip.webm", "libvpx-vp9"), ("clip.mkv", "libx264")])
def test_other_video_formats_become_a_master_mp4(tmp_path: Path, name: str, codec: str) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    source = tmp_path / name
    run_ffmpeg([
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=1", "-c:v", codec, "-pix_fmt", "yuv420p", str(source),
    ])

    filename = repository.save_image("artwork", name, source.read_bytes())

    assert filename == "clip.mp4"
    info = probe(tmp_path / "projects" / "artwork" / filename)
    assert (info.width, info.height) == (160, 90)
    assert info.duration == pytest.approx(1, abs=0.1)


def test_animation_frames_of_uneven_length_keep_their_timing(tmp_path: Path) -> None:
    from scripts.video_utils import frame_times

    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    frames = [Image.new("RGB", (16, 16), (index * 80, 0, 0)) for index in range(4)]
    animated = BytesIO()
    frames[0].save(animated, "GIF", save_all=True, append_images=frames[1:], duration=[100, 100, 100, 1000], loop=0)

    master = tmp_path / "projects" / "artwork" / repository.save_image("artwork", "hold.gif", animated.getvalue())

    # A steady 10 frames a second: the last picture is held for ten of them.
    times, end = frame_times(master)
    assert len(times) == 13 and float(end) == pytest.approx(1.3)
    assert probe(master).duration == pytest.approx(1.3, abs=0.01)


@pytest.mark.parametrize(("name", "save_format"), [
    ("photo.heic", "HEIF"), ("scan.tiff", "TIFF"), ("art.avif", "AVIF"), ("old.bmp", "BMP"),
])
def test_more_picture_formats_are_converted_to_webp(tmp_path: Path, name: str, save_format: str) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    content = BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(content, save_format)

    filename = repository.save_image("artwork", name, content.getvalue())

    assert filename == f"{Path(name).stem}.webp"
    with Image.open(tmp_path / "projects" / "artwork" / filename) as stored:
        assert stored.format == "WEBP" and stored.size == (40, 30)
    with pytest.raises(ValueError, match="не совпадает с расширением"):
        repository.save_image("artwork", f"other{Path(name).suffix}", image_bytes())


def test_animation_loop_is_checked_and_the_default_is_not_written(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    (tmp_path / "projects" / "artwork" / "a.mp4").write_bytes(b"video")
    (tmp_path / "projects" / "artwork" / "b.mp4").write_bytes(b"video")
    metadata = repository.list_projects()[0]["metadata"]
    metadata["images"] = [
        {"file": "a.mp4", "alt": "A", "loop": "pingpong"},
        {"file": "b.mp4", "alt": "B", "loop": "repeat"},
    ]
    repository.save_project("artwork", metadata, "")
    images = repository.list_projects()[0]["metadata"]["images"]
    assert images == [{"file": "a.mp4", "alt": "A", "loop": "pingpong"}, {"file": "b.mp4", "alt": "B"}]

    metadata["images"][0]["loop"] = "sideways"
    with pytest.raises(ValueError, match="режим повтора"):
        repository.save_project("artwork", metadata, "")


def test_save_home_gallery_validates_and_persists_layout(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    project = repository.create_project("artwork", "Artwork")
    filename = repository.save_image("artwork", "cover.png", image_bytes())
    project["metadata"]["images"] = [{"file": filename, "alt": "Cover", "cover": True}]
    repository.save_project("artwork", project["metadata"], "")
    layout = [{
        "project": "artwork",
        "file": filename,
        "x": 0.25,
        "y": 2.5,
        "width": 10.75,
        "height": 1.25,
        "crop_x": 25,
        "crop_y": 80,
    }]

    assert repository.save_home_gallery(layout) == layout
    assert repository.read_config()["home_gallery"]["covers"] == layout
    with pytest.raises(ValueError, match="between 0 and 100"):
        repository.save_home_gallery([{**layout[0], "crop_x": 101}])
    with pytest.raises(ValueError, match="12-column canvas"):
        repository.save_home_gallery([{**layout[0], "width": 12}])
    with pytest.raises(ValueError, match="height must be between 0.5 and 12"):
        repository.save_home_gallery([{**layout[0], "height": 0.25}])


def test_round_cover_layout_keeps_touching_edges_without_overlap() -> None:
    left = round_cover_layout({"x": 0, "y": 9.206172326459717, "width": 3.30604444, "height": 4.95})
    right = round_cover_layout({"x": 3.30604444, "y": 9.206172326459717, "width": 5.4586, "height": 4.83})

    assert left["y"] == 9.2062
    assert left["width"] == 3.306
    assert right["x"] == 3.306
    validate_home_gallery({
        "exclude": ["site-builder"],
        "home_gallery": {"covers": [
            {"project": "a", "file": "1.png", **left},
            {"project": "a", "file": "2.png", **right},
        ]},
    })


def test_save_project_restores_project_file_when_config_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = create_site(tmp_path)
    project = repository.create_project("artwork", "Artwork")
    filename = repository.save_image("artwork", "cover.png", image_bytes())
    project_file = tmp_path / "projects" / "artwork" / "index.md"
    original_text = project_file.read_text(encoding="utf-8")

    from scripts import site_builder
    real_atomic_write = site_builder.atomic_write

    def failing_atomic_write(path: Path, text: str) -> None:
        if path.name == "_config.yml":
            raise OSError("disk full")
        real_atomic_write(path, text)

    monkeypatch.setattr(site_builder, "atomic_write", failing_atomic_write)
    project["metadata"]["images"] = [{"file": filename, "alt": "Cover", "cover": True}]

    with pytest.raises(OSError, match="disk full"):
        repository.save_project("artwork", project["metadata"], "")
    assert project_file.read_text(encoding="utf-8") == original_text


def test_save_all_writes_projects_and_config_together(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    first = repository.create_project("first", "First")
    second = repository.create_project("second", "Second")
    first_file = repository.save_image("first", "a.png", image_bytes())
    second_file = repository.save_image("second", "b.png", image_bytes())
    first["metadata"]["images"] = [{"file": first_file, "alt": "A", "cover": True}]
    second["metadata"]["images"] = [{"file": second_file, "alt": "B", "cover": True}]
    config = repository.read_config()
    config["title"] = "Renamed"

    state = repository.save_all(config, [
        {"slug": "first", "metadata": first["metadata"], "content": "One"},
        {"slug": "second", "metadata": second["metadata"], "content": "Two"},
    ])

    assert state["config"]["title"] == "Renamed"
    covers = state["config"]["home_gallery"]["covers"]
    assert [(cover["project"], cover["y"]) for cover in covers] == [("first", 0), ("second", 4)]
    assert {project["slug"]: project["content"] for project in state["projects"]} == {
        "first": "One", "second": "Two",
    }


def test_save_all_writes_nothing_when_one_project_is_invalid(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    good = repository.create_project("good", "Good")
    repository.create_project("bad", "Bad")
    config = repository.read_config()
    config["title"] = "Changed"
    config_before = (tmp_path / "_config.yml").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="needs non-empty alt text"):
        repository.save_all(config, [
            {"slug": "good", "metadata": good["metadata"], "content": "Changed"},
            {"slug": "bad", "metadata": {
                "layout": "project", "title": "Bad", "images": [{"file": "x.webp", "alt": ""}],
            }, "content": ""},
        ])
    assert (tmp_path / "_config.yml").read_text(encoding="utf-8") == config_before
    assert "Changed" not in (tmp_path / "projects" / "good" / "index.md").read_text(encoding="utf-8")


def test_delete_project_moves_folder_to_trash_and_drops_covers(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    project = repository.create_project("old-work", "Old Work")
    filename = repository.save_image("old-work", "cover.png", image_bytes())
    project["metadata"]["images"] = [{"file": filename, "alt": "Cover", "cover": True}]
    repository.save_project("old-work", project["metadata"], "")

    state = repository.delete_project("old-work")

    assert state["projects"] == []
    assert state["config"]["home_gallery"]["covers"] == []
    assert not (tmp_path / "projects" / "old-work").exists()
    trashed = list((tmp_path / ".builder-trash").iterdir())
    assert len(trashed) == 1 and (trashed[0] / filename).is_file()


def test_uploads_get_unique_names_and_portraits_go_to_site_images(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")

    assert repository.save_image("artwork", "cover.png", image_bytes()) == "cover.webp"
    assert repository.save_image("artwork", "cover.png", image_bytes()) == "cover-2.webp"

    portrait = repository.save_portrait("Me.png", image_bytes())
    assert portrait == "/assets/images/portrait-me.webp"
    content, content_type = repository.read_site_image(portrait)
    assert content and content_type == "image/webp"
    with pytest.raises(NotFoundError):
        repository.read_site_image("/projects/artwork/cover.webp")
    with pytest.raises(ValueError):
        repository.read_site_image("/assets/images/../../_config.yml")


def test_parked_covers_may_sit_beside_the_canvas_and_overlap() -> None:
    base = {"project": "a", "x": 0, "y": 0, "width": 6, "height": 4}
    config = {"exclude": ["site-builder"], "home_gallery": {"covers": [
        {**base, "file": "1.png"},
        {**base, "file": "2.png", "x": 13, "width": 4, "parked": True},
        {**base, "file": "3.png", "x": 14, "y": -2, "width": 4, "parked": True},
    ]}}
    validate_home_gallery(config)

    config["home_gallery"]["covers"][1]["x"] = 20
    with pytest.raises(ValueError, match="pasteboard"):
        validate_home_gallery(config)
    config["home_gallery"]["covers"][1]["x"] = 13
    config["home_gallery"]["covers"][1]["parked"] = "yes"
    with pytest.raises(ValueError, match="parked must be"):
        validate_home_gallery(config)


def test_thumbnails_are_small_cached_and_versioned(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    filename = repository.save_image("artwork", "big.png", image_bytes())
    version = repository.list_projects()[0]["versions"][filename]

    content, content_type = repository.read_thumbnail("artwork", filename, 160)
    with Image.open(BytesIO(content)) as preview:
        assert content_type == "image/webp" and max(preview.size) <= 160
    cached = list((tmp_path / ".builder-cache" / "thumbnails" / "artwork").iterdir())
    assert [path.name for path in cached] == [f"{filename}.160.{version}.webp"]
    with pytest.raises(ValueError, match="Preview width"):
        repository.read_thumbnail("artwork", filename, 333)


def test_validate_home_gallery_rejects_removed_legacy_keys() -> None:
    cover = {"project": "a", "file": "1.png", "x": 0, "y": 0, "width": 6, "height": 4}
    with pytest.raises(ValueError, match="removed keys"):
        validate_home_gallery({
            "exclude": ["site-builder"],
            "home_gallery": {"covers": [{**cover, "size": "large"}]},
        })
    with pytest.raises(ValueError, match="x must be between"):
        validate_home_gallery({
            "exclude": ["site-builder"],
            "home_gallery": {"covers": [{key: value for key, value in cover.items() if key != "x"}]},
        })


def test_validate_home_gallery_rejects_overlapping_covers() -> None:
    cover = {"project": "artwork", "file": "cover.webp", "x": 1, "y": 2, "width": 4, "height": 3}
    touching_config = {
        "exclude": ["site-builder"],
        "home_gallery": {"covers": [cover, {**cover, "project": "another-work", "x": 5}]},
    }
    config = {
        "exclude": ["site-builder"],
        "home_gallery": {"covers": [cover, {**cover, "project": "another-work", "x": 4}]},
    }

    validate_home_gallery(touching_config)
    with pytest.raises(ValueError, match="must not overlap"):
        validate_home_gallery(config)


def test_repository_rejects_bad_image_and_duplicate_project(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("new-work", "New Work")

    with pytest.raises(ValueError, match="не совпадает с расширением"):
        repository.save_image("new-work", "cover.jpg", image_bytes("PNG"))
    with pytest.raises(ConflictError, match="already exists"):
        repository.create_project("new-work", "Duplicate")


def test_repository_rejects_project_directory_symlink(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "projects" / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="inside the projects folder"):
        repository.create_project("escape", "Escape")


def test_repository_keeps_builder_excluded_from_generated_site(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    config = repository.read_config()
    config["exclude"] = ["tests"]

    with pytest.raises(ValueError, match="Keep site-builder"):
        repository.save_config(config)


def test_config_save_preserves_folded_bio_and_wraps_yaml_lines(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    config = repository.read_config()
    config["artist"] = {
        "bio": (
            "An artist based in Warsaw. She creates editorial and fashion illustration "
            "for print and digital media, combining traditional and digital techniques."
        ),
    }

    repository.save_config(config)

    saved_yaml = repository.config_path.read_text(encoding="utf-8")
    assert "  bio: >-" in saved_yaml
    assert max(map(len, saved_yaml.splitlines())) < 240
    assert repository.read_config() == config


def test_build_runs_image_generation_before_jekyll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = create_site(tmp_path)
    commands = []

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    monkeypatch.setattr("scripts.site_builder.subprocess.run", fake_run)

    assert repository.build_site() == "done\ndone\ndone"
    assert commands[0][-2:] == ["-m", "scripts.generate_image_variants"]
    assert commands[1] == ["bundle", "exec", "jekyll", "build"]
    assert commands[2][-4:] == ["-m", "scripts.prune_unused_assets", "--site-dir", "_site"]


def test_local_http_server_serves_site_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = create_site(tmp_path)
    monkeypatch.setattr(repository, "build_site", lambda: "Build complete")
    (tmp_path / "_site").mkdir()
    (tmp_path / "_site" / "index.html").write_text("<h1>Preview</h1>", encoding="utf-8")
    (tmp_path / "_site" / "assets").mkdir()
    (tmp_path / "_site" / "assets" / "styles.css").write_text("body {}", encoding="utf-8")
    preview_server = PreviewServer(("127.0.0.1", 0), repository)
    preview_thread = threading.Thread(target=preview_server.serve_forever, daemon=True)
    preview_thread.start()
    preview_url = f"http://127.0.0.1:{preview_server.server_port}/"
    server = BuilderServer(("127.0.0.1", 0), repository, preview_url)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with urlopen(f"{base_url}/") as response:
            assert "<title>Конструктор — Katzaryna</title>" in response.read().decode("utf-8")
        with urlopen(f"{preview_url}") as response:
            assert response.read() == b"<h1>Preview</h1>"
        with urlopen(f"{preview_url}assets/styles.css") as response:
            assert response.read() == b"body {}"
        with pytest.raises(HTTPError) as error:
            urlopen(f"{preview_url}%2e%2e/_config.yml")
        assert error.value.code == 404
        with pytest.raises(HTTPError) as error:
            urlopen(Request(f"{base_url}/api/state", headers={"Host": "attacker.example"}))
        assert error.value.code == 400
        with urlopen(f"{base_url}/api/state") as response:
            result = json.loads(response.read())
        assert result["projects"] == []
        assert result["config"]["home_gallery"]["compact"] is True
        build_request = Request(
            f"{base_url}/api/build",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(build_request) as response:
            build_result = json.loads(response.read())
        assert build_result["preview_url"] == preview_url
        assert build_result["output"] == "Build complete"

        request = Request(
            f"{base_url}/api/projects",
            data=json.dumps({"slug": "new-work", "title": "New Work"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request) as response:
            project = json.loads(response.read())
        assert project["slug"] == "new-work"

        image_request = Request(
            f"{base_url}/api/projects/new-work/images/cover.png",
            data=image_bytes(),
            headers={"Content-Type": "image/png"},
            method="PUT",
        )
        with urlopen(image_request) as response:
            uploaded_image = json.loads(response.read())
            assert response.status == 201
        assert uploaded_image["file"] == "cover.webp"

        metadata = project["metadata"]
        metadata["images"] = [{"file": "cover.webp", "alt": "Cover", "cover": True}]
        config = result["config"]
        config["home_gallery"]["covers"] = []
        save_request = Request(
            f"{base_url}/api/save",
            data=json.dumps({
                "config": config,
                "projects": [{"slug": "new-work", "metadata": metadata, "content": "Project text"}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(save_request) as response:
            saved_state = json.loads(response.read())
        assert saved_state["projects"][0]["metadata"]["images"][0]["file"] == "cover.webp"
        assert saved_state["projects"][0]["content"] == "Project text"
        saved_cover = saved_state["config"]["home_gallery"]["covers"][0]
        assert saved_cover["file"] == "cover.webp"

        saved_state["config"]["home_gallery"]["covers"] = [{
            **saved_cover, "x": 1.5, "y": 2.25, "width": 9.5, "height": 1.75,
        }]
        layout_request = Request(
            f"{base_url}/api/save",
            data=json.dumps({"config": saved_state["config"], "projects": []}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(layout_request) as response:
            moved_cover = json.loads(response.read())["config"]["home_gallery"]["covers"][0]
        assert (moved_cover["x"], moved_cover["y"], moved_cover["width"], moved_cover["height"]) == (
            1.5, 2.25, 9.5, 1.75,
        )

        with pytest.raises(HTTPError) as error:
            urlopen(f"{base_url}/api/site-image?path=/_config.yml")
        assert error.value.code == 400

        cross_origin_request = Request(
            f"{base_url}/api/save",
            data=json.dumps({"config": result["config"], "projects": []}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "http://malicious.example",
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as error:
            urlopen(cross_origin_request)
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        preview_server.shutdown()
        preview_server.server_close()
        preview_thread.join(timeout=2)


def test_site_images_are_stored_by_kind_and_sized_for_their_use(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    large = BytesIO()
    Image.new("RGBA", (3000, 1000), (0, 0, 0, 0)).save(large, "PNG")

    wordmark = repository.save_site_image("wordmark", "Katzaryna.png", large.getvalue())
    logo = repository.save_site_image("client", "Kneipp Logo.png", large.getvalue())
    photo = repository.save_site_image("about", "Me.png", large.getvalue())

    assert wordmark == "/assets/images/wordmark-katzaryna.webp"
    assert logo == "/assets/images/client-kneipp-logo.webp"
    with Image.open(tmp_path / wordmark.lstrip("/")) as image:
        assert image.size == (1600, 533) and image.mode == "RGBA"
    with Image.open(tmp_path / logo.lstrip("/")) as image:
        assert image.size == (800, 267)
    assert photo == "/assets/images/about-me.webp"
    with Image.open(tmp_path / photo.lstrip("/")) as image:
        assert image.size == (2560, 853)
    with pytest.raises(NotFoundError):
        repository.save_site_image("favicon", "x.png", large.getvalue())


def test_header_settings_are_validated_and_tidied(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    config = repository.read_config()
    config["artist"] = {"name": "K", "wordmark_image": ""}
    config["clients"] = [
        {"logo": "/assets/images/client-a.webp", "name": "  Kneipp "},
        {"logo": "/assets/images/client-b.webp", "name": "   "},
    ]
    repository.save_config(config)

    saved = repository.read_config()
    assert "wordmark_image" not in saved["artist"]
    assert saved["clients"] == [
        {"logo": "/assets/images/client-a.webp", "name": "Kneipp"},
        {"logo": "/assets/images/client-b.webp"},
    ]

    config["clients"] = []
    repository.save_config(config)
    assert "clients" not in repository.read_config()

    config = repository.read_config()
    config["artist"] = {"name": "K", "about_photo": "/assets/images/about-me.webp", "about_photo_alt": "  Me  "}
    repository.save_config(config)
    assert repository.read_config()["artist"] == {"name": "K", "about_photo": "/assets/images/about-me.webp",
                                                  "about_photo_alt": "Me"}
    config["artist"] = {"name": "K", "about_photo": "", "about_photo_alt": " "}
    repository.save_config(config)
    assert repository.read_config()["artist"] == {"name": "K"}

    for bad in ({"clients": [{"logo": "https://example.com/x.png"}]}, {"artist": {"wordmark_image": "../x.webp"}},
                {"artist": {"about_photo": "/projects/a/b.webp"}}):
        with pytest.raises(ValueError):
            repository.save_config({**repository.read_config(), **bad})


def test_clients_tab_switch_stores_only_off(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.save_config({**repository.read_config(), "clients_tab": False})
    assert repository.read_config()["clients_tab"] is False

    repository.save_config({**repository.read_config(), "clients_tab": True})
    assert "clients_tab" not in repository.read_config()

    with pytest.raises(ValueError):
        repository.save_config({**repository.read_config(), "clients_tab": "no"})


def test_content_check_reports_missing_header_images(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    config = repository.read_config()
    config["artist"] = {"wordmark_image": "/assets/images/wordmark-gone.webp", "about_photo": "/assets/images/about-gone.webp"}
    config["clients"] = [{"logo": "/assets/images/client-gone.webp", "name": "Kneipp"}]
    repository.save_config(config)

    problems = repository.check_content([])

    assert any("Надпись в шапке" in problem for problem in problems)
    assert any("Фото в окне About" in problem for problem in problems)
    assert any("Логотип клиента Kneipp" in problem for problem in problems)


def test_unlisted_images_can_be_deleted_but_used_ones_cannot(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("art", "Art")
    used = repository.save_image("art", "used.png", image_bytes())
    cover = repository.save_image("art", "cover.png", image_bytes())
    spare = repository.save_image("art", "spare.png", image_bytes())
    project_file = tmp_path / "projects" / "art" / "index.md"
    metadata, content = parse_project(project_file.read_text(encoding="utf-8"))
    metadata["images"] = [{"file": used, "alt": "Used"}]
    project_file.write_text(serialize_project(metadata, content), encoding="utf-8")
    config = repository.read_config()
    config["home_gallery"]["covers"] = [{"project": "art", "file": cover, "x": 0, "y": 0, "width": 6, "height": 4}]
    (tmp_path / "_config.yml").write_text(yaml.safe_dump(config), encoding="utf-8")

    assert repository.delete_unlisted_image("art", spare) == {"deleted": spare}
    assert not (tmp_path / "projects" / "art" / spare).exists()
    trashed = list((tmp_path / ".builder-trash" / "files" / "art").glob(f"*-{spare}"))
    assert len(trashed) == 1

    for still_used in (used, cover):
        with pytest.raises(ConflictError):
            repository.delete_unlisted_image("art", still_used)
        assert (tmp_path / "projects" / "art" / still_used).is_file()
    with pytest.raises(NotFoundError):
        repository.delete_unlisted_image("art", spare)
    with pytest.raises(ValueError):
        repository.delete_unlisted_image("art", "../index.md")


def test_search_console_code_is_taken_from_a_pasted_tag(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    code = "Sy8zl0UuITLzST_GzsAntsXppMuPEivvF4btiIqTCeM"
    tag = f'<meta name="google-site-verification" content="{code}" />'
    for pasted in (tag, f"  {code} "):
        repository.save_config({**repository.read_config(), "search_console": {"verification": pasted}})
        assert repository.read_config()["search_console"] == {"verification": code}

    repository.save_config({**repository.read_config(), "search_console": {"verification": ""}})
    assert "search_console" not in repository.read_config()

    for bad in ("<script>alert(1)</script>", 'content="short"', {"verification": 5}):
        settings = bad if isinstance(bad, dict) else {"verification": bad}
        with pytest.raises(ValueError):
            repository.save_config({**repository.read_config(), "search_console": settings})


def test_about_layout_is_validated_and_keeps_only_changes(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    config = repository.read_config()
    config["about_layout"] = {"photo_side": "right", "photo_position": "center", "text_position": "top",
                              "mobile_photo": "above", "photo_width": 49.6, "photo_fill": True}
    repository.save_config(config)
    assert repository.read_config()["about_layout"] == {
        "photo_side": "right", "text_position": "top", "photo_width": 50, "photo_fill": True,
    }

    config = repository.read_config()
    config["about_layout"] = {"photo_side": "left", "photo_fill": False}
    repository.save_config(config)
    assert "about_layout" not in repository.read_config()

    for bad in ({"photo_side": "middle"}, {"photo_width": 90}, {"photo_fill": "yes"}, {"size": 3}):
        with pytest.raises(ValueError):
            repository.save_config({**repository.read_config(), "about_layout": bad})


def test_requested_range_reads_the_forms_browsers_send() -> None:
    from scripts.site_builder import requested_range

    assert requested_range("bytes=0-", 10) == (0, 9)
    assert requested_range("bytes=2-5", 10) == (2, 5)
    assert requested_range("bytes=4-100", 10) == (4, 9)
    assert requested_range("bytes=-3", 10) == (7, 9)
    # Several ranges at once, or nonsense: the whole file.
    assert requested_range("bytes=0-1,4-5", 10) is None
    assert requested_range("lines=1-2", 10) is None
    with pytest.raises(ValueError):
        requested_range("bytes=10-", 10)


def test_builder_serves_a_project_video_in_parts_for_safari(tmp_path: Path) -> None:
    repository = create_site(tmp_path)
    repository.create_project("artwork", "Artwork")
    content = bytes(range(256)) * 4
    (tmp_path / "projects" / "artwork" / "clip.mp4").write_bytes(content)
    server = BuilderServer(("127.0.0.1", 0), repository, "http://127.0.0.1:1/")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/projects/artwork/images/clip.mp4"
        with urlopen(Request(url, headers={"Range": "bytes=0-1"})) as response:
            assert response.status == 206
            assert response.headers["Content-Range"] == "bytes 0-1/1024"
            assert response.headers["Accept-Ranges"] == "bytes"
            assert response.headers["Content-Type"] == "video/mp4"
            assert response.read() == content[:2]
        with urlopen(Request(url, headers={"Range": "bytes=1000-"})) as response:
            assert response.read() == content[1000:]
        with urlopen(url) as response:
            assert response.status == 200 and response.read() == content
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url, headers={"Range": "bytes=5000-"}))
        assert error.value.code == 416
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def start_builder(repository: SiteRepository) -> tuple[BuilderServer, threading.Thread, str]:
    server = BuilderServer(("127.0.0.1", 0), repository, "http://127.0.0.1:1/")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def post_json(url: str, payload: dict) -> Request:
    return Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")


def test_builder_logs_problems_but_not_successful_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repository = create_site(tmp_path)
    server, thread, base_url = start_builder(repository)
    try:
        with urlopen(f"{base_url}/api/state"):
            pass
        with urlopen(f"{base_url}/api/status"):
            pass
        assert capsys.readouterr().err == ""

        with pytest.raises(HTTPError) as missing:
            urlopen(f"{base_url}/api/projects/nothing/images/01.jpg")
        with pytest.raises(HTTPError):
            urlopen(f"{base_url}/favicon.ico")
        with urlopen(post_json(f"{base_url}/api/client-log", {"kind": "shown", "message": "Не сохранилось"})):
            pass
        with urlopen(post_json(f"{base_url}/api/client-log", {"kind": "error", "message": "TypeError: boom"})):
            pass

        def broken_state() -> dict:
            raise KeyError("covers")

        monkeypatch.setattr(repository, "state", broken_state)
        with pytest.raises(HTTPError) as crashed:
            urlopen(f"{base_url}/api/state")
        assert crashed.value.code == 500
        assert json.loads(crashed.value.read())["error"] == site_builder.INTERNAL_ERROR
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    lines = capsys.readouterr().err.splitlines()
    problem = json.loads(missing.value.read())["error"]
    assert any(" WARN GET /api/projects/nothing/images/01.jpg → 404 in " in line and problem in line for line in lines)
    assert not any("favicon" in line or "client-log" in line for line in lines)
    assert any(line.endswith(" WARN Shown to the user: Не сохранилось") for line in lines)
    assert any(line.endswith(" ERROR Browser error: TypeError: boom") for line in lines)
    assert any(" ERROR GET /api/state → 500 in " in line and "unexpected error:" in line for line in lines)
    assert any("KeyError: 'covers'" in line for line in lines)


def test_builder_logs_changes_with_their_outcome(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = create_site(tmp_path)
    server, thread, base_url = start_builder(repository)
    try:
        with urlopen(post_json(f"{base_url}/api/projects", {"slug": "new-work", "title": "New work"})):
            pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    [line] = capsys.readouterr().err.splitlines()
    assert " POST /api/projects → 201 in " in line
    assert " WARN " not in line and " ERROR " not in line


def test_builder_notes_when_the_previous_run_vanished(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    marker = tmp_path / site_builder.RUN_MARKER
    marker.parent.mkdir(parents=True)
    gone = subprocess.Popen(["true"])
    gone.wait()

    marker.write_text(json.dumps({"pid": gone.pid, "started": "2026-12-31 13:02:13"}))
    site_builder.note_previous_run(tmp_path)
    assert f"WARN The previous builder (pid {gone.pid}, started 2026-12-31 13:02:13) ended without stopping" in (
        capsys.readouterr().err
    )

    for pid in (site_builder.os.getpid(), site_builder.os.getppid()):  # this run after a restart; a live one
        marker.write_text(json.dumps({"pid": pid}))
        site_builder.note_previous_run(tmp_path)
    site_builder.remove_run_marker(tmp_path)
    site_builder.note_previous_run(tmp_path)
    assert capsys.readouterr().err == ""


def test_builder_marks_a_running_builder(tmp_path: Path) -> None:
    site_builder.write_run_marker(tmp_path)
    assert json.loads((tmp_path / site_builder.RUN_MARKER).read_text())["pid"] == site_builder.os.getpid()
    site_builder.remove_run_marker(tmp_path)
    assert not (tmp_path / site_builder.RUN_MARKER).exists()
