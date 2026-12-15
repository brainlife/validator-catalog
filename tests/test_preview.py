import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import nibabel as nib
import numpy as np
from PIL import Image
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import preview


def setup_task(tmp_path, name, data, affine=None, rule_name="neuro/mask"):
    work = tmp_path / "validator"
    work.mkdir()
    source = tmp_path / "producer"
    source.mkdir()
    affine = np.eye(4) if affine is None else affine
    image = nib.MGHImage(data, affine) if name.endswith((".mgz", ".mgh")) else nib.Nifti1Image(data, affine)
    nib.save(image, str(source / name))
    # Upload paths need not have extensions; validation links the canonical name.
    (source / name).rename(source / "blob")
    config = {"image": "../producer/blob", "_outputs": [{"datatype": "id", "meta": {"subject": "one"},
                                                           "tags": ["tag"], "datatype_tags": ["dtag"]}]}
    (work / "config.json").write_text(json.dumps(config))
    rules = {"id": {"name": rule_name, "files": [{"id": "image", "filename": name, "required": True}]}}
    rules_path = work / "rules.json"
    rules_path.write_text(json.dumps(rules))
    subprocess.run([sys.executable, str(ROOT / "validate.py"), "--rules", str(rules_path)], cwd=work, check=True)
    return work


def render(work):
    preview.update_product(work / "config.json", work / "product.json", work / "rules.json")
    return json.loads((work / "product.json").read_text())


def png(entry):
    return Image.open(io.BytesIO(base64.b64decode(entry["base64"], validate=True))).convert("RGB")


@pytest.mark.parametrize("name", ["volume.nii", "volume.nii.gz", "volume.mgh", "volume.mgz"])
def test_preserves_validated_output_and_product_and_is_idempotent(tmp_path, name):
    data = np.zeros((20, 21, 22), dtype=np.float32)
    data[2, 3, 4] = 1
    work = setup_task(tmp_path, name, data)
    original = json.loads((work / "product.json").read_text())
    original["brainlife"] = [{"type": "image/png", "name": "Application QC", "base64": "original"}]
    original["errors"] = ["an unrelated validation error"]
    original["warnings"] = ["existing warning"]
    (work / "product.json").write_text(json.dumps(original))
    result = render(work)
    assert (work / "output" / name).is_symlink()
    assert (work / "output" / name).resolve() == (tmp_path / "producer" / "blob")
    assert {k: v for k, v in result.items() if k != "brainlife"} == {k: v for k, v in original.items() if k != "brainlife"}
    assert result["brainlife"][0] == original["brainlife"][0]
    entry = result["brainlife"][1]
    assert entry["name"] == name and entry["type"] == "image/png" and entry["desc"]
    rendered = np.array(png(entry))
    # Each panel includes the one off-center nonzero voxel, excluding captions.
    for panel in np.hsplit(rendered[:preview.PANEL], 3):
        assert panel.max() > 150
    assert result == render(work)
    assert not (work / "secondary").exists()


def test_reorients_permuted_flipped_axes_and_preserves_voxel_aspect(tmp_path):
    data = np.zeros((9, 21, 7), dtype=np.int16)
    data[2:5, 8:12, 3:6] = 1
    affine = np.diag([1.0, 1.75, 3.0, 1.0])
    image = nib.Nifti1Image(data, affine)
    path = tmp_path / "corners.nii.gz"
    nib.save(image, str(path))
    expected, _ = preview.volume_preview(path, False)
    reordered = image.as_reoriented(np.array([[1, -1], [2, 1], [0, -1]]))
    nib.save(reordered, str(path))
    actual, _ = preview.volume_preview(path, False)
    np.testing.assert_array_equal(np.asarray(expected), np.asarray(actual))
    # Axial panel has physical dimensions 9 mm x 36.75 mm. The block's 3 x 4
    # voxels occupy approximately 12 x 29 pixels rather than 3:4 square pixels.
    axial = np.array(actual)[:preview.PANEL, 2 * preview.PANEL:, 0]
    y, x = np.nonzero(axial)
    assert (x.max() - x.min() + 1) / (y.max() - y.min() + 1) == pytest.approx(3 / 7, abs=.08)


def test_first_frame_and_empty_nonfinite_frame(tmp_path):
    data = np.zeros((12, 13, 14, 2), dtype=np.float32)
    data[3, 4, 5, 0] = np.nan
    data[3, 4, 6, 0] = np.inf
    data[:, :, :, 1] = 743
    work = setup_task(tmp_path, "bold.nii.gz", data)
    entry = render(work)["brainlife"][0]
    assert "First of 2 volumes" in entry["desc"]
    assert "No finite nonzero voxels" in entry["desc"]
    assert np.array(png(entry))[:preview.PANEL].max() == 0


def test_parcellations_show_multiple_labels_in_constant_ranges(tmp_path):
    data = np.zeros((25, 24, 23), dtype=np.int16)
    data[2:10, 5:15, 9:12] = 41
    data[11:18, 5:15, 9:12] = 42
    work = setup_task(tmp_path, "parc.nii.gz", data, rule_name="neuro/parcellation/volume")
    product = render(work)
    assert product["secondary"] is False
    pixels = np.array(png(product["brainlife"][0]))
    colors = np.unique(pixels[:preview.PANEL].reshape(-1, 3), axis=0)
    assert len(colors) >= 3 and np.any(colors[:, 0] != colors[:, 1])


def test_generic_images_only_render_output_and_one_declared_directory(tmp_path):
    out = tmp_path / "output"
    directory = out / "images"
    directory.mkdir(parents=True)
    (tmp_path / "config.json").write_text(json.dumps({"_outputs": [{"datatype": "img"}]}))
    (tmp_path / "rules.json").write_text(json.dumps({"img": {"name": "generic/images", "files": []}}))
    (tmp_path / "product.json").write_text('{"warnings":[],"errors":[],"brainlife":[]}')
    for name in ("z.png", "custom.jpg", "images/one.png", "images/two.jpeg", "other/secret.png"):
        path = out / name
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (20, 10), "red").save(str(path))
    result = render(tmp_path)
    assert [e["name"] for e in result["brainlife"]] == ["custom.jpg", "images/one.png", "images/two.jpeg"]
    assert "3 of 4" in result["brainlife"][0]["desc"]
    assert not result["warnings"]


@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hardlink"])
def test_generic_png_canonical_alias_has_one_preview_and_distinct_images_keep_their_slots(tmp_path, link):
    out = tmp_path / "output"
    out.mkdir()
    producer = tmp_path / "producer"
    producer.mkdir()
    original = producer / "app-psd.png"
    Image.new("RGB", (10, 10), "red").save(original)
    link(original, out / "app-psd.png")
    link(original, out / "image.png")
    for name in ("distinct.png", "extra.png"):
        # Equal content at a different path can still be an intentionally distinct output.
        (out / name).write_bytes(original.read_bytes())
    (tmp_path / "config.json").write_text(json.dumps({"image": "producer/app-psd.png", "_outputs": [{"datatype": "png"}]}))
    (tmp_path / "product.json").write_text('{"brainlife": [], "errors": [], "warnings": []}')
    (tmp_path / "rules.json").write_text(json.dumps({"png": {"name": "generic/image/png",
        "files": [{"id": "image", "filename": "image.png", "required": True}]}}))
    result = render(tmp_path)
    assert [entry["name"] for entry in result["brainlife"]] == ["image.png", "distinct.png", "extra.png"]
    assert not any("limited" in entry["desc"] for entry in result["brainlife"])


def test_oversize_malformed_missing_and_nonvisual_entries(tmp_path, monkeypatch):
    data = np.zeros((4, 5, 6), dtype=np.int16)
    work = setup_task(tmp_path, "volume.nii.gz", data)
    monkeypatch.setattr(preview, "MAX_VOXELS", 10)
    result = render(work)
    assert not result["brainlife"] and not result["errors"]
    assert "preview size limit" in result["warnings"][0]
    (tmp_path / "producer" / "blob").write_bytes(b"bad")
    result = render(work)
    assert len(result["warnings"]) == 2 and not result["brainlife"]
    (tmp_path / "producer" / "blob").unlink()
    (work / "product.json").write_text('{"warnings":[],"errors":[],"brainlife":[]}')
    assert not render(work)["warnings"]
    (work / "rules.json").write_text(json.dumps({"id": {"name": "generic/json", "files": []}}))
    Image.new("L", (20, 20)).save(str(work / "output" / "unrelated.png"))
    assert render(work) == {"errors": [], "warnings": [], "brainlife": []}


def test_enforces_png_and_complete_product_byte_limits(tmp_path, monkeypatch):
    noise = np.random.RandomState(182).randint(0, 256, (384, 384, 3), dtype=np.uint8)
    thumb = preview.encode_png(Image.fromarray(noise))
    assert len(base64.b64decode(thumb)) <= preview.MAX_PNG_BYTES
    work = setup_task(tmp_path, "image.nii", np.ones((4, 5, 6), dtype=np.float32))
    result = json.loads((work / "product.json").read_text())
    result["payload"] = "x" * 1000
    (work / "product.json").write_text(json.dumps(result))
    monkeypatch.setattr(preview, "MAX_PRODUCT_BYTES", 1300)
    result = render(work)
    assert not result["brainlife"] and "size limit" in result["warnings"][0]
    assert len(result["payload"]) == 1000
    assert (work / "product.json").stat().st_size <= 1300


def test_preview_runtime_failure_does_not_fail_main(tmp_path):
    work = setup_task(tmp_path, "image.nii.gz", np.ones((4, 5, 6), dtype=np.float32))
    (work / "config.json").write_text(json.dumps(
        {"mask": "../producer/blob", "_outputs": [{"datatype": "5a281aee2c214c9ba83ce620"}]}))
    # Substitute only the external runtime; real catalog validation still runs.
    fake = tmp_path / "singularity"
    fake.write_text('#!/bin/bash\nshift 2\ncase "$1" in *dipy*) exit 55;; esac\nshift\nexec "$@"\n')
    fake.chmod(0o755)
    result = subprocess.run(["/bin/bash", str(ROOT / "main")], cwd=work, capture_output=True, text=True,
                            env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"]})
    assert result.returncode == 0
    assert "preview runtime failed" in result.stderr
    assert (work / "output" / "mask.nii.gz").is_symlink()
    product = json.loads((work / "product.json").read_text())
    assert product["errors"] == []
    assert product["secondary"] is False
    assert product["brainlife"] == []
    assert any("runtime failed" in warning for warning in product["warnings"])


def test_downsampling_retains_sparse_off_center_voxels_on_all_three_planes(tmp_path):
    data = np.zeros((256, 256, 256), dtype=np.uint8)
    data[1, 1, 1] = 1  # maps between nearest-neighbor samples at this resolution
    path = tmp_path / "sparse.nii"
    nib.save(nib.Nifti1Image(data, np.eye(4)), str(path))
    image, _ = preview.volume_preview(path, False)
    for panel in np.hsplit(np.asarray(image)[:preview.PANEL], 3):
        assert np.any(panel > 0)


def test_thumbnail_composites_transparency_and_respects_jpeg_orientation(tmp_path):
    path = tmp_path / "overlay.png"
    image = Image.new("RGBA", (2, 1), (255, 0, 0, 0))
    image.putpixel((1, 0), (0, 0, 0, 255))
    image.save(path)
    thumb, _ = preview.raster_preview(path)
    assert np.asarray(thumb).tolist() == [[[224, 224, 224], [0, 0, 0]]]
    jpeg = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (12, 8), "white")
    exif = image.getexif()
    exif[274] = 6
    image.save(jpeg, exif=exif)
    thumb, _ = preview.raster_preview(jpeg)
    assert thumb.size == (8, 12)


def test_main_skips_preview_runtime_for_nonvisual_outputs(tmp_path):
    fake = tmp_path / "singularity"
    fake.write_text('#!/bin/bash\nshift 2\ncase "$1" in *dipy*) touch unexpected-dipy; exit 55;; esac\nshift\nexec "$@"\n')
    fake.chmod(0o755)
    (tmp_path / "record.json").write_text('{"ok":true}')
    (tmp_path / "config.json").write_text('{"data":"record.json","_outputs":[{"datatype":"unknown"}]}')
    subprocess.run(["/bin/bash", str(ROOT / "main")], cwd=tmp_path, check=True,
                   env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"]})
    assert not (tmp_path / "unexpected-dipy").exists()
    assert json.loads((tmp_path / "product.json").read_text())["secondary"] is False
    assert json.loads((tmp_path / "output/record.json").read_text()) == {"ok": True}


def test_16_bit_grayscale_png_is_scaled_not_clipped_to_white(tmp_path):
    # A 0-4000 gradient: without intensity scaling almost every pixel clips to 255.
    ramp = np.tile(np.linspace(0, 4000, 64).astype(np.uint16), (16, 1))
    path = tmp_path / "gradient.png"
    Image.fromarray(ramp).save(path)
    with Image.open(str(path)) as check:
        assert check.mode.startswith("I")  # "I;16" on current Pillow, "I" on older versions
    thumb, desc = preview.raster_preview(path)
    gray = np.asarray(thumb)[..., 0]
    assert np.mean(gray == 255) < 0.1
    assert gray[:, 0].max() < 32 and gray[:, -1].min() > 223
    assert np.all(np.diff(gray[8].astype(int)) >= 0)
    assert "scaled" in desc


def test_32_bit_integer_image_is_scaled(tmp_path):
    ramp = np.tile(np.linspace(0, 70000, 64).astype(np.int32), (4, 1))
    gray = np.asarray(preview.scale_to_8bit(Image.fromarray(ramp)))
    assert gray.dtype == np.uint8 and gray[0, 0] == 0 and gray[0, -1] == 255 and 100 < gray[0, 32] < 155


def test_constant_high_bit_depth_image_does_not_divide_by_zero(tmp_path):
    path = tmp_path / "flat.png"
    Image.fromarray(np.full((4, 4), 3000, dtype=np.uint16)).save(path)
    thumb, _ = preview.raster_preview(path)
    assert thumb.size == (4, 4)


def test_phone_mpo_jpeg_uses_first_image_and_its_orientation(tmp_path):
    path = tmp_path / "photo.jpg"
    first = Image.new("RGB", (12, 8), (200, 30, 30))
    second = Image.new("RGB", (12, 8), (30, 30, 200))
    exif = first.getexif()
    exif[274] = 6
    first.save(path, format="MPO", save_all=True, append_images=[second], exif=exif)
    with Image.open(str(path)) as check:
        assert check.format == "MPO" and getattr(check, "n_frames", 1) == 2
    thumb, _ = preview.raster_preview(path)
    assert thumb.size == (8, 12)
    red, green, blue = np.asarray(thumb).reshape(-1, 3).mean(axis=0)
    assert red > 150 and blue < 80
