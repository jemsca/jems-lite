"""local_photos_client.py - jems-photos' own local-folder provider."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

_MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".bmp", ".tiff", ".webp",
    ".mp4", ".mov", ".avi", ".m4v",
}


class LocalPhotosError(Exception):
    """Raised for a real problem reading the configured #files instance."""


@dataclass
class MediaItem:
    id: str
    filename: str
    mime_type: str
    product_url: str = ""
    description: str = ""
    base_url: str = ""
    creation_time: str = ""


@dataclass
class UploadResult:
    media_item: MediaItem
    duplicate: bool = field(default=False)


def _scoped(folder: str, album_id: Optional[str]) -> str:
    if not album_id:
        return folder
    return f"{folder.strip('/')}/{album_id}".strip("/") if folder else album_id


class LocalPhotosClient:
    """A #files-backed folder of photo/video files, one album per
    immediate subfolder. `creation_time` is the file's own modified-time
    (no EXIF parsing - a real, accepted limitation, same shape
    google_photos_client.py's own filename-only dedup is)."""

    CAPABILITIES = {"list_media_items", "sweep_new_items", "find_duplicate_groups"}

    def __init__(self, files_provider: Any, folder: str = "", base_path: Optional[str] = None):
        self._files = files_provider
        self.folder = folder
        self.base_path = Path(base_path) if base_path is not None else None

    def _media_item(self, entry: Dict[str, object]) -> MediaItem:
        path = entry["path"]
        filename = Path(path).name
        mime_type, _ = mimetypes.guess_type(filename)
        return MediaItem(
            id=path, filename=filename,
            mime_type=mime_type or "application/octet-stream",
            creation_time=entry.get("created_at", ""),
        )

    @staticmethod
    def _is_media(path: str) -> bool:
        return Path(path).suffix.lower() in _MEDIA_EXTENSIONS

    def list_media_items(
        self, album_id: Optional[str] = None, max_results: Optional[int] = 100,
    ) -> List[MediaItem]:
        """Items under `album_id` (or the whole configured folder), newest
        modified-time first - matches Google Photos' own newest-first
        `list_media_items` convention. One #files round trip
        (`sweep_new_files` with no cutoff returns everything). #files'
        own vocabulary has no extension filter, so this provider applies
        the same media-extension filter the direct-filesystem version
        used to, client-side, on the already-returned entries - no extra
        round trips."""
        entries = self._files.sweep_new_files(_scoped(self.folder, album_id))
        items = [self._media_item(entry) for entry in entries if self._is_media(entry["path"])]
        return items[:max_results] if max_results is not None else items

    def sweep_new_items(
        self, since: Optional[str] = None, album_id: Optional[str] = None,
        max_results: int = 200,
    ) -> List[MediaItem]:
        """Items modified after `since` (an ISO 8601 UTC cutoff, e.g."""
        entries = self._files.sweep_new_files(_scoped(self.folder, album_id), since=since)
        items = [self._media_item(entry) for entry in entries if self._is_media(entry["path"])]
        return items[:max_results]

    def find_duplicate_groups(
        self, album_id: Optional[str] = None, max_results: int = 500,
    ) -> Dict[str, List[MediaItem]]:
        """Items sharing an exact content hash within the scanned scope,
        grouped by that hash - report-only, never deletes. `max_results`
        is accepted for interface compatibility with the Google Photos
        provider but not applied here: the hashing happens entirely
        inside #files' own process (`files.find_duplicate_groups`), so
        there's no per-file cost on this side to cap. Non-media paths are
        filtered out of each group client-side, same reasoning as
        `list_media_items`'s own filter; a group left with only one
        media file after filtering is dropped."""
        groups = self._files.find_duplicate_groups(_scoped(self.folder, album_id))
        result = {}
        for digest, paths in groups.items():
            media_paths = [path for path in paths if self._is_media(path)]
            if len(media_paths) > 1:
                result[digest] = [self._media_item({"path": path, "created_at": ""}) for path in media_paths]
        return result


def build_client_for_instance(
    instance_cfg: Dict[str, Any], files_provider: Any, base_path: Optional[str] = None,
) -> LocalPhotosClient:
    """`files_provider` and `base_path` are both built by the caller
    (`photos_factory.py`) - this function only reads the remaining,
    purely cosmetic `folder` override."""
    folder = instance_cfg.get("folder", "")
    if not isinstance(folder, str):
        raise ValueError("A 'local' photos instance's folder must be a string.")
    return LocalPhotosClient(files_provider, folder=folder, base_path=base_path)
