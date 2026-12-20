"""Atomic writes for login, subscription and conversation state."""

import json
import os
import tempfile
from pathlib import Path


def write_private_json(path: Path, data: object) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the temporary file private from creation, on the same filesystem.
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".agentrelay-private-", delete=False
    )
    try:
        with tmp:
            json.dump(data, tmp)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
