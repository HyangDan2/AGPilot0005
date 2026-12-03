"""WO-R3.1 WO-01: per-file capability state.

A file's validity and what can be done with it are separate questions. A healthy PNG has no text
layer, so "text index" is not applicable to it -- that must never make the whole file look FAILED.

Each capability is reported on its own:

* ``direct_read``  -- the reader can return the original's text (``supported`` / ``vision_only`` /
  ``unsupported``).
* ``text_index``   -- keyword (FTS) index state for the current revision.
* ``vector_index`` -- embedding state for the current revision.
* ``vision``       -- whether a page/image can be looked at (``supported`` / ``not_applicable``).
  Whether the deployment has a working vision model is reported by the vision call itself
  (``vision_unavailable``), never guessed here.
* ``ocr``          -- whether scanned text can be recovered on this deployment.
"""

from __future__ import annotations

import os
from pathlib import PurePosixPath
from typing import Any, Dict, Optional

TEXT_INDEXABLE_STRUCTURED = {".pdf", ".docx", ".pptx", ".xlsx"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VISION_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}

# Index-time outcomes that describe the file, not a failure of the system.
# content_not_captured: a browser-folder file whose text the browser did not send (WP-06).
NOT_APPLICABLE_CODES = {"unsupported_media_type", "no_extractable_text", "content_not_captured"}


def _ext(name: str) -> str:
    return PurePosixPath(name or "").suffix.lower()


def ocr_available() -> bool:
    """OCR is available only when the deployment says so (the parser host has an OCR engine)."""

    return (os.environ.get("AGCORE_OCR_AVAILABLE") or "").strip().lower() in ("1", "true", "yes", "on")


def _text_index_state(index_status: Optional[str], index_error: Optional[str]) -> str:
    status = (index_status or "").upper()
    if status == "SKIPPED":
        return "not_applicable"
    if status in ("READY", "PARTIAL"):
        return status.lower()
    if status in ("PENDING", "INDEXING"):
        return "pending"
    if status == "STALE":
        return "stale"
    if status == "CANCELLED":
        return "cancelled"
    if status == "FAILED":
        return "failed"
    return "none"


def file_capabilities(
    name: str,
    mime_type: Optional[str],
    index_status: Optional[str],
    index_error: Optional[str],
    *,
    textual: bool,
    embeddings_enabled: bool,
) -> Dict[str, Any]:
    ext = _ext(name)
    image = ext in IMAGE_EXTENSIONS or (mime_type or "").startswith("image/")
    if textual or ext in TEXT_INDEXABLE_STRUCTURED:
        direct = "supported"
    elif image:
        direct = "vision_only"
    else:
        direct = "unsupported"

    text_state = _text_index_state(index_status, index_error)
    if text_state == "ready":
        # On READY, index_error carries the embedding error (the text index itself succeeded).
        vector = "failed" if index_error else ("ready" if embeddings_enabled else "disabled")
    elif text_state in ("pending", "stale", "cancelled"):
        vector = text_state if embeddings_enabled else "disabled"
    elif text_state == "not_applicable":
        vector = "not_applicable"
    else:
        vector = text_state if embeddings_enabled else "disabled"

    caps: Dict[str, Any] = {
        "direct_read": direct,
        "text_index": text_state,
        "vector_index": vector,
        "vision": "supported" if (image or ext in VISION_EXTENSIONS) else "not_applicable",
        "ocr": ("available" if ocr_available() else "unavailable") if (image or ext == ".pdf") else "not_applicable",
    }
    if index_error == "content_not_captured":
        # Listed from a browser folder whose content never reached the server (WP-06).
        caps["direct_read"] = "not_captured"
    if text_state == "not_applicable" and index_error:
        caps["text_index_reason"] = index_error
    if text_state == "partial" and index_error:
        caps["text_index_reason"] = index_error
    if text_state == "failed" and index_error:
        caps["text_index_error"] = index_error
    return caps
