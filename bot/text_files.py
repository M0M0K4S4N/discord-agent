"""Atomic UTF-8 writes for human editors."""

import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory


def replace_text(path: Path, text: str) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / path.name
        staged.write_bytes(text.encode("utf-8"))
        staged.chmod(mode)
        os.replace(staged, path)
