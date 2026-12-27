"""Local bus cursor persistence. Only notification IDs are stored."""

import hashlib
import json
import os
import tempfile
from pathlib import Path


def default_state_file(url, db, channel):
    """Use a different cursor for each Odoo endpoint/database/channel."""
    identity = json.dumps([url.rstrip("/"), db, channel], separators=(",", ":"))
    name = hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"
    directory = os.environ.get("XDG_STATE_HOME")
    if not directory or not Path(directory).is_absolute():
        directory = Path.home() / ".local" / "state"
    return Path(directory) / "odoo-printer" / name


def load_state(filename):
    try:
        with filename.open(encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return {"last": None, "seen": []}
    except OSError as exc:
        raise StatePersistenceError("Cannot read print cursor: %s" % filename) from exc

    # Never silently fall back to a fresh subscription for a damaged file.
    if (
        not isinstance(state, dict)
        or "last" not in state
        or not (state.get("last") is None or is_notification_id(state.get("last")))
        or not isinstance(state.get("seen"), list)
        or not all(is_notification_id(item) for item in state["seen"])
    ):
        raise ValueError("Invalid print notification state file: %s" % filename)
    return state


def is_notification_id(value):
    return type(value) is int and value >= 0


class StatePersistenceError(RuntimeError):
    """A cursor cannot be stored; stop rather than risking restart replay."""


def save_state(filename, state):
    try:
        _save_state(filename, state)
    except OSError as exc:
        raise StatePersistenceError("Cannot persist print cursor: %s" % filename) from exc


def _save_state(filename, state):
    filename.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Atomic replacement prevents a partial state file on interruption.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=filename.parent, delete=False
    ) as stream:
        temp_path = Path(stream.name)
        try:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temp_path, filename)
        finally:
            if temp_path.exists():
                temp_path.unlink()
