from __future__ import annotations

import io
import json
import tarfile
import zipfile

import pytest

from workhub.shared.api import ValidationError
from workhub.skills.domain.archive import (
    build_export_archive,
    export_media_type,
    normalize_export_format,
)
from workhub.skills.domain.skill import SkillFile, build_manifest

SKILL_MD = b"---\nname: demo-skill\ndescription: Demo skill\n---\n# Demo\n"


def _files() -> tuple[SkillFile, ...]:
    return (
        SkillFile(path="SKILL.md", content=SKILL_MD),
        SkillFile(path="scripts/run.sh", content=b"#!/bin/sh\necho ok\n", mode="0755"),
    )


def _manifest() -> dict[str, object]:
    return build_manifest(
        slug="demo-skill",
        name="demo-skill",
        description="Demo skill",
        semver="1.0.0",
        parent=None,
        files=_files(),
    )


def test_export_formats_are_normalized() -> None:
    assert normalize_export_format(" TGZ ") == "tar.gz"
    assert normalize_export_format("tar.gz") == "tar.gz"
    assert normalize_export_format("zip") == "zip"
    assert export_media_type("zip") == "application/zip"
    assert export_media_type("tgz") == "application/gzip"
    with pytest.raises(ValidationError):
        normalize_export_format("rar")


def test_tar_gz_export_is_deterministic_and_contains_the_manifest() -> None:
    files = _files()
    manifest = _manifest()

    first = build_export_archive(files=files, manifest=manifest, fmt="tar.gz")
    second = build_export_archive(files=reversed(files), manifest=manifest, fmt="tar.gz")

    assert first == second
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
        assert archive.getnames() == ["manifest.json", "SKILL.md", "scripts/run.sh"]
        extracted = archive.extractfile("manifest.json")
        assert extracted is not None
        assert json.loads(extracted.read())["semver"] == "1.0.0"
        assert archive.getmember("scripts/run.sh").mode == 0o755
        assert archive.getmember("SKILL.md").mtime == 0


def test_zip_export_contains_the_manifest_and_preserves_modes() -> None:
    archive_bytes = build_export_archive(files=_files(), manifest=_manifest(), fmt="zip")

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert archive.namelist() == ["manifest.json", "SKILL.md", "scripts/run.sh"]
        assert json.loads(archive.read("manifest.json"))["slug"] == "demo-skill"
        assert (archive.getinfo("scripts/run.sh").external_attr >> 16) & 0o777 == 0o755


def test_export_rejects_reserved_manifest_path() -> None:
    with pytest.raises(ValidationError):
        build_export_archive(
            files=(
                SkillFile(path="SKILL.md", content=SKILL_MD),
                SkillFile(path="manifest.json", content=b"{}"),
            ),
            manifest=_manifest(),
            fmt="zip",
        )
