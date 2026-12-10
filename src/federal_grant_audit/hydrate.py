"""Deterministic API hydration, atomic snapshot promotion, and fail-closed SHA-256 verification."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import datetime as dt
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .sources import (
    ASSISTANCE_AWARD_TYPE_CODES,
    DAIMS_ASSISTANCE_AWARD_TYPE_CODES,
    FISCAL_YEARS,
    INSTITUTIONS,
    INSTITUTIONS_BY_SLUG,
    InstitutionSpec,
    LEGACY_ASSISTANCE_AWARD_TYPE_CODES,
    NIH_INCLUDE_FIELDS,
    NIH_PAGE_LIMIT,
    NIH_REPORTER_ENDPOINT,
    USASPENDING_ALLOWED_AWARD_TYPES,
    USASPENDING_COUNT_ENDPOINT,
    USASPENDING_DAIMS_AWARD_TYPES,
    USASPENDING_ENDPOINT,
    USASPENDING_EXPECTED_AGENCY,
    USASPENDING_EXPECTED_SUB_AGENCY,
    USASPENDING_FIELDS,
    USASPENDING_FY_WINDOWS,
    USASPENDING_LEGACY_AWARD_TYPES,
    USASPENDING_MATERIAL_FIELDS,
    USASPENDING_PAGE_LIMIT,
    USASPENDING_WINDOW_END,
    USASPENDING_WINDOW_START,
    USER_AGENT,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_DIR = REPO_ROOT / "data/raw"
DEFAULT_MANIFEST = REPO_ROOT / "data/source_manifest.json"
DEFAULT_PROVENANCE_MD = REPO_ROOT / "data/PROVENANCE.md"
SNAPSHOTS_DIR_NAME = "snapshots"
CURRENT_LINK_NAME = "current"

MANIFEST_SCHEMA_VERSION = "2.0.0"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
STRICT_INT_STR_RE = re.compile(r"^\d+$")

REQUIRED_MANIFEST_KEYS = {
    "schema_version",
    "license_notice",
    "cohort_institutions",
    "daims_award_type_comparison",
    "sources",
}
REQUIRED_SOURCE_KEYS = {
    "source_id",
    "system",
    "institution_slug",
    "institution_name",
    "uei",
    "endpoint",
    "paginated_request_spec",
    "request_payload_sha256",
    "relative_path",
    "sha256",
    "byte_size",
    "row_count",
    "retrieved_utc",
    "http_date",
    "http_date_status",
    "agency_publication_date",
}


@dataclass(frozen=True)
class ResolvedSnapshot:
    """Immutable snapshot paths resolved once per reader invocation."""

    raw_dir: Path
    manifest_path: Path
    provenance_path: Path
    generation_id: str | None
    snapshots_dir: Path | None


class PinnedSnapshot:
    """FD-pinned reader handle keeping manifest bytes and raw directory inode fixed for one full reader lifecycle."""

    def __init__(
        self,
        snapshot: ResolvedSnapshot,
        manifest_bytes: bytes | None,
        raw_dir_fd: int | None,
    ) -> None:
        self.snapshot = snapshot
        self.manifest_bytes = manifest_bytes
        self._raw_dir_fd = raw_dir_fd
        self._closed = False

    @property
    def has_raw_dir(self) -> bool:
        return self._raw_dir_fd is not None and not self._closed

    def open_raw_binary(self, relative_path: str):
        """Open a single-segment extract file directly from the pinned raw directory inode (zero path re-resolution)."""
        if self._closed:
            raise ManifestError("PinnedSnapshot is already closed")
        if (
            not relative_path
            or "/" in relative_path
            or "\\" in relative_path
            or relative_path in (".", "..")
        ):
            raise ManifestError(f"Path escapes raw_dir: {relative_path}")
        if self._raw_dir_fd is None:
            raise ManifestError(f"Missing pinned raw file: {self.snapshot.raw_dir / relative_path}")
        try:
            fd = os.open(relative_path, os.O_RDONLY, dir_fd=self._raw_dir_fd)
        except FileNotFoundError as exc:
            raise ManifestError(
                f"Missing pinned raw file: {self.snapshot.raw_dir / relative_path}"
            ) from exc
        except OSError as exc:
            raise ManifestError(
                f"Unable to open pinned raw file {self.snapshot.raw_dir / relative_path}: {exc}"
            ) from exc
        return os.fdopen(fd, "rb")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._raw_dir_fd is not None:
                try:
                    os.close(self._raw_dir_fd)
                finally:
                    self._raw_dir_fd = None

    def __enter__(self) -> PinnedSnapshot:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class ManifestError(ValueError):
    """Raised when source_manifest.json, raw row contents, or API pagination fails fail-closed validation."""


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_DARWIN_PC_CASE_SENSITIVE = 11
_DARWIN_O_SYMLINK = getattr(os, "O_SYMLINK", 0x200000)


def _nearest_existing_dir(path: Path) -> Path:
    cur = Path(os.path.abspath(str(path)))
    while True:
        if cur.is_dir():
            return cur
        if cur.parent == cur:
            return cur
        cur = cur.parent


def _is_path_case_insensitive(path: Path) -> bool:
    """Detect whether the filesystem/directory containing `path` resolves entry names case-insensitively."""
    if os.name == "nt":
        return True
    existing_dir = _nearest_existing_dir(path)
    if sys.platform == "darwin":
        try:
            pc = os.pathconf(str(existing_dir), _DARWIN_PC_CASE_SENSITIVE)
            if pc == 0:
                return True
            if pc == 1:
                return False
        except OSError:
            pass
    # Cross-platform read-only fallback via same-device lstat case-swap probe
    try:
        base_st = os.lstat(existing_dir)
    except OSError:
        return False
    base_dev = base_st.st_dev
    cur = existing_dir
    while True:
        name = cur.name
        if name and any(ch.isascii() and ch.isalpha() for ch in name):
            swapped = name.swapcase()
            if swapped != name:
                alt = cur.parent / swapped
                try:
                    st1 = os.lstat(cur)
                    if st1.st_dev != base_dev:
                        break
                    st2 = os.lstat(alt)
                    if st2.st_dev == st1.st_dev:
                        return st2.st_ino == st1.st_ino
                except FileNotFoundError:
                    return False
                except OSError:
                    pass
        if cur.parent == cur:
            break
        cur = cur.parent
    try:
        with os.scandir(existing_dir) as it:
            for entry in it:
                name = entry.name
                if not any(ch.isascii() and ch.isalpha() for ch in name):
                    continue
                swapped = name.swapcase()
                if swapped == name:
                    continue
                try:
                    st1 = os.lstat(entry.path)
                    st2 = os.lstat(existing_dir / swapped)
                    if st2.st_dev == st1.st_dev:
                        return st2.st_ino == st1.st_ino
                except FileNotFoundError:
                    return False
                except OSError:
                    continue
    except OSError:
        pass
    return False


def _darwin_f_getpath(path: Path, *, follow_leaf_symlink: bool) -> Path | None:
    if sys.platform != "darwin" or not hasattr(fcntl, "F_GETPATH"):
        return None
    try:
        st = os.stat(path) if follow_leaf_symlink else os.lstat(path)
    except OSError:
        return None
    mode = st.st_mode
    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or (not follow_leaf_symlink and stat.S_ISLNK(mode))):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not follow_leaf_symlink:
        flags |= _DARWIN_O_SYMLINK
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\x00" * 1024)
        text = raw.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
        return Path(text) if text else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _canonicalize_existing_entry_name(parent_dir: Path, leaf_name: str) -> str:
    """Return the exact on-disk spelling of `parent_dir / leaf_name` (without dereferencing a leaf symlink) if it exists."""
    candidate = parent_dir / leaf_name
    try:
        target_st = os.lstat(candidate)
    except OSError:
        return leaf_name
    try:
        with os.scandir(parent_dir) as it:
            for entry in it:
                try:
                    ent_st = os.lstat(entry.path)
                except OSError:
                    continue
                if ent_st.st_dev == target_st.st_dev and ent_st.st_ino == target_st.st_ino:
                    return entry.name
    except OSError:
        pass
    return leaf_name


def _canonicalize_existing_dir(dir_path: Path) -> Path:
    """Resolve symlinks AND (on case-insensitive filesystems) exact on-disk case spelling for an existing directory."""
    real_dir = Path(os.path.realpath(str(dir_path)))
    if not _is_path_case_insensitive(real_dir):
        return real_dir
    gp = _darwin_f_getpath(real_dir, follow_leaf_symlink=True)
    if gp is not None:
        return gp
    cur = Path(real_dir.anchor) if real_dir.anchor else Path("/")
    for part in real_dir.parts[1:]:
        cur = cur / _canonicalize_existing_entry_name(cur, part)
    return cur


def _norm_abs_path(path: Path) -> Path:
    """Resolve existing ancestor symlinks AND (on case-insensitive filesystems) exact on-disk spellings for existing ancestors and leaf without dereferencing a leaf symlink."""
    abs_p = Path(os.path.abspath(str(path)))
    if abs_p.parent == abs_p:
        return abs_p
    if not _is_path_case_insensitive(abs_p):
        return Path(os.path.realpath(str(abs_p.parent))) / abs_p.name

    gp = _darwin_f_getpath(abs_p, follow_leaf_symlink=False)
    if gp is not None:
        return gp

    trailing: list[str] = [abs_p.name]
    cur = abs_p.parent
    while not cur.is_dir() and cur.parent != cur:
        trailing.append(cur.name)
        cur = cur.parent
    canon = _canonicalize_existing_dir(cur) if cur.is_dir() else Path(os.path.realpath(str(cur)))
    for part in reversed(trailing):
        if canon.is_dir():
            part = _canonicalize_existing_entry_name(canon, part)
        canon = canon / part
    return canon


def _path_identity_key(path: Path) -> str:
    """Filesystem-aware identity key: casefolded on case-insensitive volumes, exact case on case-sensitive volumes."""
    norm = _norm_abs_path(path)
    s = str(norm)
    return s.casefold() if _is_path_case_insensitive(norm) else s


def _path_names_equal(a: str, b: str, *, case_insensitive: bool) -> bool:
    return a.casefold() == b.casefold() if case_insensitive else a == b


def _paths_equal(a: Path, b: Path, *, case_insensitive: bool | None = None) -> bool:
    na = _norm_abs_path(a)
    nb = _norm_abs_path(b)
    ci = _is_path_case_insensitive(na) if case_insensitive is None else case_insensitive
    if ci:
        return str(na).casefold() == str(nb).casefold()
    return na == nb


def _get_thread_lock(lock_file: Path) -> threading.Lock:
    key = _path_identity_key(lock_file)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _snapshot_writer_lock(lock_file: Path) -> Iterator[None]:
    """Serialize snapshot writers across BOTH threads and separate OS processes via threading.Lock + fcntl.flock."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(lock_file)
    with tlock:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def _snapshot_multi_lock(lock_files: Iterable[Path]) -> Iterator[None]:
    """Acquire multiple writer lock files in strict lexicographically sorted identity-key order (deadlock-free across threads & processes)."""
    by_key: dict[str, Path] = {}
    for lf in lock_files:
        norm_lf = _norm_abs_path(lf)
        key = _path_identity_key(norm_lf)
        by_key.setdefault(key, norm_lf)
    unique_sorted = [by_key[k] for k in sorted(by_key)]
    with ExitStack() as stack:
        for lf in unique_sorted:
            stack.enter_context(_snapshot_writer_lock(lf))
        yield


def _path_lock_file(path_abs: Path, kind: str) -> Path:
    """Shared lock file for any writer targeting `path_abs` (or any filesystem alias of it), placed under `<parent>/snapshots/.locks/`."""
    tag = sha256_bytes(_path_identity_key(path_abs).encode("utf-8"))[:16]
    return path_abs.parent / SNAPSHOTS_DIR_NAME / ".locks" / f"{kind}_{tag}.lock"


def _hydrate_writer_lock_files(raw_abs: Path, manifest_abs: Path, prov_abs: Path) -> list[Path]:
    """Lock set shared by any writers targeting the same manifest, provenance, raw directory, or canonical store (including case aliases on case-insensitive volumes)."""
    man_ci = _is_path_case_insensitive(manifest_abs)
    raw_ci = _is_path_case_insensitive(raw_abs)
    locks = [
        _path_lock_file(manifest_abs, "manifest"),
        _path_lock_file(prov_abs, "prov"),
        _path_lock_file(raw_abs, "raw"),
    ]
    if _is_canonical_snapshot_layout(raw_abs, manifest_abs) or _path_names_equal(
        manifest_abs.name, "source_manifest.json", case_insensitive=man_ci
    ):
        locks.append(manifest_abs.parent / SNAPSHOTS_DIR_NAME / ".hydrate.lock")
    if _path_names_equal(raw_abs.name, "raw", case_insensitive=raw_ci):
        locks.append(raw_abs.parent / SNAPSHOTS_DIR_NAME / ".hydrate.lock")
    return locks


def _symlink_lexical_target(link_path: Path) -> Path:
    link_norm = _norm_abs_path(link_path)
    raw_target = os.readlink(link_path)
    return Path(os.path.normpath(os.path.join(str(link_norm.parent), raw_target)))


def _norm_through_store(path: Path) -> Path:
    """Normalize ancestor symlinks of a store path without dereferencing a `current` commit pointer."""
    ci = _is_path_case_insensitive(path)
    if _path_names_equal(path.parent.name, CURRENT_LINK_NAME, case_insensitive=ci):
        return _norm_abs_path(path.parent.parent) / CURRENT_LINK_NAME / path.name
    return _norm_abs_path(path)


def _path_is_inside_snapshot_store_single(cand: Path, *, case_insensitive: bool) -> bool:
    parts = cand.parts
    for idx, part in enumerate(parts):
        p_cmp = part.casefold() if case_insensitive else part
        if p_cmp.startswith(".snapshots_"):
            return True
        if p_cmp == (SNAPSHOTS_DIR_NAME.casefold() if case_insensitive else SNAPSHOTS_DIR_NAME):
            if idx + 1 < len(parts):
                c_cmp = parts[idx + 1].casefold() if case_insensitive else parts[idx + 1]
                cur_cmp = CURRENT_LINK_NAME.casefold() if case_insensitive else CURRENT_LINK_NAME
                if c_cmp == cur_cmp or c_cmp.startswith(("gen_", ".stage_", ".retired_", ".locks")):
                    return True
            store_dir = Path(*parts[: idx + 1])
            if (store_dir / CURRENT_LINK_NAME).is_symlink() or (store_dir / ".hydrate.lock").exists():
                return True
    return False


def _is_inside_snapshot_store(path: Path) -> bool:
    """True if `path` (lexically or after ancestor-only resolution, without dereferencing a leaf symlink) lies inside a snapshot store."""
    ci = _is_path_case_insensitive(path)
    for cand in (Path(os.path.abspath(str(path))), _norm_abs_path(path)):
        if _path_is_inside_snapshot_store_single(cand, case_insensitive=ci):
            return True
    return False


def _path_targets_snapshot_store(target: Path) -> bool:
    return _is_inside_snapshot_store(target)


def _custom_store_stem_re(manifest_abs: Path) -> re.Pattern[str]:
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", manifest_abs.stem) or "manifest"
    flags = re.IGNORECASE if _is_path_case_insensitive(manifest_abs) else 0
    return re.compile(rf"^\.snapshots_{re.escape(safe_stem)}_[0-9a-f]{{12}}$", flags)


def _extract_custom_store_from_link(link_path: Path, expected_leaf: str) -> Path | None:
    if not link_path.is_symlink():
        return None
    ci = _is_path_case_insensitive(link_path)
    lex_target = _symlink_lexical_target(link_path)
    if not _path_names_equal(lex_target.name, expected_leaf, case_insensitive=ci) or not _path_names_equal(
        lex_target.parent.name, CURRENT_LINK_NAME, case_insensitive=ci
    ):
        return None
    store = _norm_abs_path(lex_target.parent.parent)
    store_name = store.name.casefold() if ci else store.name
    if not (store_name.startswith(".snapshots_") and store.is_dir() and not store.is_symlink()):
        return None
    return store


def _owner_matches_pair(store_dir: Path, raw_abs: Path, manifest_abs: Path) -> bool | None:
    """Return True if `store_dir/owner.json` matches `(raw_abs, manifest_abs)`, False if owned by another pair/corrupt, None if absent."""
    owner_file = store_dir / "owner.json"
    if not owner_file.exists():
        return None
    try:
        owner = _json_loads_strict(owner_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ManifestError):
        return False
    if not isinstance(owner, dict):
        return False
    owner_raw = owner.get("raw_dir")
    owner_man = owner.get("manifest_path")
    if not isinstance(owner_raw, str) or not isinstance(owner_man, str):
        return False
    return _paths_equal(Path(owner_raw), raw_abs) and _paths_equal(Path(owner_man), manifest_abs)


def _resolve_existing_custom_store_for_pair(raw_dir: Path, manifest_path: Path) -> Path:
    """Resolve the custom snapshot store for `(raw_dir, manifest_path)`, recognizing pre-upgrade `f44f65f` stores created via symlinked parents."""
    raw_abs = _norm_abs_path(raw_dir)
    manifest_abs = _norm_abs_path(manifest_path)
    norm_store = _custom_snapshot_store_dir(raw_abs, manifest_abs)

    def _store_accepts_pair(candidate: Path, *, allow_unowned: bool) -> bool:
        if not (candidate.is_dir() and not candidate.is_symlink()):
            return False
        if not (candidate / CURRENT_LINK_NAME).is_symlink():
            return False
        owned = _owner_matches_pair(candidate, raw_abs, manifest_abs)
        if owned is True:
            return True
        if owned is False:
            return False
        return allow_unowned

    # 1. Exact ancestor-normalized store (standard post-upgrade path)
    if _store_accepts_pair(norm_store, allow_unowned=True):
        return norm_store

    # 2. Pre-upgrade `f44f65f` lexical-abspath store (when caller invokes via symlinked parent)
    raw_lex = Path(os.path.abspath(str(raw_dir)))
    man_lex = Path(os.path.abspath(str(manifest_path)))
    legacy_store = manifest_abs.parent / _custom_snapshot_store_dir(raw_lex, man_lex).name
    if not _paths_equal(legacy_store, norm_store) and _store_accepts_pair(legacy_store, allow_unowned=True):
        return _norm_abs_path(legacy_store)

    # 3. Existing store in `manifest_abs.parent` whose `owner.json` explicitly names `(raw_abs, manifest_abs)`
    if manifest_abs.parent.is_dir():
        for entry in sorted(manifest_abs.parent.iterdir(), key=lambda p: p.name):
            if not (entry.is_dir() and not entry.is_symlink() and entry.name.startswith(".snapshots_")):
                continue
            entry_norm = _norm_abs_path(entry)
            if _store_accepts_pair(entry_norm, allow_unowned=False):
                return entry_norm

    # 4. Pre-upgrade `f44f65f` bound store without `owner.json` invoked via real path (or alternate symlink alias):
    #    require FULL-PAIR evidence — BOTH `manifest_abs` and `raw_abs` must link through the exact same
    #    `.snapshots_*` store in `manifest_abs.parent`. Never infer ownership from filename stem alone.
    m_store = _extract_custom_store_from_link(manifest_abs, "source_manifest.json")
    r_store = _extract_custom_store_from_link(raw_abs, "raw")
    if (
        m_store is not None
        and r_store is not None
        and _paths_equal(m_store, r_store)
        and _paths_equal(m_store.parent, manifest_abs.parent)
        and _store_accepts_pair(m_store, allow_unowned=True)
    ):
        return m_store

    return norm_store


def _reject_paths_inside_snapshot_store(
    raw_dir: Path,
    manifest_path: Path,
    raw_abs: Path,
    manifest_abs: Path,
    prov_abs: Path,
) -> None:
    """Reject mutating operations targeting paths inside any snapshot store BEFORE creating locks or altering files."""
    for label, orig, norm in (
        ("raw_dir", raw_dir, raw_abs),
        ("manifest", manifest_path, manifest_abs),
        ("provenance", prov_abs, prov_abs),
    ):
        if _is_inside_snapshot_store(orig) or _is_inside_snapshot_store(norm):
            raise ManifestError(
                f"Snapshot-store ownership conflict: {label} path {orig} (resolved: {norm}) lies inside an "
                "internal snapshot store and cannot be used as a writable hydration target."
            )


def _canonical_raw_dir_is_owned(raw_dir_candidate: Path) -> str | None:
    """Return an ownership reason string if `raw_dir_candidate` belongs to a canonical layout (established, legacy, incomplete, or clean checkout)."""
    ci = _is_path_case_insensitive(raw_dir_candidate)
    if not _path_names_equal(raw_dir_candidate.name, "raw", case_insensitive=ci):
        return None
    canonical_current = raw_dir_candidate.parent / SNAPSHOTS_DIR_NAME / CURRENT_LINK_NAME
    if canonical_current.is_symlink():
        return f"established canonical snapshot at {canonical_current}"
    canonical_manifest = raw_dir_candidate.parent / "source_manifest.json"
    if canonical_manifest.is_file() and not canonical_manifest.is_symlink():
        return f"canonical pin at {canonical_manifest}"
    return None


def _validate_hydration_ownership_locked(
    *,
    raw_abs: Path,
    manifest_abs: Path,
    prov_abs: Path,
    expected_custom_store: Path | None = None,
) -> None:
    """Fail closed under the shared writer lock if `manifest_abs`, `prov_abs`, or `raw_abs` is already owned by another pair or obstructed."""
    _reject_paths_inside_snapshot_store(raw_abs, manifest_abs, raw_abs, manifest_abs, prov_abs)

    if not raw_abs.is_symlink() and raw_abs.exists() and not raw_abs.is_dir():
        raise ManifestError(
            f"Raw path obstruction: {raw_abs} is occupied by a non-directory file; refusing to overwrite it or alter mirrors."
        )
    if not manifest_abs.is_symlink() and manifest_abs.exists() and manifest_abs.is_dir():
        raise ManifestError(f"Manifest path obstruction: {manifest_abs} is a directory.")
    if not prov_abs.is_symlink() and prov_abs.exists() and prov_abs.is_dir():
        raise ManifestError(f"Provenance path obstruction: {prov_abs} is a directory.")

    is_canonical = _is_canonical_snapshot_layout(raw_abs, manifest_abs)
    if not is_canonical and expected_custom_store is None:
        expected_custom_store = _custom_snapshot_store_dir(raw_abs, manifest_abs)
    canonical_raw = manifest_abs.parent / "raw"
    canonical_snapshots = manifest_abs.parent / SNAPSHOTS_DIR_NAME
    canonical_current = canonical_snapshots / CURRENT_LINK_NAME

    # 1. Check whether `manifest_abs` is already symlink-bound to a different snapshot store
    if manifest_abs.is_symlink():
        lex_target = _symlink_lexical_target(manifest_abs)
        if is_canonical:
            if _path_targets_snapshot_store(lex_target):
                raise ManifestError(
                    f"Manifest ownership conflict: canonical manifest {manifest_abs} is currently bound to "
                    f"custom snapshot store ({os.readlink(manifest_abs)}) and cannot be overwritten for raw_dir={raw_abs}."
                )
        else:
            assert expected_custom_store is not None
            expected_manifest_target = expected_custom_store / CURRENT_LINK_NAME / "source_manifest.json"
            if not _link_targets_path(manifest_abs, expected_manifest_target) and _path_targets_snapshot_store(lex_target):
                raise ManifestError(
                    f"Manifest ownership conflict: {manifest_abs} is already owned by another snapshot pair "
                    f"({os.readlink(manifest_abs)}) and cannot be taken over for raw_dir={raw_abs}."
                )

    # 2. Check custom snapshot stores in `manifest_abs.parent` and `raw_abs.parent`
    #    (catches both post-upgrade `owner.json` pairs AND pre-upgrade `f44f65f` default-restore stores without `owner.json`)
    manifest_stem_re = _custom_store_stem_re(manifest_abs)
    scanned_dirs: list[Path] = []
    for parent_dir in (manifest_abs.parent, raw_abs.parent):
        if parent_dir.is_dir() and not any(_paths_equal(parent_dir, d) for d in scanned_dirs):
            scanned_dirs.append(parent_dir)
    for parent_dir in scanned_dirs:
        for entry in sorted(parent_dir.iterdir(), key=lambda p: p.name):
            if not (entry.is_dir() and not entry.is_symlink() and entry.name.startswith(".snapshots_")):
                continue
            entry_norm = _norm_abs_path(entry)
            if expected_custom_store is not None and _paths_equal(entry_norm, expected_custom_store):
                continue
            if not (entry / CURRENT_LINK_NAME).is_symlink():
                continue
            owner_file = entry / "owner.json"
            if owner_file.is_file():
                try:
                    owner = _json_loads_strict(owner_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError, ManifestError):
                    continue
                if not isinstance(owner, dict):
                    continue
                owner_raw_s = owner.get("raw_dir")
                owner_man_s = owner.get("manifest_path")
                owner_prov_s = owner.get("provenance_path")
                o_raw = _norm_abs_path(Path(owner_raw_s)) if isinstance(owner_raw_s, str) else None
                o_man = _norm_abs_path(Path(owner_man_s)) if isinstance(owner_man_s, str) else None
                o_prov = _norm_abs_path(Path(owner_prov_s)) if isinstance(owner_prov_s, str) else None
                if o_man is not None and _paths_equal(o_man, manifest_abs) and (o_raw is None or not _paths_equal(o_raw, raw_abs)):
                    raise ManifestError(
                        f"Manifest ownership conflict: {manifest_abs} is already owned by pair "
                        f"(raw_dir={owner_raw_s}, store={entry.name}) and cannot be taken over for raw_dir={raw_abs}."
                    )
                if o_prov is not None and _paths_equal(o_prov, prov_abs) and (o_raw is None or not _paths_equal(o_raw, raw_abs)):
                    raise ManifestError(
                        f"Provenance ownership conflict: {prov_abs} is already owned by pair "
                        f"(raw_dir={owner_raw_s}, store={entry.name}) and cannot be taken over for raw_dir={raw_abs}."
                    )
                if o_raw is not None and _paths_equal(o_raw, raw_abs) and (o_man is None or not _paths_equal(o_man, manifest_abs)):
                    raise ManifestError(
                        f"Raw-directory ownership conflict: {raw_abs} is already owned by pair "
                        f"(manifest={owner_man_s}, store={entry.name}) and cannot be bound to manifest={manifest_abs}."
                    )
                continue

            # Pre-upgrade `f44f65f` store (no `owner.json`): detect active ownership of a standalone regular manifest
            if _paths_equal(parent_dir, manifest_abs.parent) and manifest_stem_re.match(entry.name) is not None and manifest_abs.is_file():
                other_owned = False
                try:
                    other_gen = (entry / CURRENT_LINK_NAME).resolve(strict=True)
                    other_raw = other_gen / "raw"
                    other_man = other_gen / "source_manifest.json"
                    if other_man.is_file():
                        try:
                            if _json_loads_strict(manifest_abs.read_text(encoding="utf-8")) == _json_loads_strict(
                                other_man.read_text(encoding="utf-8")
                            ):
                                other_owned = True
                        except (OSError, json.JSONDecodeError, ManifestError):
                            pass
                    if not other_owned and other_raw.is_dir():
                        try:
                            verify_raw_sources(
                                raw_dir=other_raw,
                                manifest_path=manifest_abs,
                                _already_resolved=True,
                            )
                            other_owned = True
                        except ManifestError:
                            pass
                except OSError:
                    pass
                if other_owned:
                    raise ManifestError(
                        f"Manifest ownership conflict: {manifest_abs} is already owned by pre-upgrade "
                        f"snapshot store {entry.name} and cannot be taken over for raw_dir={raw_abs}."
                    )

    # 3. Protect canonical `source_manifest.json` across ALL canonical states:
    #    established `snapshots/current`, valid/incomplete/corrupted canonical `raw/`, and clean checkouts
    #    with tracked regular `source_manifest.json` (and/or `PROVENANCE.md`) while `raw/` is absent.
    man_ci = _is_path_case_insensitive(manifest_abs)
    if not is_canonical and _path_names_equal(manifest_abs.name, "source_manifest.json", case_insensitive=man_ci):
        assert expected_custom_store is not None
        custom_store_already_active = (expected_custom_store / CURRENT_LINK_NAME).is_symlink()
        if canonical_current.is_symlink():
            raise ManifestError(
                f"Manifest ownership conflict: {manifest_abs} is owned by the established canonical snapshot "
                f"at {canonical_current} (raw_dir={canonical_raw}) and cannot be taken over for custom raw_dir={raw_abs}."
            )
        if not custom_store_already_active:
            if canonical_raw.exists() or canonical_raw.is_symlink():
                raise ManifestError(
                    f"Manifest ownership conflict: {manifest_abs} belongs to the canonical layout with "
                    f"{canonical_raw} and cannot be taken over for custom raw_dir={raw_abs}."
                )
            if manifest_abs.exists() and not manifest_abs.is_symlink():
                raise ManifestError(
                    f"Manifest ownership conflict: existing canonical pin {manifest_abs} (regular file) "
                    f"cannot be taken over for custom raw_dir={raw_abs}; use canonical raw_dir={canonical_raw} "
                    "or specify a dedicated custom manifest path."
                )
            if prov_abs.exists() and not prov_abs.is_symlink():
                raise ManifestError(
                    f"Provenance ownership conflict: existing canonical {prov_abs} (regular file) "
                    f"cannot be overwritten for custom raw_dir={raw_abs}; use canonical raw_dir={canonical_raw} "
                    "or specify a dedicated custom manifest path."
                )

    # 4. Check whether `prov_abs` is already symlink-bound to a different snapshot store
    if prov_abs.is_symlink():
        lex_prov = _symlink_lexical_target(prov_abs)
        if is_canonical:
            if _path_targets_snapshot_store(lex_prov):
                raise ManifestError(
                    f"Provenance ownership conflict: {prov_abs} is bound to another snapshot store ({os.readlink(prov_abs)})."
                )
        else:
            assert expected_custom_store is not None
            expected_prov_target = expected_custom_store / CURRENT_LINK_NAME / "PROVENANCE.md"
            if not _link_targets_path(prov_abs, expected_prov_target) and _path_targets_snapshot_store(lex_prov):
                raise ManifestError(
                    f"Provenance ownership conflict: {prov_abs} is already owned by another snapshot pair "
                    f"({os.readlink(prov_abs)}) and cannot be taken over for raw_dir={raw_abs}."
                )

    # 5. Check whether `raw_abs` is already owned (either symlink-bound to another store OR an existing canonical `raw/` directory)
    if raw_abs.is_symlink():
        lex_raw = _symlink_lexical_target(raw_abs)
        expected_raw_target = (
            canonical_snapshots / CURRENT_LINK_NAME / "raw"
            if is_canonical
            else expected_custom_store / CURRENT_LINK_NAME / "raw"  # type: ignore[operator]
        )
        if not _link_targets_path(raw_abs, expected_raw_target) and _path_targets_snapshot_store(lex_raw):
            raise ManifestError(
                f"Raw-directory ownership conflict: {raw_abs} is already owned by another snapshot pair "
                f"({os.readlink(raw_abs)}) and cannot be bound to manifest={manifest_abs}."
            )
        if not is_canonical and not _link_targets_path(raw_abs, expected_raw_target):
            try:
                resolved_raw = raw_abs.resolve(strict=True)
            except OSError:
                resolved_raw = None
            if resolved_raw is not None:
                if _is_inside_snapshot_store(resolved_raw):
                    raise ManifestError(
                        f"Raw-directory ownership conflict: {raw_abs} resolves inside snapshot store {resolved_raw} "
                        f"and cannot be bound to manifest={manifest_abs}."
                    )
                canonical_reason = _canonical_raw_dir_is_owned(resolved_raw)
                if canonical_reason is not None:
                    raise ManifestError(
                        f"Raw-directory ownership conflict: {raw_abs} resolves to {resolved_raw}, which is owned by "
                        f"the {canonical_reason} and cannot be bound to manifest={manifest_abs}."
                    )
    elif not is_canonical:
        canonical_reason = _canonical_raw_dir_is_owned(raw_abs)
        if canonical_reason is not None:
            raise ManifestError(
                f"Raw-directory ownership conflict: {raw_abs} is owned by the {canonical_reason} "
                f"and cannot be taken over for custom manifest={manifest_abs}."
            )


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise ManifestError(f"Non-finite JSON numeric constant not allowed: {token!r}")


def _parse_finite_json_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ManifestError(f"Non-finite or overflowed JSON float not allowed: {token!r}")
    return val


def _json_loads_strict(text: str) -> Any:
    return json.loads(
        text,
        parse_constant=_reject_nonfinite_json_constant,
        parse_float=_parse_finite_json_float,
    )


def _fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_canonical_snapshot_layout(raw_abs: Path, manifest_abs: Path) -> bool:
    """True only when the caller targets the canonical `<data_root>/raw` + `<data_root>/source_manifest.json` pair (filesystem-aware)."""
    ci = _is_path_case_insensitive(manifest_abs)
    return _path_names_equal(manifest_abs.name, "source_manifest.json", case_insensitive=ci) and _paths_equal(
        raw_abs, manifest_abs.parent / "raw", case_insensitive=ci
    )


def _custom_snapshot_store_dir(raw_abs: Path, manifest_abs: Path) -> Path:
    """Deterministic pair-scoped immutable snapshot store for an explicit non-canonical `(raw_dir, manifest)` pair."""
    pair_tag = sha256_bytes(f"{raw_abs}\0{manifest_abs}".encode("utf-8"))[:12]
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", manifest_abs.stem) or "manifest"
    return manifest_abs.parent / f".snapshots_{safe_stem}_{pair_tag}"


def _custom_provenance_path(manifest_abs: Path) -> Path:
    ci = _is_path_case_insensitive(manifest_abs)
    if _path_names_equal(manifest_abs.name, "source_manifest.json", case_insensitive=ci):
        return manifest_abs.parent / "PROVENANCE.md"
    return manifest_abs.with_suffix(".provenance.md")


def _link_targets_path(link_path: Path, expected_target: Path) -> bool:
    """True iff `link_path` is a symlink whose ancestor-normalized target matches `expected_target` without dereferencing `current`."""
    if not link_path.is_symlink():
        return False
    resolved_lex = _symlink_lexical_target(link_path)
    norm_actual = _norm_through_store(resolved_lex)
    norm_expected = _norm_through_store(Path(os.path.normpath(str(expected_target))))
    ci_anchor = (
        norm_expected.parent.parent
        if norm_expected.parent.name == CURRENT_LINK_NAME
        else norm_expected
    )
    if _is_path_case_insensitive(ci_anchor):
        return str(norm_actual).casefold() == str(norm_expected).casefold()
    return norm_actual == norm_expected


def resolve_active_snapshot(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
) -> ResolvedSnapshot:
    """Resolve the active immutable generation ONCE per invocation.

    Explicit-path contract:
    - Canonical pair (`<data_root>/raw` + `<data_root>/source_manifest.json`): if `<data_root>/snapshots/current`
      exists, resolves its symlink target ONCE to concrete immutable paths so overlapping promotions cannot
      create a mixed raw/manifest view. Without `snapshots/current` (clean clone / legacy replay), resolves
      directly to `(<data_root>/raw, <data_root>/source_manifest.json)`.
    - Explicit custom paths (alternate `--manifest` filename OR non-sibling `--raw-dir`): NEVER silently falls
      back to canonical `<manifest_dir>/snapshots/current`. If BOTH `raw_dir` and `manifest_path` exist as
      symlinks pointing through the pair-scoped commit pointer `<custom_store>/current`, resolves that single
      commit pointer ONCE to immutable generation paths. Otherwise (including missing alternate `--manifest`
      or standalone direct files), resolves directly to the exact caller-supplied paths.
    """
    raw_abs = _norm_abs_path(raw_dir)
    manifest_abs = _norm_abs_path(manifest_path)
    data_root = manifest_abs.parent
    snapshots_dir = data_root / SNAPSHOTS_DIR_NAME
    current_link = snapshots_dir / CURRENT_LINK_NAME

    if _is_canonical_snapshot_layout(raw_abs, manifest_abs) and current_link.is_symlink():
        snapshots_resolved = snapshots_dir.resolve()
        try:
            gen_dir = current_link.resolve(strict=True)
        except OSError as exc:
            raise ManifestError(f"Active snapshot pointer {current_link} is broken: {exc}") from exc
        if not gen_dir.is_relative_to(snapshots_resolved) or not gen_dir.is_dir():
            raise ManifestError(
                f"Active snapshot pointer {current_link} resolves outside {snapshots_resolved}: {gen_dir}"
            )
        return ResolvedSnapshot(
            raw_dir=gen_dir / "raw",
            manifest_path=gen_dir / "source_manifest.json",
            provenance_path=gen_dir / "PROVENANCE.md",
            generation_id=gen_dir.name,
            snapshots_dir=snapshots_resolved,
        )

    if not _is_canonical_snapshot_layout(raw_abs, manifest_abs):
        custom_store = _resolve_existing_custom_store_for_pair(raw_dir, manifest_path)
        custom_current = custom_store / CURRENT_LINK_NAME
        # Resolve the pair-scoped commit pointer whenever `current` exists and `manifest_abs` links through it.
        # Because writers ALWAYS wire `manifest_abs -> current/source_manifest.json` BEFORE moving legacy raw_abs
        # aside and BEFORE switching `current` to a new generation, a fresh reader always sees a complete committed
        # generation even if SIGKILL struck after retiring legacy raw_abs or right after flipping `current`, while
        # missing or unrelated alternate manifests never match and still fail closed.
        if custom_current.is_symlink() and _link_targets_path(
            manifest_abs, custom_current / "source_manifest.json"
        ):
            custom_store_resolved = custom_store.resolve()
            try:
                gen_dir = custom_current.resolve(strict=True)
            except OSError as exc:
                raise ManifestError(f"Active custom snapshot pointer {custom_current} is broken: {exc}") from exc
            if not gen_dir.is_relative_to(custom_store_resolved) or not gen_dir.is_dir():
                raise ManifestError(
                    f"Active custom snapshot pointer {custom_current} resolves outside {custom_store_resolved}: {gen_dir}"
                )
            return ResolvedSnapshot(
                raw_dir=gen_dir / "raw",
                manifest_path=gen_dir / "source_manifest.json",
                provenance_path=gen_dir / "PROVENANCE.md",
                generation_id=gen_dir.name,
                snapshots_dir=custom_store_resolved,
            )

    return ResolvedSnapshot(
        raw_dir=raw_abs.resolve(),
        manifest_path=manifest_abs.resolve(),
        provenance_path=_custom_provenance_path(manifest_abs).resolve(),
        generation_id=None,
        snapshots_dir=None,
    )


@contextmanager
def open_pinned_snapshot(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    *,
    _already_resolved: bool = False,
    on_after_raw_fd_open: Callable[[ResolvedSnapshot], None] | None = None,
) -> Iterator[PinnedSnapshot]:
    """Resolve the active snapshot ONCE and pin its manifest bytes + raw directory FD coherently for the reader's entire lifetime.

    When acquiring from a pre-migration legacy layout (`generation_id is None`), detects any concurrent
    migration or manifest/raw-inode transition between opening `raw_dir_fd` and reading `manifest_bytes`
    and retries acquisition cleanly against the newly committed immutable generation.
    """
    manifest_bytes: bytes | None = None
    raw_dir_fd: int | None = None
    snap: ResolvedSnapshot | None = None
    try:
        for attempt in range(4):
            if _already_resolved:
                manifest_res = Path(manifest_path).resolve()
                snap = ResolvedSnapshot(
                    raw_dir=Path(raw_dir).resolve(),
                    manifest_path=manifest_res,
                    provenance_path=_custom_provenance_path(manifest_res),
                    generation_id=None,
                    snapshots_dir=None,
                )
            else:
                snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)

            manifest_stat_before: tuple[int, int, int, int] | None = None
            if not _already_resolved and snap.generation_id is None:
                try:
                    st_m = os.stat(str(snap.manifest_path))
                    manifest_stat_before = (st_m.st_dev, st_m.st_ino, st_m.st_mtime_ns, st_m.st_size)
                except OSError:
                    manifest_stat_before = None

            raw_dir_fd = None
            manifest_bytes = None
            if snap.raw_dir.is_dir():
                try:
                    raw_dir_fd = os.open(str(snap.raw_dir), os.O_RDONLY | os.O_DIRECTORY)
                except OSError:
                    raw_dir_fd = None

            if on_after_raw_fd_open is not None and attempt == 0:
                on_after_raw_fd_open(snap)

            if snap.manifest_path.is_file():
                try:
                    manifest_bytes = snap.manifest_path.read_bytes()
                except OSError:
                    manifest_bytes = None

            if _already_resolved or snap.generation_id is not None:
                break

            # Coherence check for pre-migration direct/legacy paths: did a first migration commit or
            # did the raw directory inode / manifest file change while we were acquiring the pair?
            recheck_snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)
            raw_changed = False
            if raw_dir_fd is not None:
                try:
                    fd_st = os.fstat(raw_dir_fd)
                    cur_st = os.stat(str(raw_dir))
                    snap_st = os.stat(str(snap.raw_dir))
                    if (fd_st.st_dev, fd_st.st_ino) != (cur_st.st_dev, cur_st.st_ino) or (
                        fd_st.st_dev,
                        fd_st.st_ino,
                    ) != (snap_st.st_dev, snap_st.st_ino):
                        raw_changed = True
                except OSError:
                    raw_changed = True
            manifest_changed = False
            if manifest_stat_before is not None:
                try:
                    st_m2 = os.stat(str(manifest_path))
                    if (st_m2.st_dev, st_m2.st_ino, st_m2.st_mtime_ns, st_m2.st_size) != manifest_stat_before:
                        manifest_changed = True
                except OSError:
                    manifest_changed = True

            if recheck_snap.generation_id is not None or raw_changed or manifest_changed:
                if raw_dir_fd is not None:
                    os.close(raw_dir_fd)
                    raw_dir_fd = None
                continue
            break

        assert snap is not None
        pin = PinnedSnapshot(snapshot=snap, manifest_bytes=manifest_bytes, raw_dir_fd=raw_dir_fd)
        raw_dir_fd = None  # ownership transferred to PinnedSnapshot
        try:
            yield pin
        finally:
            pin.close()
    finally:
        if raw_dir_fd is not None:
            os.close(raw_dir_fd)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _parse_strict_int(val: Any, field_name: str, context: str) -> int:
    """Parse an exact integer without silently truncating floats (e.g. rejects 123.9, 2022.9, NaN, bool)."""
    if val is None or isinstance(val, bool):
        raise ManifestError(f"{context}: missing or boolean {field_name}: {val!r}")
    if isinstance(val, float):
        raise ManifestError(f"{context}: non-integer float {field_name} rejected before coercion: {val!r}")
    if isinstance(val, int):
        return val
    if isinstance(val, str) and STRICT_INT_STR_RE.fullmatch(val.strip()):
        return int(val.strip())
    raise ManifestError(f"{context}: non-integer {field_name}: {val!r}")


def _parse_iso_utc(value: Any, field_name: str, source_id: str) -> dt.datetime:
    if not isinstance(value, str) or not ISO_UTC_RE.match(value):
        raise ManifestError(f"Invalid {field_name} in {source_id}: {value!r}")
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise ManifestError(f"Invalid calendar date in {field_name} for {source_id}: {value!r}") from exc


def _validate_http_date_fields(
    http_date: Any,
    http_date_status: Any,
    source_id: str,
) -> None:
    if http_date_status not in ("observed", "missing"):
        raise ManifestError(
            f"Invalid http_date_status in {source_id}: {http_date_status!r} (expected 'observed' or 'missing')"
        )
    if http_date_status == "missing":
        if http_date is not None:
            raise ManifestError(f"http_date must be null when http_date_status is 'missing' in {source_id}")
        return
    if not isinstance(http_date, str) or not http_date.strip():
        raise ManifestError(f"http_date must be a valid HTTP-date string when status is 'observed' in {source_id}")
    try:
        parsed = parsedate_to_datetime(http_date)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"Malformed HTTP Date header in {source_id}: {http_date!r}") from exc
    if parsed is None or parsed.tzinfo is None:
        raise ManifestError(f"HTTP Date header missing timezone in {source_id}: {http_date!r}")


def _validate_optional_finite_number(val: Any, field_name: str, context: str) -> None:
    if val is None or val == "":
        return
    if not _is_finite_number(val):
        raise ManifestError(f"{context}: non-finite or invalid monetary field {field_name!r}: {val!r}")


def _validate_nih_row(
    row: Any,
    *,
    slug: str,
    seen_appl_ids: set[int],
    expected_fy: int | None = None,
) -> int:
    if not isinstance(row, dict) or row.get("appl_id") is None:
        raise ManifestError(f"NIH RePORTER malformed row without appl_id for {slug}")
    appl_id = _parse_strict_int(row.get("appl_id"), "appl_id", f"NIH RePORTER ({slug})")
    if appl_id <= 0:
        raise ManifestError(f"NIH RePORTER non-positive appl_id for {slug}: {appl_id!r}")
    if appl_id in seen_appl_ids:
        raise ManifestError(f"NIH RePORTER duplicate appl_id={appl_id} across/within partitions for {slug}")

    ctx = f"NIH RePORTER ({slug} appl_id={appl_id})"
    fy_val = _parse_strict_int(row.get("fiscal_year"), "fiscal_year", ctx)

    if expected_fy is not None and fy_val != expected_fy:
        raise ManifestError(
            f"NIH RePORTER off-year row in {slug}: partition FY{expected_fy} returned appl_id={appl_id} with fiscal_year={fy_val}"
        )
    if fy_val not in FISCAL_YEARS:
        raise ManifestError(
            f"NIH RePORTER out-of-window fiscal_year={fy_val} for {slug} appl_id={appl_id} (expected {FISCAL_YEARS})"
        )

    for fld in ("award_amount", "direct_cost_amt", "indirect_cost_amt"):
        _validate_optional_finite_number(row.get(fld), fld, ctx)

    fundings = row.get("agency_ic_fundings")
    if isinstance(fundings, list):
        for idx, item in enumerate(fundings):
            if isinstance(item, dict):
                for fld in ("total_cost", "direct_cost_ic", "indirect_cost_ic"):
                    _validate_optional_finite_number(item.get(fld), f"agency_ic_fundings[{idx}].{fld}", ctx)

    seen_appl_ids.add(appl_id)
    return appl_id


def _normalize_usaspending_material_value(field: str, val: Any, *, inst_slug: str, key: str) -> Any:
    if val is None:
        return None
    if field in ("Award Amount", "Total Outlays"):
        if not _is_finite_number(val):
            raise ManifestError(
                f"USASpending non-finite numeric {field!r} for {inst_slug} ({key}): {val!r}"
            )
        return round(float(val), 2)
    if isinstance(val, str):
        s = val.strip()
        if field in ("Recipient UEI", "Award ID"):
            return s.upper()
        return s
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if not math.isfinite(float(val)):
            raise ManifestError(
                f"USASpending non-finite numeric {field!r} for {inst_slug} ({key}): {val!r}"
            )
        return float(val)
    return json.dumps(val, sort_keys=True)


def _assert_usaspending_repeat_consistent(
    *,
    existing: dict[str, Any],
    incoming: dict[str, Any],
    inst_slug: str,
    key: str,
) -> None:
    """Fail closed when the same USASpending award recurs across FY windows with conflicting material fields."""
    for field in USASPENDING_MATERIAL_FIELDS:
        old_val = _normalize_usaspending_material_value(field, existing.get(field), inst_slug=inst_slug, key=key)
        new_val = _normalize_usaspending_material_value(field, incoming.get(field), inst_slug=inst_slug, key=key)
        if old_val != new_val:
            raise ManifestError(
                f"Conflicting USASpending repeat observation for {inst_slug} ({key}) on material field {field!r}: "
                f"existing={existing.get(field)!r} vs incoming={incoming.get(field)!r}"
            )


def _validate_usaspending_row(row: Any, *, inst: InstitutionSpec) -> tuple[str, str]:
    """Validate USASpending row scope (UEI, agency, subagency, award type) and return (key, award_type)."""
    if not isinstance(row, dict):
        raise ManifestError(f"USASpending malformed non-object row for {inst.slug}")
    key = str(row.get("generated_internal_id") or row.get("Award ID") or "").strip()
    if not key:
        raise ManifestError(f"USASpending row missing Award ID and generated_internal_id for {inst.slug}")

    row_uei = str(row.get("Recipient UEI") or "").strip().upper()
    if row_uei != inst.uei:
        raise ManifestError(
            f"USASpending row Recipient UEI mismatch in {inst.slug} ({key}): expected {inst.uei}, got {row_uei!r}"
        )

    agency = str(row.get("Awarding Agency") or "").strip()
    if agency != USASPENDING_EXPECTED_AGENCY:
        raise ManifestError(
            f"USASpending out-of-scope Awarding Agency in {inst.slug} ({key}): "
            f"expected {USASPENDING_EXPECTED_AGENCY!r}, got {agency!r}"
        )

    sub_agency = str(row.get("Awarding Sub Agency") or "").strip()
    if sub_agency != USASPENDING_EXPECTED_SUB_AGENCY:
        raise ManifestError(
            f"USASpending out-of-scope Awarding Sub Agency in {inst.slug} ({key}): "
            f"expected {USASPENDING_EXPECTED_SUB_AGENCY!r}, got {sub_agency!r}"
        )

    award_type = str(row.get("Award Type") or "").strip()
    if award_type not in USASPENDING_ALLOWED_AWARD_TYPES:
        raise ManifestError(
            f"USASpending out-of-scope Award Type in {inst.slug} ({key}): {award_type!r} "
            f"(allowed: {sorted(USASPENDING_ALLOWED_AWARD_TYPES)})"
        )
    if not str(row.get("Award ID") or "").strip():
        raise ManifestError(f"USASpending row missing non-empty Award ID for {inst.slug} ({key})")
    ctx = f"USASpending ({inst.slug} {key})"
    for fld in ("Award Amount", "Total Outlays"):
        _validate_optional_finite_number(row.get(fld), fld, ctx)
    return key, award_type


def build_nih_request_spec(inst: InstitutionSpec) -> dict[str, Any]:
    """Return the exact paginated request specification executed by fetch_nih_institution."""
    return {
        "endpoint": NIH_REPORTER_ENDPOINT,
        "pagination_strategy": "per_fiscal_year_offset",
        "limit": NIH_PAGE_LIMIT,
        "sort_field": "appl_id",
        "sort_order": "asc",
        "include_fields": list(NIH_INCLUDE_FIELDS),
        "partitions": [
            {"criteria": {"fiscal_years": [fy], "org_names": [inst.nih_org_name]}}
            for fy in FISCAL_YEARS
        ],
    }


def build_usaspending_request_spec(inst: InstitutionSpec) -> dict[str, Any]:
    """Return the exact paginated request specification executed by fetch_usaspending_institution."""
    return {
        "endpoint": USASPENDING_ENDPOINT,
        "pagination_strategy": "per_fiscal_year_page",
        "limit": USASPENDING_PAGE_LIMIT,
        "sort": "Award ID",
        "order": "asc",
        "fields": list(USASPENDING_FIELDS),
        "base_filters": {
            "award_type_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
            "agencies": [
                {
                    "type": "awarding",
                    "tier": "subtier",
                    "name": USASPENDING_EXPECTED_SUB_AGENCY,
                    "toptier_name": USASPENDING_EXPECTED_AGENCY,
                }
            ],
            "recipient_search_text": [inst.uei],
        },
        "partitions": [
            {"time_period": [{"start_date": start_d, "end_date": end_d}]}
            for start_d, end_d in USASPENDING_FY_WINDOWS
        ],
    }


def expected_request_payload_sha256(spec: dict[str, Any]) -> str:
    return sha256_bytes(json.dumps(spec, sort_keys=True).encode("utf-8"))


def _post_json(url: str, payload: dict[str, Any], retries: int = 4) -> tuple[Any, str | None]:
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read().decode("utf-8")
                raw_date = resp.headers.get("Date")
                http_date = raw_date.strip() if isinstance(raw_date, str) and raw_date.strip() else None
                return _json_loads_strict(raw), http_date
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"POST {url} failed after {retries} attempts: {last_err}")


def fetch_nih_institution(
    inst: InstitutionSpec,
    post_fn=_post_json,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Fetch all FY 2022–2025 NIH RePORTER projects for one institution with fail-closed partition & uniqueness checks."""
    all_rows: dict[int, dict[str, Any]] = {}
    seen_all_appl_ids: set[int] = set()
    last_http_date: str | None = None
    request_spec = build_nih_request_spec(inst)

    for fy in FISCAL_YEARS:
        offset = 0
        expected_total: int | None = None
        fy_count = 0
        while True:
            payload = {
                "criteria": {"fiscal_years": [fy], "org_names": [inst.nih_org_name]},
                "include_fields": list(NIH_INCLUDE_FIELDS),
                "offset": offset,
                "limit": NIH_PAGE_LIMIT,
                "sort_field": "appl_id",
                "sort_order": "asc",
            }
            data, http_date = post_fn(NIH_REPORTER_ENDPOINT, payload)
            if not isinstance(data, dict):
                raise ManifestError(f"NIH RePORTER returned non-object payload for {inst.slug} FY{fy} offset={offset}")
            if "results" not in data or not isinstance(data["results"], list):
                raise ManifestError(f"NIH RePORTER missing list 'results' for {inst.slug} FY{fy} offset={offset}")
            meta = data.get("meta")
            if not isinstance(meta, dict) or not _is_nonneg_int(meta.get("total")):
                raise ManifestError(f"NIH RePORTER missing non-negative integer meta.total for {inst.slug} FY{fy} offset={offset}")
            total = int(meta["total"])
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise ManifestError(
                    f"NIH RePORTER meta.total drifted mid-pagination for {inst.slug} FY{fy}: {expected_total} -> {total}"
                )

            if http_date is not None:
                _validate_http_date_fields(http_date, "observed", f"nih_reporter_{inst.slug}")
                last_http_date = http_date

            batch = data["results"]
            if len(batch) > NIH_PAGE_LIMIT:
                raise ManifestError(
                    f"NIH RePORTER returned batch size {len(batch)} > limit {NIH_PAGE_LIMIT} for {inst.slug} FY{fy}"
                )
            if total > 0 and len(batch) == 0 and offset < total:
                raise ManifestError(
                    f"NIH RePORTER incomplete pagination for {inst.slug} FY{fy}: empty batch at offset={offset} < total={total}"
                )

            for row in batch:
                appl_id = _validate_nih_row(
                    row, slug=inst.slug, seen_appl_ids=seen_all_appl_ids, expected_fy=fy
                )
                all_rows[appl_id] = row
                fy_count += 1

            offset += len(batch)
            if offset > total:
                raise ManifestError(
                    f"NIH RePORTER returned more rows ({offset}) than meta.total ({total}) for {inst.slug} FY{fy}"
                )
            if offset == total:
                break
            time.sleep(0.15)

        if fy_count != (expected_total or 0):
            raise ManifestError(
                f"NIH RePORTER row count mismatch for {inst.slug} FY{fy}: "
                f"received={fy_count} vs meta.total={expected_total}"
            )

    if not all_rows:
        raise ManifestError(f"NIH RePORTER returned zero rows across FY22-25 for {inst.slug}")

    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, request_spec, last_http_date


def fetch_usaspending_count(
    inst: InstitutionSpec,
    award_type_codes: tuple[str, ...],
    start_date: str = USASPENDING_WINDOW_START,
    end_date: str = USASPENDING_WINDOW_END,
    post_fn=_post_json,
) -> tuple[int, str | None]:
    """Fetch official USASpending grants count for an institution, date range, and award-type set."""
    payload = {
        "filters": {
            "award_type_codes": list(award_type_codes),
            "time_period": [{"start_date": start_date, "end_date": end_date}],
            "agencies": [
                {
                    "type": "awarding",
                    "tier": "subtier",
                    "name": USASPENDING_EXPECTED_SUB_AGENCY,
                    "toptier_name": USASPENDING_EXPECTED_AGENCY,
                }
            ],
            "recipient_search_text": [inst.uei],
        }
    }
    data, http_date = post_fn(USASPENDING_COUNT_ENDPOINT, payload)
    if not isinstance(data, dict) or not isinstance(data.get("results"), dict):
        raise ManifestError(f"USASpending count API returned malformed payload for {inst.slug}")
    grants = data["results"].get("grants")
    if not _is_nonneg_int(grants):
        raise ManifestError(f"USASpending count API missing non-negative integer grants for {inst.slug}: {grants!r}")
    if http_date is not None:
        _validate_http_date_fields(http_date, "observed", f"usaspending_count_{inst.slug}")
    return int(grants), http_date


def fetch_usaspending_institution(
    inst: InstitutionSpec,
    post_fn=_post_json,
    verify_combined_count: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Fetch all USASpending HHS/NIH assistance awards (FY22–FY25) for one UEI with strict row-scope checks."""
    all_rows: dict[str, dict[str, Any]] = {}
    last_http_date: str | None = None
    request_spec = build_usaspending_request_spec(inst)
    base_filters = request_spec["base_filters"]

    expected_combined_count: int | None = None
    if verify_combined_count:
        expected_combined_count, count_http_date = fetch_usaspending_count(
            inst, ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn
        )
        if count_http_date is not None:
            last_http_date = count_http_date

    for start_d, end_d in USASPENDING_FY_WINDOWS:
        page = 1
        while True:
            fy_filters = dict(base_filters)
            fy_filters["time_period"] = [{"start_date": start_d, "end_date": end_d}]
            payload = {
                "fields": list(USASPENDING_FIELDS),
                "filters": fy_filters,
                "limit": USASPENDING_PAGE_LIMIT,
                "page": page,
                "sort": "Award ID",
                "order": "asc",
            }
            data, http_date = post_fn(USASPENDING_ENDPOINT, payload)
            if not isinstance(data, dict):
                raise ManifestError(f"USASpending returned non-object payload for {inst.slug} {start_d}..{end_d} p={page}")
            if "results" not in data or not isinstance(data["results"], list):
                raise ManifestError(f"USASpending missing list 'results' for {inst.slug} {start_d}..{end_d} p={page}")
            meta = data.get("page_metadata")
            if not isinstance(meta, dict):
                raise ManifestError(f"USASpending missing page_metadata for {inst.slug} {start_d}..{end_d} p={page}")
            if not isinstance(meta.get("hasNext"), bool):
                raise ManifestError(f"USASpending missing boolean page_metadata.hasNext for {inst.slug} p={page}")
            meta_page = meta.get("page")
            if not _is_nonneg_int(meta_page) or meta_page != page:
                raise ManifestError(
                    f"USASpending page_metadata.page mismatch for {inst.slug}: expected {page}, got {meta_page!r}"
                )

            if http_date is not None:
                _validate_http_date_fields(http_date, "observed", f"usaspending_{inst.slug}")
                last_http_date = http_date

            batch = data["results"]
            if len(batch) > USASPENDING_PAGE_LIMIT:
                raise ManifestError(
                    f"USASpending batch size {len(batch)} > limit {USASPENDING_PAGE_LIMIT} for {inst.slug} p={page}"
                )
            if meta["hasNext"] and len(batch) == 0:
                raise ManifestError(
                    f"USASpending incomplete pagination for {inst.slug} {start_d}..{end_d}: empty batch with hasNext=True at p={page}"
                )

            for row in batch:
                key, _ = _validate_usaspending_row(row, inst=inst)
                if key in all_rows:
                    _assert_usaspending_repeat_consistent(
                        existing=all_rows[key],
                        incoming=row,
                        inst_slug=inst.slug,
                        key=key,
                    )
                else:
                    # Validate finite numeric material fields even on first observation
                    for field in ("Award Amount", "Total Outlays"):
                        _normalize_usaspending_material_value(
                            field, row.get(field), inst_slug=inst.slug, key=key
                        )
                    all_rows[key] = row

            if not meta["hasNext"]:
                break
            page += 1
            time.sleep(0.1)

    if not all_rows:
        raise ManifestError(f"USASpending returned zero rows across FY22-25 for {inst.slug}")

    if expected_combined_count is not None and len(all_rows) != expected_combined_count:
        raise ManifestError(
            f"USASpending row count mismatch for {inst.slug}: paginated unique={len(all_rows)} "
            f"vs spending_by_award_count={expected_combined_count}"
        )

    ordered = [all_rows[k] for k in sorted(all_rows)]
    return ordered, request_spec, last_http_date


def fetch_daims_comparison(post_fn=_post_json) -> dict[str, Any]:
    """Capture a dated official USASpending award-count comparison of legacy (02-05) vs DAIMS (F001/F002)."""
    rows: list[dict[str, Any]] = []
    last_http_date: str | None = None
    for inst in INSTITUTIONS:
        legacy_n, d1 = fetch_usaspending_count(inst, LEGACY_ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        daims_n, d2 = fetch_usaspending_count(inst, DAIMS_ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        combined_n, d3 = fetch_usaspending_count(inst, ASSISTANCE_AWARD_TYPE_CODES, post_fn=post_fn)
        for d in (d1, d2, d3):
            if d is not None:
                last_http_date = d
        if legacy_n + daims_n != combined_n:
            raise ManifestError(
                f"USASpending DAIMS count additivity mismatch for {inst.slug}: "
                f"legacy({legacy_n}) + daims({daims_n}) != combined({combined_n})"
            )
        rows.append(
            {
                "institution_slug": inst.slug,
                "institution_name": inst.display_name,
                "uei": inst.uei,
                "legacy_02_05_awards": legacy_n,
                "daims_f001_f002_awards": daims_n,
                "combined_awards": combined_n,
                "daims_share_pct": round(100.0 * daims_n / max(combined_n, 1), 2),
            }
        )
    tot_legacy = sum(r["legacy_02_05_awards"] for r in rows)
    tot_daims = sum(r["daims_f001_f002_awards"] for r in rows)
    tot_combined = sum(r["combined_awards"] for r in rows)
    return {
        "endpoint": USASPENDING_COUNT_ENDPOINT,
        "action_window": [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END],
        "legacy_codes": list(LEGACY_ASSISTANCE_AWARD_TYPE_CODES),
        "daims_codes": list(DAIMS_ASSISTANCE_AWARD_TYPE_CODES),
        "combined_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
        "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "http_date": last_http_date,
        "http_date_status": "observed" if last_http_date is not None else "missing",
        "agency_publication_date": None,
        "total_legacy_02_05_awards": tot_legacy,
        "total_daims_f001_f002_awards": tot_daims,
        "total_combined_awards": tot_combined,
        "daims_share_pct": round(100.0 * tot_daims / max(tot_combined, 1), 2),
        "by_institution": rows,
    }


def _write_canonical_jsonl(path: Path, rows: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows]
    content = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    path.write_bytes(content)
    return sha256_bytes(content), len(content)


def _validate_daims_metadata(daims: Any) -> dict[str, dict[str, int]]:
    """Strictly validate DAIMS institution identities, non-negative subgroup counts, additivity, totals, and shares."""
    if not isinstance(daims, dict):
        raise ManifestError("Manifest daims_award_type_comparison must be an object.")
    if daims.get("endpoint") != USASPENDING_COUNT_ENDPOINT:
        raise ManifestError(f"Invalid DAIMS comparison endpoint: {daims.get('endpoint')!r}")
    if daims.get("action_window") != [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END]:
        raise ManifestError(f"Invalid DAIMS comparison action_window: {daims.get('action_window')!r}")
    if daims.get("legacy_codes") != list(LEGACY_ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS legacy_codes")
    if daims.get("daims_codes") != list(DAIMS_ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS daims_codes")
    if daims.get("combined_codes") != list(ASSISTANCE_AWARD_TYPE_CODES):
        raise ManifestError("Invalid DAIMS combined_codes")
    _parse_iso_utc(daims.get("retrieved_utc"), "retrieved_utc", "daims_award_type_comparison")
    _validate_http_date_fields(
        daims.get("http_date"), daims.get("http_date_status"), "daims_award_type_comparison"
    )
    if daims.get("agency_publication_date") is not None:
        raise ManifestError("daims_award_type_comparison.agency_publication_date must be null (API does not supply it)")

    daims_insts = daims.get("by_institution")
    if not isinstance(daims_insts, list) or len(daims_insts) != len(INSTITUTIONS):
        raise ManifestError("daims_award_type_comparison.by_institution must cover all 6 institutions")

    expected_cohort = [inst.slug for inst in INSTITUTIONS]
    if [r.get("institution_slug") if isinstance(r, dict) else None for r in daims_insts] != expected_cohort:
        raise ManifestError("daims_award_type_comparison.by_institution slugs mismatch configured cohort")

    by_slug: dict[str, dict[str, int]] = {}
    sum_legacy = 0
    sum_daims = 0
    sum_combined = 0
    for rec in daims_insts:
        if not isinstance(rec, dict):
            raise ManifestError("daims_award_type_comparison.by_institution entries must be objects")
        slug = rec["institution_slug"]
        inst = INSTITUTIONS_BY_SLUG[slug]
        if rec.get("institution_name") != inst.display_name:
            raise ManifestError(f"DAIMS institution_name mismatch for {slug}: {rec.get('institution_name')!r}")
        if rec.get("uei") != inst.uei:
            raise ManifestError(f"DAIMS UEI mismatch for {slug}: expected {inst.uei}, got {rec.get('uei')!r}")

        leg = rec.get("legacy_02_05_awards")
        dms = rec.get("daims_f001_f002_awards")
        cmb = rec.get("combined_awards")
        if not (_is_nonneg_int(leg) and _is_nonneg_int(dms) and _is_nonneg_int(cmb)):
            raise ManifestError(
                f"DAIMS counts must be non-negative integers for {slug}: legacy={leg!r}, daims={dms!r}, combined={cmb!r}"
            )
        if leg + dms != cmb:
            raise ManifestError(
                f"DAIMS additivity mismatch for {slug}: legacy({leg}) + daims({dms}) != combined({cmb})"
            )
        exp_share = round(100.0 * dms / max(cmb, 1), 2)
        act_share = rec.get("daims_share_pct")
        if not _is_finite_number(act_share) or abs(float(act_share) - exp_share) > 1e-6:
            raise ManifestError(
                f"DAIMS daims_share_pct mismatch or non-finite value for {slug}: expected {exp_share}, got {act_share!r}"
            )
        sum_legacy += leg
        sum_daims += dms
        sum_combined += cmb
        by_slug[slug] = {"legacy": leg, "daims": dms, "combined": cmb}

    tot_leg = daims.get("total_legacy_02_05_awards")
    tot_dms = daims.get("total_daims_f001_f002_awards")
    tot_cmb = daims.get("total_combined_awards")
    if not (_is_nonneg_int(tot_leg) and _is_nonneg_int(tot_dms) and _is_nonneg_int(tot_cmb)):
        raise ManifestError("DAIMS top-level totals must be non-negative integers")
    if tot_leg != sum_legacy or tot_dms != sum_daims or tot_cmb != sum_combined or (tot_leg + tot_dms != tot_cmb):
        raise ManifestError(
            f"DAIMS top-level totals disagree with institution sums: "
            f"reported=({tot_leg}, {tot_dms}, {tot_cmb}) vs sum=({sum_legacy}, {sum_daims}, {sum_combined})"
        )
    exp_tot_share = round(100.0 * tot_dms / max(tot_cmb, 1), 2)
    act_tot_share = daims.get("daims_share_pct")
    if not _is_finite_number(act_tot_share) or abs(float(act_tot_share) - exp_tot_share) > 1e-6:
        raise ManifestError(
            f"DAIMS top-level daims_share_pct mismatch or non-finite value: expected {exp_tot_share}, got {act_tot_share!r}"
        )

    return by_slug


def validate_manifest_structure(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ManifestError("Manifest root must be a JSON object.")
    missing_root = REQUIRED_MANIFEST_KEYS - set(manifest.keys())
    if missing_root:
        raise ManifestError(f"Manifest missing required keys: {sorted(missing_root)}")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ManifestError(
            f"Unsupported manifest schema_version: {manifest.get('schema_version')!r} (expected {MANIFEST_SCHEMA_VERSION!r})"
        )
    expected_cohort = [inst.slug for inst in INSTITUTIONS]
    if manifest.get("cohort_institutions") != expected_cohort:
        raise ManifestError(
            f"Manifest cohort_institutions mismatch: got {manifest.get('cohort_institutions')!r}, expected {expected_cohort!r}"
        )

    daims_by_slug = _validate_daims_metadata(manifest.get("daims_award_type_comparison"))

    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ManifestError("Manifest 'sources' must be a non-empty list.")

    expected_source_ids = {
        *(f"nih_reporter_{inst.slug}" for inst in INSTITUTIONS),
        *(f"usaspending_{inst.slug}" for inst in INSTITUTIONS),
    }
    seen_ids: set[str] = set()

    for idx, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise ManifestError(f"Manifest source[{idx}] must be an object.")
        missing = REQUIRED_SOURCE_KEYS - set(entry.keys())
        if missing:
            raise ManifestError(f"Manifest source[{idx}] missing keys: {sorted(missing)}")
        sid = entry["source_id"]
        if not isinstance(sid, str) or sid not in expected_source_ids or sid in seen_ids:
            raise ManifestError(f"Unexpected or duplicate source_id: {sid!r}")
        seen_ids.add(sid)

        slug = entry["institution_slug"]
        if slug not in INSTITUTIONS_BY_SLUG:
            raise ManifestError(f"Unknown institution_slug in {sid}: {slug!r}")
        inst = INSTITUTIONS_BY_SLUG[slug]
        if entry["institution_name"] != inst.display_name:
            raise ManifestError(f"institution_name mismatch in {sid}: {entry['institution_name']!r}")
        if entry["uei"] != inst.uei:
            raise ManifestError(f"UEI mismatch in {sid}: expected {inst.uei}, got {entry['uei']!r}")

        rel = entry["relative_path"]
        if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts:
            raise ManifestError(f"Unsafe relative_path in {sid}: {rel!r}")

        is_nih = sid == f"nih_reporter_{slug}"
        if is_nih:
            expected_system = "NIH RePORTER API v2"
            expected_endpoint = NIH_REPORTER_ENDPOINT
            expected_rel = f"nih_reporter_{slug}_fy22_25.jsonl"
            expected_spec = build_nih_request_spec(inst)
            if entry.get("fiscal_years") != list(FISCAL_YEARS):
                raise ManifestError(f"fiscal_years mismatch in {sid}: {entry.get('fiscal_years')!r}")
        else:
            if sid != f"usaspending_{slug}":
                raise ManifestError(f"source_id {sid} does not match institution_slug {slug}")
            expected_system = "USASpending.gov API v2"
            expected_endpoint = USASPENDING_ENDPOINT
            expected_rel = f"usaspending_{slug}_fy22_25.jsonl"
            expected_spec = build_usaspending_request_spec(inst)
            if entry.get("action_window") != [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END]:
                raise ManifestError(f"action_window mismatch in {sid}: {entry.get('action_window')!r}")
            if entry.get("award_type_codes") != list(ASSISTANCE_AWARD_TYPE_CODES):
                raise ManifestError(f"award_type_codes mismatch in {sid}: {entry.get('award_type_codes')!r}")
            if entry["row_count"] != daims_by_slug[slug]["combined"]:
                raise ManifestError(
                    f"Row count in {sid} ({entry['row_count']}) disagrees with daims_award_type_comparison "
                    f"({daims_by_slug[slug]['combined']})"
                )

        if entry["system"] != expected_system:
            raise ManifestError(f"System mismatch in {sid}: expected {expected_system!r}, got {entry['system']!r}")
        if entry["endpoint"] != expected_endpoint:
            raise ManifestError(f"Endpoint mismatch in {sid}: expected {expected_endpoint!r}, got {entry['endpoint']!r}")
        if rel != expected_rel:
            raise ManifestError(f"Unexpected relative_path in {sid}: expected {expected_rel!r}, got {rel!r}")
        if entry["paginated_request_spec"] != expected_spec:
            raise ManifestError(f"paginated_request_spec mismatch in {sid} vs canonical fetcher spec")
        exp_req_sha = expected_request_payload_sha256(expected_spec)
        if entry["request_payload_sha256"] != exp_req_sha:
            raise ManifestError(
                f"request_payload_sha256 mismatch in {sid}: expected {exp_req_sha}, got {entry['request_payload_sha256']!r}"
            )

        if not isinstance(entry["sha256"], str) or not HEX64_RE.match(entry["sha256"]):
            raise ManifestError(f"Invalid sha256 in {sid}: {entry['sha256']!r}")
        if not _is_nonneg_int(entry["row_count"]) or entry["row_count"] == 0:
            raise ManifestError(f"Invalid positive row_count in {sid}: {entry['row_count']!r}")
        if not _is_nonneg_int(entry["byte_size"]) or entry["byte_size"] == 0:
            raise ManifestError(f"Invalid positive byte_size in {sid}: {entry['byte_size']!r}")

        _parse_iso_utc(entry["retrieved_utc"], "retrieved_utc", sid)
        _validate_http_date_fields(entry["http_date"], entry["http_date_status"], sid)
        if entry["agency_publication_date"] is not None:
            raise ManifestError(f"agency_publication_date must be null in {sid} (API does not supply it)")

    missing_sources = expected_source_ids - seen_ids
    if missing_sources:
        raise ManifestError(
            f"Manifest missing required cohort sources ({len(seen_ids)}/{len(expected_source_ids)}): {sorted(missing_sources)}"
        )

    return manifest


def render_provenance_markdown(manifest: dict[str, Any]) -> str:
    daims = manifest["daims_award_type_comparison"]
    lines = [
        "# Source Provenance Ledger",
        "",
        "All 12 raw data extracts are official U.S. federal public-domain datasets (`17 U.S.C. § 105`) retrieved directly from NIH RePORTER API v2 and USASpending.gov API v2 without API keys or synthetic records.",
        "",
        "Timestamps below explicitly distinguish **UTC retrieval timestamp** and **observed HTTP `Date` header** (`missing` if omitted by the server). Agency first-publication dates for individual grant records are left unset (`null` in `source_manifest.json`) because neither API supplies an authoritative record-level first-publication timestamp.",
        "",
        "| Source ID | System | Institution | UEI | Rows | Bytes | SHA-256 (first 16) | Retrieved UTC | Observed HTTP Date |",
        "|---|---|---|---|---:|---:|---|---|---|",
    ]
    for s in manifest["sources"]:
        http_disp = f"`{s['http_date']}`" if s["http_date_status"] == "observed" else "`missing`"
        lines.append(
            f"| `{s['source_id']}` | {s['system']} | {s['institution_slug']} | `{s['uei']}` | "
            f"{s['row_count']:,} | {s['byte_size']:,} | `{s['sha256'][:16]}` | `{s['retrieved_utc']}` | {http_disp} |"
        )
    daims_http = f"`{daims['http_date']}`" if daims["http_date_status"] == "observed" else "`missing`"
    lines.extend(
        [
            "",
            "## USASpending.gov Legacy (`02`–`05`) vs. DAIMS (`F001`/`F002`) Award Count Evidence",
            "",
            f"- **Endpoint:** `{daims['endpoint']}`",
            f"- **Action window:** `{daims['action_window'][0]}` to `{daims['action_window'][1]}`",
            f"- **Retrieved UTC:** `{daims['retrieved_utc']}` · **Observed HTTP Date:** {daims_http} · **Agency publication date:** unset (`null`)",
            "",
            "| Institution | UEI | Legacy `02`–`05` | DAIMS `F001`/`F002` | Combined (`02`–`05`, `F001`/`F002`) | DAIMS Share |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for r in daims["by_institution"]:
        lines.append(
            f"| {r['institution_name']} | `{r['uei']}` | {r['legacy_02_05_awards']:,} | "
            f"{r['daims_f001_f002_awards']:,} | {r['combined_awards']:,} | {r['daims_share_pct']:.2f}% |"
        )
    lines.append(
        f"| **TOTAL (6 AMCs)** | — | **{daims['total_legacy_02_05_awards']:,}** | "
        f"**{daims['total_daims_f001_f002_awards']:,}** | **{daims['total_combined_awards']:,}** | **{daims['daims_share_pct']:.2f}%** |"
    )
    return "\n".join(lines) + "\n"


def write_provenance_markdown(manifest: dict[str, Any], out_path: Path = DEFAULT_PROVENANCE_MD) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_provenance_markdown(manifest), encoding="utf-8")


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        shutil.copy2(src, tmp)
        _fsync_file(tmp)
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    except BaseException:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _atomic_symlink_replace(target: str, link_path: Path) -> None:
    """Atomically create or switch a symlink via one POSIX os.replace() syscall."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
        _fsync_dir(link_path.parent)
    except BaseException:
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink(missing_ok=True)
        raise


def _seed_legacy_generation_if_needed(
    *,
    raw_dir: Path,
    manifest_path: Path,
    prov_path: Path,
    snapshots_dir: Path,
) -> Path | None:
    """If no snapshots/current exists yet and a verified legacy snapshot exists, preserve it as Gen 0 without touching originals."""
    current_link = snapshots_dir / CURRENT_LINK_NAME
    if current_link.is_symlink():
        return current_link.resolve(strict=True)
    if not (raw_dir.exists() and manifest_path.exists()):
        return None
    # Verify legacy snapshot first; only seed if it is valid
    try:
        verify_raw_sources(raw_dir=raw_dir, manifest_path=manifest_path, _already_resolved=True)
    except ManifestError:
        return None
    seed_stage = Path(tempfile.mkdtemp(prefix=".stage_seed_", dir=snapshots_dir))
    try:
        seed_raw = seed_stage / "raw"
        seed_raw.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(raw_dir.iterdir()):
            if src_file.is_file():
                dst = seed_raw / src_file.name
                shutil.copy2(src_file, dst)
                _fsync_file(dst)
        seed_manifest = seed_stage / "source_manifest.json"
        shutil.copy2(manifest_path, seed_manifest)
        _fsync_file(seed_manifest)
        seed_prov = seed_stage / "PROVENANCE.md"
        loaded = _json_loads_strict(seed_manifest.read_text(encoding="utf-8"))
        expected_seed_prov = render_provenance_markdown(loaded).encode("utf-8")
        if prov_path.is_file() and prov_path.read_bytes() == expected_seed_prov:
            shutil.copy2(prov_path, seed_prov)
        else:
            seed_prov.write_bytes(expected_seed_prov)
        _fsync_file(seed_prov)
        verify_raw_sources(raw_dir=seed_raw, manifest_path=seed_manifest, _already_resolved=True)
        _fsync_dir(seed_raw)
        _fsync_dir(seed_stage)

        man_sha = sha256_file(seed_manifest)[:12]
        seed_id = f"gen_{time.time_ns()}_seed_{man_sha}"
        seed_dir = snapshots_dir / seed_id
        os.replace(seed_stage, seed_dir)
        _fsync_dir(snapshots_dir)
        _atomic_symlink_replace(seed_id, current_link)
        return seed_dir
    except BaseException:
        if seed_stage.exists():
            shutil.rmtree(seed_stage, ignore_errors=True)
        raise


def _validate_generation_provenance(
    *,
    gen_prov: Path,
    verified_manifest: dict[str, Any],
    gen_manifest: Path,
) -> bytes:
    """Validate that a generation's PROVENANCE.md exists and matches the canonical rendering of its verified manifest."""
    if not gen_prov.is_file():
        raise ManifestError(f"Active generation missing PROVENANCE.md: {gen_prov}")
    expected_prov_bytes = render_provenance_markdown(verified_manifest).encode("utf-8")
    actual_prov_bytes = gen_prov.read_bytes()
    if actual_prov_bytes != expected_prov_bytes:
        raise ManifestError(
            f"Active generation PROVENANCE.md at {gen_prov} does not match verified manifest "
            f"{gen_manifest} (stale or tampered provenance); refusing to publish tracked mirrors."
        )
    return actual_prov_bytes


def _sync_canonical_mirrors_from_gen_locked(
    *,
    gen_dir: Path,
    raw_abs: Path,
    manifest_abs: Path,
    prov_abs: Path,
    snapshots_dir: Path,
    sync_manifest_and_prov: bool = True,
    verified_manifest: dict[str, Any] | None = None,
) -> None:
    """Restore tracked canonical mirrors (`source_manifest.json`, `PROVENANCE.md`) and `raw` link from a verified active generation."""
    # Pre-flight path & provenance checks BEFORE mutating either tracked mirror or `raw_abs`
    if not raw_abs.is_symlink() and raw_abs.exists() and not raw_abs.is_dir():
        raise ManifestError(
            f"Canonical raw path obstruction: {raw_abs} is occupied by a non-directory file; "
            "refusing to modify tracked mirrors or overwrite the existing file."
        )
    if sync_manifest_and_prov:
        if not manifest_abs.is_symlink() and manifest_abs.exists() and manifest_abs.is_dir():
            raise ManifestError(
                f"Canonical manifest path obstruction: {manifest_abs} is a directory; refusing to modify mirrors."
            )
        if not prov_abs.is_symlink() and prov_abs.exists() and prov_abs.is_dir():
            raise ManifestError(
                f"Canonical provenance path obstruction: {prov_abs} is a directory; refusing to modify mirrors."
            )
        src_manifest = gen_dir / "source_manifest.json"
        src_prov = gen_dir / "PROVENANCE.md"
        if not src_manifest.is_file():
            raise ManifestError(f"Active generation missing source_manifest.json: {src_manifest}")
        if verified_manifest is None:
            verified_manifest = validate_manifest_structure(
                _json_loads_strict(src_manifest.read_text(encoding="utf-8"))
            )
        src_prov_bytes = _validate_generation_provenance(
            gen_prov=src_prov,
            verified_manifest=verified_manifest,
            gen_manifest=src_manifest,
        )
        src_manifest_bytes = src_manifest.read_bytes()
        if (
            manifest_abs.is_symlink()
            or not manifest_abs.is_file()
            or manifest_abs.read_bytes() != src_manifest_bytes
        ):
            _atomic_copy_file(src_manifest, manifest_abs)
        if (
            prov_abs.is_symlink()
            or not prov_abs.is_file()
            or prov_abs.read_bytes() != src_prov_bytes
        ):
            _atomic_copy_file(src_prov, prov_abs)

    desired_rel = f"{SNAPSHOTS_DIR_NAME}/{CURRENT_LINK_NAME}/raw"
    if raw_abs.is_symlink():
        if os.readlink(raw_abs) != desired_rel:
            _atomic_symlink_replace(desired_rel, raw_abs)
    elif not raw_abs.exists():
        _atomic_symlink_replace(desired_rel, raw_abs)
    elif raw_abs.is_dir():
        # Retain the retired legacy raw directory inside snapshots/ (never rmtree during refresh!)
        # so any reader that already pinned the legacy directory FD before migration completes cleanly.
        retired = snapshots_dir / f".retired_legacy_raw_{os.getpid()}_{time.time_ns()}"
        os.replace(raw_abs, retired)
        _atomic_symlink_replace(desired_rel, raw_abs)
        _fsync_dir(snapshots_dir)
    else:
        raise ManifestError(
            f"Canonical raw path obstruction: {raw_abs} is not a directory or symlink."
        )


def recover_canonical_mirrors(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
) -> dict[str, Any]:
    """Offline, idempotent recovery: verify the active canonical generation and restore tracked mirrors under the canonical writer lock."""
    raw_abs = _norm_abs_path(raw_dir)
    manifest_abs = _norm_abs_path(manifest_path)
    prov_abs = _custom_provenance_path(manifest_abs)
    _reject_paths_inside_snapshot_store(raw_dir, manifest_path, raw_abs, manifest_abs, prov_abs)
    if not _is_canonical_snapshot_layout(raw_abs, manifest_abs):
        raise ManifestError(
            f"Canonical mirror recovery applies only to canonical <data_root>/raw + <data_root>/source_manifest.json layouts "
            f"(got raw_dir={raw_abs}, manifest={manifest_abs})."
        )
    raw_abs = manifest_abs.parent / "raw"
    manifest_abs = manifest_abs.parent / "source_manifest.json"
    prov_abs = manifest_abs.parent / "PROVENANCE.md"
    snapshots_dir = manifest_abs.parent / SNAPSHOTS_DIR_NAME
    current_link = snapshots_dir / CURRENT_LINK_NAME

    with _snapshot_multi_lock(_hydrate_writer_lock_files(raw_abs, manifest_abs, prov_abs)):
        _validate_hydration_ownership_locked(
            raw_abs=raw_abs,
            manifest_abs=manifest_abs,
            prov_abs=prov_abs,
        )
        if not current_link.is_symlink():
            raise ManifestError(f"No active canonical snapshot generation pointer found at {current_link}.")
        snapshots_resolved = snapshots_dir.resolve()
        try:
            gen_dir = current_link.resolve(strict=True)
        except OSError as exc:
            raise ManifestError(f"Active canonical snapshot pointer {current_link} is broken: {exc}") from exc
        if not gen_dir.is_relative_to(snapshots_resolved) or not gen_dir.is_dir():
            raise ManifestError(
                f"Active canonical snapshot pointer {current_link} resolves outside {snapshots_resolved}: {gen_dir}"
            )
        gen_raw = gen_dir / "raw"
        gen_manifest = gen_dir / "source_manifest.json"
        gen_prov = gen_dir / "PROVENANCE.md"

        # Fail-closed verification of the active generation AND its provenance BEFORE writing any tracked mirror
        verified_manifest = verify_raw_sources(
            raw_dir=gen_raw,
            manifest_path=gen_manifest,
            _already_resolved=True,
        )
        _validate_generation_provenance(
            gen_prov=gen_prov,
            verified_manifest=verified_manifest,
            gen_manifest=gen_manifest,
        )
        _sync_canonical_mirrors_from_gen_locked(
            gen_dir=gen_dir,
            raw_abs=raw_abs,
            manifest_abs=manifest_abs,
            prov_abs=prov_abs,
            snapshots_dir=snapshots_dir,
            sync_manifest_and_prov=True,
            verified_manifest=verified_manifest,
        )
        # Re-verify the restored tracked manifest directly against the verified active extracts
        verify_raw_sources(
            raw_dir=gen_raw,
            manifest_path=manifest_abs,
            _already_resolved=True,
        )
        return verified_manifest


def _publish_canonical_generation_locked(
    *,
    stage_raw: Path,
    stage_manifest: Path,
    stage_prov: Path,
    raw_abs: Path,
    manifest_abs: Path,
    prov_abs: Path,
    write_manifest: bool,
    on_promote_step: Callable[[str], None] | None = None,
) -> Path:
    """Publish a verified complete generation through ONE atomic symlink switch under the writer lock.

    Committed generations are NEVER pruned during refresh so active readers pinned to earlier
    generations always complete safely over their full lifetime.
    """
    data_root = manifest_abs.parent
    snapshots_dir = data_root / SNAPSHOTS_DIR_NAME
    current_link = snapshots_dir / CURRENT_LINK_NAME
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    # 1. Preserve any pre-existing legacy snapshot under snapshots/ BEFORE staging the new generation
    _seed_legacy_generation_if_needed(
        raw_dir=raw_abs,
        manifest_path=manifest_abs,
        prov_path=prov_abs,
        snapshots_dir=snapshots_dir,
    )

    # 2. Materialize & verify the complete immutable candidate generation inside snapshots/
    cand_stage = Path(tempfile.mkdtemp(prefix=".stage_cand_", dir=snapshots_dir))
    cand_gen_dir: Path | None = None
    try:
        cand_raw = cand_stage / "raw"
        cand_raw.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(stage_raw.iterdir()):
            if src_file.is_file():
                dst = cand_raw / src_file.name
                shutil.copy2(src_file, dst)
                _fsync_file(dst)
        cand_manifest = cand_stage / "source_manifest.json"
        cand_prov = cand_stage / "PROVENANCE.md"
        shutil.copy2(stage_manifest, cand_manifest)
        shutil.copy2(stage_prov, cand_prov)
        _fsync_file(cand_manifest)
        _fsync_file(cand_prov)

        # Fail-closed verification on the complete immutable candidate before publication
        verify_raw_sources(raw_dir=cand_raw, manifest_path=cand_manifest, _already_resolved=True)
        _fsync_dir(cand_raw)
        _fsync_dir(cand_stage)

        man_sha = sha256_file(cand_manifest)[:12]
        gen_id = f"gen_{time.time_ns()}_{os.getpid()}_{man_sha}"
        cand_gen_dir = snapshots_dir / gen_id
        os.replace(cand_stage, cand_gen_dir)
        _fsync_dir(snapshots_dir)

        if on_promote_step:
            on_promote_step("before_activation_switch")

        # 3. ONE atomic generation switch (extracts + manifest + provenance switch together in one rename(2))
        _atomic_symlink_replace(gen_id, current_link)

        if on_promote_step:
            on_promote_step("after_activation_switch")
    except BaseException:
        if cand_stage.exists():
            shutil.rmtree(cand_stage, ignore_errors=True)
        # Clean up ONLY our own unactivated candidate directory if the switch never committed it
        if cand_gen_dir is not None and cand_gen_dir.exists():
            active_now = current_link.resolve() if current_link.is_symlink() else None
            if active_now != cand_gen_dir.resolve():
                shutil.rmtree(cand_gen_dir, ignore_errors=True)
        raise

    # 4. Post-activation mirror updates (still serialized under writer lock)
    _sync_canonical_mirrors_from_gen_locked(
        gen_dir=cand_gen_dir,
        raw_abs=raw_abs,
        manifest_abs=manifest_abs,
        prov_abs=prov_abs,
        snapshots_dir=snapshots_dir,
        sync_manifest_and_prov=write_manifest,
    )

    return cand_gen_dir


def _publish_explicit_paths_locked(
    *,
    stage_raw: Path,
    stage_manifest: Path,
    stage_prov: Path,
    raw_abs: Path,
    manifest_abs: Path,
    prov_abs: Path,
    write_manifest: bool,
    custom_store: Path | None = None,
    on_promote_step: Callable[[str], None] | None = None,
) -> Path:
    """Publish a verified snapshot for an explicit non-canonical `(raw_dir, manifest)` pair through ONE atomic commit point.

    Both `raw_abs` and `manifest_abs` (and `prov_abs`) symlink through `<custom_store>/current`, so every
    re-pin switches extracts, manifest, and provenance together in ONE POSIX `os.replace()` syscall while
    retaining previous generations for active readers and crash safety on both sides of the commit point.
    """
    raw_abs.parent.mkdir(parents=True, exist_ok=True)
    manifest_abs.parent.mkdir(parents=True, exist_ok=True)
    prov_abs.parent.mkdir(parents=True, exist_ok=True)

    if custom_store is None:
        custom_store = _custom_snapshot_store_dir(raw_abs, manifest_abs)
    current_link = custom_store / CURRENT_LINK_NAME
    custom_store.mkdir(parents=True, exist_ok=True)
    owner_payload = json.dumps(
        {
            "raw_dir": str(raw_abs),
            "manifest_path": str(manifest_abs),
            "provenance_path": str(prov_abs),
        },
        indent=2,
        sort_keys=True,
    ) + "\n"
    owner_file = custom_store / "owner.json"
    if not owner_file.is_file() or owner_file.read_text(encoding="utf-8") != owner_payload:
        tmp_owner = custom_store / f".owner.json.tmp.{os.getpid()}.{time.time_ns()}"
        tmp_owner.write_text(owner_payload, encoding="utf-8")
        _fsync_file(tmp_owner)
        os.replace(tmp_owner, owner_file)
        _fsync_dir(custom_store)

    rel_raw_to_current = os.path.relpath(current_link / "raw", raw_abs.parent)
    rel_manifest_to_current = os.path.relpath(current_link / "source_manifest.json", manifest_abs.parent)
    rel_prov_to_current = os.path.relpath(current_link / "PROVENANCE.md", prov_abs.parent)

    def _retire_dir_and_symlink(src_dir: Path, link_target: str) -> None:
        if src_dir.is_symlink():
            if os.readlink(src_dir) != link_target:
                _atomic_symlink_replace(link_target, src_dir)
        elif not src_dir.exists():
            _atomic_symlink_replace(link_target, src_dir)
        elif src_dir.is_dir():
            # Keep retired legacy raw dir intact (never rmtree during refresh!) for any FD-pinned reader.
            # Place on same parent filesystem as src_dir if custom_store is on another mount; fall back cleanly.
            retired = src_dir.parent / f".retired_legacy_{src_dir.name}_{os.getpid()}_{time.time_ns()}"
            os.replace(src_dir, retired)
            if on_promote_step:
                on_promote_step("after_retire_legacy_raw")
            try:
                _atomic_symlink_replace(link_target, src_dir)
            except BaseException:
                if retired.exists() and not src_dir.exists():
                    os.replace(retired, src_dir)
                raise
        else:
            raise ManifestError(
                f"Raw path obstruction: {src_dir} is occupied by a non-directory file; refusing to overwrite it."
            )

    def _seed_verified_explicit_generation() -> Path:
        """Seed an immutable generation in `custom_store` from the exact accepted `(raw_abs, manifest_abs)` and switch `current_link` to it."""
        seed_stage = Path(tempfile.mkdtemp(prefix=".stage_seed_", dir=custom_store))
        try:
            seed_raw = seed_stage / "raw"
            seed_raw.mkdir(parents=True, exist_ok=True)
            for src_file in sorted(raw_abs.iterdir()):
                if src_file.is_file():
                    dst = seed_raw / src_file.name
                    shutil.copy2(src_file, dst)
                    _fsync_file(dst)
            seed_manifest = seed_stage / "source_manifest.json"
            shutil.copy2(manifest_abs, seed_manifest)
            _fsync_file(seed_manifest)
            seed_prov = seed_stage / "PROVENANCE.md"
            loaded = _json_loads_strict(seed_manifest.read_text(encoding="utf-8"))
            expected_seed_prov = render_provenance_markdown(loaded).encode("utf-8")
            if prov_abs.is_file() and prov_abs.read_bytes() == expected_seed_prov:
                shutil.copy2(prov_abs, seed_prov)
            else:
                seed_prov.write_bytes(expected_seed_prov)
            _fsync_file(seed_prov)
            verify_raw_sources(raw_dir=seed_raw, manifest_path=seed_manifest, _already_resolved=True)
            _fsync_dir(seed_raw)
            _fsync_dir(seed_stage)

            man_sha = sha256_file(seed_manifest)[:12]
            seed_id = f"gen_{time.time_ns()}_seed_{man_sha}"
            seed_dir = custom_store / seed_id
            os.replace(seed_stage, seed_dir)
            _fsync_dir(custom_store)
            _atomic_symlink_replace(seed_id, current_link)
            return seed_dir
        except BaseException:
            if seed_stage.exists():
                shutil.rmtree(seed_stage, ignore_errors=True)
            raise

    # 1. Enforce commit-point binding for EVERY accepted existing custom snapshot BEFORE advancing `current_link`:
    #    covers standalone dir+manifest, post-default-restore standalone manifest (including whitespace-only or
    #    formatting rewrites whose bytes differ from the stored copy), external symlink manifests, and crash
    #    recovery after legacy-raw retirement.
    had_existing_valid_snapshot = False
    if write_manifest:
        if manifest_abs.exists() and not manifest_abs.is_symlink() and manifest_abs.is_dir():
            raise ManifestError(f"Explicit manifest path {manifest_abs} is a directory and cannot be bound.")

        manifest_already_bound = current_link.is_symlink() and _link_targets_path(
            manifest_abs, current_link / "source_manifest.json"
        )
        if manifest_already_bound:
            try:
                verify_raw_sources(raw_dir=raw_abs, manifest_path=manifest_abs)
                had_existing_valid_snapshot = True
            except ManifestError:
                had_existing_valid_snapshot = False
            if not _link_targets_path(prov_abs, current_link / "PROVENANCE.md"):
                _atomic_symlink_replace(rel_prov_to_current, prov_abs)
            _retire_dir_and_symlink(raw_abs, rel_raw_to_current)
        elif raw_abs.exists() and manifest_abs.exists():
            try:
                verify_raw_sources(raw_dir=raw_abs, manifest_path=manifest_abs, _already_resolved=True)
                existing_is_valid = True
            except ManifestError:
                existing_is_valid = False

            if existing_is_valid:
                had_existing_valid_snapshot = True
                reusable_current = False
                if current_link.is_symlink():
                    try:
                        active_gen = current_link.resolve(strict=True)
                        active_man = active_gen / "source_manifest.json"
                        active_raw = active_gen / "raw"
                        if active_man.is_file() and manifest_abs.read_bytes() == active_man.read_bytes():
                            verify_raw_sources(
                                raw_dir=active_raw,
                                manifest_path=active_man,
                                _already_resolved=True,
                            )
                            reusable_current = True
                    except (OSError, ManifestError):
                        reusable_current = False

                if not reusable_current:
                    # Preserve the exact accepted manifest bytes (including any whitespace/formatting)
                    # and verified raw files in an immutable generation before binding `manifest_abs`.
                    _seed_verified_explicit_generation()

                if on_promote_step:
                    on_promote_step("before_bind_existing_manifest")
                # Wire `manifest_abs` FIRST so `resolve_active_snapshot` resolves `current_link`
                # atomically even if SIGKILL strikes immediately after retiring legacy `raw_abs`.
                _atomic_symlink_replace(rel_manifest_to_current, manifest_abs)
                if not _link_targets_path(prov_abs, current_link / "PROVENANCE.md"):
                    _atomic_symlink_replace(rel_prov_to_current, prov_abs)
                _retire_dir_and_symlink(raw_abs, rel_raw_to_current)

    # 2. Materialize & verify the complete immutable candidate generation inside custom_store
    cand_stage = Path(tempfile.mkdtemp(prefix=".stage_custom_", dir=custom_store))
    cand_gen_dir: Path | None = None
    try:
        cand_raw = cand_stage / "raw"
        cand_raw.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(stage_raw.iterdir()):
            if src_file.is_file():
                dst = cand_raw / src_file.name
                shutil.copy2(src_file, dst)
                _fsync_file(dst)
        cand_manifest = cand_stage / "source_manifest.json"
        cand_prov = cand_stage / "PROVENANCE.md"
        shutil.copy2(stage_manifest, cand_manifest)
        shutil.copy2(stage_prov, cand_prov)
        _fsync_file(cand_manifest)
        _fsync_file(cand_prov)

        verify_raw_sources(raw_dir=cand_raw, manifest_path=cand_manifest, _already_resolved=True)
        _fsync_dir(cand_raw)
        _fsync_dir(cand_stage)

        man_sha = sha256_file(cand_manifest)[:12]
        gen_id = f"gen_{time.time_ns()}_{os.getpid()}_{man_sha}"
        cand_gen_dir = custom_store / gen_id
        os.replace(cand_stage, cand_gen_dir)
        _fsync_dir(custom_store)

        if on_promote_step:
            on_promote_step("before_activation_switch")

        # Hard commit-point invariant: NEVER advance `current_link` if a previously valid snapshot's
        # `manifest_abs` or `raw_abs` is not bound to `current_link`. Fail before changing what readers see.
        if write_manifest and had_existing_valid_snapshot:
            manifest_bound = current_link.is_symlink() and _link_targets_path(
                manifest_abs, current_link / "source_manifest.json"
            )
            raw_bound = current_link.is_symlink() and _link_targets_path(
                raw_abs, current_link / "raw"
            )
            if not (manifest_bound and raw_bound):
                raise ManifestError(
                    f"Refusing to advance custom snapshot pointer {current_link}: "
                    f"existing snapshot paths are not both bound to the commit point "
                    f"(manifest_bound={manifest_bound}, raw_bound={raw_bound}). Previous snapshot left verifiable."
                )

        # 3. ONE durable atomic commit point: switch `current_link` to the verified generation!
        #    When raw_abs & manifest_abs already point through `current_link` (every re-pin from any
        #    previously valid snapshot, including post-restore and whitespace-rewritten manifests),
        #    extracts, manifest, and provenance switch simultaneously in this single POSIX rename(2).
        _atomic_symlink_replace(gen_id, current_link)

        if on_promote_step:
            on_promote_step("after_current_switch")

        # Wire caller-requested explicit paths through `current_link` on brand-new creation or default restore
        # (idempotent no-op when already bound above before the switch).
        if write_manifest:
            if not _link_targets_path(manifest_abs, current_link / "source_manifest.json"):
                _atomic_symlink_replace(rel_manifest_to_current, manifest_abs)
            if not _link_targets_path(prov_abs, current_link / "PROVENANCE.md"):
                _atomic_symlink_replace(rel_prov_to_current, prov_abs)
        _retire_dir_and_symlink(raw_abs, rel_raw_to_current)

        if on_promote_step:
            on_promote_step("after_activation_switch")
    except BaseException:
        if cand_stage.exists():
            shutil.rmtree(cand_stage, ignore_errors=True)
        if cand_gen_dir is not None and cand_gen_dir.exists():
            active_now = current_link.resolve() if current_link.is_symlink() else None
            if active_now != cand_gen_dir.resolve():
                shutil.rmtree(cand_gen_dir, ignore_errors=True)
        raise

    verify_raw_sources(raw_dir=raw_abs, manifest_path=manifest_abs)
    return cand_gen_dir


def prune_inactive_snapshots(
    snapshots_dir: Path,
    keep_previous: int = 1,
) -> list[str]:
    """Explicit offline maintenance helper to prune old inactive generations and retired legacy raw dirs when no readers are active."""
    snapshots_dir = _canonicalize_existing_dir(snapshots_dir) if snapshots_dir.is_dir() else snapshots_dir.resolve()
    current_link = snapshots_dir / CURRENT_LINK_NAME
    if not snapshots_dir.exists() or not current_link.is_symlink():
        return []
    lock_files: list[Path] = [snapshots_dir / ".hydrate.lock"]
    owner_file = snapshots_dir / "owner.json"
    if owner_file.is_file():
        try:
            owner = _json_loads_strict(owner_file.read_text(encoding="utf-8"))
            if isinstance(owner, dict) and owner.get("raw_dir") and owner.get("manifest_path"):
                o_raw = _norm_abs_path(Path(owner["raw_dir"]))
                o_man = _norm_abs_path(Path(owner["manifest_path"]))
                o_prov = _norm_abs_path(Path(owner.get("provenance_path") or _custom_provenance_path(o_man)))
                lock_files.extend(_hydrate_writer_lock_files(o_raw, o_man, o_prov))
        except (OSError, json.JSONDecodeError, ManifestError):
            pass
    elif snapshots_dir.name == SNAPSHOTS_DIR_NAME:
        c_raw = _norm_abs_path(snapshots_dir.parent / "raw")
        c_man = _norm_abs_path(snapshots_dir.parent / "source_manifest.json")
        c_prov = _norm_abs_path(snapshots_dir.parent / "PROVENANCE.md")
        lock_files.extend(_hydrate_writer_lock_files(c_raw, c_man, c_prov))
    with _snapshot_multi_lock(lock_files):
        active_name = current_link.resolve(strict=True).name
        gens = sorted(
            [
                p
                for p in snapshots_dir.iterdir()
                if p.is_dir() and not p.is_symlink() and p.name.startswith("gen_")
            ],
            key=lambda p: p.name,
        )
        inactive = [p for p in gens if p.name != active_name]
        to_remove = inactive[:-keep_previous] if keep_previous > 0 else inactive
        removed: list[str] = []
        for stale in to_remove:
            shutil.rmtree(stale, ignore_errors=True)
            removed.append(stale.name)
        for retired in sorted(
            p for p in snapshots_dir.iterdir() if p.is_dir() and p.name.startswith(".retired_legacy_raw_")
        ):
            shutil.rmtree(retired, ignore_errors=True)
        return removed


def hydrate_all(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    write_manifest: bool = False,
    post_fn=_post_json,
    on_promote_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Hydrate all 12 extracts into staging, serialize under writer lock, verify against active pin (default) or new manifest (--write-manifest), and activate atomically."""
    raw_abs = _norm_abs_path(raw_dir)
    manifest_abs = _norm_abs_path(manifest_path)
    is_canonical = _is_canonical_snapshot_layout(raw_abs, manifest_abs)
    prov_abs = _custom_provenance_path(manifest_abs)
    _reject_paths_inside_snapshot_store(raw_dir, manifest_path, raw_abs, manifest_abs, prov_abs)
    lock_files = _hydrate_writer_lock_files(raw_abs, manifest_abs, prov_abs)

    pre_snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)
    if not write_manifest and not pre_snap.manifest_path.exists():
        raise ManifestError(
            f"Pinned manifest not found at {pre_snap.manifest_path}. "
            "Default hydrate verifies live extracts against an existing pin; pass --write-manifest to create or re-pin a new snapshot."
        )

    with tempfile.TemporaryDirectory(prefix="grant_hydrate_stage_") as tmp_str:
        stage_raw = Path(tmp_str) / "raw"
        stage_raw.mkdir(parents=True, exist_ok=True)
        stage_manifest = Path(tmp_str) / "source_manifest.json"
        stage_prov = Path(tmp_str) / "PROVENANCE.md"

        daims_comparison = fetch_daims_comparison(post_fn=post_fn)
        entries: list[dict[str, Any]] = []

        for inst in INSTITUTIONS:
            # 1. NIH RePORTER
            nih_rows, nih_spec, nih_http_date = fetch_nih_institution(inst, post_fn=post_fn)
            nih_rel = f"nih_reporter_{inst.slug}_fy22_25.jsonl"
            nih_sha, nih_bytes = _write_canonical_jsonl(stage_raw / nih_rel, nih_rows)
            entries.append(
                {
                    "source_id": f"nih_reporter_{inst.slug}",
                    "system": "NIH RePORTER API v2",
                    "institution_slug": inst.slug,
                    "institution_name": inst.display_name,
                    "uei": inst.uei,
                    "endpoint": NIH_REPORTER_ENDPOINT,
                    "paginated_request_spec": nih_spec,
                    "request_payload_sha256": expected_request_payload_sha256(nih_spec),
                    "relative_path": nih_rel,
                    "sha256": nih_sha,
                    "byte_size": nih_bytes,
                    "row_count": len(nih_rows),
                    "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_date": nih_http_date,
                    "http_date_status": "observed" if nih_http_date is not None else "missing",
                    "agency_publication_date": None,
                    "fiscal_years": list(FISCAL_YEARS),
                }
            )
            print(f"Hydrated {nih_rel}: {len(nih_rows):,} rows ({nih_bytes:,} bytes)")

            # 2. USASpending.gov
            usa_rows, usa_spec, usa_http_date = fetch_usaspending_institution(inst, post_fn=post_fn)
            usa_rel = f"usaspending_{inst.slug}_fy22_25.jsonl"
            usa_sha, usa_bytes = _write_canonical_jsonl(stage_raw / usa_rel, usa_rows)
            entries.append(
                {
                    "source_id": f"usaspending_{inst.slug}",
                    "system": "USASpending.gov API v2",
                    "institution_slug": inst.slug,
                    "institution_name": inst.display_name,
                    "uei": inst.uei,
                    "endpoint": USASPENDING_ENDPOINT,
                    "paginated_request_spec": usa_spec,
                    "request_payload_sha256": expected_request_payload_sha256(usa_spec),
                    "relative_path": usa_rel,
                    "sha256": usa_sha,
                    "byte_size": usa_bytes,
                    "row_count": len(usa_rows),
                    "retrieved_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_date": usa_http_date,
                    "http_date_status": "observed" if usa_http_date is not None else "missing",
                    "agency_publication_date": None,
                    "action_window": [USASPENDING_WINDOW_START, USASPENDING_WINDOW_END],
                    "award_type_codes": list(ASSISTANCE_AWARD_TYPE_CODES),
                }
            )
            print(f"Hydrated {usa_rel}: {len(usa_rows):,} rows ({usa_bytes:,} bytes)")

        candidate_manifest = validate_manifest_structure(
            {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "license_notice": "Official U.S. government public-domain data (17 U.S.C. § 105) from NIH RePORTER and USASpending.gov; zero synthetic data.",
                "cohort_institutions": [inst.slug for inst in INSTITUTIONS],
                "daims_award_type_comparison": daims_comparison,
                "sources": entries,
            }
        )
        stage_manifest.write_text(json.dumps(candidate_manifest, indent=2) + "\n", encoding="utf-8")
        write_provenance_markdown(candidate_manifest, stage_prov)

        # Fail-closed verification on the complete staged candidate generation first
        verify_raw_sources(raw_dir=stage_raw, manifest_path=stage_manifest, _already_resolved=True)

        if on_promote_step:
            on_promote_step("before_writer_lock")

        # Serialize ownership validation, active-pin checks, activation, and mirror updates under shared path locks
        with _snapshot_multi_lock(lock_files):
            # Re-normalize under the writer lock so if a competing writer just created a case-variant
            # entry before releasing the lock, we observe its exact on-disk spelling & ownership state.
            raw_abs = _norm_abs_path(raw_dir)
            manifest_abs = _norm_abs_path(manifest_path)
            is_canonical = _is_canonical_snapshot_layout(raw_abs, manifest_abs)
            prov_abs = _custom_provenance_path(manifest_abs)
            if is_canonical:
                raw_abs = manifest_abs.parent / "raw"
                manifest_abs = manifest_abs.parent / "source_manifest.json"
                prov_abs = manifest_abs.parent / "PROVENANCE.md"
            expected_custom_store = (
                None if is_canonical else _resolve_existing_custom_store_for_pair(raw_dir, manifest_path)
            )
            _validate_hydration_ownership_locked(
                raw_abs=raw_abs,
                manifest_abs=manifest_abs,
                prov_abs=prov_abs,
                expected_custom_store=expected_custom_store,
            )
            if not write_manifest:
                # Re-resolve the active pin UNDER the writer lock so a stale default refresh can NEVER undo a newer re-pin!
                current_snap = resolve_active_snapshot(raw_dir=raw_dir, manifest_path=manifest_path)
                if not current_snap.manifest_path.exists():
                    raise ManifestError(f"Pinned manifest not found at {current_snap.manifest_path}")
                try:
                    installed_manifest = verify_raw_sources(
                        raw_dir=stage_raw,
                        manifest_path=current_snap.manifest_path,
                        _already_resolved=True,
                    )
                except ManifestError as exc:
                    raise ManifestError(
                        f"Live API snapshot differs from active pinned manifest at {current_snap.manifest_path} ({exc}). "
                        "Active snapshot left untouched; re-run with --write-manifest to explicitly re-pin a new snapshot."
                    ) from exc

                # If the verified snapshot is already installed and passes verification, treat matching default refresh as a safe no-op
                # (also reconciling any stale canonical mirrors or missing compatibility raw symlink from that verified active generation).
                installed_valid = False
                if current_snap.raw_dir.exists():
                    try:
                        verify_raw_sources(
                            raw_dir=current_snap.raw_dir,
                            manifest_path=current_snap.manifest_path,
                            _already_resolved=True,
                        )
                        installed_valid = True
                    except ManifestError:
                        # Installed raw files are missing or corrupted; fall through to restore verified files matching pin
                        installed_valid = False
                if installed_valid:
                    if is_canonical and current_snap.generation_id is not None and current_snap.snapshots_dir is not None:
                        _sync_canonical_mirrors_from_gen_locked(
                            gen_dir=current_snap.manifest_path.parent,
                            raw_abs=raw_abs,
                            manifest_abs=manifest_abs,
                            prov_abs=prov_abs,
                            snapshots_dir=current_snap.snapshots_dir,
                            sync_manifest_and_prov=True,
                            verified_manifest=installed_manifest,
                        )
                    elif not is_canonical and current_snap.generation_id is not None and not raw_abs.exists():
                        assert expected_custom_store is not None
                        custom_current = expected_custom_store / CURRENT_LINK_NAME
                        _atomic_symlink_replace(
                            os.path.relpath(custom_current / "raw", raw_abs.parent),
                            raw_abs,
                        )
                    return installed_manifest

                # Restore missing/damaged raw files matching the verified pin
                shutil.copy2(current_snap.manifest_path, stage_manifest)
                expected_installed_prov = render_provenance_markdown(installed_manifest).encode("utf-8")
                if current_snap.provenance_path.is_file() and current_snap.provenance_path.read_bytes() == expected_installed_prov:
                    shutil.copy2(current_snap.provenance_path, stage_prov)
                else:
                    stage_prov.write_bytes(expected_installed_prov)
                if is_canonical:
                    _publish_canonical_generation_locked(
                        stage_raw=stage_raw,
                        stage_manifest=stage_manifest,
                        stage_prov=stage_prov,
                        raw_abs=raw_abs,
                        manifest_abs=manifest_abs,
                        prov_abs=prov_abs,
                        write_manifest=False,
                        on_promote_step=on_promote_step,
                    )
                else:
                    _publish_explicit_paths_locked(
                        stage_raw=stage_raw,
                        stage_manifest=stage_manifest,
                        stage_prov=stage_prov,
                        raw_abs=raw_abs,
                        manifest_abs=manifest_abs,
                        prov_abs=prov_abs,
                        write_manifest=False,
                        custom_store=expected_custom_store,
                        on_promote_step=on_promote_step,
                    )
                return installed_manifest

            # Explicit re-pin mode (--write-manifest): activate atomically under writer lock
            if is_canonical:
                _publish_canonical_generation_locked(
                    stage_raw=stage_raw,
                    stage_manifest=stage_manifest,
                    stage_prov=stage_prov,
                    raw_abs=raw_abs,
                    manifest_abs=manifest_abs,
                    prov_abs=prov_abs,
                    write_manifest=True,
                    on_promote_step=on_promote_step,
                )
            else:
                _publish_explicit_paths_locked(
                    stage_raw=stage_raw,
                    stage_manifest=stage_manifest,
                    stage_prov=stage_prov,
                    raw_abs=raw_abs,
                    manifest_abs=manifest_abs,
                    prov_abs=prov_abs,
                    write_manifest=True,
                    custom_store=expected_custom_store,
                    on_promote_step=on_promote_step,
                )
            return candidate_manifest


def _verify_pinned_snapshot(pin: PinnedSnapshot) -> dict[str, Any]:
    """Verify manifest structure, per-file digests/sizes, row schemas, DAIMS parity, and cross-extract ID uniqueness via one pinned FD handle."""
    resolved_manifest = pin.snapshot.manifest_path
    if pin.manifest_bytes is None:
        raise ManifestError(f"Manifest not found: {resolved_manifest}")
    try:
        manifest = _json_loads_strict(pin.manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"Manifest JSON invalid: {exc}") from exc
    validate_manifest_structure(manifest)

    daims_by_slug = {
        r["institution_slug"]: r for r in manifest["daims_award_type_comparison"]["by_institution"]
    }
    seen_nih_appl_ids_global: dict[int, str] = {}
    seen_usa_keys_global: dict[str, str] = {}

    for entry in manifest["sources"]:
        rel = entry["relative_path"]
        inst = INSTITUTIONS_BY_SLUG[entry["institution_slug"]]
        is_nih = entry["system"] == "NIH RePORTER API v2"
        seen_nih_appl_ids: set[int] = set()
        seen_usa_keys: set[str] = set()
        observed_legacy_n = 0
        observed_daims_n = 0
        row_count = 0
        with pin.open_raw_binary(rel) as bfh:
            raw_data = bfh.read()

        actual_bytes = len(raw_data)
        if actual_bytes != entry["byte_size"]:
            raise ManifestError(
                f"Byte-size mismatch for {entry['source_id']}: expected {entry['byte_size']}, got {actual_bytes}"
            )
        actual_sha = sha256_bytes(raw_data)
        if actual_sha != entry["sha256"]:
            raise ManifestError(
                f"SHA-256 mismatch for {entry['source_id']}: expected {entry['sha256']}, got {actual_sha}"
            )

        try:
            decoded_text = raw_data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError(f"Invalid UTF-8 in {entry['source_id']}: {exc}") from exc

        for line_num, line in enumerate(decoded_text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                obj = _json_loads_strict(line)
            except json.JSONDecodeError as exc:
                raise ManifestError(
                    f"Malformed JSONL line {line_num} in {entry['source_id']}: {exc}"
                ) from exc
            if not isinstance(obj, dict):
                raise ManifestError(f"Non-object JSONL line {line_num} in {entry['source_id']}")
            if is_nih:
                appl_id = _validate_nih_row(obj, slug=inst.slug, seen_appl_ids=seen_nih_appl_ids)
                prev_src = seen_nih_appl_ids_global.get(appl_id)
                if prev_src is not None:
                    raise ManifestError(
                        f"Cross-extract NIH appl_id collision: {appl_id} appears in both {prev_src} and {entry['source_id']}"
                    )
                seen_nih_appl_ids_global[appl_id] = entry["source_id"]
            else:
                key, award_type = _validate_usaspending_row(obj, inst=inst)
                if key in seen_usa_keys:
                    raise ManifestError(f"Duplicate USASpending award key {key} in {entry['source_id']}")
                prev_src = seen_usa_keys_global.get(key)
                if prev_src is not None:
                    raise ManifestError(
                        f"Cross-extract USASpending generated_internal_id collision: {key} appears in both {prev_src} and {entry['source_id']}"
                    )
                seen_usa_keys.add(key)
                seen_usa_keys_global[key] = entry["source_id"]
                if award_type in USASPENDING_DAIMS_AWARD_TYPES:
                    observed_daims_n += 1
                elif award_type in USASPENDING_LEGACY_AWARD_TYPES:
                    observed_legacy_n += 1
            row_count += 1

        if row_count != entry["row_count"]:
            raise ManifestError(
                f"Row-count mismatch for {entry['source_id']}: expected {entry['row_count']}, got {row_count}"
            )
        if not is_nih:
            d_rec = daims_by_slug[inst.slug]
            if observed_legacy_n != d_rec["legacy_02_05_awards"] or observed_daims_n != d_rec["daims_f001_f002_awards"]:
                raise ManifestError(
                    f"DAIMS metadata disagrees with pinned Award Type distribution for {inst.slug}: "
                    f"manifest=(legacy={d_rec['legacy_02_05_awards']}, daims={d_rec['daims_f001_f002_awards']}) "
                    f"vs pinned_rows=(legacy={observed_legacy_n}, daims={observed_daims_n})"
                )

    return manifest


def verify_raw_sources(
    raw_dir: Path = DEFAULT_RAW_DIR,
    manifest_path: Path = DEFAULT_MANIFEST,
    *,
    on_resolved_snapshot: Callable[[ResolvedSnapshot], None] | None = None,
    on_after_raw_fd_open: Callable[[ResolvedSnapshot], None] | None = None,
    _already_resolved: bool = False,
    _pinned_snapshot: PinnedSnapshot | None = None,
) -> dict[str, Any]:
    if _pinned_snapshot is not None:
        if on_resolved_snapshot is not None:
            on_resolved_snapshot(_pinned_snapshot.snapshot)
        return _verify_pinned_snapshot(_pinned_snapshot)

    with open_pinned_snapshot(
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        _already_resolved=_already_resolved,
        on_after_raw_fd_open=on_after_raw_fd_open,
    ) as pin:
        if on_resolved_snapshot is not None:
            on_resolved_snapshot(pin.snapshot)
        return _verify_pinned_snapshot(pin)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hydrate, verify, or recover canonical mirrors for pinned federal grant sources.")
    parser.add_argument("command", choices=["hydrate", "verify", "recover-mirrors"])
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--write-manifest", action="store_true")
    args = parser.parse_args()
    if args.command == "hydrate":
        hydrate_all(raw_dir=args.raw_dir, manifest_path=args.manifest, write_manifest=args.write_manifest)
    elif args.command == "recover-mirrors":
        m = recover_canonical_mirrors(raw_dir=args.raw_dir, manifest_path=args.manifest)
        snap = resolve_active_snapshot(raw_dir=args.raw_dir, manifest_path=args.manifest)
        print(
            f"Recovered canonical mirrors ({args.manifest} & {_custom_provenance_path(_norm_abs_path(args.manifest))}) "
            f"from verified generation {snap.generation_id} ({len(m['sources'])} sources)."
        )
    else:
        with open_pinned_snapshot(raw_dir=args.raw_dir, manifest_path=args.manifest) as pin:
            m = _verify_pinned_snapshot(pin)
            gen_note = f" (generation {pin.snapshot.generation_id})" if pin.snapshot.generation_id else ""
            print(f"Verified {len(m['sources'])} pinned federal grant sources in {pin.snapshot.raw_dir}{gen_note}.")


if __name__ == "__main__":
    main()
