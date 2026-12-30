"""Local bus cursor persistence. Only notification IDs are stored."""

import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path


def is_notification_id(value):
    return type(value) is int and value >= 0


class StatePersistenceError(RuntimeError):
    """The persistent notification state could not be accessed."""


class StateFile:
    """Persistent notification state, exclusively owned by one client.

    Use as a context manager. The lock lives in a separate file because
    atomically replacing the JSON file changes its inode.
    """

    def __init__(self, filename=None, *, url=None, db=None, channel=None):
        if filename is None:
            if not all((url, db, channel)):
                raise ValueError("URL, database and channel are required for a default state file")
            filename = self.default_filename(url, db, channel)
        self.filename = Path(filename).expanduser().resolve()
        self._lock_fd = None

    @staticmethod
    def default_filename(url, db, channel):
        """Return a unique state-file path for an endpoint/database/channel."""
        identity = json.dumps([url.rstrip("/"), db, channel], separators=(",", ":"))
        name = hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"
        directory = os.environ.get("XDG_STATE_HOME")
        if not directory or not Path(directory).is_absolute():
            directory = Path.home() / ".local" / "state"
        return Path(directory) / "odoo-printer" / name

    def __enter__(self):
        if self._lock_fd is not None:
            raise RuntimeError("State file is already open")
        lock_path = self.filename.with_name(self.filename.name + ".lock")
        try:
            self.filename.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(fd)
                raise
        except BlockingIOError as exc:
            raise StatePersistenceError(
                "State file already in use: %s" % self.filename
            ) from exc
        except OSError as exc:
            raise StatePersistenceError(
                "Cannot open print state: %s" % self.filename
            ) from exc
        self._lock_fd = fd
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def close(self):
        if self._lock_fd is not None:
            fd, self._lock_fd = self._lock_fd, None
            # Closing the descriptor releases the lock. Do not unlink the lock
            # file: another client may already have opened the same inode.
            os.close(fd)

    def _require_lock(self):
        if self._lock_fd is None:
            raise RuntimeError("State file must be opened with a context manager")

    def load(self):
        self._require_lock()
        try:
            with self.filename.open(encoding="utf-8") as stream:
                state = json.load(stream)
        except FileNotFoundError:
            return {"last": None, "seen": []}
        except OSError as exc:
            raise StatePersistenceError(
                "Cannot read print cursor: %s" % self.filename
            ) from exc

        # Never silently fall back to a fresh subscription for a damaged file.
        if (
            not isinstance(state, dict)
            or "last" not in state
            or not (state.get("last") is None or is_notification_id(state.get("last")))
            or not isinstance(state.get("seen"), list)
            or not all(is_notification_id(item) for item in state["seen"])
        ):
            raise ValueError("Invalid print notification state file: %s" % self.filename)
        return state

    def save(self, state):
        self._require_lock()
        try:
            self._save(state)
        except OSError as exc:
            raise StatePersistenceError(
                "Cannot persist print cursor: %s" % self.filename
            ) from exc

    def _save(self, state):
        # The random name is only for the temporary file. Atomic replacement
        # keeps the previous complete state intact if writing is interrupted.
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.filename.parent, delete=False
            ) as stream:
                temp_path = Path(stream.name)
                json.dump(state, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.filename)
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
