from __future__ import annotations

import os
from pathlib import Path


def policy_data_dir() -> Path:
    """Return the policy data root, which may be mounted outside the source tree."""
    configured = os.getenv("POLICIES_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent.parent / "policies"
