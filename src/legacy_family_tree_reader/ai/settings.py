"""Per-run settings passed by the pipeline launcher."""
import datetime
import os
from pathlib import Path
from .runtime import DEFAULT_MODEL

OUT = Path(os.environ.get("LEGACY_AI_OUTPUT", "legacy-ai-output")).resolve()
DOCUMENTS = Path(os.environ["LEGACY_AI_DOCUMENTS"]).resolve() if os.environ.get("LEGACY_AI_DOCUMENTS") else None
ANCHORS = tuple(int(value) for value in os.environ.get("LEGACY_AI_ANCHORS", "").split(",") if value)
ENDPOINT = os.environ.get("LEGACY_AI_ENDPOINT", "http://127.0.0.1:19346")
MODEL = os.environ.get("LEGACY_AI_MODEL", DEFAULT_MODEL)
AS_OF = datetime.date.fromisoformat(os.environ.get("LEGACY_AI_AS_OF", datetime.date.today().isoformat()))
WEIGHTS = Path(os.environ.get("LEGACY_AI_GLINER", "~/.cache/legacy-family-tree-reader/gliner")).expanduser()


def document_paths(suffixes):
    if DOCUMENTS is None:
        return []
    return sorted(
        p for p in DOCUMENTS.rglob("*")
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in suffixes
        and not p.is_relative_to(OUT)
        and not any(part.startswith(".") for part in p.relative_to(DOCUMENTS).parts)
    )
