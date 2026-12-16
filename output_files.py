"""Assemble the validator-owned output directory for symlink-following or AWS Batch archives.

On other runners files stay symlinks and folders become folders of hard links (a symlink
if hard links fail), so a dependent task can copy a folder with `cp -R`.
"""
import errno
import os
from pathlib import Path
import shutil
import tempfile


class OutputFiles:
    def __init__(self, folder, materialize, allowed):
        self.folder = folder
        self.materialize = materialize
        self.allowed = allowed
        self.sources = {}
        self.parents = set()
        self.copies = {}

    def add(self, source, name, hard_link=False):
        """hard_link: on symlink runners, publish a file as a hard link (a symlink if that fails)."""
        source = Path(source)
        name = Path(name)
        if name.is_absolute() or ".." in name.parts:
            raise ValueError("invalid output filename")
        if name == Path("."):
            for entry in source.iterdir():
                self.add(entry, entry.name)
            return
        if name in self.sources:
            previous = self.sources[name]
            if previous == source or previous.exists() and source.exists() and previous.samefile(source):
                return
            raise ValueError(f"multiple sources map to {name}")
        if name in self.parents or any(parent in self.sources for parent in name.parents):
            raise ValueError(f"conflicting file and directory mappings for {name}")
        target = self.folder / name
        if os.path.lexists(target):
            raise ValueError(f"output filename already exists: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink() and source.is_dir() and (source.resolve() == source.parent.resolve() or
                                                        source.resolve() in source.parent.resolve().parents):
            raise ValueError("cyclic directory link in App output")
        if self.materialize:
            try:
                self._copy(source, target, set())
            except (OSError, RuntimeError, ValueError):
                self._discard(target)
                raise
        else:
            if source.is_dir() or hard_link and source.is_file():
                # A dependent task in the same process reads this folder in place, and Apps copy it
                # with `cp -R "$input" ./name/`, which copies a symlinked folder as a link and fails.
                # A folder of hard links is a real folder that costs no extra disk space.
                try:
                    self._copy(source, target, set(), hard_links_only=True)
                    self.sources[name] = source
                    self.parents.update(name.parents)
                    return
                except (OSError, RuntimeError, ValueError):
                    # Another filesystem, links not permitted, special files: keep the old link.
                    self._discard(target)
            # Anchor the link to its final location, not our scratch directory.
            target.symlink_to(os.path.relpath(source, Path("output") / name.parent))
        self.sources[name] = source
        self.parents.update(name.parents)

    def write(self, name, data):
        """Publish a file the validator generated (not taken from the inputs) as a real file."""
        name = Path(name)
        if name.is_absolute() or ".." in name.parts or name in self.sources or name in self.parents \
                or any(parent in self.sources for parent in name.parents):
            raise ValueError(f"cannot write generated file {name}")
        target = self.folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "x") as stream:
            stream.write(data)
        self.sources[name] = target
        self.parents.update(name.parents)

    def _discard(self, target):
        """Keep a failed directory copy from leaking a partial artifact into the output."""
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif os.path.lexists(target):
            target.unlink()
        self.copies = {inode: copy for inode, copy in self.copies.items()
                       if copy != target and target not in copy.parents}

    def _copy(self, source, target, parents, hard_links_only=False):
        path = source.resolve(strict=True)
        if not hard_links_only and not any(root == path or root in path.parents for root in self.allowed):
            raise ValueError("source link leaves the declared inputs")
        info = path.stat()
        identity = (info.st_dev, info.st_ino)
        if path.is_dir():
            if source.is_symlink() and (path == source.parent.resolve() or path in source.parent.resolve().parents):
                raise ValueError("cyclic directory link in App output")
            if identity in parents:
                raise ValueError("cyclic directory link in App output")
            target.mkdir()
            for child in path.iterdir():
                self._copy(child, target / child.name, parents | {identity}, hard_links_only)
        elif path.is_file():
            if identity in self.copies:
                os.link(self.copies[identity], target)
            else:
                try:
                    os.link(path, target)
                except OSError as exc:
                    # Staged mounts can prohibit hard links or be a different filesystem.
                    if hard_links_only or exc.errno not in (errno.EXDEV, errno.EPERM, errno.EROFS, errno.ENOTSUP,
                                                            errno.ENOSYS):
                        raise
                    shutil.copy2(path, target)
                self.copies[identity] = target
        else:
            raise ValueError("expected a regular file or directory")


def publish(config, allowed, collect):
    """Build in a private directory so reruns replace old validator artifacts without editing inputs."""
    options = config.get("_catalog_batch")
    materialize = isinstance(options, dict) and options.get("materialize_output") is True
    with tempfile.TemporaryDirectory(dir=".") as temporary:
        temp = Path(temporary)
        writer = OutputFiles(temp / "new", materialize, allowed)
        product = collect(writer)
        old = temp / "previous"
        dest = Path("output")
        if os.path.lexists(dest):
            dest.rename(old)
        try:
            if writer.folder.is_dir():
                writer.folder.rename(dest)
        except OSError:
            if os.path.lexists(old):
                old.rename(dest)
            raise
        return product
