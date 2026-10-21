#!/usr/bin/env python3
"""Validate the source tree and the reproducible SPT Skill archive.

The repository root is the directory two levels above this file.  The module
also exposes the source-file and archive helpers used by ``package.py`` so the
two commands cannot silently package different file sets.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import zipfile
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, Mapping, Sequence
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
ROOT_FILE_NAMES = ("README.md", "LICENSE", "CHANGELOG.md", "CONTRIBUTING.md", "catalog.json")
IGNORED_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tmp",
        "node_modules",
        "dist",
        "build",
    }
)

INLINE_LINK_RE = re.compile(
    r"!?\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)\n]+))"
)
REFERENCE_DEFINITION_RE = re.compile(
    r"^\s{0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|(\S+))\s*$"
)
REFERENCE_LINK_RE = re.compile(r"!?\[[^\]\n]+\]\[([^\]\n]+)\]")
COLLAPSED_REFERENCE_RE = re.compile(r"!?\[([^\]\n]+)\]\[\]")
FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
FRONTMATTER_FIELD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$")


class ValidationError(Exception):
    """A user-facing validation failure without a Python traceback."""


def repository_root() -> Path:
    """Return the root implied by the script location, independent of cwd."""

    return ROOT


def _posix_path(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _normalise_relative(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label} must be a non-empty relative path")
    value = value.strip().replace("\\", "/")
    if value.startswith("/") or value.startswith("~"):
        raise ValidationError(f"{label} must stay relative to the repository: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValidationError(f"{label} is not a canonical relative path: {value!r}")
    if ":" in parts[0]:
        raise ValidationError(f"{label} contains a drive or URI scheme: {value!r}")
    normalised = PurePosixPath(*parts).as_posix()
    if normalised != value:
        raise ValidationError(f"{label} is not a canonical relative path: {value!r}")
    return normalised


def _inside(root: Path, relative: object, label: str) -> tuple[Path, str]:
    normalised = _normalise_relative(relative, label)
    root_resolved = root.resolve()
    candidate = (root / Path(*normalised.split("/"))).resolve(strict=False)
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValidationError(f"{label} escapes the repository: {normalised}") from exc
    return candidate, normalised


def _is_ignored(path: Path) -> bool:
    return any(part in IGNORED_DIR_NAMES for part in path.parts)


def _iter_files(base: Path) -> Iterator[Path]:
    """Yield regular files below *base*, excluding build/cache directories."""

    if not base.exists():
        return
    for directory, dirnames, filenames in os.walk(base, followlinks=False):
        directory_path = Path(directory)
        dirnames[:] = sorted(
            name for name in dirnames if name not in IGNORED_DIR_NAMES
        )
        for name in sorted(filenames):
            path = directory_path / name
            if _is_ignored(path):
                continue
            if path.is_file():
                yield path


def load_catalog(root: Path | None = None) -> dict:
    root = (root or repository_root()).resolve()
    catalog_path = root / "catalog.json"
    if not catalog_path.is_file():
        raise ValidationError(f"missing catalog.json: {catalog_path}")
    try:
        value = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read valid JSON from {catalog_path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("catalog.json must contain a JSON object")
    return value


def _validate_catalog_shape(root: Path, catalog: Mapping[str, object]) -> dict:
    required = ("schema_version", "version", "date", "skill", "archive", "topics")
    missing = [key for key in required if key not in catalog]
    if missing:
        raise ValidationError(f"catalog.json is missing required fields: {', '.join(missing)}")
    if catalog["schema_version"] != SCHEMA_VERSION:
        raise ValidationError(
            f"catalog schema_version must be {SCHEMA_VERSION}, got {catalog['schema_version']!r}"
        )
    for key in ("version", "date", "skill", "archive"):
        if not isinstance(catalog[key], str) or not catalog[key].strip():
            raise ValidationError(f"catalog field {key!r} must be a non-empty string")
    try:
        parsed_date = date.fromisoformat(catalog["date"])
    except ValueError as exc:
        raise ValidationError(
            f"catalog date must be ISO YYYY-MM-DD, got {catalog['date']!r}"
        ) from exc
    if parsed_date.isoformat() != catalog["date"]:
        raise ValidationError(f"catalog date is not canonical ISO YYYY-MM-DD: {catalog['date']!r}")
    if not 1980 <= parsed_date.year <= 2107:
        raise ValidationError(
            "catalog date year must be between 1980 and 2107 for ZIP DOS timestamps: "
            f"{catalog['date']!r}"
        )
    if not isinstance(catalog["topics"], list) or not catalog["topics"]:
        raise ValidationError("catalog topics must be a non-empty array")

    _, archive_rel = _inside(root, catalog["archive"], "catalog archive")
    skill_dir, skill_rel = _inside(root, catalog["skill"], "catalog skill")
    if not skill_dir.is_dir():
        raise ValidationError(f"catalog skill directory does not exist: {skill_rel}")
    if skill_dir.name != skill_rel.rsplit("/", 1)[-1]:
        raise ValidationError(f"catalog skill does not resolve to a directory name: {skill_rel}")

    topics = catalog["topics"]
    ids: list[int] = []
    paths: list[str] = []
    for position, topic in enumerate(topics, start=1):
        if not isinstance(topic, dict):
            raise ValidationError(f"catalog topic {position} must be an object")
        for key in ("id", "title", "path", "summary"):
            if key not in topic:
                raise ValidationError(f"catalog topic {position} is missing {key!r}")
        topic_id = topic["id"]
        if isinstance(topic_id, bool) or not isinstance(topic_id, int) or topic_id < 1:
            raise ValidationError(f"catalog topic {position} has an invalid id: {topic_id!r}")
        for key in ("title", "summary"):
            if not isinstance(topic[key], str) or not topic[key].strip():
                raise ValidationError(f"catalog topic {position} field {key!r} must be non-empty")
        _, topic_rel = _inside(root, topic["path"], f"topic {topic_id} path")
        if not topic_rel.lower().endswith(".md"):
            raise ValidationError(f"topic {topic_id} path must point to a Markdown file: {topic_rel}")
        ids.append(topic_id)
        paths.append(topic_rel)

    if sorted(ids) != list(range(1, len(ids) + 1)):
        raise ValidationError(
            "topic ids must be unique and continuous from 1: " + ", ".join(map(str, ids))
        )
    if len({path.casefold() for path in paths}) != len(paths):
        raise ValidationError("topic paths must be unique, including case-insensitive collisions")

    return {
        "catalog": dict(catalog),
        "skill_dir": skill_dir,
        "skill_rel": skill_rel,
        "archive_path": (root / Path(*archive_rel.split("/"))).resolve(strict=False),
        "archive_rel": archive_rel,
        "topics": topics,
        "topic_paths": paths,
    }


def _read_frontmatter(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"cannot read Skill frontmatter {path}: {exc}") from exc
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        raise ValidationError(f"Skill must start with YAML frontmatter: {path}")
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
    except StopIteration as exc:
        raise ValidationError(f"Skill frontmatter has no closing ---: {path}") from exc
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = FRONTMATTER_FIELD_RE.match(line)
        if not match:
            continue
        key, value = match.group(1), (match.group(2) or "").strip()
        if key in {"name", "description"}:
            fields[key] = value
    for key in ("name", "description"):
        if not fields.get(key):
            raise ValidationError(f"Skill frontmatter requires a non-empty {key}: {path}")
    return fields


def _without_markdown_code(text: str) -> str:
    """Remove fenced and inline code while preserving line boundaries."""

    cleaned: list[str] = []
    fence_char: str | None = None
    for line in text.splitlines():
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)[0]
            if fence_char is None:
                fence_char = marker
            elif marker == fence_char:
                fence_char = None
            cleaned.append("")
            continue
        if fence_char is not None:
            cleaned.append("")
            continue
        cleaned.append(INLINE_CODE_RE.sub("", line))
    return "\n".join(cleaned)


def _markdown_targets(text: str) -> Iterator[tuple[int, str]]:
    """Yield inline and reference-style Markdown link targets with line numbers."""

    cleaned = _without_markdown_code(text)
    lines = cleaned.splitlines()
    definitions: dict[str, str] = {}
    # Reference definitions may appear after their uses, so collect them in a
    # first pass before resolving reference-style links in the second pass.
    for line in lines:
        definition = REFERENCE_DEFINITION_RE.match(line)
        if definition:
            target = definition.group(1) or definition.group(2)
            if target:
                label = line[line.find("[") + 1 : line.find("]")].strip().casefold()
                definitions[label] = target

    for line_number, line in enumerate(lines, start=1):
        definition = REFERENCE_DEFINITION_RE.match(line)
        if definition:
            target = definition.group(1) or definition.group(2)
            if target:
                yield line_number, target

        for match in INLINE_LINK_RE.finditer(line):
            target = match.group(1) or match.group(2)
            if target:
                yield line_number, target

        for match in REFERENCE_LINK_RE.finditer(line):
            label = match.group(1).strip().casefold()
            if label in definitions:
                yield line_number, definitions[label]

        for match in COLLAPSED_REFERENCE_RE.finditer(line):
            label = match.group(1).strip().casefold()
            if label in definitions:
                yield line_number, definitions[label]


def _external_or_fragment(target: str) -> bool:
    target = target.strip()
    if not target or target.startswith("#") or target.startswith("//"):
        return True
    parsed = urlsplit(target)
    return bool(parsed.scheme)


def _check_markdown_links(root: Path, *, allow_missing: Iterable[Path] = ()) -> None:
    root = root.resolve()
    allowed_missing = {path.resolve(strict=False) for path in allow_missing}
    for markdown in _iter_files(root):
        if markdown.suffix.lower() != ".md":
            continue
        try:
            text = markdown.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValidationError(f"cannot read Markdown file {markdown}: {exc}") from exc
        for line_number, raw_target in _markdown_targets(text):
            if _external_or_fragment(raw_target):
                continue
            parsed = urlsplit(raw_target)
            target_path = unquote(parsed.path)
            if not target_path or target_path.startswith("/"):
                # A leading slash is a site-root URL rather than a repository-relative link.
                continue
            target_path = target_path.replace("\\", "/")
            candidate = (markdown.parent / Path(*PurePosixPath(target_path).parts)).resolve(strict=False)
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise ValidationError(
                    f"relative Markdown link escapes repository at "
                    f"{_posix_path(markdown, root)}:{line_number}: {raw_target}"
                ) from exc
            if not candidate.exists() and candidate not in allowed_missing:
                raise ValidationError(
                    f"missing Markdown link target at "
                    f"{_posix_path(markdown, root)}:{line_number}: {raw_target}"
                )


def _check_frontmatter_and_routes(root: Path, info: Mapping[str, object]) -> None:
    skill_dir = info["skill_dir"]
    assert isinstance(skill_dir, Path)
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        raise ValidationError(f"missing total Skill entry: {_posix_path(skill_file, root)}")
    fields = _read_frontmatter(skill_file)
    if fields["name"] != skill_dir.name:
        raise ValidationError(
            f"Skill frontmatter name {fields['name']!r} does not match directory {skill_dir.name!r}"
        )

    try:
        skill_text = skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"cannot read total Skill entry {skill_file}: {exc}") from exc
    routed_text = _without_markdown_code(skill_text)
    topic_paths = info["topic_paths"]
    assert isinstance(topic_paths, list)
    skill_root = skill_dir.resolve()
    for topic_rel in topic_paths:
        topic_path = (root / Path(*topic_rel.split("/"))).resolve()
        try:
            route_rel = topic_path.relative_to(skill_root).as_posix()
        except ValueError as exc:
            raise ValidationError(f"topic is outside Skill directory and cannot be routed: {topic_rel}") from exc
        if route_rel not in routed_text and topic_rel not in routed_text:
            raise ValidationError(f"topic is not routed from total SKILL.md: {topic_rel}")


def source_files(root: Path, catalog: Mapping[str, object], info: Mapping[str, object] | None = None) -> list[tuple[str, Path]]:
    """Return the exact deterministic package file list.

    The allowlist intentionally omits the old archive, .git, build output and
    all other root files.  ``package.py`` imports this function.
    """

    root = root.resolve()
    if info is None:
        info = _validate_catalog_shape(root, catalog)
    skill_dir = info["skill_dir"]
    assert isinstance(skill_dir, Path)
    candidates: dict[str, Path] = {}

    for name in ROOT_FILE_NAMES:
        path = root / name
        if path.is_file():
            candidates[name] = path

    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for path in sorted(docs_dir.glob("*.md"), key=lambda item: item.name.casefold()):
            if path.is_file():
                candidates[f"docs/{path.name}"] = path

    for path in _iter_files(skill_dir):
        candidates[_posix_path(path, root)] = path

    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        for path in sorted(scripts_dir.glob("*.py"), key=lambda item: item.name.casefold()):
            if path.is_file():
                candidates[f"scripts/{path.name}"] = path

    for relative, path in candidates.items():
        resolved = path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValidationError(f"package source escapes repository: {relative}") from exc
        if _is_ignored(path):
            raise ValidationError(f"package source is inside an ignored/cache directory: {relative}")
    return sorted(candidates.items(), key=lambda item: item[0])


def _check_topics_on_disk(root: Path, info: Mapping[str, object]) -> None:
    skill_dir = info["skill_dir"]
    assert isinstance(skill_dir, Path)
    topic_dir = skill_dir / "references" / "topics"
    if not topic_dir.is_dir():
        raise ValidationError(f"missing topic directory: {_posix_path(topic_dir, root)}")
    disk_paths = {
        _posix_path(path, root)
        for path in _iter_files(topic_dir)
        if path.suffix.lower() == ".md"
    }
    catalog_paths = set(info["topic_paths"])
    if disk_paths != catalog_paths:
        missing = sorted(disk_paths - catalog_paths)
        extra = sorted(catalog_paths - disk_paths)
        details: list[str] = []
        if missing:
            details.append("not in catalog: " + ", ".join(missing))
        if extra:
            details.append("not on disk: " + ", ".join(extra))
        raise ValidationError("catalog topics do not exactly cover references/topics/*.md (" + "; ".join(details) + ")")

    for topic_rel in sorted(catalog_paths):
        topic_path = (root / Path(*topic_rel.split("/"))).resolve()
        if not topic_path.is_file():
            raise ValidationError(f"catalog topic does not exist: {topic_rel}")
        try:
            topic_path.relative_to(topic_dir.resolve())
        except ValueError as exc:
            raise ValidationError(f"catalog topic is outside references/topics: {topic_rel}") from exc


def validate_sources(root: Path | None = None, *, source_only: bool = False) -> dict:
    """Validate catalog, source files, Markdown links and topic routing."""

    root = (root or repository_root()).resolve()
    catalog = load_catalog(root)
    info = _validate_catalog_shape(root, catalog)
    _check_topics_on_disk(root, info)
    _check_frontmatter_and_routes(root, info)
    # A source-only pass is intentionally useful before the newly declared
    # archive has been built.  Only that one generated ZIP may be absent; all
    # other relative Markdown targets must already exist.
    missing_allowed = (info["archive_path"],) if source_only else ()
    _check_markdown_links(root, allow_missing=missing_allowed)
    info["source_files"] = source_files(root, catalog, info)
    source_names = {relative.casefold() for relative, _ in info["source_files"]}
    if info["archive_rel"].casefold() in source_names:
        raise ValidationError(
            "catalog archive path collides with a package source: " + info["archive_rel"]
        )
    return info


def _safe_zip_name(name: str) -> str:
    if not name or "\\" in name or name.startswith("/"):
        raise ValidationError(f"archive entry is not a safe relative path: {name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValidationError(f"archive entry is not a safe relative path: {name!r}")
    if ":" in parts[0]:
        raise ValidationError(f"archive entry contains a drive or URI scheme: {name!r}")
    canonical = PurePosixPath(*parts).as_posix()
    if canonical != name:
        raise ValidationError(f"archive entry is not canonical: {name!r}")
    return canonical


def validate_archive(root: Path, info: Mapping[str, object], archive_path: Path | None = None) -> None:
    """Check ZIP integrity, safety, exact members and exact source bytes."""

    root = root.resolve()
    archive = archive_path or info["archive_path"]
    assert isinstance(archive, Path)
    archive = archive.resolve(strict=False)
    try:
        archive.relative_to(root)
    except ValueError as exc:
        raise ValidationError(f"archive is outside repository: {archive}") from exc
    if not archive.is_file():
        raise ValidationError(f"archive does not exist: {_posix_path(archive, root)}")

    expected = dict(info["source_files"])
    try:
        with zipfile.ZipFile(archive, "r") as bundle:
            try:
                corrupt = bundle.testzip()
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                raise ValidationError(f"archive integrity check failed: {archive}: {exc}") from exc
            if corrupt is not None:
                raise ValidationError(f"archive has corrupt entry: {corrupt}")
            infos = bundle.infolist()
            names = [_safe_zip_name(info_item.filename) for info_item in infos]
            if len(names) != len(set(names)):
                duplicates = sorted({name for name in names if names.count(name) > 1})
                raise ValidationError("archive contains duplicate entries: " + ", ".join(duplicates))
            if len(names) != len({name.casefold() for name in names}):
                raise ValidationError("archive contains case-insensitive duplicate entries")
            actual = set(names)
            expected_names = set(expected)
            if actual != expected_names:
                missing = sorted(expected_names - actual)
                extra = sorted(actual - expected_names)
                details: list[str] = []
                if missing:
                    details.append("missing: " + ", ".join(missing))
                if extra:
                    details.append("unexpected: " + ", ".join(extra))
                raise ValidationError("archive members do not match current package sources (" + "; ".join(details) + ")")

            for info_item, name in zip(infos, names):
                if info_item.is_dir():
                    raise ValidationError(f"archive contains a directory entry instead of a source file: {name}")
                source = expected[name]
                try:
                    source_bytes = source.read_bytes()
                    archive_bytes = bundle.read(info_item)
                except OSError as exc:
                    raise ValidationError(f"cannot compare archive entry {name}: {exc}") from exc
                if archive_bytes != source_bytes:
                    raise ValidationError(f"archive bytes are stale or altered for: {name}")
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"archive is not a valid ZIP: {archive}: {exc}") from exc


def validate_repo(root: Path | None = None, *, source_only: bool = False, archive_path: Path | None = None) -> dict:
    root = (root or repository_root()).resolve()
    info = validate_sources(root, source_only=source_only)
    if not source_only:
        validate_archive(root, info, archive_path=archive_path)
    return info


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate the SPT Skill source tree and archive.")
    parser.add_argument(
        "--source-only",
        action="store_true",
        help="validate catalog, sources, Markdown links and routes, but skip the ZIP archive",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    root = repository_root()
    try:
        info = validate_repo(root, source_only=args.source_only)
    except ValidationError as exc:
        print(f"validate: ERROR: {exc}", file=sys.stderr)
        return 1
    source_count = len(info["source_files"])
    topic_count = len(info["topics"])
    suffix = " (source-only; archive skipped)" if args.source_only else ""
    print(f"validate: OK ({topic_count} topics, {source_count} package sources){suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
