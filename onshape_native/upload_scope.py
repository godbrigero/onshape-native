"""Optional explicit read scope for caller-selected multipart upload sources."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .client import OnshapeError


def upload_source(path: str) -> Path:
    source = Path(path).expanduser().resolve()
    raw = os.environ.get("ONSHAPE_NATIVE_UPLOAD_SCOPE")
    if raw is None:
        return source
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {"rules"} or not isinstance(value["rules"], list) or not value["rules"]:
            raise ValueError
        matches = []
        for rule in value["rules"]:
            if (not isinstance(rule, dict) or set(rule) != {"path", "access"}
                    or not isinstance(rule["path"], str) or not rule["path"] or rule["access"] not in ("read", "deny")):
                raise ValueError
            root = Path(rule["path"]).expanduser()
            if not root.is_absolute():
                raise ValueError
            root = root.resolve()
            if source.is_relative_to(root):
                matches.append((len(root.parts), rule["access"] == "deny"))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        raise OnshapeError("Invalid configured upload scope; no file opened or request sent.") from None
    if not matches or max(matches)[1]:
        raise OnshapeError(f"Source is outside the configured upload scope: {source}. No file opened or request sent.")
    return source
