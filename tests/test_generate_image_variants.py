import base64
from io import BytesIO
from pathlib import Path

from PIL import Image

from scripts.generate_image_variants import PLACEHOLDER_SIZE, placeholder_data_uri, responsive_widths
from scripts.image_utils import color_manage_image


def decode_placeholder(uri: str) -> Image.Image:
    prefix = "data:image/webp;base64,"
    assert uri.startswith(prefix)
    image = Image.open(BytesIO(base64.b64decode(uri[len(prefix):])))
    image.load()
    return image


def test_placeholder_is_a_tiny_untagged_preview() -> None:
    profile = (Path(__file__).parent / "fixtures" / "display-p3.icc").read_bytes()
    source = Image.new("RGB", (600, 400), (0, 255, 0))
    source.info["icc_profile"] = profile
    uri = placeholder_data_uri(color_manage_image(source))

    preview = decode_placeholder(uri)
    assert max(preview.size) == PLACEHOLDER_SIZE
    assert preview.size == (16, 11)
    assert "icc_profile" not in preview.info
    # Display P3 green is outside sRGB: converted, it keeps some red.
    red, green, _ = preview.convert("RGB").getpixel((8, 5))
    assert green > 200 and red < 120
    assert len(uri) < 600


def test_transparent_images_get_no_placeholder() -> None:
    assert placeholder_data_uri(color_manage_image(Image.new("RGBA", (40, 40), (0, 0, 0, 0)))) is None


def test_responsive_widths_keep_full_source_resolution() -> None:
    targets = (480, 960, 1440)
    assert responsive_widths(300, targets) == [300]
    assert responsive_widths(480, targets) == [480]
    assert responsive_widths(854, targets) == [480, 854]
    assert responsive_widths(1280, targets) == [480, 960, 1280]
    assert responsive_widths(1440, targets) == [480, 960, 1440]
    assert responsive_widths(4000, targets) == [480, 960, 1440]


def test_generator_reuses_unchanged_outputs(tmp_path, monkeypatch, capsys) -> None:
    import shutil

    from PIL import Image

    from scripts import generate_image_variants as generator

    root = tmp_path
    (root / "config").mkdir()
    shutil.copy(generator.ROOT / "config" / "image_optimization.toml", root / "config")
    project = root / "projects" / "demo"
    project.mkdir(parents=True)
    (project / "index.md").write_text(
        "---\nlayout: project\ntitle: Demo\nimages:\n- file: art.png\n  alt: Art\n---\n", encoding="utf-8",
    )
    Image.new("RGB", (600, 400), "red").save(project / "art.png")
    monkeypatch.setattr(generator, "ROOT", root)
    monkeypatch.setattr(generator, "PROJECTS", root / "projects")
    monkeypatch.setattr(generator, "OUTPUT", root / "assets" / "optimized")
    monkeypatch.setattr(generator, "MANIFEST", root / "_data" / "variants.json")
    monkeypatch.setattr(generator, "CACHE", root / "assets" / "optimized" / ".build-cache.json")
    monkeypatch.setattr(generator, "settings_fingerprint", lambda: "settings")

    generator.create_variants()
    assert "1 built, 0 unchanged" in capsys.readouterr().out
    assert (root / "assets" / "optimized" / "demo" / "art" / "480.webp").is_file()
    import json

    entry = json.loads((root / "_data" / "variants.json").read_text())["projects/demo/art.png"]
    assert decode_placeholder(entry["placeholder"]).size == (16, 11)
    assert entry["sources"][0]["avif"] == "/assets/optimized/demo/art/480.avif"
    with Image.open(root / "assets" / "optimized" / "demo" / "art" / "480.avif") as avif:
        assert (avif.format, avif.size) == ("AVIF", (480, 320))

    generator.create_variants()
    assert "0 built, 1 unchanged" in capsys.readouterr().out

    Image.new("RGB", (600, 400), "blue").save(project / "art.png")
    generator.create_variants()
    assert "1 built, 0 unchanged" in capsys.readouterr().out


def test_site_images_are_round_versioned_and_sized(tmp_path, monkeypatch) -> None:
    import json

    from scripts import generate_image_variants as generator

    (tmp_path / "assets" / "images").mkdir(parents=True)
    Image.new("RGB", (300, 200), (30, 90, 200)).save(tmp_path / "assets" / "images" / "me.png")
    Image.new("RGBA", (400, 80), (0, 0, 0, 0)).save(tmp_path / "assets" / "images" / "name.png")
    (tmp_path / "_config.yml").write_text(
        "artist:\n  portrait: /assets/images/me.png\n  wordmark_image: /assets/images/name.png\n", encoding="utf-8",
    )
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    monkeypatch.setattr(generator, "OUTPUT", tmp_path / "assets" / "optimized")
    monkeypatch.setattr(generator, "MANIFEST", tmp_path / "_data" / "variants.json")
    (tmp_path / "_data").mkdir()

    icons = generator.create_site_images()

    assert json.loads((tmp_path / "_data" / "generated_site_images.json").read_text()) == icons
    for name, size in (("icon_32", 32), ("icon_192", 192), ("apple_touch", 180)):
        path, version = icons[name].split("?v=")
        assert version
        with Image.open(tmp_path / path.lstrip("/")) as icon:
            assert icon.size == (size, size)
            corner, centre = icon.convert("RGBA").getpixel((0, 0)), icon.convert("RGBA").getpixel((size // 2, size // 2))
            assert centre == (30, 90, 200, 255)
            # Tabs get transparent corners; the iPhone icon a white tile.
            if name == "apple_touch":
                assert corner == (255, 255, 255, 255)
            else:
                assert corner[3] == 0
    with Image.open(tmp_path / icons["portrait"].split("?")[0].lstrip("/")) as portrait:
        assert (portrait.format, portrait.size) == ("WEBP", (192, 192))
    assert (icons["wordmark_width"], icons["wordmark_height"]) == (400, 80)
    # Narrower than 480: one light copy at its own width; the original stays.
    assert icons["wordmark_sources"] == [{"src": icons["wordmark"], "width": 400}]
    with Image.open(tmp_path / icons["wordmark"].split("?")[0].lstrip("/")) as wordmark:
        assert (wordmark.format, wordmark.size, wordmark.mode) == ("WEBP", (400, 80), "RGBA")
    assert (tmp_path / "assets" / "images" / "name.png").exists()

    Image.new("RGBA", (1600, 400), (0, 0, 0, 0)).save(tmp_path / "assets" / "images" / "name.png")
    icons = generator.create_site_images()
    assert [source["width"] for source in icons["wordmark_sources"]] == [480, 720]
    with Image.open(tmp_path / icons["wordmark"].split("?")[0].lstrip("/")) as wordmark:
        assert wordmark.size == (720, 180)

    (tmp_path / "_config.yml").write_text("artist: {}\n", encoding="utf-8")
    assert generator.create_site_images() == {}
    assert not (tmp_path / "_data" / "generated_site_images.json").exists()


def test_avif_variants_carry_the_rights_metadata(tmp_path, monkeypatch) -> None:
    from scripts import generate_image_variants as generator

    (tmp_path / "_config.yml").write_text(
        "url: https://example.org\nartist:\n  full_name: Ann Artist\n", encoding="utf-8",
    )
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    source = tmp_path / "art.png"
    Image.new("RGB", (600, 400), "red").save(source)
    variants, files = {}, set()

    generator.build_source(source, "art.png", tmp_path / "out", "", variants, files, generator.rights_xmp())

    with Image.open(tmp_path / "out" / "480.avif") as avif:
        xmp = avif.info.get("xmp") or b""
    assert b"Ann Artist" in xmp and b"DMI-PROHIBITED-EXCEPTSEARCHENGINEINDEXING" in xmp


def test_about_photo_gets_responsive_variants(tmp_path, monkeypatch, capsys) -> None:
    import json
    import shutil

    from scripts import generate_image_variants as generator

    root = tmp_path
    (root / "config").mkdir()
    shutil.copy(generator.ROOT / "config" / "image_optimization.toml", root / "config")
    (root / "projects").mkdir()
    (root / "assets" / "images").mkdir(parents=True)
    Image.new("RGB", (1200, 1600), "green").save(root / "assets" / "images" / "about-me.webp")
    (root / "_config.yml").write_text("artist:\n  about_photo: /assets/images/about-me.webp\n", encoding="utf-8")
    monkeypatch.setattr(generator, "ROOT", root)
    monkeypatch.setattr(generator, "PROJECTS", root / "projects")
    monkeypatch.setattr(generator, "OUTPUT", root / "assets" / "optimized")
    monkeypatch.setattr(generator, "MANIFEST", root / "_data" / "variants.json")
    monkeypatch.setattr(generator, "CACHE", root / "assets" / "optimized" / ".build-cache.json")
    monkeypatch.setattr(generator, "settings_fingerprint", lambda: "settings")

    generator.create_variants()

    entry = json.loads((root / "_data" / "variants.json").read_text())["assets/images/about-me.webp"]
    assert (entry["width"], entry["height"]) == (1200, 1600)
    assert [source["width"] for source in entry["sources"]] == [480, 720, 1080, 1200]
    assert entry["sources"][0]["avif"] == "/assets/optimized/site-images/about-me/480.avif"
    assert (root / "assets" / "optimized" / "site-images" / "about-me" / "1200.webp").is_file()
    generator.create_variants()
    assert "0 built, 1 unchanged" in capsys.readouterr().out.splitlines()[-1]
