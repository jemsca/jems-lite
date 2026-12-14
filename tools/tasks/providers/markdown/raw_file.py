"""Raw file transport used by the Markdown task-grammar connector."""

from pathlib import Path
from typing import Any, Optional


class RawFile:
    """Read/write supplied file bytes without interpreting their location or contents."""

    def __init__(self, file_path: str, client: Optional[Any] = None):
        self.path = Path(file_path)
        self.client = client

    def read(self) -> str:
        if self.client is not None:
            return self.client.read_file(self.file_path)
        return self.path.read_text(encoding="utf-8")

    def write(self, content: str) -> None:
        if self.client is not None:
            self.client.write_file(self.file_path, content)
            return
        self.path.write_text(content, encoding="utf-8")

    @property
    def file_path(self) -> str:
        return self.path.as_posix()
