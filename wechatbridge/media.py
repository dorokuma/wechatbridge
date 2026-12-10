"""Unified inbound media value type (L1, stdlib only).

``MediaItem`` is produced by the inbound-media pipeline (a later refactor
commit) and consumed by prompt assembly / post-run hooks.  It deliberately
carries no client or message reference — it is an immutable value object.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MediaItem:
    """One inbound media attachment.

    ``kind`` is one of ``"image"`` / ``"file"`` / ``"video"`` / ``"voice"``.
    The sha256 is computed once when bytes are written to disk (in a worker
    thread — or streamed for videos, which never hold the full file in RAM);
    voice items carry a transcript instead of a file hash.
    """

    kind: str
    local_path: str = ""
    mime: str = ""
    sha256: str = ""
    size: int = 0
    source_msg_id: str = ""
    original_name: str = ""
    transcript: str = ""
