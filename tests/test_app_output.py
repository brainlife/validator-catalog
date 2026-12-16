import errno
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import zlib

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import output_files
import validate

REPORT_HTML = "5e56dc330f7fa604cc3cc291"
IMAGE_PNG = "59666a40b09297d8d8271dfc"
PARC_VOLUME = "5c1a7489f9109beac4a88a1f"
TCKS = "5dcf0047c4ae28d7f2298f48"
IMAGE_CFG = {"image": "image.png"}
REPORT_CFG = {"index": "index.html", "html": "html"}


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\x7f")) + chunk(b"IEND", b""))


def write(folder, name, data):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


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



def archived_with_warning(product, text):
    """An App output that does not match the catalog is reported but still archived."""
    assert product["errors"] == []
    assert any("archived as written" in w and text in w for w in product["warnings"]), product["warnings"]


def set_config(work, update):
    config = json.loads((work / "config.json").read_text())
    update(config)
    (work / "config.json").write_text(json.dumps(config))


def batch_options(enabled=True):
    return {"materialize_output": enabled, "producer_output": {"task_id": "task", "subdir": "out_dir"},
            "producer_staged": True}


def test_standalone_report_normalizes_index_and_preserves_relative_assets(tmp_path):
    html = "<!doctype html><html><img src='assets/plot.png'></html>"
    work, rules = _app_output(tmp_path, REPORT_HTML, {"report.html": html, "assets/plot.png": png()}, REPORT_CFG)
    assert not validate.run(work, rules)["errors"]
    assert (work / "output/index.html").read_text() == html
    assert (work / "output/report.html").read_text() == html
    assert (work / "output/assets/plot.png").read_bytes() == png()
    assert not (work / "output/html").exists()


def test_canonical_report_layout_keeps_index_and_nested_assets(tmp_path):
    work, rules = _app_output(tmp_path, REPORT_HTML, {"index.html": "<div>QC</div>", "html/log.txt": "QC"}, REPORT_CFG)
    product = validate.run(work, rules)
    assert not product["errors"]
    assert (work / "output/index.html").read_text() == "<div>QC</div>"
    assert (work / "output/html/log.txt").read_text() == "QC"


def test_nested_report_keeps_original_asset_base(tmp_path):
    work, rules = _app_output(tmp_path, REPORT_HTML, {"html/index.html": "<html><img src='qc.png'>",
                                                        "html/qc.png": png()}, REPORT_CFG)
    assert not validate.run(work, rules)["errors"]
    assert not (work / "output/index.html").exists()
    assert (work / "output/html/index.html").read_text().endswith("src='qc.png'>")
    assert (work / "output/html/qc.png").is_file()


@pytest.mark.parametrize("files", [{"readme.txt": "no HTML"}, {"html/style.css": "*{}"},
                                   {"wrong.html": "plain text"}, {"fake.html": "<!-- <html> -->"},
                                   {"one.html": "<html></html>", "two.html": "<html></html>"}])
def test_invalid_or_ambiguous_report_does_not_replace_entry(tmp_path, files):
    work, rules = _app_output(tmp_path, REPORT_HTML, files, REPORT_CFG)
    archived_with_warning(validate.run(work, rules), "")
    assert not (work / "output/index.html").exists()
    assert {p.name for p in (work / "output").iterdir()} == {Path(name).parts[0] for name in files}


@pytest.mark.parametrize("batch", [False, True])
def test_png_alias_and_original_filename_survive_publication(tmp_path, batch):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"psd.png": png(), "notes.txt": "extra",
                                                    "figs/plot.svg": "<svg/>"}, IMAGE_CFG)
    set_config(work, lambda c: c.update(_catalog_batch=batch_options(batch)))
    assert not validate.run(work, rules)["errors"]
    output = work / "output"
    assert (output / "image.png").samefile(output / "psd.png")
    assert (output / "image.png").is_symlink() == (not batch)
    assert not (output / "figs").is_symlink()  # folders are real folders on every runner
    if batch:
        assert not any(p.is_symlink() for p in output.rglob("*"))
        (tmp_path / "task").rename(tmp_path / "removed-producer")
    assert (output / "image.png").read_bytes() == png()
    assert (output / "figs/plot.svg").read_text() == "<svg/>"
    assert (output / "notes.txt").read_text() == "extra"


@pytest.mark.parametrize("bad", [b"not png", b"\x89PNG\r\n\x1a\ntruncated", png()[:-1]])
def test_invalid_alternate_png_kept_but_not_accepted(tmp_path, bad):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"wrong.png": bad}, IMAGE_CFG)
    archived_with_warning(validate.run(work, rules), "wrong.png")
    assert not (work / "output/image.png").exists()
    assert (work / "output/wrong.png").read_bytes() == bad


def test_png_requires_unambiguous_alternative_and_prefers_canonical(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"a.png": png(), "b.png": "bad"}, IMAGE_CFG)
    archived_with_warning(validate.run(work, rules), "Multiple .png")
    write(tmp_path / "task/out_dir", "image.png", png())
    assert not validate.run(work, rules)["errors"]
    assert (work / "output/b.png").read_text() == "bad"


def test_canonical_fields_are_required_and_notes_do_not_supply_typed_data(tmp_path):
    work, rules = _app_output(tmp_path, PARC_VOLUME, {"notes.txt": "not a parcellation"},
                              {"parc": "parc.nii.gz", "label": "label.json"})
    product = validate.run(work, rules)
    archived_with_warning(product, "label.json: expected a file")
    archived_with_warning(product, "parc.nii.gz: expected a file")
    assert (work / "output/notes.txt").read_text() == "not a parcellation"


def test_corrupt_canonical_file_is_reported_and_still_archived(tmp_path):
    work, rules = _app_output(tmp_path, PARC_VOLUME, {"label.json": "{bad"},
                              {"parc": "parc.nii.gz", "label": "label.json"})
    archived_with_warning(validate.run(work, rules), "cannot be read as json")
    assert (work / "output/label.json").read_text() == "{bad"


@pytest.mark.parametrize("datatype,files,roles", [
    # A .tck that is not an MRtrix track file is not rebuilt into tcks/.
    (TCKS, {"a.tck": "not tracks"}, {"tcks_json": "tcks.json", "tcks": "tcks"}),
    # generic/images has no documented images.json format, so it is never rebuilt.
    ("5967b799b09297d8d831709e", {"a.jpg": "loose"}, {"images_json": "images.json", "images": "images"}),
])
def test_collection_without_declared_layout_is_reported_and_still_archived(tmp_path, datatype, files, roles):
    work, rules = _app_output(tmp_path, datatype, files, roles)
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert sum("archived as written" in w for w in product["warnings"]) == 2
    assert sorted(p.name for p in (work / "output").iterdir()) == sorted(files)


def tck(count=None, extra=""):
    header = "mrtrix tracks\ndatatype: Float32LE\n" + (f"count: {count}\n" if count is not None else "") + extra
    return (header + "file: . 128\nEND\n").encode() + b"\0" * 16


def rebuilt_with_warning(product, count):
    assert product["errors"] == []
    assert not any("archived as written" in w for w in product["warnings"]), product["warnings"]
    assert any(f"rebuilt tcks/ and tcks.json from {count} loose .tck" in w for w in product["warnings"]), \
        product["warnings"]


@pytest.mark.parametrize("batch", [False, True])
def test_loose_tract_bundles_from_an_app_are_rebuilt_into_the_standard_layout(tmp_path, batch):
    # The layout reported on brainlife.io: neuro/tcks with bundles but no tcks/ or tcks.json.
    bundles = {f"OR_{h}_ecc_{lo}_{hi}.tck": tck(lo * 100 + hi)
               for h in ("lh", "rh") for lo, hi in ((3, 7), (7, 15), (15, 30))}
    work, rules = _app_output(tmp_path, TCKS, bundles, {"tcks_json": "tcks.json", "tcks": "tcks"})
    set_config(work, lambda c: c.update(_catalog_batch=batch_options(batch)))
    product = validate.run(work, rules)
    rebuilt_with_warning(product, 6)
    assert product["secondary"] is False
    output = work / "output"
    assert (output / "tcks").is_dir() and not (output / "tcks").is_symlink()
    manifest = json.loads((output / "tcks.json").read_text())
    assert manifest == [{"name": Path(n).stem, "filename": n, "nfibers": int(Path(n).stem.split("_")[3]) * 100
                         + int(Path(n).stem.split("_")[4])} for n in sorted(bundles)]
    # A real folder of real files, so a dependent App can `cp -R` it (brainlife/amaretti-next#35).
    assert not any(p.is_symlink() for p in (output / "tcks").rglob("*"))
    if batch:
        assert not any(p.is_symlink() for p in output.rglob("*"))
        (tmp_path / "task").rename(tmp_path / "removed-producer")
    else:
        dependent = tmp_path / "dependent"
        dependent.mkdir()
        subprocess.run(["cp", "-R", "../validator/output/tcks", "./tcks/"], cwd=dependent, check=True)
        assert sorted(p.name for p in (dependent / "tcks").iterdir()) == sorted(bundles)
    for name, data in bundles.items():
        assert (output / "tcks" / name).read_bytes() == data
        assert (output / name).read_bytes() == data  # the loose originals are kept too


def test_tck_header_without_a_count_gets_null_nfibers(tmp_path):
    files = {"a.tck": tck(), "b.tck": tck("many"), "c.tck": tck(5, extra="count: 7\n")}
    work, rules = _app_output(tmp_path, TCKS, files, {"tcks_json": "tcks.json", "tcks": "tcks"})
    rebuilt_with_warning(validate.run(work, rules), 3)
    manifest = json.loads((work / "output/tcks.json").read_text())
    assert [e["nfibers"] for e in manifest] == [None, None, 5]


def test_count_after_end_of_header_is_ignored(tmp_path):
    files = {"a.tck": b"mrtrix tracks\nEND\ncount: 9\n"}
    work, rules = _app_output(tmp_path, TCKS, files, {"tcks_json": "tcks.json", "tcks": "tcks"})
    rebuilt_with_warning(validate.run(work, rules), 1)
    assert json.loads((work / "output/tcks.json").read_text())[0]["nfibers"] is None


@pytest.mark.parametrize("files", [
    {"a.tck": tck(3), "tcks/b.tck": tck(4)},          # the App also wrote a tcks/ folder
    {"a.tck": tck(3), "tcks.json": "[]"},              # the App wrote its own manifest
    {"a.tck": tck(3), "b.tck": b"not a track file"},   # one loose file is not a .tck
    {"notes.txt": "no tracks"},                        # nothing to rebuild from
])
def test_ambiguous_tract_layouts_are_archived_as_written(tmp_path, files):
    work, rules = _app_output(tmp_path, TCKS, files, {"tcks_json": "tcks.json", "tcks": "tcks"})
    product = validate.run(work, rules)
    assert product["errors"] == []
    assert any("archived as written" in w for w in product["warnings"]), product["warnings"]
    assert not any("rebuilt" in w for w in product["warnings"])
    if "tcks.json" not in files:
        assert not os.path.lexists(work / "output/tcks.json")
    if not any(n.startswith("tcks/") for n in files):
        assert not os.path.lexists(work / "output/tcks")


def test_upload_with_loose_tracks_is_not_rebuilt(tmp_path):
    work, rules = _app_output(tmp_path, TCKS, {"a.tck": tck(3)}, {"tcks_json": "tcks.json", "tcks": "tcks"})
    set_config(work, lambda c: c.pop("_app"))
    product = validate.run(work, rules)
    assert any("tcks: expected a directory" in e for e in product["errors"])
    assert not (work / "output/tcks.json").is_file()


def test_missing_declared_app_folder_fails_without_broken_links(tmp_path):
    # The App declared out_dir, but the folder is not in the task: nothing to archive.
    work, rules = _app_output(tmp_path, TCKS, {"a.tck": "mrtrix tracks\nEND\n"},
                              {"tcks_json": "tcks.json", "tcks": "tcks"})
    for entry in (tmp_path / "task/out_dir").iterdir():
        entry.unlink()
    (tmp_path / "task/out_dir").rmdir()
    product = validate.run(work, rules)
    assert any("App output folder 'out_dir' was not found" in e for e in product["errors"]), product["errors"]
    assert not (work / "output").exists() or not any((work / "output").iterdir())


def _legacy_app_output(tmp, datatype, files, config_files):
    # Older Apps map each configured file from the task root (subdir "./").
    work, rules = _app_output(tmp, datatype, {}, {})
    for name, data in files.items():
        write(tmp / "task", name, data)
    def legacy(config):
        config.update({fid: f"../task/{name}" for fid, name in config_files.items()})
        config["_inputs"][0]["subdir"] = "./"
    set_config(work, legacy)
    return work, rules


def test_legacy_mapping_skips_missing_paths_and_archives_the_rest(tmp_path):
    work, rules = _legacy_app_output(tmp_path, TCKS, {"tcks/a.tck": "mrtrix tracks\nEND\n"},
                                     {"tcks_json": "tcks.json", "tcks": "tcks"})
    product = validate.run(work, rules)
    archived_with_warning(product, "tcks.json")
    assert (work / "output/tcks/a.tck").read_text() == "mrtrix tracks\nEND\n"
    assert not os.path.lexists(work / "output/tcks.json")


def test_legacy_mapping_with_only_a_stray_log_fails(tmp_path):
    # A log in the task folder is not data: only the configured paths are published.
    work, rules = _legacy_app_output(tmp_path, TCKS, {"app.log": "started\n"},
                                     {"tcks_json": "tcks.json", "tcks": "tcks"})
    product = validate.run(work, rules)
    assert "App output contains no data for this datatype" in product["errors"]
    assert not any("archived as written" in w for w in product["warnings"])
    assert not (work / "output").exists() or not any((work / "output").iterdir())


def test_app_output_with_only_empty_files_still_fails(tmp_path):
    work, rules = _app_output(tmp_path, TCKS, {"empty.tck": ""}, {"tcks_json": "tcks.json", "tcks": "tcks"})
    assert "App output contains no data for this datatype" in validate.run(work, rules)["errors"]


def test_empty_optional_only_app_output_fails(tmp_path):
    rules = json.loads((ROOT / "rules.json").read_text())
    pet = next(key for key, rule in rules.items() if rule["name"] == "neuro/pet")
    roles = {f["id"]: f["filename"] for f in rules[pet]["files"]}
    work, rules = _app_output(tmp_path, pet, {"notes.txt": "no PET data"}, roles)
    assert validate.run(work, rules)["errors"]


@pytest.mark.parametrize("batch", [False, True])
def test_real_finalize_upload_envelope_keeps_only_configured_files(tmp_path, batch):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"alt.png": png(), "unrelated.txt": "extra"}, IMAGE_CFG)
    # Warehouse finalize-upload has provenance and a subdir, but has no _app.
    def as_upload(config):
        del config["_app"]
        config["_catalog_batch"] = {"materialize_output": batch}
        config["_inputs"] = [{"id": "upload", "task_id": "task", "subdir": "upload"}]
        config["image"] = "../task/upload/image.png"
    (tmp_path / "task/out_dir").rename(tmp_path / "task/upload")
    set_config(work, as_upload)
    assert any("image.png: expected a file" in e for e in validate.run(work, rules)["errors"])
    assert not (work / "output/alt.png").exists()
    write(tmp_path / "task/upload", "image.png", png())
    assert not validate.run(work, rules)["errors"]
    assert sorted(p.name for p in (work / "output").iterdir()) == ["image.png"]


def test_many_companions_get_a_bounded_summary(tmp_path):
    files = {f"qc-{i:04}.txt": "x" for i in range(120)}
    files["image.png"] = png()
    work, rules = _app_output(tmp_path, IMAGE_PNG, files, IMAGE_CFG)
    result = validate.run(work, rules)
    assert not result["errors"]
    assert len(result["warnings"]) == 1
    assert "120" in result["warnings"][0] and len(result["warnings"][0]) < 512
    assert len(list((work / "output").iterdir())) == 121


@pytest.mark.parametrize("batch", [False, True])
def test_retry_replaces_old_entries_and_preserves_producer(tmp_path, batch):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"old.png": png(), "stale.txt": "stale"}, IMAGE_CFG)
    set_config(work, lambda c: c.update(_catalog_batch=batch_options(batch)))
    validate.run(work, rules)
    producer = tmp_path / "task/out_dir"
    (producer / "old.png").rename(producer / "new.png")
    (producer / "stale.txt").unlink()
    assert not validate.run(work, rules)["errors"]
    assert sorted(p.name for p in (work / "output").iterdir()) == ["image.png", "new.png"]
    assert (producer / "new.png").read_bytes() == png()


def test_batch_only_publishes_declared_tree_and_rejects_cycles(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"image.png": png()}, IMAGE_CFG)
    source = tmp_path / "task/out_dir"
    (tmp_path / "unrelated.txt").write_text("unrelated")
    (source / "outside.txt").symlink_to(tmp_path / "unrelated.txt")
    (source / "self").symlink_to(source)
    set_config(work, lambda c: c.update(_catalog_batch=batch_options()))
    product = validate.run(work, rules)
    assert any("leaves the declared inputs" in e for e in product["errors"])
    assert any("cyclic directory link" in e for e in product["errors"])
    assert not (work / "output/outside.txt").exists()

@pytest.mark.parametrize("options", [
    {"materialize_output": True},
    {"materialize_output": True, "producer_output": {"task_id": "task", "subdir": "out_dir"}},
    {"materialize_output": True, "producer_output": {"task_id": "wrong", "subdir": "out_dir"},
     "producer_staged": True},
])
def test_unconfirmed_batch_tree_is_not_published(tmp_path, options):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"image.png": png(), "plot.txt": "partially staged"}, IMAGE_CFG)
    set_config(work, lambda c: c.update(_catalog_batch=options))
    result = validate.run(work, rules)
    assert len(result["errors"]) == 1 and "AWS Batch" in result["errors"][0]
    assert not (work / "output").exists()


@pytest.mark.parametrize("batch", [False, True])
def test_conflicting_destinations_never_overwrite_either_input(tmp_path, batch):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"image.png": png(), "sub/image.png": b"another file"}, IMAGE_CFG)
    set_config(work, lambda c: c.update(another="../task/out_dir/sub/image.png", _catalog_batch=batch_options(batch)))
    result = validate.run(work, rules)
    assert any("multiple sources" in e for e in result["errors"])
    assert (tmp_path / "task/out_dir/image.png").read_bytes() == png()
    assert (tmp_path / "task/out_dir/sub/image.png").read_bytes() == b"another file"
    assert (work / "output/image.png").read_bytes() == png()


def test_batch_normalizes_producer_subdir_and_allows_legacy_root_mappings(tmp_path):
    work, rules = _app_output(tmp_path, IMAGE_PNG, {"image.png": png()}, IMAGE_CFG)
    def staged(config):
        config["_catalog_batch"] = batch_options()
        config["_inputs"][0]["subdir"] = "./out_dir//"
    set_config(work, staged)
    assert not validate.run(work, rules)["errors"]
    def legacy(config):
        config["_inputs"][0]["subdir"] = "./"
        config["_catalog_batch"] = {"materialize_output": True}
    set_config(work, legacy)
    assert not validate.run(work, rules)["errors"]
    assert not (work / "output/image.png").is_symlink()


@pytest.mark.parametrize("batch", [False, True])
def test_canonical_report_directory_cannot_link_its_own_ancestor(tmp_path, batch):
    work, rules = _app_output(tmp_path, REPORT_HTML, {"index.html": "<html>QC</html>"}, REPORT_CFG)
    (tmp_path / "task/out_dir/html").symlink_to(tmp_path / "task/out_dir")
    set_config(work, lambda c: c.update(_catalog_batch=batch_options(batch)))
    assert any("cyclic directory" in e for e in validate.run(work, rules)["errors"])
    assert not (work / "output/html").exists()


CORTEXMAP = "5c58aa5ef9109beac4b52f61"


def test_directory_output_is_a_real_folder_a_dependent_app_can_copy(tmp_path):
    # brainlife/amaretti-next#35: a dependent task in the same process reads
    # ../<validator>/output/cortexmap. Apps copy it with `cp -R "$cortexmap" ./cortexmap/`;
    # GNU cp copies a symlinked folder as a link, which fails ("cannot create symbolic link").
    files = {"cortexmap/surf/lh.white.surf.gii": "surf", "cortexmap/func/lh.ndi.func.gii": "ndi"}
    work, rules = _app_output(tmp_path, CORTEXMAP, files, {"cortexmap": "cortexmap"})
    assert not validate.run(work, rules)["errors"]
    folder = work / "output/cortexmap"
    assert folder.is_dir() and not folder.is_symlink()
    assert not any(p.is_symlink() for p in folder.rglob("*"))
    # Hard links: no second copy of the data on disk.
    assert (folder / "func/lh.ndi.func.gii").samefile(tmp_path / "task/out_dir/cortexmap/func/lh.ndi.func.gii")
    dependent = tmp_path / "dependent"
    dependent.mkdir()
    subprocess.run(["cp", "-R", "../validator/output/cortexmap", "./cortexmap/"], cwd=dependent, check=True)
    assert (dependent / "cortexmap/func/lh.ndi.func.gii").read_text() == "ndi"


def test_directory_output_falls_back_to_a_link_when_hard_links_fail(tmp_path, monkeypatch):
    files = {"cortexmap/func/lh.ndi.func.gii": "ndi"}
    work, rules = _app_output(tmp_path, CORTEXMAP, files, {"cortexmap": "cortexmap"})

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "hard links not allowed")
    monkeypatch.setattr(output_files.os, "link", refuse)
    assert not validate.run(work, rules)["errors"]
    folder = work / "output/cortexmap"
    assert folder.is_symlink()
    assert (folder / "func/lh.ndi.func.gii").read_text() == "ndi"
