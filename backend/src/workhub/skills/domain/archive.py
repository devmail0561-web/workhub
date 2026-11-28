"""Archives d'export déterministes d'une version de Skill."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import zipfile
from collections.abc import Iterable, Mapping

from workhub.shared.api import ValidationError
from workhub.skills.domain.skill import RESERVED_FILE_PATHS, SkillFile

MANIFEST_ENTRY = "manifest.json"
EXPORT_FORMATS = frozenset({"tar.gz", "tgz", "zip"})
_ARCHIVE_MTIME = 0
_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)


def normalize_export_format(fmt: str) -> str:
    """Valide et normalise un format d'export."""
    normalized = fmt.strip().lower()
    if normalized == "tgz":
        normalized = "tar.gz"
    if normalized not in EXPORT_FORMATS:
        raise ValidationError("Format d'export invalide : utiliser tar.gz ou zip")
    return normalized


def export_media_type(fmt: str) -> str:
    """Retourne le type MIME d'un format d'export normalisé."""
    return "application/zip" if normalize_export_format(fmt) == "zip" else "application/gzip"


def build_export_archive(
    *,
    files: Iterable[SkillFile],
    manifest: Mapping[str, object],
    fmt: str,
) -> bytes:
    """Construit une archive reproductible contenant les fichiers et le manifeste."""
    normalized = normalize_export_format(fmt)
    entries = sorted(files, key=lambda item: item.path)
    for file in entries:
        if file.path in RESERVED_FILE_PATHS:
            raise ValidationError(f"Le chemin {file.path!r} est réservé à l'export")
    manifest_payload = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if normalized == "zip":
        return _build_zip(entries, manifest_payload)
    return _build_tar_gz(entries, manifest_payload)


def _build_tar_gz(files: list[SkillFile], manifest_payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        _add_tar_entry(archive, MANIFEST_ENTRY, manifest_payload, "0644")
        for file in files:
            _add_tar_entry(archive, file.path, file.content, file.mode)
    return gzip.compress(buffer.getvalue(), mtime=_ARCHIVE_MTIME)


def _add_tar_entry(
    archive: tarfile.TarFile,
    path: str,
    content: bytes,
    mode: str,
) -> None:
    info = tarfile.TarInfo(name=path)
    info.size = len(content)
    info.mtime = _ARCHIVE_MTIME
    info.mode = int(mode, 8)
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    archive.addfile(info, io.BytesIO(content))


def _build_zip(files: list[SkillFile], manifest_payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        _add_zip_entry(archive, MANIFEST_ENTRY, manifest_payload, "0644")
        for file in files:
            _add_zip_entry(archive, file.path, file.content, file.mode)
    return buffer.getvalue()


def _add_zip_entry(
    archive: zipfile.ZipFile,
    path: str,
    content: bytes,
    mode: str,
) -> None:
    info = zipfile.ZipInfo(path, date_time=_ZIP_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100000 | int(mode, 8)) << 16
    archive.writestr(info, content)
