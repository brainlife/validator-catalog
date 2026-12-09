import gzip
import json
import os
import pathlib
import struct
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import validate  # noqa: E402


def nifti1(shape=(2, 2, 2, 3)):
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    dims = [len(shape)] + list(shape) + [1] * (7 - len(shape))
    struct.pack_into("<8h", hdr, 40, *dims)
    hdr[344:348] = b"n+1\0"
    return bytes(hdr)


def write(tmp, name, data):
    p = tmp / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    return str(p)


# --- formats --------------------------------------------------------------

def test_format_from_file_name():
    assert validate.format_for("dwi.nii.gz", False) == "nifti-gz"
    assert validate.format_for("dwi.bvecs", False) == "bvec"
    assert validate.format_for("sub.ome.zarr", True) == "zarr"
    assert validate.format_for("rois", True) == "dir"
    assert validate.format_for("notes.xyz", False) == "any"


def test_valid_nifti_gz_reports_shape(tmp_path):
    path = write(tmp_path, "t1.nii.gz", gzip.compress(nifti1((4, 5, 6))))
    errors, warnings, info = validate.check_file(path, "nifti-gz")
    assert errors == [] and info["shape"] == [4, 5, 6]


def test_corrupt_gzip_is_an_error(tmp_path):
    good = gzip.compress(nifti1())
    path = write(tmp_path, "t1.nii.gz", good[:-12])
    errors, _, _ = validate.check_file(path, "nifti-gz")
    assert errors


def test_not_a_nifti_is_an_error(tmp_path):
    path = write(tmp_path, "t1.nii.gz", gzip.compress(b"hello" * 100))
    assert validate.check_file(path, "nifti-gz")[0]


def test_invalid_json_is_an_error(tmp_path):
    assert validate.check_file(write(tmp_path, "a.json", "{nope"), "json")[0]
    assert validate.check_file(write(tmp_path, "b.json", '{"a": 1}'), "json")[0] == []


def test_ragged_tsv_is_a_warning(tmp_path):
    errors, warnings, _ = validate.check_file(write(tmp_path, "c.tsv", "a\tb\n1\t2\n3\n"), "tsv")
    assert errors == [] and warnings


def test_bvecs_must_be_numeric_three_rows(tmp_path):
    assert validate.check_file(write(tmp_path, "dwi.bvecs", "0 1\n0 0\n0 0\n"), "bvec")[0] == []
    assert validate.check_file(write(tmp_path, "x.bvecs", "a b\n"), "bvec")[0]
    assert validate.check_file(write(tmp_path, "y.bvecs", "0 1\n0 0\n"), "bvec")[1]


def test_magic_bytes(tmp_path):
    assert validate.check_file(write(tmp_path, "a.png", b"\x89PNG\r\n\x1a\n...."), "png")[0] == []
    assert validate.check_file(write(tmp_path, "b.png", b"GIF89a"), "png")[0]
    assert validate.check_file(write(tmp_path, "c.fif", b"\x00\x00\x00\x64rest"), "fif")[0] == []
    assert validate.check_file(write(tmp_path, "d.edf", b"0       header"), "edf")[0] == []
    assert validate.check_file(write(tmp_path, "e.tck", b"mrtrix tracks\n"), "tck")[0] == []


def test_empty_directory_is_a_warning(tmp_path):
    (tmp_path / "rois").mkdir()
    errors, warnings, _ = validate.check_file(str(tmp_path / "rois"), "dir")
    assert errors == [] and warnings


# --- whole run ------------------------------------------------------------

RULES = {"58c33c5fe13a50849b25879b": {"name": "neuro/dwi", "files": [
    {"id": "dwi", "filename": "dwi.nii.gz", "required": True, "format": "nifti-gz"},
    {"id": "bvecs", "filename": "dwi.bvecs", "required": True, "format": "bvec"},
    {"id": "bvals", "filename": "dwi.bvals", "required": True, "format": "bval"},
    {"id": "sbref", "filename": "sbref.nii.gz", "required": False, "format": "nifti-gz"}]}}


def _upload(tmp, bvals="0 1000 1000"):
    up = tmp / "task" / "upload"
    write(up, "dwi.nii.gz", gzip.compress(nifti1((2, 2, 2, 3))))
    write(up, "dwi.bvecs", "0 1 0\n0 0 1\n0 0 0\n")
    write(up, "dwi.bvals", bvals)
    work = tmp / "validator"
    work.mkdir()
    config = {"dwi": "../task/upload/dwi.nii.gz", "bvecs": "../task/upload/dwi.bvecs",
              "bvals": "../task/upload/dwi.bvals",
              "_outputs": [{"id": "upload", "datatype": "58c33c5fe13a50849b25879b", "meta": {"subject": "01"},
                            "tags": ["t"], "datatype_tags": ["single_shell"]}]}
    (work / "config.json").write_text(json.dumps(config))
    return work


def test_valid_upload_links_files_and_passes_metadata(tmp_path):
    work = _upload(tmp_path)
    product = validate.run(work, RULES)
    assert product["errors"] == []
    assert product["meta"] == {"subject": "01"} and product["datatype_tags"] == ["single_shell"]
    assert os.path.islink(work / "output" / "dwi.nii.gz")
    assert (work / "output" / "dwi.bvals").read_text() == "0 1000 1000"
    assert json.loads((work / "product.json").read_text()) == product


def test_gradient_count_mismatch_is_a_warning(tmp_path):
    product = validate.run(_upload(tmp_path, bvals="0 1000"), RULES)
    assert product["errors"] == [] and any("bvals" in w for w in product["warnings"])


def test_missing_required_file_is_an_error(tmp_path):
    work = _upload(tmp_path)
    config = json.loads((work / "config.json").read_text())
    del config["bvecs"]
    (work / "config.json").write_text(json.dumps(config))
    assert any("bvecs" in e for e in validate.run(work, RULES)["errors"])


def test_missing_configured_required_file_is_an_error(tmp_path):
    work = _upload(tmp_path)
    (tmp_path / "task" / "upload" / "dwi.bvecs").unlink()
    assert any("dwi.bvecs" in error for error in validate.run(work, RULES)["errors"])


def test_fif_override_skips_missing_optional_app_outputs(tmp_path):
    rules = json.loads((ROOT / "rules.json").read_text())
    datatype = "608195ce89df435fd26893c1"
    channels = "name\tstatus\nMEG001\tbad\n"
    write(tmp_path / "task" / "override", "channels.tsv", channels)
    work = tmp_path / "validator"
    work.mkdir()
    # Warehouse supplies paths for every datatype file, even absent optional outputs.
    config = {file["id"]: "../task/override/" + file["filename"] for file in rules[datatype]["files"]}
    config["_outputs"] = [{"id": "override", "datatype": datatype}]
    (work / "config.json").write_text(json.dumps(config))

    product = validate.run(work, rules)

    assert product["errors"] == []
    assert product["warnings"] == []
    assert sorted(path.name for path in (work / "output").iterdir()) == ["channels.tsv"]
    assert (work / "output" / "channels.tsv").read_text() == channels


def test_html_skips_missing_optional_index(tmp_path):
    rules = json.loads((ROOT / "rules.json").read_text())
    write(tmp_path / "task" / "report", "html/report.html", "<html>Report</html>")
    work = tmp_path / "validator"
    work.mkdir()
    config = {
        "index": "../task/report/index.html",
        "html": "../task/report/html",
        "_outputs": [{"id": "report", "datatype": "5e56dc330f7fa604cc3cc291"}],
    }
    (work / "config.json").write_text(json.dumps(config))

    product = validate.run(work, rules)

    assert product["errors"] == []
    assert sorted(path.name for path in (work / "output").iterdir()) == ["html"]
    assert (work / "output" / "html" / "report.html").read_text() == "<html>Report</html>"


def test_missing_configured_optional_directory_is_not_linked(tmp_path):
    work = _upload(tmp_path)
    rules = json.loads(json.dumps(RULES))
    rules["58c33c5fe13a50849b25879b"]["files"].append({"id": "qc", "dirname": "qc", "required": False})
    config = json.loads((work / "config.json").read_text())
    config["qc"] = "../task/upload/qc"
    (work / "config.json").write_text(json.dumps(config))

    assert validate.run(work, rules)["errors"] == []
    assert not os.path.lexists(work / "output" / "qc")


@pytest.mark.parametrize("contents", ["valid", "empty", "invalid", "directory", "dangling_symlink"])
def test_present_optional_file_is_still_validated(tmp_path, contents):
    work = _upload(tmp_path)
    optional = tmp_path / "task" / "upload" / "sbref.nii.gz"
    if contents == "directory":
        optional.mkdir()
    elif contents == "dangling_symlink":
        optional.symlink_to("missing.nii.gz")
    else:
        optional.write_bytes({"valid": gzip.compress(nifti1()), "empty": b"", "invalid": b"not gzip"}[contents])
    config = json.loads((work / "config.json").read_text())
    config["sbref"] = "../task/upload/sbref.nii.gz"
    (work / "config.json").write_text(json.dumps(config))

    product = validate.run(work, RULES)

    if contents == "valid":
        assert product["errors"] == []
        assert (work / "output" / "sbref.nii.gz").read_bytes() == optional.read_bytes()
        assert (work / "output" / "sbref.nii.gz").is_symlink()
    else:
        assert any("sbref.nii.gz" in error for error in product["errors"])


def test_unknown_datatype_only_links_files(tmp_path):
    work = _upload(tmp_path)
    product = validate.run(work, {})
    assert product["errors"] == [] and product["warnings"]
    assert os.path.islink(work / "output" / "dwi.nii.gz")


def test_internal_failure_never_blocks_an_upload(tmp_path, monkeypatch):
    work = _upload(tmp_path)
    monkeypatch.setattr(validate, "check_file", lambda *a: 1 / 0)
    product = validate.run(work, RULES)
    assert product["errors"] == [] and any("internal" in w for w in product["warnings"])
    assert os.path.islink(work / "output" / "dwi.nii.gz")


def test_command_line_runs_in_the_task_directory(tmp_path):
    work = _upload(tmp_path)
    (work / "rules.json").write_text(json.dumps(RULES))
    subprocess.run([sys.executable, str(ROOT / "validate.py"), "--rules", str(work / "rules.json")],
                   cwd=work, check=True)
    assert json.loads((work / "product.json").read_text())["errors"] == []


def test_garbled_gzip_body_is_an_error(tmp_path):
    good = bytearray(gzip.compress(nifti1() * 20))
    for i in range(20, 60):
        good[i] ^= 0xFF
    errors, _, _ = validate.check_file(write(tmp_path, "t1.nii.gz", bytes(good)), "nifti-gz")
    assert errors


def test_format_comes_from_the_file_name_when_rules_omit_it(tmp_path):
    rules = {k: {"name": v["name"], "files": [{x: y for x, y in f.items() if x != "format"} for f in v["files"]]}
             for k, v in RULES.items()}
    work = _upload(tmp_path)
    (tmp_path / "task" / "upload" / "dwi.bvals").write_text("not numbers")
    assert any("dwi.bvals" in e for e in validate.run(work, rules)["errors"])


def test_uploaded_file_missing_from_rules_is_still_linked(tmp_path):
    work = _upload(tmp_path)
    write(tmp_path / "task" / "upload", "extra.txt", "x")
    config = json.loads((work / "config.json").read_text())
    config["extra"] = "../task/upload/extra.txt"
    (work / "config.json").write_text(json.dumps(config))
    product = validate.run(work, RULES)
    assert os.path.islink(work / "output" / "extra.txt")
    assert any("extra" in w for w in product["warnings"])


def test_whole_directory_datatype_links_its_contents(tmp_path):
    # raw and neuro/dtiinit: the datatype is the whole upload directory (dirname ".")
    up = tmp_path / "task" / "upload"
    write(up, "a.txt", "a")
    write(up, "sub/b.txt", "b")
    work = tmp_path / "validator"
    work.mkdir()
    config = {"output": "../task/upload/.", "_outputs": [{"id": "upload", "datatype": "raw"}]}
    (work / "config.json").write_text(json.dumps(config))
    rules = {"raw": {"name": "raw", "files": [{"id": "output", "dirname": ".", "required": True}]}}
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert (work / "output" / "a.txt").read_text() == "a"
    assert (work / "output" / "sub" / "b.txt").read_text() == "b"


def test_dirname_with_trailing_slash_is_linked(tmp_path):
    up = tmp_path / "task" / "upload"
    write(up, "data/m.bin", "m")
    work = tmp_path / "validator"
    work.mkdir()
    config = {"mesh": "../task/upload/data/", "_outputs": [{"id": "upload", "datatype": "mesh"}]}
    (work / "config.json").write_text(json.dumps(config))
    rules = {"mesh": {"name": "mesh", "files": [{"id": "mesh", "dirname": "data/", "required": True}]}}
    assert validate.run(work, rules)["errors"] == []
    assert (work / "output" / "data" / "m.bin").read_text() == "m"


# --- App outputs written to a folder (subdir) -------------------------------
# brainlife hands the validator the datatype's file names inside the App's output folder, and archives only what the
# validator links into output/. Maximilien Chaumon's MEEG Apps (2026-12-09) write one self-contained report.html.

REPORT_HTML = "5e56dc330f7fa604cc3cc291"
IMAGE_PNG = "59666a40b09297d8d8271dfc"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def _app_output(tmp, datatype, files, config_files):
    for name, data in files.items():
        write(tmp / "task" / "out_dir", name, data)
    work = tmp / "validator"
    work.mkdir()
    config = {fid: f"../task/out_dir/{name}" for fid, name in config_files.items()}
    config["_app"] = "app"
    config["_inputs"] = [{"id": "out_dir", "subdir": "out_dir", "task_id": "task", "datatype": datatype}]
    config["_outputs"] = [{"id": "out_dir", "subdir": "output", "datatype": datatype}]
    (work / "config.json").write_text(json.dumps(config))
    return work, json.loads((ROOT / "rules.json").read_text())


def test_single_file_html_report_passes_and_is_kept(tmp_path):
    work, rules = _app_output(tmp_path, REPORT_HTML, {"report.html": "<html><img src='data:,'></html>"},
                              {"index": "index.html", "html": "html"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert (work / "output" / "report.html").read_text().startswith("<html>")


def test_html_report_with_no_html_file_is_kept_with_a_warning(tmp_path):
    work, rules = _app_output(tmp_path, REPORT_HTML, {"notes.txt": "x"}, {"index": "index.html", "html": "html"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert "required file html (html) is missing from the App's output; the rest was kept" in product["warnings"]


def test_png_with_another_name_passes_and_is_kept(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"psd.png": PNG}, {"image": "image.png"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert (work / "output" / "psd.png").read_bytes() == PNG


def test_png_with_another_name_is_still_checked(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"psd.png": "not a png"}, {"image": "image.png"})
    assert validate.run(work, rules)["errors"] == ["psd.png: does not look like a png file"]


def test_extra_files_in_the_app_output_folder_are_kept_with_a_warning(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"image.png": PNG, "notes.txt": "x", "figs/a.svg": "<svg/>"},
                              {"image": "image.png"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert sorted(p.name for p in (work / "output").iterdir()) == ["figs", "image.png", "notes.txt"]
    assert sorted(product["warnings"]) == [
        "figs is not in the datatype's file list; kept unchecked",
        "notes.txt is not in the datatype's file list; kept unchecked",
    ]


def test_a_bug_checking_an_extra_file_never_blocks_the_output(tmp_path, monkeypatch):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"psd.png": PNG}, {"image": "image.png"})
    monkeypatch.setattr(validate, "check_file", lambda *a: 1 / 0)
    product = validate.run(work, rules)
    assert product["errors"] == [] and "internal validator error on psd.png" in product["warnings"][0]
    assert os.path.islink(work / "output" / "psd.png")


# --- required files missing from an App's output ------------------------------
# Before the catalog these datatypes had no validator, so Apps were never held to the file names (2026-12-09: loose
# .tck files for neuro/tcks, loose .jpg files for generic/images). A missing required file is a warning for now; an
# App output folder with nothing in it still fails.

PARC_VOLUME = "5c1a7489f9109beac4a88a1f"
TCKS = "5dcf0047c4ae28d7f2298f48"


def test_app_output_missing_a_required_file_is_kept_with_a_warning(tmp_path):
    work, rules = _app_output(tmp_path, PARC_VOLUME, {"parc.nii.gz": gzip.compress(nifti1((2, 2, 2)))},
                              {"parc": "parc.nii.gz", "label": "label.json"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert product["warnings"] == ["required file label (label.json) is missing from the App's output; the rest was kept"]
    assert sorted(p.name for p in (work / "output").iterdir()) == ["parc.nii.gz"]


def test_app_output_under_other_names_is_kept_with_warnings(tmp_path):
    work, rules = _app_output(tmp_path, TCKS, {"OR_lh.tck": "mrtrix tracks\n", "OR_rh.tck": "mrtrix tracks\n"},
                              {"tcks": "tcks", "tcks_json": "tcks.json"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert sorted(p.name for p in (work / "output").iterdir()) == ["OR_lh.tck", "OR_rh.tck"]


def test_empty_app_output_is_still_an_error(tmp_path):
    work, rules = _app_output(tmp_path, PARC_VOLUME, {}, {"parc": "parc.nii.gz", "label": "label.json"})
    (tmp_path / "task" / "out_dir").mkdir(parents=True)
    assert sorted(validate.run(work, rules)["errors"]) == ["label.json: expected a file", "parc.nii.gz: expected a file"]


def test_app_output_with_a_corrupt_required_file_is_still_an_error(tmp_path):
    work, rules = _app_output(tmp_path, PARC_VOLUME, {"label.json": "{nope"}, {"parc": "parc.nii.gz", "label": "label.json"})
    errors = validate.run(work, rules)["errors"]
    assert len(errors) == 1 and errors[0].startswith("label.json: cannot be read as json")


def test_upload_missing_a_required_file_is_still_an_error(tmp_path):
    work = _upload(tmp_path)
    (tmp_path / "task" / "upload" / "dwi.bvecs").unlink()
    assert validate.run(work, RULES)["errors"] == ["dwi.bvecs: expected a file"]
