import os
import tempfile
from pathlib import Path
import msgpack
from typing import cast


def save_sessions(sessions: dict[str, bytes], sessions_fn: Path) -> None:
    sessions_fn.parent.mkdir(parents=True, exist_ok=True)
    payload = msgpack.packb(sessions, use_bin_type=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=sessions_fn.parent,
        prefix=f".{sessions_fn.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        tmp_path.replace(sessions_fn)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def load_sessions(sessions_fn: Path) -> dict[str, bytes]:
    if not sessions_fn.exists():
        return {}

    unpacked = msgpack.unpackb(sessions_fn.read_bytes(), raw=False)
    if not isinstance(unpacked, dict):
        raise ValueError("Invalid session file format")

    data = cast(dict[object, object], unpacked)
    sessions: dict[str, bytes] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ValueError(
                f"Expected str session key, got {type(key).__name__}")
        if not isinstance(value, bytes):
            raise ValueError(
                f"Expected bytes session data for {key!r}, "
                f"got {type(value).__name__}"
            )
        sessions[key] = value

    return sessions


def load_or_init_sessions(sessions_fn: Path) -> dict[str, bytes]:
    if not sessions_fn.exists():
        sessions: dict[str, bytes] = {}
        save_sessions(sessions, sessions_fn)
        return sessions

    return load_sessions(sessions_fn)
