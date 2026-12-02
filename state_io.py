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
