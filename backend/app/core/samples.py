"""Recognize release sample markers without matching words like 'resampled'."""
from __future__ import annotations

import re
from pathlib import Path

# Underscores are separators in scene names. Only whole folder names count:
# a directory such as "Sample.Show.S01" can contain a complete release.
_MARKER = r"(?:samples?|smpl)(?:[ ._-]*\d{1,3})?"
_FILE = re.compile(rf"(?:^|[\W_]){_MARKER}(?=$|[\W_])", re.I)
_FOLDER = re.compile(rf"[\W_]*{_MARKER}[\W_]*", re.I)


def marked_sample(path: Path, title: str | None = None) -> bool:
    if any(_FOLDER.fullmatch(part) for part in path.parent.parts):
        return True
    stem = path.stem
    if not _FILE.search(stem):
        return False
    # "The.Sample.Show.S01E01" is a main file for "The Sample Show".
    # A second marker after the title still identifies its preview.
    if title and _FILE.search(title):
        words = re.findall(r"[^\W_]+", title.casefold())
        parts = re.findall(r"[^\W_]+", stem.casefold())
        if parts[:len(words)] == words and not _FOLDER.fullmatch(stem):
            return bool(_FILE.search(" ".join(parts[len(words):])))
    return True
