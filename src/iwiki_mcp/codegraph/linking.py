"""Resolve human-authored Wiki selectors into derived code-graph links."""
from __future__ import annotations

import ctypes
from dataclasses import asdict, dataclass, field
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import sys
from typing import Callable, Iterator, Mapping, Protocol, Sequence

from filelock import Timeout

from iwiki_mcp.engine import frontmatter
from iwiki_mcp.engine.okf_artifacts import RESERVED_OKF

from .canonical import canonical_sha256
from .models import ParsedFile


_SELECTOR_KEYS = frozenset({"symbols", "files", "source_globs"})
_SPECIFICITY = {"source_glob": 0, "file": 1, "symbol": 2}
_MAX_SELECTORS = 256
_MAX_SELECTOR_BYTES = 4096
_MAX_SELECTOR_SEGMENTS = 256
_MAX_WIKI_PAGES = 10_000
_MAX_WIKI_ENTRIES = 10_000
_MAX_SELECTOR_YAML_OVERHEAD = len("    - qualified_name: ".encode("utf-8"))
_MAX_FRONTMATTER_BYTES = (
    _MAX_SELECTORS * (
        6 * _MAX_SELECTOR_BYTES + _MAX_SELECTOR_YAML_OVERHEAD
    )
    + 4096
)
_MAX_WIKI_PAGE_BYTES = _MAX_FRONTMATTER_BYTES + 1_000_000
_MAX_CAPTURE_BYTES = 64_000_000
_HAS_SAFE_DESCRIPTOR_TRAVERSAL = (
    os.open in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and bool(getattr(os, "O_NOFOLLOW", 0))
)


@dataclass(frozen=True)
class MarkdownPageSnapshot:
    """One immutable target Markdown page used for link derivation."""

    slug: str
    markdown: str


@dataclass(frozen=True)
class MarkdownDomainSnapshot:
    """One coherent target Markdown state with its canonical revision."""

    change_token: str | int
    revision: str
    pages: tuple["MarkdownPageSnapshot", ...]


class MarkdownSnapshotProvider(Protocol):
    """Target-owned source of immutable Markdown snapshots."""

    def markdown_snapshot(self, domain: str) -> MarkdownDomainSnapshot: ...


def markdown_revision(pages: Sequence[MarkdownPageSnapshot]) -> str:
    """Hash slug-ordered page digests into one canonical Markdown revision."""
    payload = [
        [page.slug, hashlib.sha256(page.markdown.encode("utf-8")).hexdigest()]
        for page in sorted(pages, key=lambda item: item.slug)
    ]
    return canonical_sha256(payload, prefix=True)


def links_stale(
    stored_revision: str | None,
    current_revision: Callable[[], str],
    *,
    stored_generation: int | None = None,
    current_generation: int | None = None,
) -> bool:
    """Report whether derived Wiki links no longer match the Markdown.

    The one predicate every storage answers `wiki_links_stale` with. Content
    decides: a snapshot whose stored revision still describes the current
    Markdown carries current links, whatever happened in between.

    The change-token counter advances on every page mutation, so equal
    generations imply equal content. A caller that has both counters passes
    them and skips the hash entirely; `current_revision` is called only when
    the counters already disagree, or when the storage keeps no counter.
    """
    if (
        stored_generation is not None
        and current_generation is not None
        and stored_generation == current_generation
    ):
        return False
    return stored_revision != current_revision()


class SelectorError(ValueError):
    """Raised when authored ``code`` frontmatter is outside MVP grammar."""


class SelectorSnapshotChanged(SelectorError):
    """Raised when Wiki page bytes drift during one graph rebuild."""


def selector_capture_budget(max_file_bytes: int, max_total_files: int) -> int:
    """Derive aggregate work while allowing one maximum legal selector page."""
    configured = max_file_bytes * max_total_files
    return min(
        _MAX_CAPTURE_BYTES,
        max(_MAX_WIKI_PAGE_BYTES, configured),
    )


class _SelectorWatch:
    """One bounded Linux event queue covering the pinned Wiki directory tree."""

    _EVENT_MASK = (
        0x00000002  # IN_MODIFY
        | 0x00000004  # IN_ATTRIB
        | 0x00000008  # IN_CLOSE_WRITE
        | 0x00000040  # IN_MOVED_FROM
        | 0x00000080  # IN_MOVED_TO
        | 0x00000100  # IN_CREATE
        | 0x00000200  # IN_DELETE
        | 0x00000400  # IN_DELETE_SELF
        | 0x00000800  # IN_MOVE_SELF
        | 0x00004000  # IN_Q_OVERFLOW
    )

    def __init__(self, descriptor: int, add_watch) -> None:
        self._descriptor = descriptor
        self._add_watch = add_watch

    @classmethod
    def create(cls) -> "_SelectorWatch":
        if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
            raise SelectorError("safe Wiki selector watch is unavailable")
        try:
            library = ctypes.CDLL(None, use_errno=True)
            initialize = library.inotify_init1
            add_watch = library.inotify_add_watch
        except (AttributeError, OSError) as exc:
            raise SelectorError("safe Wiki selector watch is unavailable") from exc
        initialize.argtypes = [ctypes.c_int]
        initialize.restype = ctypes.c_int
        add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        add_watch.restype = ctypes.c_int
        descriptor = initialize(os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        if descriptor < 0:
            raise SelectorError("safe Wiki selector watch is unavailable")
        return cls(descriptor, add_watch)

    def add_directory(self, descriptor: int) -> None:
        if self._descriptor < 0:
            raise SelectorSnapshotChanged("Wiki selector watch is invalid")
        target = f"/proc/self/fd/{descriptor}".encode("ascii")
        if self._add_watch(self._descriptor, target, self._EVENT_MASK) < 0:
            raise SelectorError("Wiki selector watch budget exceeded")

    def changed(self) -> bool:
        if self._descriptor < 0:
            raise SelectorSnapshotChanged("Wiki selector watch is invalid")
        try:
            return bool(os.read(self._descriptor, 65_536))
        except BlockingIOError:
            return False
        except OSError as exc:
            raise SelectorSnapshotChanged("Wiki selector watch failed") from exc

    def close(self) -> None:
        if self._descriptor >= 0:
            descriptor, self._descriptor = self._descriptor, -1
            os.close(descriptor)

    def __del__(self) -> None:
        try:
            self.close()
        except OSError:
            pass


def _selector_text(value: object, label: str) -> str:
    if type(value) is not str or not value:
        raise SelectorError(f"{label} selector must be a non-empty string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SelectorError(f"invalid {label} selector") from exc
    if len(encoded) > _MAX_SELECTOR_BYTES or "\0" in value:
        raise SelectorError(f"invalid {label} selector")
    return value


def _relative_selector(value: object, label: str, *, glob: bool = False) -> str:
    text = _selector_text(value, label)
    posix = PurePosixPath(text)
    windows = PureWindowsPath(text)
    if (
        text != text.strip()
        or "\\" in text
        or posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or not posix.parts
        or len(posix.parts) > _MAX_SELECTOR_SEGMENTS
        or posix.as_posix() != text
        or any(part in {"", ".", ".."} for part in posix.parts)
    ):
        raise SelectorError(f"unsafe {label} selector")
    if not glob and any(character in text for character in "*?["):
        raise SelectorError(f"invalid {label} selector")
    return posix.as_posix()


def validate_code_mapping(value: object) -> dict[str, list[object]]:
    """Validate exactly the approved selector grammar without mutating it."""
    if not isinstance(value, Mapping):
        raise SelectorError("code frontmatter must be a mapping")
    if set(value) - _SELECTOR_KEYS:
        raise SelectorError("unsupported code selector key")
    total = 0
    validated: dict[str, list[object]] = {}
    for key in ("symbols", "files", "source_globs"):
        items = value.get(key, [])
        if type(items) is not list:
            raise SelectorError(f"code.{key} must be a list")
        total += len(items)
        if total > _MAX_SELECTORS:
            raise SelectorError("too many code selectors")
        if key == "symbols":
            normalized: list[object] = []
            for item in items:
                if not isinstance(item, Mapping) or set(item) != {"qualified_name"}:
                    raise SelectorError(
                        "symbol selectors require only qualified_name"
                    )
                _selector_text(item["qualified_name"], "symbol")
                normalized.append(item)
            validated[key] = normalized
        elif key == "files":
            for item in items:
                _relative_selector(item, "file")
            validated[key] = list(items)
        else:
            for item in items:
                _relative_selector(item, "source_glob", glob=True)
            validated[key] = list(items)
    return validated


def _snapshot_rows(
    snapshot: Mapping[str, Sequence[Mapping[str, object]]], key: str
) -> tuple[Mapping[str, object], ...]:
    rows = snapshot.get(key, ())
    if not isinstance(rows, Sequence):
        raise SelectorError("invalid code graph snapshot")
    return tuple(rows)


def _link_id(
    domain: str,
    page_id: str,
    selector_kind: str,
    target_id: str,
    source: str,
) -> str:
    digest = hashlib.sha256("\0".join((
        domain, page_id, selector_kind, target_id, source,
    )).encode("utf-8")).hexdigest()
    return f"wiki:link:{digest}"


def _glob_matches(path: str, pattern: str) -> bool:
    """Match POSIX path segments; only a complete ``**`` crosses slashes."""
    path_parts = tuple(PurePosixPath(path).parts)
    pattern_parts = tuple(PurePosixPath(pattern).parts)
    memo: dict[tuple[int, int], bool] = {}

    def matches(path_index: int, pattern_index: int) -> bool:
        key = (path_index, pattern_index)
        if key in memo:
            return memo[key]
        if pattern_index == len(pattern_parts):
            result = path_index == len(path_parts)
        elif pattern_parts[pattern_index] == "**":
            result = matches(path_index, pattern_index + 1) or (
                path_index < len(path_parts)
                and matches(path_index + 1, pattern_index)
            )
        else:
            result = (
                path_index < len(path_parts)
                and fnmatch.fnmatchcase(
                    path_parts[path_index], pattern_parts[pattern_index]
                )
                and matches(path_index + 1, pattern_index + 1)
            )
        memo[key] = result
        return result

    return matches(0, 0)


def _code_mapping(markdown: str | Mapping[str, object]) -> object | None:
    if isinstance(markdown, str):
        try:
            meta, _body = frontmatter.split(markdown, strict_selectors=True)
        except frontmatter.FrontmatterError as exc:
            raise SelectorError(str(exc)) from exc
    elif isinstance(markdown, Mapping):
        meta = markdown
    else:
        raise SelectorError("Wiki page must be Markdown or frontmatter mapping")
    return meta.get("code")


@dataclass(frozen=True)
class SnapshotSelectorIndex:
    """Pre-indexed snapshot files and symbols for repeated selector resolution."""

    files_by_path: Mapping[str, Mapping[str, object]]
    sorted_files: tuple[tuple[str, Mapping[str, object]], ...]
    symbols_by_name: Mapping[str, tuple[Mapping[str, object], ...]]


def index_selector_snapshot(
    snapshot: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    check_control: Callable[[], None] | None = None,
) -> SnapshotSelectorIndex:
    """Index files and symbols once so multi-page derivation stays linear."""
    work = 0

    def checkpoint() -> None:
        nonlocal work
        work += 1
        if check_control is not None and (work == 1 or work % 32 == 0):
            check_control()

    checkpoint()
    files = _snapshot_rows(snapshot, "files")
    symbols = _snapshot_rows(snapshot, "symbols")
    files_by_path: dict[str, Mapping[str, object]] = {}
    for row in files:
        checkpoint()
        if isinstance(row, Mapping) and "path" in row and "file_id" in row:
            files_by_path[str(row["path"])] = row
    raw_symbols_by_name: dict[str, list[Mapping[str, object]]] = {}
    for row in symbols:
        checkpoint()
        if (
            not isinstance(row, Mapping)
            or "qualified_name" not in row
            or "symbol_id" not in row
        ):
            continue
        raw_symbols_by_name.setdefault(str(row["qualified_name"]), []).append(row)
    symbols_by_name = {
        name: tuple(
            sorted(candidates, key=lambda candidate: str(candidate["symbol_id"]))
        )
        for name, candidates in raw_symbols_by_name.items()
    }
    return SnapshotSelectorIndex(
        files_by_path=files_by_path,
        sorted_files=tuple(sorted(files_by_path.items())),
        symbols_by_name=symbols_by_name,
    )


def binding_selector_mapping(
    selector_kind: str, selector: str
) -> dict[str, object]:
    """Map one validated specification binding to the shared selector grammar."""
    if selector_kind == "symbol":
        return {"symbols": [{"qualified_name": selector}]}
    if selector_kind == "file":
        return {"files": [selector]}
    if selector_kind == "source_glob":
        return {"source_globs": [selector]}
    raise SelectorError("invalid specification selector kind")


def resolve_selectors(
    markdown: str | Mapping[str, object],
    snapshot: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    domain: str = "",
    page_id: str = "",
    check_control: Callable[[], None] | None = None,
    snapshot_index: SnapshotSelectorIndex | None = None,
) -> tuple[dict[str, object], ...]:
    """Resolve one page against one coherent schema-v2 snapshot."""
    code = _code_mapping(markdown)
    if code is None:
        return ()
    selectors = validate_code_mapping(code)
    work = 0

    def checkpoint() -> None:
        nonlocal work
        work += 1
        if check_control is not None and (work == 1 or work % 32 == 0):
            check_control()

    checkpoint()
    indexed = (
        snapshot_index
        if snapshot_index is not None
        else index_selector_snapshot(snapshot, check_control=check_control)
    )
    files_by_path = indexed.files_by_path
    symbols_by_name = indexed.symbols_by_name

    selected: dict[tuple[str, str], dict[str, object]] = {}

    def admit(
        selector_kind: str,
        source: str,
        *,
        symbol_id: str | None = None,
        file_id: str | None = None,
    ) -> None:
        target_type, target_id = (
            ("symbol", symbol_id) if symbol_id is not None else ("file", file_id)
        )
        assert target_id is not None
        key = (target_type, target_id)
        candidate = {
            "link_id": _link_id(
                domain, page_id, selector_kind, target_id, source
            ),
            "domain": domain,
            "page_id": page_id,
            "symbol_id": symbol_id,
            "file_id": file_id,
            "selector_kind": selector_kind,
            "relation_type": "DOCUMENTED_BY",
            "confidence": 1.0,
            "source": source,
        }
        current = selected.get(key)
        if current is None or (
            _SPECIFICITY[selector_kind], source
        ) > (
            _SPECIFICITY[str(current["selector_kind"])],
            str(current["source"]),
        ):
            selected[key] = candidate

    symbol_names = sorted({
        str(item["qualified_name"])
        for item in selectors["symbols"]
        if isinstance(item, Mapping)
    })
    file_paths = sorted({
        _relative_selector(item, "file") for item in selectors["files"]
    })
    source_globs = sorted({
        _relative_selector(item, "source_glob", glob=True)
        for item in selectors["source_globs"]
    })

    for qualified_name in symbol_names:
        checkpoint()
        for row in symbols_by_name.get(qualified_name, ()):
            checkpoint()
            admit(
                "symbol", qualified_name, symbol_id=str(row["symbol_id"])
            )
    for path in file_paths:
        checkpoint()
        row = files_by_path.get(path)
        if row is not None:
            admit("file", path, file_id=str(row["file_id"]))
    for pattern in source_globs:
        checkpoint()
        for path, row in indexed.sorted_files:
            checkpoint()
            if _glob_matches(path, pattern):
                admit("source_glob", pattern, file_id=str(row["file_id"]))

    if check_control is not None:
        check_control()

    return tuple(sorted(selected.values(), key=lambda row: str(row["link_id"])))


def _code_lint_report(
    *,
    available: bool,
    state: str,
    revision: object = None,
    findings: Sequence[Mapping[str, object]] = (),
    hint: str | None = None,
) -> dict[str, object]:
    return {
        "available": available,
        "state": state,
        "revision": revision if isinstance(revision, str) else None,
        "findings": [dict(item) for item in findings],
        "hint": hint,
    }


def _lint_unavailable(status: Mapping[str, object]) -> dict[str, object]:
    warnings = status.get("warnings")
    if (
        isinstance(warnings, Sequence)
        and "code_graph_incompatible" in warnings
    ):
        state = "incompatible"
    elif status.get("code") == "not_configured":
        state = "disabled" if status.get("enabled") is False else "missing"
    else:
        raw_state = status.get("state")
        state = raw_state if raw_state in {
            "missing", "dirty", "rebuilding", "failed", "incompatible"
        } else "failed"
    hint = "enable code_graph" if state == "disabled" else "run wiki_code_index"
    if state == "failed" and not status.get("state"):
        hint = "inspect wiki_code_status and retry"
    return _code_lint_report(
        available=False,
        state=state,
        revision=status.get("revision"),
        hint=hint,
    )


def _lint_pages(wiki_dir: str, domain: str) -> Iterator[tuple[str, str, object]]:
    root = Path(wiki_dir)
    resolver = WikiSelectorResolver(root.parent)
    watch = _SelectorWatch.create()
    descriptors = resolver._page_descriptors(
        domain,
        watch_directory=watch.add_directory,
        watch_file=watch.add_directory,
    )
    try:
        for relative, descriptor, parent_fd, name, opened_identity in descriptors:
            try:
                before = os.fstat(descriptor)
                chunks = []
                consumed = 0
                while True:
                    chunk = os.read(descriptor, 65_536)
                    if not chunk:
                        break
                    consumed += len(chunk)
                    if consumed > _MAX_WIKI_PAGE_BYTES:
                        raise SelectorError("Wiki page byte budget exceeded")
                    chunks.append(chunk)
                after = os.fstat(descriptor)
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)

                def identity(value):
                    return (
                        value.st_dev,
                        value.st_ino,
                        value.st_size,
                        value.st_mtime_ns,
                    )
                if (
                    identity(before) != identity(after)
                    or (current.st_dev, current.st_ino) != opened_identity
                    or identity(after) != identity(current)
                ):
                    raise SelectorSnapshotChanged(
                        "Wiki page changed during code lint"
                    )
                markdown = b"".join(chunks).decode("utf-8")
                try:
                    meta, _body = frontmatter.split(
                        markdown, strict_selectors=True
                    )
                    code = meta.get("code")
                except frontmatter.FrontmatterError:
                    code = {"invalid": True}
                if code is not None:
                    yield f"{domain}/{relative[:-3]}", relative, code
            finally:
                os.close(descriptor)
                os.close(parent_fd)
        if watch.changed():
            raise SelectorSnapshotChanged(
                "Wiki selector snapshot changed during code lint"
            )
    finally:
        try:
            descriptors.close()
        finally:
            watch.close()


def _selector_policy(project_dir: str, config):
    from .discovery import build_ignore_spec

    return build_ignore_spec(project_dir, config)


def _secret_selector(value: str) -> bool:
    from .discovery import _is_secret_like

    for part in PurePosixPath(value).parts:
        literal = part.strip("*?[]!")
        if literal and _is_secret_like(literal):
            return True
    return False


def _built_in_ignored(value: str) -> bool:
    from .discovery import _EXCLUDED_DIRECTORIES

    return any(
        part.casefold() in _EXCLUDED_DIRECTORIES
        for part in PurePosixPath(value).parts[:-1]
    )


def _ignored_selector(value: str, config, ignore_spec) -> bool:
    from .discovery import _TEST_DIRECTORIES

    parts = tuple(part.casefold() for part in PurePosixPath(value).parts)
    return (
        _built_in_ignored(value)
        or ignore_spec.match_file(value)
        or (
            not config.include_tests
            and any(part in _TEST_DIRECTORIES for part in parts)
        )
    )


def _glob_has_ignored_match(
    project_dir: str, pattern: str, config, ignore_spec
) -> bool:
    """Bounded descriptor traversal of excluded path names, never contents."""
    from .discovery import (
        _EXCLUDED_DIRECTORIES,
        _open_directory,
        _open_root_directory,
    )

    root = Path(project_dir).resolve(strict=True)
    root_descriptor = _open_root_directory(root)
    frames: list[tuple[int, str, int]] = [(root_descriptor, "", 0)]
    scanned_entries = 0
    scanned_directories = 1
    try:
        while frames:
            descriptor, parent, depth = frames.pop()
            try:
                with os.scandir(descriptor) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
                for entry in entries:
                    scanned_entries += 1
                    if scanned_entries > 100_000:
                        return False
                    relative = f"{parent}/{entry.name}" if parent else entry.name
                    status = os.stat(
                        entry.name,
                        dir_fd=descriptor,
                        follow_symlinks=False,
                    )
                    if stat.S_ISLNK(status.st_mode):
                        continue
                    if stat.S_ISDIR(status.st_mode):
                        if (
                            depth >= 256
                            or scanned_directories >= 10_000
                            or entry.name.casefold() in _EXCLUDED_DIRECTORIES
                        ):
                            continue
                        try:
                            child = _open_directory(
                                descriptor, entry.name, status
                            )
                        except Exception:
                            continue
                        scanned_directories += 1
                        frames.append((child, relative, depth + 1))
                        continue
                    if (
                        stat.S_ISREG(status.st_mode)
                        and PurePosixPath(entry.name).suffix.casefold() == ".py"
                        and _glob_matches(relative, pattern)
                        and _ignored_selector(relative, config, ignore_spec)
                    ):
                        return True
            finally:
                os.close(descriptor)
        return False
    finally:
        for descriptor, _parent, _depth in frames:
            os.close(descriptor)


def _path_state(project_dir: str, relative: str) -> str:
    root = Path(project_dir).resolve(strict=True)
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        try:
            status = current.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unsafe"
        if stat.S_ISLNK(status.st_mode):
            return "unsafe"
    return "file" if current.is_file() else "missing"


def _finding(
    finding_type: str,
    page_id: str,
    selector_kind: str | None = None,
    selector: str | None = None,
    **details: object,
) -> dict[str, object]:
    item: dict[str, object] = {"type": finding_type, "page_id": page_id}
    if selector_kind is not None:
        item["selector_kind"] = selector_kind
    if selector is not None:
        item["selector"] = selector
    item.update(details)
    return item


def _valid_lint_selectors(
    code: object,
    *,
    page_id: str,
    project_dir: str,
    files_by_path: Mapping[str, Mapping[str, object]],
    symbols_by_name: Mapping[str, Sequence[Mapping[str, object]]],
    ignore_spec,
    config,
) -> tuple[dict[str, list[object]], list[dict[str, object]]]:
    valid: dict[str, list[object]] = {
        "symbols": [], "files": [], "source_globs": [],
    }
    findings: list[dict[str, object]] = []
    if not isinstance(code, Mapping):
        return valid, [_finding("unsafe_selector", page_id)]
    if set(code) - _SELECTOR_KEYS:
        findings.append(_finding("unsafe_selector", page_id))

    selector_count = sum(
        len(items) for key in _SELECTOR_KEYS
        if type(items := code.get(key, [])) is list
    )
    if selector_count > _MAX_SELECTORS:
        return valid, [*findings, _finding("unsafe_selector", page_id)]

    symbols = code.get("symbols", [])
    if type(symbols) is not list:
        findings.append(_finding("unsafe_selector", page_id, "symbol"))
        symbols = []
    for item in symbols:
        try:
            if not isinstance(item, Mapping) or set(item) != {"qualified_name"}:
                raise SelectorError("invalid symbol selector")
            name = _selector_text(item["qualified_name"], "symbol")
        except SelectorError:
            findings.append(_finding("unsafe_selector", page_id, "symbol"))
            continue
        matches = tuple(symbols_by_name.get(name, ()))
        if not matches:
            findings.append(_finding(
                "unknown_symbol", page_id, "symbol", name
            ))
        elif len(matches) > 1:
            findings.append(_finding(
                "ambiguous_symbol", page_id, "symbol", name,
                matches=len(matches),
            ))
        valid["symbols"].append({"qualified_name": name})

    files = code.get("files", [])
    if type(files) is not list:
        findings.append(_finding("unsafe_selector", page_id, "file"))
        files = []
    for item in files:
        try:
            path = _relative_selector(item, "file")
        except SelectorError:
            findings.append(_finding(
                "unsafe_selector", page_id, "file",
                item if isinstance(item, str) else None,
            ))
            continue
        if _secret_selector(path):
            findings.append(_finding(
                "secret_selector", page_id, "file", path
            ))
            continue
        if _ignored_selector(path, config, ignore_spec):
            findings.append(_finding(
                "ignored_selector", page_id, "file", path
            ))
            continue
        path_state = _path_state(project_dir, path)
        if path_state == "unsafe":
            findings.append(_finding(
                "unsafe_selector", page_id, "file", path
            ))
            continue
        if path not in files_by_path:
            findings.append(_finding(
                "missing_file", page_id, "file", path
            ))
        valid["files"].append(path)

    globs = code.get("source_globs", [])
    if type(globs) is not list:
        findings.append(_finding("unsafe_selector", page_id, "source_glob"))
        globs = []
    for item in globs:
        try:
            pattern = _relative_selector(item, "source_glob", glob=True)
        except SelectorError:
            findings.append(_finding(
                "unsafe_selector", page_id, "source_glob",
                item if isinstance(item, str) else None,
            ))
            continue
        if _secret_selector(pattern):
            findings.append(_finding(
                "secret_selector", page_id, "source_glob", pattern
            ))
            continue
        if _ignored_selector(pattern, config, ignore_spec):
            findings.append(_finding(
                "ignored_selector", page_id, "source_glob", pattern
            ))
            continue
        if not any(_glob_matches(path, pattern) for path in files_by_path):
            finding_type = (
                "ignored_selector"
                if _glob_has_ignored_match(
                    project_dir, pattern, config, ignore_spec
                )
                else "empty_glob"
            )
            findings.append(_finding(
                finding_type, page_id, "source_glob", pattern
            ))
        valid["source_globs"].append(pattern)
    return valid, findings


def _lint_ready_domain(
    wiki_dir: str,
    *,
    domain: str,
    runtime,
    status: Mapping[str, object],
) -> dict[str, object]:
    revision = status.get("revision")
    store = runtime._store
    if store is None or not isinstance(revision, str):
        return _lint_unavailable(status)
    ignore_spec = _selector_policy(runtime.binding.project_dir, runtime.config)
    findings: list[dict[str, object]] = []
    with store.read_lease() as connection:
        repository = store.repository_state(connection, domain)
        if repository != ("ready", revision):
            return _code_lint_report(
                available=False,
                state="dirty",
                revision=revision,
                hint="run wiki_code_index",
            )
        files = tuple(
            dict(zip(("file_id", "path"), row))
            for row in connection.execute(
                "SELECT file_id, path FROM files WHERE repository_id = ?",
                (domain,),
            )
        )
        symbols = tuple(
            dict(zip(("symbol_id", "qualified_name"), row))
            for row in connection.execute(
                "SELECT symbol_id, qualified_name FROM symbols "
                "WHERE file_id IN (SELECT file_id FROM files "
                "WHERE repository_id = ?)",
                (domain,),
            )
        )
        actual_by_page: dict[str, set[tuple[object, ...]]] = {}
        for row in connection.execute(
            "SELECT page_id, symbol_id, file_id, selector_kind, source "
            "FROM wiki_code_links WHERE domain = ?",
            (domain,),
        ):
            actual_by_page.setdefault(str(row[0]), set()).add(tuple(row[1:]))

        files_by_path = {str(row["path"]): row for row in files}
        symbols_by_name: dict[str, list[Mapping[str, object]]] = {}
        for row in symbols:
            symbols_by_name.setdefault(str(row["qualified_name"]), []).append(row)
        snapshot_rows = {"files": files, "symbols": symbols}
        snapshot_index = index_selector_snapshot(snapshot_rows)
        observed_pages: set[str] = set()
        for page_id, _relative, code in _lint_pages(wiki_dir, domain):
            observed_pages.add(page_id)
            valid, page_findings = _valid_lint_selectors(
                code,
                page_id=page_id,
                project_dir=runtime.binding.project_dir,
                files_by_path=files_by_path,
                symbols_by_name=symbols_by_name,
                ignore_spec=ignore_spec,
                config=runtime.config,
            )
            findings.extend(page_findings)
            expected_links = resolve_selectors(
                {"code": valid},
                snapshot_rows,
                domain=domain,
                page_id=page_id,
                snapshot_index=snapshot_index,
            )
            expected_rows = {
                (
                    row["symbol_id"], row["file_id"],
                    row["selector_kind"], row["source"],
                )
                for row in expected_links
            }
            provenance: dict[tuple[str, str], set[tuple[str, str]]] = {}
            for kind, values in (
                ("file", valid["files"]),
                ("source_glob", valid["source_globs"]),
            ):
                for selector in values:
                    for path, row in files_by_path.items():
                        if (
                            (kind == "file" and path == selector)
                            or (
                                kind == "source_glob"
                                and _glob_matches(path, str(selector))
                            )
                        ):
                            key = ("file", str(row["file_id"]))
                            provenance.setdefault(key, set()).add(
                                (kind, str(selector))
                            )
            for target, selectors in sorted(provenance.items()):
                if len(selectors) > 1:
                    findings.append(_finding(
                        "conflicting_selectors", page_id,
                        selectors=[
                            {"kind": kind, "selector": selector}
                            for kind, selector in sorted(selectors)
                        ],
                        target_type=target[0],
                        target_id=target[1],
                    ))
            if expected_rows != actual_by_page.get(page_id, set()):
                findings.append(_finding("stale_revision", page_id))
        for page_id in sorted(set(actual_by_page) - observed_pages):
            findings.append(_finding("stale_revision", page_id))

    findings.sort(key=lambda item: json.dumps(
        item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ))
    return _code_lint_report(
        available=True,
        state="ready",
        revision=revision,
        findings=findings,
        hint=None,
    )


def _read_only_status(runtime) -> Mapping[str, object]:
    """Mirror status inspection while deliberately omitting recovery writes."""
    if not hasattr(runtime, "_unavailable"):
        return runtime.status()
    unavailable = runtime._unavailable()
    if unavailable is not None:
        return {
            **unavailable,
            "enabled": unavailable.get("code") != "not_configured",
        }
    from .runtime import _metadata, _pending_final_verify

    metadata: dict[str, object] = {}
    status: Mapping[str, object] = {}
    for _attempt in range(4):
        before = dict(_metadata(runtime.paths.metadata))
        status = runtime._read_status(
            persisted_metadata=before,
            normalization_versions=runtime._normalization_versions(),
        )
        after = dict(_metadata(runtime.paths.metadata))
        if before == after:
            metadata = after
            break
    else:
        return {
            "enabled": True,
            "state": "rebuilding",
            "revision": after.get("revision"),
            "fresh": False,
            "hint": "run wiki_code_index",
        }
    if (
        metadata.get("state") in {"rebuilding", "recovering"}
        or _pending_final_verify(metadata)
    ):
        return {
            **status,
            "state": "rebuilding",
            "fresh": False,
            "hint": "run wiki_code_index",
        }
    if metadata.get("state") == "failed":
        return {
            **status,
            "state": "failed",
            "fresh": False,
            "hint": "run wiki_code_index",
        }
    return status


def lint_domain(wiki_dir: str, *, domain: str, runtime) -> dict[str, object]:
    """Lint authored selectors against a ready snapshot without rebuilding."""
    try:
        status = _read_only_status(runtime)
        if not isinstance(status, Mapping):
            raise TypeError("invalid code graph status")
        if status.get("state") != "ready" or status.get("fresh") is False:
            return _lint_unavailable(status)
        result = _lint_ready_domain(
            wiki_dir, domain=domain, runtime=runtime, status=status
        )
        if hasattr(runtime, "paths") and runtime.paths is not None:
            from .runtime import _metadata

            current = dict(_metadata(runtime.paths.metadata))
            if (
                current.get("state") != "ready"
                or current.get("revision") != result.get("revision")
            ):
                return _lint_unavailable({
                    "enabled": True,
                    "state": current.get("state", "failed"),
                    "revision": current.get("revision"),
                })
        return result
    except Exception:
        return _code_lint_report(
            available=False,
            state="failed",
            hint="inspect wiki_code_status and retry",
        )


def _parsed_snapshot(
    parsed_files: tuple[ParsedFile, ...],
) -> dict[str, tuple[dict[str, object], ...]]:
    return {
        "files": tuple(asdict(item.file) for item in parsed_files),
        "symbols": tuple(
            asdict(symbol) for item in parsed_files for symbol in item.symbols
        ),
    }


def _rows_fingerprint(
    rows: Sequence[object],
    check_control: Callable[[], None] | None = None,
) -> str:
    """Hash deterministic JSON rows without one aggregate serialization."""
    digest = hashlib.sha256()
    digest.update(b"[")
    for index, row in enumerate(rows):
        if check_control is not None:
            check_control()
        if index:
            digest.update(b",")
        digest.update(json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8"))
    digest.update(b"]")
    if check_control is not None:
        check_control()
    return digest.hexdigest()


@dataclass(frozen=True)
class WikiPageSnapshot:
    """Compact selector authority plus page-generation evidence."""

    relative: str
    page_id: str
    content_hash: str
    selectors: object | None


@dataclass(frozen=True)
class WikiSelectorSnapshot:
    """Exact Wiki page generation used by fingerprints and derived links."""

    domain: str
    pages: tuple[WikiPageSnapshot, ...]
    fingerprint: str
    generation_fingerprint: str
    max_bytes: int
    _watch: _SelectorWatch | None = field(
        default=None, repr=False, compare=False
    )


class WikiSelectorResolver:
    """Read authored pages and derive links during an explicit full rebuild."""

    def __init__(self, base_dir: str | Path):
        self.base_dir = Path(base_dir)

    def _page_descriptors(
        self,
        domain: str,
        check_control: Callable[[], None] | None = None,
        max_entries: int = _MAX_WIKI_ENTRIES,
        watch_directory: Callable[[int], None] | None = None,
        watch_file: Callable[[int], None] | None = None,
    ) -> Iterator[tuple[str, int, int | None, str, tuple[int, int]]]:
        if PurePosixPath(domain).parts != (domain,) or domain in {".", ".."}:
            raise SelectorError("unsafe Wiki domain")
        if not _HAS_SAFE_DESCRIPTOR_TRAVERSAL:
            raise SelectorError("safe Wiki selector capture is unavailable")
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_flags |= getattr(os, "O_NOFOLLOW", 0)
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        file_flags |= getattr(os, "O_NONBLOCK", 0)
        try:
            base_fd = os.open(self.base_dir, directory_flags)
            domain_fd = os.open(domain, directory_flags, dir_fd=base_fd)
        except OSError as exc:
            try:
                os.close(base_fd)
            except (NameError, OSError):
                pass
            if isinstance(exc, FileNotFoundError):
                raise SelectorError("Wiki domain unavailable") from exc
            raise SelectorError("unsafe Wiki page tree") from exc
        domain_status = os.fstat(domain_fd)
        accepted = 0
        traversed = 0
        watched = 0
        stack: list[tuple[str, int, int, str, tuple[int, int], list, int]] = []
        root_pending = True

        def entries(directory_fd: int) -> list:
            nonlocal traversed
            result = []
            with os.scandir(directory_fd) as iterator:
                for entry in iterator:
                    traversed += 1
                    if check_control is not None:
                        check_control()
                    if traversed > max_entries:
                        raise SelectorError(
                            "Wiki selector traversal budget exceeded"
                        )
                    result.append(entry)
            result.sort(key=lambda item: item.name)
            return result

        def register_watch(
            descriptor: int,
            callback: Callable[[int], None] | None,
        ) -> None:
            nonlocal watched
            if callback is None:
                return
            watched += 1
            if watched > max_entries + 1:
                raise SelectorError("Wiki selector watch budget exceeded")
            callback(descriptor)

        try:
            register_watch(domain_fd, watch_directory)
            stack.append((
                "", domain_fd, base_fd, domain,
                (domain_status.st_dev, domain_status.st_ino),
                entries(domain_fd), 0,
            ))
            root_pending = False
            while stack:
                (
                    prefix, directory_fd, parent_fd, name, opened_identity,
                    directory_entries, index,
                ) = stack[-1]
                if index >= len(directory_entries):
                    verified = os.stat(
                        name, dir_fd=parent_fd, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISDIR(verified.st_mode)
                        or (verified.st_dev, verified.st_ino) != opened_identity
                    ):
                        raise SelectorSnapshotChanged(
                            "Wiki page tree changed during capture"
                        )
                    os.close(directory_fd)
                    os.close(parent_fd)
                    stack.pop()
                    continue
                entry = directory_entries[index]
                stack[-1] = (
                    prefix, directory_fd, parent_fd, name, opened_identity,
                    directory_entries, index + 1,
                )
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_dir(follow_symlinks=False):
                    child_fd = None
                    child_parent_fd = None
                    try:
                        child_fd = os.open(
                            entry.name, directory_flags, dir_fd=directory_fd
                        )
                        child_status = os.fstat(child_fd)
                        child_parent_fd = os.dup(directory_fd)
                        register_watch(child_fd, watch_directory)
                        child_entries = entries(child_fd)
                    except BaseException as exc:
                        try:
                            if child_fd is not None:
                                os.close(child_fd)
                            if child_parent_fd is not None:
                                os.close(child_parent_fd)
                        except OSError:
                            pass
                        if isinstance(exc, OSError):
                            raise SelectorError("unsafe Wiki page tree") from exc
                        raise
                    stack.append((
                        relative, child_fd, child_parent_fd, entry.name,
                        (child_status.st_dev, child_status.st_ino),
                        child_entries, 0,
                    ))
                    continue
                if (
                    not relative.endswith(".md")
                    or relative in RESERVED_OKF
                    or entry.is_symlink()
                ):
                    continue
                descriptor = None
                try:
                    descriptor = os.open(
                        entry.name, file_flags, dir_fd=directory_fd
                    )
                    status = os.fstat(descriptor)
                except OSError as exc:
                    try:
                        if descriptor is not None:
                            os.close(descriptor)
                    except OSError:
                        pass
                    raise SelectorError("unsafe Wiki page") from exc
                if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                    os.close(descriptor)
                    raise SelectorError("unsafe Wiki page")
                if status.st_size > _MAX_WIKI_PAGE_BYTES:
                    os.close(descriptor)
                    raise SelectorError("Wiki page byte budget exceeded")
                if watch_file is not None:
                    try:
                        register_watch(descriptor, watch_file)
                    except BaseException:
                        os.close(descriptor)
                        raise
                accepted += 1
                if accepted > _MAX_WIKI_PAGES:
                    os.close(descriptor)
                    raise SelectorError(
                        "too many Wiki pages for selector resolution"
                    )
                try:
                    page_parent_fd = os.dup(directory_fd)
                except OSError:
                    os.close(descriptor)
                    raise
                yield (
                    relative, descriptor, page_parent_fd, entry.name,
                    (status.st_dev, status.st_ino),
                )
        except Timeout:
            raise
        except OSError as exc:
            raise SelectorError("unsafe Wiki page tree") from exc
        finally:
            if root_pending:
                os.close(domain_fd)
                os.close(base_fd)
            for (
                _prefix, directory_fd, parent_fd, _name, _identity,
                _entries, _index,
            ) in stack:
                os.close(directory_fd)
                os.close(parent_fd)

    @staticmethod
    def _read_page(
        descriptor: int,
        *,
        remaining: int,
        check_control: Callable[[], None] | None,
    ) -> tuple[str, object | None, int]:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise SelectorSnapshotChanged("Wiki page identity changed during capture")
        if remaining <= 0:
            raise SelectorError("Wiki selector capture budget exceeded")
        digest = hashlib.sha256()
        frontmatter_bytes = bytearray()
        consumed = 0
        while True:
            if check_control is not None:
                check_control()
            chunk = os.read(descriptor, min(65_536, remaining - consumed + 1))
            if not chunk:
                break
            consumed += len(chunk)
            if consumed > remaining:
                raise SelectorError("Wiki selector capture budget exceeded")
            digest.update(chunk)
            if len(frontmatter_bytes) < _MAX_WIKI_PAGE_BYTES:
                room = _MAX_WIKI_PAGE_BYTES - len(frontmatter_bytes)
                frontmatter_bytes.extend(chunk[:room])
        after = os.fstat(descriptor)
        if not stat.S_ISREG(after.st_mode) or after.st_nlink != 1:
            raise SelectorSnapshotChanged("Wiki page identity changed during capture")

        def identity(value):
            return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns
        if identity(before) != identity(after):
            raise SelectorSnapshotChanged("Wiki page changed during capture")
        selectors: object | None = None
        prefix = bytes(frontmatter_bytes)
        if prefix.startswith(b"---\n"):
            end = prefix.find(b"\n---\n", 4)
            if end < 0:
                if before.st_size > len(prefix):
                    raise SelectorError("Wiki frontmatter capture budget exceeded")
            else:
                try:
                    block = prefix[:end + 5].decode("utf-8")
                    meta, _body = frontmatter.split(block, strict_selectors=True)
                    if "code" in meta:
                        selectors = validate_code_mapping(meta["code"])
                except (UnicodeError, frontmatter.FrontmatterError, SelectorError):
                    selectors = {"invalid": True}
        return digest.hexdigest(), selectors, consumed

    def capture(
        self,
        *,
        domain: str,
        check_control: Callable[[], None] | None = None,
        max_bytes: int = _MAX_CAPTURE_BYTES,
    ) -> WikiSelectorSnapshot:
        """Capture compact selectors plus bounded page-generation evidence."""
        pages: list[WikiPageSnapshot] = []
        consumed = 0
        watch = _SelectorWatch.create()
        descriptors = self._page_descriptors(
            domain,
            check_control,
            max_entries=_MAX_WIKI_ENTRIES,
            watch_directory=watch.add_directory,
            watch_file=watch.add_directory,
        )
        captured = False
        try:
            for (
                relative, descriptor, parent_fd, name, opened_identity
            ) in descriptors:
                try:
                    content_hash, selectors, used = self._read_page(
                        descriptor,
                        remaining=max_bytes - consumed,
                        check_control=check_control,
                    )
                    consumed += used
                    current = os.stat(
                        name, dir_fd=parent_fd, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISREG(current.st_mode)
                        or current.st_nlink != 1
                        or (current.st_dev, current.st_ino) != opened_identity
                    ):
                        raise SelectorSnapshotChanged(
                            "Wiki page name changed during capture"
                        )
                except OSError as exc:
                    raise SelectorSnapshotChanged(
                        "Wiki page name changed during capture"
                    ) from exc
                finally:
                    os.close(descriptor)
                    os.close(parent_fd)
                pages.append(WikiPageSnapshot(
                    relative=relative,
                    page_id=f"{domain}/{relative[:-3]}",
                    content_hash=content_hash,
                    selectors=selectors,
                ))
            captured = True
        finally:
            try:
                descriptors.close()
            except BaseException:
                watch.close()
                raise
            if not captured:
                watch.close()
        try:
            changed = watch.changed()
        except BaseException:
            watch.close()
            raise
        if changed:
            watch.close()
            raise SelectorSnapshotChanged(
                "Wiki selector snapshot changed during capture"
            )
        pages.sort(key=lambda page: page.relative)
        selector_rows = [
            (page.relative, page.selectors)
            for page in pages
            if page.selectors is not None
        ]
        generation_rows = [
            (page.relative, page.content_hash) for page in pages
        ]
        try:
            return WikiSelectorSnapshot(
                domain=domain,
                pages=tuple(pages),
                fingerprint=_rows_fingerprint(selector_rows, check_control),
                generation_fingerprint=_rows_fingerprint(
                    generation_rows, check_control
                ),
                max_bytes=max_bytes,
                _watch=watch,
            )
        except BaseException:
            watch.close()
            raise

    def fingerprint(
        self,
        *,
        domain: str,
        snapshot: WikiSelectorSnapshot | None = None,
    ) -> str:
        """Return the exact captured page-generation fingerprint."""
        captured = snapshot or self.capture(domain=domain)
        owned = snapshot is None
        try:
            if captured.domain != domain:
                raise SelectorError("Wiki selector snapshot domain mismatch")
            return captured.fingerprint
        finally:
            if owned:
                self.close_snapshot(captured)

    def verify_snapshot(
        self,
        snapshot: WikiSelectorSnapshot,
        *,
        check_control: Callable[[], None] | None = None,
    ) -> None:
        """Check constant-work generation evidence without rescanning pages."""
        if check_control is not None:
            check_control()
        watch = snapshot._watch
        if (
            watch is None
            or watch.changed()
        ):
            raise SelectorSnapshotChanged(
                "Wiki selector snapshot changed during rebuild"
            )
        if check_control is not None:
            check_control()

    @staticmethod
    def close_snapshot(snapshot: WikiSelectorSnapshot) -> None:
        """Release ephemeral generation evidence owned by a snapshot."""
        if snapshot._watch is not None:
            try:
                snapshot._watch.close()
            except OSError:
                pass

    def resolve_snapshot(
        self,
        selector_snapshot: WikiSelectorSnapshot,
        *,
        domain: str,
        project_dir: str,
        parsed_files: tuple[ParsedFile, ...],
        relations: object,
        snapshot: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
        check_control: Callable[[], None] | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Resolve links from captured bytes without rereading Markdown."""
        del project_dir, relations
        if selector_snapshot.domain != domain:
            raise SelectorError("Wiki selector snapshot domain mismatch")
        coherent = snapshot if snapshot is not None else _parsed_snapshot(parsed_files)
        indexed = index_selector_snapshot(coherent, check_control=check_control)
        links: list[dict[str, object]] = []
        for page in selector_snapshot.pages:
            if check_control is not None:
                check_control()
            if page.selectors is None:
                continue
            try:
                page_links = resolve_selectors(
                    {"code": page.selectors},
                    coherent,
                    domain=domain,
                    page_id=page.page_id,
                    check_control=check_control,
                    snapshot_index=indexed,
                )
            except SelectorError:
                continue
            links.extend(page_links)
        if check_control is not None:
            check_control()
        return tuple(sorted(links, key=lambda row: str(row["link_id"])))

    def resolve(
        self,
        *,
        domain: str,
        project_dir: str,
        parsed_files: tuple[ParsedFile, ...],
        relations: object,
        snapshot: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
    ) -> tuple[dict[str, object], ...]:
        captured = self.capture(domain=domain)
        try:
            return self.resolve_snapshot(
                captured,
                domain=domain,
                project_dir=project_dir,
                parsed_files=parsed_files,
                relations=relations,
                snapshot=snapshot,
            )
        finally:
            self.close_snapshot(captured)
