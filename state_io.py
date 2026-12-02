"""Shared atomic JSON writes for greatgoldnews state files.

V2.18 Phase 4 item 1 (Atomic Save & Backup).

Problem it fixes: every state save used ``Path.write_text`` directly,
which truncates the file first and then writes. A crash (or a killed
runner) mid-write left a truncated JSON file; the next load then read
``{}`` and a later save permanently wiped the open trade, history and
stats. There was no backup and no check that what was written was valid.

Guarantees of :func:`atomic_write_json`:
- the destination file is NEVER left truncated: the new content is
  written to a temp file in the same directory, flushed and fsynced,
  then moved into place with ``os.replace`` (atomic on one filesystem),
  followed by a directory fsync;
- the previous GOOD file is kept as ``<name>.bak`` (updated only when
  the current file still parses as valid JSON, so a corrupt file never
  overwrites a good backup);
- after the replace, the file is re-read and parsed, and must equal the
  object that was written — on any mismatch the ``.bak`` is restored
  and ``RuntimeError`` is raised;
- on any failure before the replace, the original file is untouched
  and the temp file is removed.

Scope and limits (honest):
- this is per-write atomicity, not cross-process locking. Runs are
  serialised by the shared GitHub Actions concurrency group
  (``gold-bot-shared-state``), so two writers never run at once;
- ``.bak`` is a local, same-filesystem recovery copy only. It is NOT
  committed to git (the workflows ``git add`` named files only), so
  the cross-run backup remains the committed state in git history.
  Item 3 (Load/Restore) will use ``.bak`` for recovery; item 1 only
  creates and maintains it.
- callers must NOT swallow the ``RuntimeError``: a failed save must
  fail the run loudly (workflow failure alert) rather than silently
  continue with unsaved state.
"""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def _bak_path(path):
    return path.with_name(path.name + ".bak")


def _load_json_file(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _fsync_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _restore_bak(path, bak):
    """Best-effort restore of the previous good file; never raises."""
    if not bak.is_file():
        return
    try:
        shutil.copyfile(bak, path)
        _fsync_dir(path.parent)
    except OSError:
        pass


def atomic_write_json(path, obj, *, indent=2):
    """Atomically write *obj* as JSON to *path* (see module docstring).

    Raises ``RuntimeError`` (or ``OSError``) on failure; on failure
    before the replace the original file is untouched, and on a
    post-write validation failure the ``.bak`` is restored.
    """
    path = Path(path)
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    json.loads(text)  # serialisation must succeed before touching disk
    bak = _bak_path(path)
    if path.is_file():
        try:
            _load_json_file(path)
        except (OSError, ValueError):
            pass  # corrupt current file: keep the older .bak, don't overwrite it
        else:
            shutil.copyfile(path, bak)
            _fsync_file(bak)
    tmp = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.",
                                        suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
        _fsync_dir(path.parent)
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        landed = _load_json_file(path)
    except (OSError, ValueError) as exc:
        _restore_bak(path, bak)
        raise RuntimeError(
            f"atomic write validation failed for {path}: {exc}") from exc
    if landed != obj:
        _restore_bak(path, bak)
        raise RuntimeError(
            f"atomic write validation failed for {path}: content mismatch")
    return path


# ---------------------------------------------------------------------------
# Loading with recovery (V2.18 Phase 4 item 3 — Load/Restore)
# ---------------------------------------------------------------------------

def _git_head_json(path):
    """Best-effort: read *path*'s committed version from git HEAD.

    Returns a dict, or None when unavailable (not a git repo, file not
    tracked at HEAD, git failed, or the committed content is not a
    JSON object). Never raises.
    """
    try:
        result = subprocess.run(
            ["git", "show", f"HEAD:{Path(path).name}"],
            cwd=str(Path(path).parent), capture_output=True, text=True,
            timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def load_json_recovered(path):
    """Load a JSON object from *path*, recovering when it is damaged.

    Returns ``(data, source)`` where source is one of:
    - ``"file"`` — the file parsed as a JSON object;
    - ``"missing"`` — no file exists yet (first run); data is ``{}``;
    - ``"bak"`` — the file was unreadable (missing, truncated,
      invalid JSON, or not a JSON object) and ``<name>.bak`` parsed;
    - ``"git"`` — file and ``.bak`` both unusable, but the version
      committed at git HEAD parsed.

    Raises ``RuntimeError`` when the file exists but is unreadable AND
    no usable backup exists. Callers must warn loudly and must NOT
    continue with an empty state that a later save would persist
    (that silent wipe is exactly what this item fixes). A Telegram
    restore alert for this case is Phase 4 item 4, not built yet.
    """
    path = Path(path)
    if not path.exists():
        return {}, "missing"
    try:
        data = _load_json_file(path)
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a JSON object")
        return data, "file"
    except (OSError, ValueError):
        pass
    bak = _bak_path(path)
    if bak.is_file():
        try:
            data = _load_json_file(bak)
            if isinstance(data, dict):
                return data, "bak"
        except (OSError, ValueError):
            pass
    data = _git_head_json(path)
    if data is not None:
        return data, "git"
    raise RuntimeError(
        f"{path} is unreadable and no usable backup exists "
        f"(.bak missing/corrupt, git HEAD unavailable/corrupt). "
        f"Refusing to continue with an empty state.")


def pick_str(raw, key, default=""):
    """Return ``raw[key]`` if it is a string, else *default*."""
    value = raw.get(key, default)
    return value if isinstance(value, str) else default


def pick_list(raw, key):
    """Return ``raw[key]`` if it is a list, else ``[]``."""
    value = raw.get(key, [])
    return value if isinstance(value, list) else []


def pick_dict(raw, key):
    """Return ``raw[key]`` if it is a dict, else ``{}``."""
    value = raw.get(key, {})
    return value if isinstance(value, dict) else {}


def pick_int(raw, key, default=0):
    """Return ``int(raw[key])``; on any conversion error, *default*.

    This is the safe form of the old ``int(raw.get("count", 0))``,
    which sat outside any ``try`` and crashed the whole run when
    ``count`` was e.g. ``"abc"`` or ``None``.
    """
    try:
        return int(raw.get(key, default))
    except (TypeError, ValueError):
        return default


def is_number(value):
    """True for JSON numbers (int/float, not bool)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)
