# SPDX-License-Identifier: AGPL-3.0-or-later
"""What changed between two texts, and a conversation's files as a tree.

Both are plain functions of what they are given, bounded so that no text or
path makes them slow: a change too large to compare line by line is given as
all of the old lines and all of the new, and folders nest only so deep."""

from difflib import SequenceMatcher
from typing import Iterable, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

# Unchanged lines shown around a change.
CONTEXT = 3
# The most lines, on either side, compared line by line, once the same
# beginning and end are set aside: comparing takes time with their product.
MAX_COMPARED = 2000
# Folders below this are part of the file's name.
MAX_DEPTH = 20


class Hunk(BaseModel):
    """Lines that changed together, with a few around them."""

    old_start: int = Field(..., description="Its first line in the older text, from 1")
    new_start: int = Field(..., description="Its first line in the newer text, from 1")
    lines: List[str] = Field(
        ..., description="Each after ' ' (the same), '-' (removed) or '+' (added)"
    )


class Difference(BaseModel):
    added: int = Field(..., description="How many lines were added")
    removed: int = Field(..., description="How many lines were removed")
    hunks: List[Hunk]


def _same(old: List[str], new: List[str]) -> int:
    """How many lines the two begin with alike."""
    count = 0
    for before, after in zip(old, new):
        if before != after:
            break
        count += 1
    return count


def difference(old_text: str, new_text: str) -> Difference:
    old, new = old_text.splitlines(), new_text.splitlines()
    head = _same(old, new)
    tail = _same(old[head:][::-1], new[head:][::-1])
    # The lines around the change stay in, for its context.
    start = max(0, head - CONTEXT)
    kept = max(0, tail - CONTEXT)
    old, new = old[start : len(old) - kept], new[start : len(new) - kept]
    if max(len(old), len(new)) <= MAX_COMPARED:
        groups = list(SequenceMatcher(None, old, new).get_grouped_opcodes(CONTEXT))
    else:
        lead = head - start
        old_end, new_end = len(old) - (tail - kept), len(new) - (tail - kept)
        groups = [
            [
                ("equal", 0, lead, 0, lead),
                ("replace", lead, old_end, lead, new_end),
                ("equal", old_end, len(old), new_end, len(new)),
            ]
        ]
    hunks: List[Hunk] = []
    added = removed = 0
    for group in groups:
        lines: List[str] = []
        for tag, old_from, old_to, new_from, new_to in group:
            if tag == "equal":
                lines += [f" {line}" for line in old[old_from:old_to]]
                continue
            lines += [f"-{line}" for line in old[old_from:old_to]]
            lines += [f"+{line}" for line in new[new_from:new_to]]
            removed += old_to - old_from
            added += new_to - new_from
        hunks.append(
            Hunk(
                old_start=start + group[0][1] + 1,
                new_start=start + group[0][3] + 1,
                lines=lines,
            )
        )
    return Difference(added=added, removed=removed, hunks=hunks)


class TreeEntry(BaseModel):
    """A folder, or a file, of a tree given as rows: top to bottom, each
    folder before what is in it."""

    kind: Literal["folder", "file"]
    name: str
    path: str = Field(..., description="Its folders and its name, joined by '/'")
    depth: int = Field(..., description="How many folders it is in")
    artifact_id: Optional[str] = Field(None, description="The file's artifact")
    mime_type: Optional[str] = None
    file_size: Optional[int] = Field(None, description="In bytes, where known")


class StoredFile(BaseModel):
    id: str
    relative_path: str
    mime_type: Optional[str] = None
    file_size: Optional[int] = None


def _parts(relative_path: str) -> List[str]:
    """A path's folders and name. It is only shown, never opened: ``.``,
    ``..`` and empty parts are left out."""
    parts = [
        part
        for part in relative_path.replace("\\", "/").split("/")
        if part.strip() and part not in (".", "..")
    ] or ["(no name)"]
    if len(parts) > MAX_DEPTH + 1:
        parts = parts[:MAX_DEPTH] + ["/".join(parts[MAX_DEPTH:])]
    return parts


def tree(files: Iterable[StoredFile]) -> List[TreeEntry]:
    """The files in their folders, folders first and each by name."""

    def order(item: Tuple[List[str], StoredFile]) -> List[Tuple[int, str, str]]:
        *folders, name = item[0]
        return [(0, part.casefold(), part) for part in folders] + [
            (1, name.casefold(), name)
        ]

    entries: List[TreeEntry] = []
    open_folders: List[str] = []
    for parts, file in sorted(
        ((_parts(file.relative_path), file) for file in files), key=order
    ):
        *folders, name = parts
        shared = _same(open_folders, folders)
        for depth in range(shared, len(folders)):
            entries.append(
                TreeEntry(
                    kind="folder",
                    name=folders[depth],
                    path="/".join(folders[: depth + 1]),
                    depth=depth,
                )
            )
        open_folders = folders
        entries.append(
            TreeEntry(
                kind="file",
                name=name,
                path="/".join(parts),
                depth=len(folders),
                artifact_id=file.id,
                mime_type=file.mime_type,
                file_size=file.file_size,
            )
        )
    return entries
