"""Durable file and lock primitives without domain policy."""

from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
import tempfile
import threading
from typing import TYPE_CHECKING

from transcribe.paths import CACHE_DIR, DATA_DIR

if TYPE_CHECKING:
    from collections.abc import Iterator

_LOCK_GUARD = threading.RLock()
_HELD_LOCKS: dict[Path, tuple[int, int, int, int]] = {}
_PARENT_COMPONENT = ".."
SOURCE_CONTROL_TRANSLATION = dict.fromkeys((*range(9), 11, 12, *range(14, 32), *range(127, 160)))
_MARKDOWN_SUFFIX = ".md"


def _failure(
    category: str,
    code: str,
    message: str,
    recovery: str,
    *,
    partial_state: dict[str, object] | None = None,
) -> RuntimeError:
    state = f"; partial state: {partial_state!r}" if partial_state is not None else ""
    return RuntimeError(f"{code} [{category}]: {message}; recovery: {recovery}{state}")


def fsync_directory(path: Path) -> None:
    """Persist directory-entry changes without following a symlink."""
    descriptor = os.open(
        path,
        os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_temporary(tmp: Path, path: Path) -> None:
    tmp.replace(path)
    fsync_directory(path.parent)
    if tmp.parent != path.parent:
        fsync_directory(tmp.parent)


def _atomic_temporary_directory(path: Path) -> Path:
    try:
        path.relative_to(DATA_DIR)
    except ValueError:
        return path.parent
    temporary_directory = CACHE_DIR / "data-atomic"
    temporary_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if temporary_directory.stat().st_dev != path.parent.stat().st_dev:
        message = "data atomic temporary directory must share the target filesystem"
        raise RuntimeError(message)
    return temporary_directory


def _clean_current_source_markdown(path: Path, content: str) -> str:
    if path.suffix != _MARKDOWN_SUFFIX:
        return content
    try:
        path.relative_to(DATA_DIR)
    except ValueError:
        return content
    return content.translate(SOURCE_CONTROL_TRANSLATION)


def atomic_text_write(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Write text through a flushed temporary file and durable rename."""
    content = _clean_current_source_markdown(path, content)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=_atomic_temporary_directory(path), suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding=encoding) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_temporary(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _enter_reentrant_lock(path: Path) -> bool:
    process = os.getpid()
    owner = threading.get_ident()
    with _LOCK_GUARD:
        held = _HELD_LOCKS.get(path)
        if held is None or held[:2] != (process, owner):
            return False
        _HELD_LOCKS[path] = (process, owner, held[2], held[3] + 1)
    return True


def _leave_reentrant_lock(path: Path) -> None:
    process = os.getpid()
    owner = threading.get_ident()
    with _LOCK_GUARD:
        current = _HELD_LOCKS[path]
        _HELD_LOCKS[path] = (process, owner, current[2], current[3] - 1)


def _open_lock_file(path: Path) -> int:
    """Open a lock file through pinned, non-symlink directory descriptors."""
    if _PARENT_COMPONENT in path.parts:
        message = f"lock path contains a redirected component: {path}"
        raise OSError(message)
    directory_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", directory_flags)
    try:
        for component in path.parent.parts[1:]:
            try:
                child = os.open(component, directory_flags, dir_fd=directory)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(component, dir_fd=directory)
                child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(
            path.name,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
    finally:
        os.close(directory)


@contextlib.contextmanager
def _file_lock(lock_path: Path, *, blocking: bool) -> Iterator[bool]:
    """Acquire one process-reentrant exclusive flock without symlink following."""
    path = lock_path.absolute()
    process = os.getpid()
    owner = threading.get_ident()
    if _enter_reentrant_lock(path):
        try:
            yield True
        finally:
            _leave_reentrant_lock(path)
        return

    try:
        descriptor = _open_lock_file(path)
    except OSError as exc:
        failure = _failure(
            "unavailable",
            "FILE_LOCK_OPEN_FAILED",
            f"Could not open the lock file: {path}",
            "Repair the lock path or its parent permissions and retry",
            partial_state={"path": str(path)},
        )
        raise failure from exc
    try:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(descriptor, flags)
        except BlockingIOError:
            yield False
            return
        except OSError as exc:
            failure = _failure(
                "unavailable",
                "FILE_LOCK_ACQUISITION_FAILED",
                f"Could not acquire the lock file: {path}",
                "Retry after verifying the filesystem supports flock",
                partial_state={"path": str(path)},
            )
            raise failure from exc
        with _LOCK_GUARD:
            _HELD_LOCKS[path] = (process, owner, descriptor, 1)
        try:
            yield True
        finally:
            with _LOCK_GUARD:
                current = _HELD_LOCKS[path]
                if current[3] != 1:
                    message = f"file lock still has nested holders: {path}"
                    raise RuntimeError(message)
                del _HELD_LOCKS[path]
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def exclusive_file_lock(lock_path: Path, *, blocking: bool) -> Iterator[bool]:
    """Acquire one exclusive process-reentrant flock."""
    with _file_lock(lock_path, blocking=blocking) as acquired:
        yield acquired
