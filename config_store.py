"""Read, create and atomically update UTF-8 JSON object configuration files."""

import json
import os
from pathlib import Path
import stat
import tempfile
import threading
from weakref import WeakValueDictionary


_path_locks = WeakValueDictionary()
_path_locks_guard = threading.Lock()


def _lock_for(path):
    with _path_locks_guard:
        lock = _path_locks.get(path)
        if lock is None:
            lock = _path_locks[path] = threading.RLock()
        return lock


def _require_object(value):
    if not isinstance(value, dict):
        raise ValueError("Configuration must be a JSON object")
    return value


def _invalid_constant(_value):
    raise ValueError("Configuration contains an invalid JSON number")


def _read_object(file):
    try:
        return _require_object(json.load(file, parse_constant=_invalid_constant))
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("Configuration is not valid UTF-8 JSON") from None


def load_json_object(path, default=None):
    """Read a JSON object, returning default if the file does not exist."""
    path = Path(path).resolve()
    with _lock_for(path):
        try:
            with path.open(encoding="utf-8-sig") as file:
                return _read_object(file)
        except FileNotFoundError:
            return default


def _sync_directory(directory):
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Some filesystems and platforms cannot sync directory entries.
        pass


def _publish(path, data, mode=None):
    file = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent,
        prefix=f".{path.name}.", suffix=".tmp", delete=False,
    )
    staged = Path(file.name)
    try:
        with file:
            json.dump(data, file, indent=2, ensure_ascii=False, allow_nan=False)
            file.write("\n")
            file.flush()
            if os.name != "nt":
                os.fchmod(file.fileno(), mode if mode is not None else 0o600)
            os.fsync(file.fileno())
        if mode is not None:
            os.replace(staged, path)
        elif os.name == "nt":
            # Windows rename fails if the destination already exists.
            os.rename(staged, path)
        else:
            # Hard-link publication atomically fails if someone created the name.
            os.link(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    _sync_directory(path.parent)


def update_json_object(path, updates):
    """Shallow-merge keys in a serialized read/modify/write and return the result."""
    _require_object(updates)
    path = Path(path).resolve()
    with _lock_for(path):
        try:
            with path.open(encoding="utf-8-sig") as file:
                current = _read_object(file)
                mode = stat.S_IMODE(os.fstat(file.fileno()).st_mode)
        except FileNotFoundError:
            current = {}
            mode = None
        current.update(updates)
        _publish(path, current, mode)
        return current


def write_json_object(path, data):
    """Create a JSON object file atomically, raising FileExistsError if present."""
    _require_object(data)
    path = Path(path).absolute()
    with _lock_for(path.resolve()):
        _publish(path, data)
