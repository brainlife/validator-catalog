"""Resolve the catalog's alternative App report/image layouts in a dedicated output folder."""
import os
from pathlib import Path
import re
import struct
import zlib


def normalized_subdir(value):
    if not value:
        return ""
    if not isinstance(value, str) or value.startswith("/") or re.search(r"[\\\x00-\x1f\x7f]", value) or ".." in value.split("/"):
        return None
    return "/".join(part for part in value.split("/") if part not in ("", "."))


def output_folder(config):
    if not config.get("_app"):
        return None  # finalize-upload sets task_id and subdir too
    source = (config.get("_inputs") or [{}])[0]
    subdir = normalized_subdir(source.get("subdir"))
    task_id = source.get("task_id")
    if not isinstance(task_id, str) or Path(task_id).name != task_id or task_id in ("", ".", ".."):
        return None
    if not subdir:
        return None  # legacy root-layout Apps use only their configured files
    parent = Path("..") / task_id
    folder = parent / subdir
    if folder.is_dir() and parent.resolve() in folder.resolve().parents:
        return folder
    return None


def batch_staging_error(config, folder):
    """A scheduler descriptor is insufficient: the runner must acknowledge the complete copy."""
    options = config.get("_catalog_batch")
    if not isinstance(options, dict) or options.get("materialize_output") is not True:
        return None
    source = (config.get("_inputs") or [{}])[0]
    descriptor = options.get("producer_output")
    subdir = normalized_subdir(source.get("subdir"))
    if subdir is None:
        return "Invalid AWS Batch producer subdirectory"
    expects_folder = bool(config.get("_app") and subdir)
    if not expects_folder and descriptor is None:
        return None  # uploads and legacy per-file App mappings
    expected = {"task_id": source.get("task_id"), "subdir": subdir}
    if not expects_folder or descriptor != expected:
        return "AWS Batch producer output descriptor does not match the App input"
    if options.get("producer_staged") is not True or folder is None:
        return "AWS Batch runner did not confirm staging the complete App output folder"
    return None


def has_document(path):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        head = stream.read(65536)
    head = re.sub(br"<!--.*?-->", b"", head, flags=re.S).lstrip(b"\xef\xbb\xbf \t\r\n")
    return bool(re.match(br"(?:<\?xml[^>]*>\s*)?<(?:!doctype\s+html\b|html(?:\s|>))", head, re.I))


def check_png(path):
    """Check the PNG envelope without decoding the pixels or allocating an image-sized buffer."""
    with path.open("rb") as stream:
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ValueError("does not look like a png file")
        first = True
        has_data = False
        while True:
            header = stream.read(8)
            if len(header) != 8:
                raise ValueError("incomplete PNG")
            size, kind = struct.unpack(">I4s", header)
            if first and (kind != b"IHDR" or size != 13):
                raise ValueError("missing PNG image header")
            if first:
                dimensions = stream.read(8)
                width, height = struct.unpack(">II", dimensions)
                stream.seek(-8, os.SEEK_CUR)
                if not width or not height:
                    raise ValueError("empty PNG dimensions")
                first = False
            crc = zlib.crc32(kind)
            left = size
            while left:
                data = stream.read(min(65536, left))
                if not data:
                    raise ValueError("truncated PNG chunk")
                crc = zlib.crc32(data, crc)
                left -= len(data)
            if stream.read(4) != struct.pack(">I", crc):
                raise ValueError("invalid PNG checksum")
            has_data |= kind == b"IDAT" and size > 0
            if kind == b"IEND":
                if size or not has_data:
                    raise ValueError("missing PNG image data")
                return


def contains_file(folder, predicate):
    """Walk until the first matching file, following staged directories once."""
    pending = [folder]
    seen = set()
    while pending:
        directory = pending.pop()
        info = directory.stat()
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        for entry in directory.iterdir():
            if entry.is_dir():
                pending.append(entry)
            elif entry.is_file() and predicate(entry):
                return True
    return False


def resolve_entry(folder, datatype, uploaded, errors):
    """Override only a documented filename alternative. Return true for a root HTML report."""
    if datatype == "report/html":
        role, suffix, standard = "index", ".html", "index.html"
    elif datatype == "generic/image/png":
        role, suffix, standard = "image", ".png", "image.png"
    else:
        return False

    configured = Path(uploaded.get(role, folder / standard))
    canonical = os.path.lexists(configured)
    if canonical:
        if datatype == "report/html" and os.path.lexists(uploaded.get("html", folder / "html")):
            return False  # Keep normal catalog validation for canonical inputs.
        candidate = configured
    else:
        # Several PNGs are fine (an App with several figures): the first by file name, the order the previews
        # use, is the image and every PNG is kept. Several HTML files leave the report ambiguous.
        candidates = sorted((p for p in folder.iterdir() if p.name.lower().endswith(suffix) and p.is_file()),
                            key=lambda p: p.name)
        if len(candidates) > 1 and datatype == "report/html":
            errors.append(f"Multiple {suffix} files could be the entry; provide {standard}")
            return False
        if not candidates:
            if datatype == "report/html":
                # Keep nested reports at their original location so their relative asset URLs remain correct.
                nested = Path(uploaded.get("html", folder / "html"))
                if nested.is_dir() and not contains_file(nested, lambda p: p.suffix.lower() == ".html" and has_document(p)):
                    errors.append("html/: no HTML report document found")
            return False
        candidate = candidates[0]

    try:
        if datatype == "report/html":
            if not has_document(candidate):
                errors.append(f"{candidate.name}: no HTML report document found")
                return False
        elif not canonical:
            check_png(candidate)
    except (ValueError, OSError, EOFError, struct.error) as exc:
        errors.append(f"{candidate.name}: {exc}")
        return False
    uploaded[role] = str(candidate)
    return datatype == "report/html"
