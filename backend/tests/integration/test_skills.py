from __future__ import annotations

import io
import json
import tarfile
import zipfile
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from workhub.audit.infrastructure.repositories import SqlAlchemyAuditRecorder
from workhub.iam.application.bootstrap import bootstrap_admin
from workhub.iam.application.integrations import IntegrationService
from workhub.iam.infrastructure.repositories import (
    SqlAlchemyApiTokenRepository,
    SqlAlchemyIntegrationRepository,
    SqlAlchemyUserRepository,
)
from workhub.iam.infrastructure.security import Argon2PasswordHasher, OpaqueApiTokenFactory
from workhub.shared.api import (
    PreconditionFailedError,
    Principal,
    PrincipalType,
    SystemClock,
    ValidationError,
)
from workhub.skills.application.service import SkillService
from workhub.skills.domain.skill import SkillFile
from workhub.skills.infrastructure.repositories import (
    SkillDependencyRow,
    SkillRow,
    SkillVersionRow,
    SqlAlchemySkillRepository,
)

pytestmark = pytest.mark.integration


def _skill_service(session: AsyncSession) -> SkillService:
    return SkillService(
        skills=SqlAlchemySkillRepository(session),
        audit=SqlAlchemyAuditRecorder(session),
        commit=session.commit,
        clock=SystemClock(),
    )


def _integration_service(session: AsyncSession) -> IntegrationService:
    return IntegrationService(
        integrations=SqlAlchemyIntegrationRepository(session),
        tokens=SqlAlchemyApiTokenRepository(session),
        token_factory=OpaqueApiTokenFactory(),
        audit=SqlAlchemyAuditRecorder(session),
        commit=session.commit,
        clock=SystemClock(),
    )


async def _admin(session: AsyncSession) -> Principal:
    user = await bootstrap_admin(
        users=SqlAlchemyUserRepository(session),
        password_hasher=Argon2PasswordHasher(),
        clock=SystemClock(),
        email=f"owner-{uuid4()}@example.test",
        display_name="Ada",
        password="correct-horse-battery",
    )
    await session.commit()
    return user.to_principal()


async def test_integration_owner_origin_etag_and_published_visibility(
    session: AsyncSession,
) -> None:
    owner = await _admin(session)
    slug = f"demo-{uuid4().hex[:8]}"
    skill_md = f"---\nname: {slug}\ndescription: Demo skill\n---\n# Demo\n".encode()
    integrations = _integration_service(session)
    created_integration = await integrations.create(
        owner,
        name="OpenCode",
        kind="opencode",
        scopes=["skills:read", "skills:propose"],
    )
    integration = Principal(
        id=created_integration.integration.id,
        type=PrincipalType.INTEGRATION,
        display_name="OpenCode",
        scopes=frozenset({"skills:read", "skills:propose", "skills:publish"}),
        owner_user_id=owner.id,
    )
    skills = _skill_service(session)

    created = await skills.create(
        integration,
        slug=slug,
        domain="security",
        files=(SkillFile(path="SKILL.md", content=skill_md, mode="755"),),
    )
    row = (
        await session.execute(select(SkillRow).where(SkillRow.id == created.skill.id))
    ).scalar_one()
    assert row.owner_id == owner.id
    assert created.draft.files[0].mode == "0755"

    version = await skills.publish(
        integration,
        slug,
        semver="1.0.0",
        changelog="Initial version",
        expected_lock_version=0,
    )
    version_row = (
        await session.execute(select(SkillVersionRow).where(SkillVersionRow.id == version.id))
    ).scalar_one()
    assert version.origin_kind == "integration"
    assert version.origin_integration_id == integration.id
    assert version_row.origin_kind == "integration"
    assert version_row.origin_integration_id == integration.id

    reader = Principal(
        id=uuid4(),
        type=PrincipalType.INTEGRATION,
        display_name="Reader",
        scopes=frozenset({"skills:read"}),
        owner_user_id=uuid4(),
    )
    assert (await skills.get(reader, slug)).slug == slug
    assert await skills.list_versions(reader, slug)
    assert (await skills.get_version(reader, slug, "1.0.0")).manifest["slug"] == slug

    with pytest.raises(PreconditionFailedError):
        await skills.put_file(
            integration,
            slug,
            path="notes.txt",
            content=b"stale",
            expected_lock_version=0,
        )


async def test_skill_dependencies_are_persisted_and_cycles_rejected(
    session: AsyncSession,
) -> None:
    owner = await _admin(session)
    suffix = uuid4().hex[:8]
    base_slug = f"base-{suffix}"
    demo_slug = f"demo-{suffix}"
    skills = _skill_service(session)
    for slug in (base_slug, demo_slug):
        content = f"---\nname: {slug}\ndescription: Skill {slug}\n---\n".encode()
        await skills.create(
            owner,
            slug=slug,
            domain="security",
            files=(SkillFile(path="SKILL.md", content=content),),
        )
    await skills.publish(owner, base_slug, semver="1.0.0", changelog="base")
    version = await skills.publish(
        owner,
        demo_slug,
        semver="1.0.0",
        changelog="depends on base",
        dependencies=({"slug": base_slug, "constraint": "^1.0.0"},),
    )

    rows = (
        (
            await session.execute(
                select(SkillDependencyRow).where(SkillDependencyRow.version_id == version.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].version_constraint == "^1.0.0"
    detail = await skills.get_version(owner, demo_slug, "1.0.0")
    assert [(item.slug, item.resolved_semver) for item in detail.dependencies] == [
        (base_slug, "1.0.0")
    ]

    with pytest.raises(ValidationError, match="Cycle de dépendances"):
        await skills.publish(
            owner,
            base_slug,
            semver="1.1.0",
            changelog="would create a cycle",
            dependencies=({"slug": demo_slug, "constraint": "^1.0.0"},),
        )


async def test_skill_lifecycle_is_persisted_without_archiving_versions(
    session: AsyncSession,
) -> None:
    owner = await _admin(session)
    slug = f"lifecycle-{uuid4().hex[:8]}"
    content = f"---\nname: {slug}\ndescription: Skill {slug}\n---\n".encode()
    skills = _skill_service(session)
    created = await skills.create(
        owner,
        slug=slug,
        domain="security",
        files=(SkillFile(path="SKILL.md", content=content),),
    )
    await skills.transition(owner, slug, target_status="review")
    await skills.publish(owner, slug, semver="1.0.0", changelog="v1")
    await skills.transition(owner, slug, target_status="deprecated")
    archived = await skills.transition(owner, slug, target_status="archived")

    skill_row = (
        await session.execute(select(SkillRow).where(SkillRow.id == created.skill.id))
    ).scalar_one()
    assert skill_row.status_logical == "archived"
    assert skill_row.archived_at is not None
    version_row = (
        await session.execute(
            select(SkillVersionRow).where(SkillVersionRow.skill_id == skill_row.id)
        )
    ).scalar_one()
    assert version_row.status == "published"
    assert archived.archived_at is not None


async def test_rollback_restores_old_content_and_draft(session: AsyncSession) -> None:
    owner = await _admin(session)
    slug = f"rollback-{uuid4().hex[:8]}"
    content = f"---\nname: {slug}\ndescription: Skill {slug}\n---\n".encode()
    skills = _skill_service(session)
    await skills.create(
        owner,
        slug=slug,
        domain="security",
        files=(SkillFile(path="SKILL.md", content=content),),
    )
    await skills.publish(owner, slug, semver="1.0.0", changelog="v1")
    await skills.put_file(
        owner,
        slug,
        path="notes.txt",
        content=b"notes\n",
        expected_lock_version=1,
    )
    await skills.publish(owner, slug, semver="2.0.0", changelog="v2")

    rolled = await skills.rollback(
        owner,
        slug,
        from_semver="1.0.0",
        semver="3.0.0",
        changelog="retour à v1",
    )

    assert rolled.semver == "3.0.0"
    detail = await skills.get_version(owner, slug, "3.0.0")
    assert [file.path for file in detail.files] == ["SKILL.md"]
    draft = await skills.get_draft(owner, slug)
    assert [file.path for file in draft.files] == ["SKILL.md"]
    assert draft.lock_version == 4


async def test_export_reads_verified_blobs_and_manifest(session: AsyncSession) -> None:
    owner = await _admin(session)
    slug = f"export-{uuid4().hex[:8]}"
    content = f"---\nname: {slug}\ndescription: Skill {slug}\n---\n".encode()
    skills = _skill_service(session)
    await skills.create(
        owner,
        slug=slug,
        domain="security",
        files=(SkillFile(path="SKILL.md", content=content),),
    )
    await skills.put_file(
        owner,
        slug,
        path="scripts/run.sh",
        content=b"#!/bin/sh\necho ok\n",
        mode="0755",
        expected_lock_version=0,
    )
    published = await skills.publish(owner, slug, semver="1.0.0", changelog="v1")

    exported = await skills.export_version(owner, slug, "1.0.0", fmt="tgz")
    assert exported.filename == f"{slug}-1.0.0.tar.gz"
    assert exported.manifest_sha256 == published.manifest_sha256
    with tarfile.open(fileobj=io.BytesIO(exported.content), mode="r:gz") as archive:
        assert archive.getnames() == ["manifest.json", "SKILL.md", "scripts/run.sh"]
        assert archive.getmember("scripts/run.sh").mode == 0o755
        manifest_file = archive.extractfile("manifest.json")
        assert manifest_file is not None
        manifest = json.loads(manifest_file.read())
    assert manifest["slug"] == slug
    assert manifest["semver"] == "1.0.0"

    zipped = await skills.export_version(owner, slug, "1.0.0", fmt="zip")
    assert zipped.media_type == "application/zip"
    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        assert archive.namelist() == ["manifest.json", "SKILL.md", "scripts/run.sh"]
