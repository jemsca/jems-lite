"""The "local_drive" connector - the #files raw-file contract (read/write/ list, no domain semantics) against a plain local filesystem path."""

from __future__ import annotations

import os
import shutil
import difflib
from datetime import datetime, timezone
import hashlib
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Union, IO


class LocalDriveClient:
    """No credentials - a file is a plain path on a filesystem this process
    can already reach (local disk, mapped drive, or UNC share)."""

    CAPABILITIES = {
        "read_file",
        "write_file",
        "list_files",
        "read_bytes",
        "write_bytes",
        "delete_file",
        "move_file",
        "copy_file",
        "rename_file",
        "open_file",
        "raw_read",
        "edit_file",
        "update_file",
        "compare_files",
        "metadata",
        "exists",
        "create_folder",
        "move_folder",
        "copy_folder",
        "delete_folder",
        "sweep_new_files",
        "find_duplicate_groups",
    }

    def __init__(self, base_path: str):
        self.base_path = Path(base_path)

    def _resolve(self, relative_path: str) -> Path:
        """Joins `relative_path` onto `base_path` and checks it doesn't
        escape via `..` - LEXICALLY (os.path.normpath), matching
        ObsidianClient's own guard and its own documented reason: a
        `Path.resolve()` check would follow a reparse point/symlink and
        could reject (or silently allow past) a legitimate path depending
        on what it points at. Lexical normalization catches a genuine
        `..`-escape attempt without caring what any link along the way
        resolves to."""
        joined = os.path.normpath(str(self.base_path / relative_path))
        base = os.path.normpath(str(self.base_path))
        try:
            common = os.path.commonpath([joined, base])
        except ValueError:
            common = ""
        if os.path.normcase(common) != os.path.normcase(base):
            raise ValueError(
                f"{relative_path!r} resolves outside base_path {self.base_path!r} - refusing.")
        return Path(joined)

    def read_file(self, relative_path: str) -> str:
        return self._resolve(relative_path).read_text(encoding="utf-8")

    @contextmanager
    def open_file(
        self,
        relative_path: str,
        mode: str = "r",
        *,
        encoding: Optional[str] = "utf-8",
    ) -> Iterator[IO]:
        """Open a provider file; callers own the handle through the context."""
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            path = self._resolve(relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            path = self._resolve(relative_path)
        kwargs = {} if "b" in mode else {"encoding": encoding}
        with path.open(mode, **kwargs) as handle:
            yield handle

    def raw_read(self, relative_path: str) -> bytes:
        """Read the stored bytes without decoding or newline translation."""
        return self.read_bytes(relative_path)

    def write_file(self, relative_path: str, content: str) -> None:
        """Writes `content` verbatim - the caller owns the full text (no
        partial-update primitive at this layer, same as ObsidianClient's
        own write_note). Creates the parent directory if it doesn't exist
        yet."""
        path = self._resolve(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def edit_file(self, relative_path: str, editor: Callable[[str], str]) -> None:
        """Apply a text editor function to the current content and save it."""
        current = self.read_file(relative_path)
        updated = editor(current)
        if not isinstance(updated, str):
            raise TypeError("editor must return text")
        self.write_file(relative_path, updated)

    def update_file(
        self,
        relative_path: str,
        content: Union[str, bytes],
        *,
        expected_sha256: Optional[str] = None,
    ) -> None:
        """Replace a file, optionally refusing a stale read-modify-write."""
        path = self._resolve(relative_path)
        if expected_sha256 is not None:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != expected_sha256:
                raise ValueError(
                    f"{relative_path!r} changed since it was read "
                    f"(expected SHA-256 {expected_sha256}, got {actual})"
                )
        if isinstance(content, bytes):
            self.write_bytes(relative_path, content)
        elif isinstance(content, str):
            self.write_file(relative_path, content)
        else:
            raise TypeError("content must be str or bytes")

    def read_bytes(self, relative_path: str) -> bytes:
        return self._resolve(relative_path).read_bytes()

    def write_bytes(
        self, relative_path: str, content: bytes, content_type: str = "application/octet-stream",
    ) -> str:
        """`content_type` is accepted (not used - a local filesystem has no MIME metadata to attach) only so this matches google_drive_client's/ onedrive_client's own `write_bytes(path, content, content_type=...)` signature - `tools/files/request_handler.py`'s `files.upload_file` handler calls every configured provider the same way regardless of which one is behind it, so a provider missing the parameter crashes with a TypeError the first time something actually uploads through it."""
        path = self._resolve(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return relative_path

    def delete_file(self, relative_path: str) -> None:
        """Delete one file identified relative to ``base_path``."""
        self._resolve(relative_path).unlink()

    def move_file(self, source_path: str, destination_path: str) -> None:
        """Move a file without reading it through the text or byte APIs."""
        source = self._resolve(source_path)
        destination = self._resolve(destination_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, destination)

    def rename_file(self, relative_path: str, new_name: str) -> None:
        source = self._resolve(relative_path)
        destination = source.parent / new_name
        os.replace(source, destination)

    def copy_file(self, source_path: str, destination_path: str) -> None:
        """Copy a file while preserving filesystem metadata where supported."""
        source = self._resolve(source_path)
        destination = self._resolve(destination_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    def compare_files(self, first_path: str, second_path: str) -> str:
        """Return a unified text diff; an empty string means equal content."""
        first = self.read_file(first_path).splitlines(keepends=True)
        second = self.read_file(second_path).splitlines(keepends=True)
        return "".join(
            difflib.unified_diff(
                first,
                second,
                fromfile=first_path,
                tofile=second_path,
            )
        )

    def metadata(self, relative_path: str) -> Dict[str, object]:
        """Return stable, provider-neutral metadata for one file or folder."""
        path = self._resolve(relative_path)
        stat = path.stat()
        return {
            "path": Path(relative_path).as_posix(),
            "name": path.name,
            "is_file": path.is_file(),
            "is_directory": path.is_dir(),
            "size": stat.st_size,
            "created_at": stat.st_ctime,
            "modified_at": stat.st_mtime,
            "accessed_at": stat.st_atime,
        }

    def exists(self, relative_path: str) -> bool:
        return self._resolve(relative_path).exists()

    def create_folder(self, relative_path: str) -> None:
        self._resolve(relative_path).mkdir(parents=True, exist_ok=True)

    def move_folder(self, source_path: str, destination_path: str) -> None:
        """Move a folder (and everything under it) without reading its contents."""
        source = self._resolve(source_path)
        destination = self._resolve(destination_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))

    def copy_folder(self, source_path: str, destination_path: str) -> None:
        """Recursively copy a folder; `destination_path` must not already exist."""
        source = self._resolve(source_path)
        destination = self._resolve(destination_path)
        shutil.copytree(source, destination)

    def delete_folder(self, relative_path: str) -> None:
        """Delete a folder and everything under it."""
        shutil.rmtree(self._resolve(relative_path))

    _SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules"}

    def list_files(self, folder: str = "") -> List[str]:
        """Every file under `folder` (relative to `base_path`), recursive,
        as base_path-relative paths (forward slashes, matching this
        family's own path convention elsewhere). No extension filter -
        unlike ObsidianClient's own *.md-only list_notes, this provider's
        domain is files in general, not one document type. Prunes common
        noise directories during the walk (not just filtered from the
        final list) for the same reason ObsidianClient's own list_notes
        does - a real repo-rooted base_path can have thousands of files
        under .git/node_modules that are wasted work to descend into."""
        base = self._resolve(folder)
        out: List[str] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in self._SKIP_DIRS]
            for name in filenames:
                full = Path(dirpath) / name
                out.append(full.relative_to(self.base_path).as_posix())
        return sorted(out)

    def sweep_new_files(self, folder: str = "", since: Optional[str] = None) -> List[Dict[str, object]]:
        """Files under `folder` created at or after `since` (an ISO 8601 timestamp, e.g."""
        cutoff = datetime.fromisoformat(since.replace("Z", "+00:00")) if since else None
        results: List[Dict[str, object]] = []
        for path in self.list_files(folder):
            stat = self._resolve(path).stat()
            created_at = datetime.fromtimestamp(stat.st_ctime, tz=timezone.utc)
            if cutoff is None or created_at >= cutoff:
                results.append({"path": path, "created_at": created_at.isoformat().replace("+00:00", "Z")})
        results.sort(key=lambda r: r["created_at"], reverse=True)
        return results

    def find_duplicate_groups(self, folder: str = "") -> Dict[str, List[str]]:
        groups: Dict[str, List[str]] = {}
        for path in self.list_files(folder):
            digest = hashlib.md5(self.read_bytes(path)).hexdigest()
            groups.setdefault(digest, []).append(path)
        return {digest: paths for digest, paths in groups.items() if len(paths) > 1}
