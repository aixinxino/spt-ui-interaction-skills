#!/usr/bin/env python3
"""Build the deterministic ZIP declared by the repository catalog."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Sequence

import validate


ROOT = Path(__file__).resolve().parents[1]


def _zip_timestamp(catalog_date: str) -> tuple[int, int, int, int, int, int]:
    try:
        parsed = date.fromisoformat(catalog_date)
    except ValueError as exc:
        raise validate.ValidationError(f"catalog date is not ISO YYYY-MM-DD: {catalog_date!r}") from exc
    if not 1980 <= parsed.year <= 2107:
        raise validate.ValidationError(
            "catalog date year must be between 1980 and 2107 for ZIP DOS timestamps: "
            f"{catalog_date!r}"
        )
    return parsed.year, parsed.month, parsed.day, 0, 0, 0


def _write_zip(root: Path, info: dict, destination: Path) -> None:
    catalog = info["catalog"]
    sources = info["source_files"]
    assert isinstance(catalog, dict)
    assert isinstance(sources, list)
    timestamp = _zip_timestamp(catalog["date"])
    destination.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(
        destination,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
        allowZip64=False,
    ) as bundle:
        for relative, source in sources:
            try:
                payload = source.read_bytes()
            except OSError as exc:
                raise validate.ValidationError(f"cannot read package source {relative}: {exc}") from exc
            entry = zipfile.ZipInfo(relative, date_time=timestamp)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 0
            entry.create_version = 20
            entry.extract_version = 20
            entry.flag_bits = 0x800
            entry.volume = 0
            entry.internal_attr = 0
            entry.external_attr = 0
            entry.extra = b""
            entry.comment = b""
            bundle.writestr(entry, payload, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def build(root: Path | None = None) -> tuple[Path, str]:
    root = (root or ROOT).resolve()
    info = validate.validate_repo(root, source_only=True)
    archive = info["archive_path"]
    assert isinstance(archive, Path)
    archive = archive.resolve(strict=False)
    try:
        archive.relative_to(root)
    except ValueError as exc:
        raise validate.ValidationError(f"archive is outside repository: {archive}") from exc
    if archive.suffix.lower() != ".zip":
        raise validate.ValidationError(f"catalog archive must be a .zip file: {info['archive_rel']}")
    if archive.name.startswith("."):
        raise validate.ValidationError(f"catalog archive must be a normal output name: {info['archive_rel']}")

    temporary = archive.with_name(f".{archive.name}.tmp")
    if temporary.exists():
        temporary.unlink()
    try:
        _write_zip(root, info, temporary)
        validate.validate_archive(root, info, archive_path=temporary)
        os.replace(temporary, archive)
        validate.validate_archive(root, info, archive_path=archive)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return archive, digest


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the deterministic SPT Skill ZIP archive.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    _parse_args(argv)
    try:
        archive, digest = build(ROOT)
    except validate.ValidationError as exc:
        print(f"package: ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"package: ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"package: OK {archive} sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
