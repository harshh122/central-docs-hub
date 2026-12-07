"""Platform profile loader.

The generator itself is platform-neutral. Everything that only makes sense for one platform (which annotation marks a
DTO, how REST base paths are declared, which keywords mean "authentication" ...) lives in a small JSON profile under
`<project>/profiles/`. Select one with TECH_PROFILE=<name> (default: liferay), point TECH_PROFILE at a .json path, or
set TECH_PROFILE=none to run with the generic rules only; sections that need a profile rule are then skipped, never
guessed.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("mdx_generator")

PROFILES_DIR = Path(__file__).resolve().parent.parent.parent / "profiles"


def load_profile(name: str | None = None) -> dict[str, Any]:
    """Return the profile dict ({} for `none`, or when the file is missing or invalid)."""
    name = (name if name is not None else os.getenv("TECH_PROFILE", "liferay")).strip()
    if not name or name.lower() == "none":
        return {}
    path = Path(name) if name.lower().endswith(".json") else PROFILES_DIR / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Profile %r could not be loaded (%s); running with generic rules only.", str(path), exc)
        return {}
    return data if isinstance(data, dict) else {}
