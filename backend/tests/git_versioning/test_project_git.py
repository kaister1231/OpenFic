# -*- coding: utf-8 -*-
"""Tests for per-project local Git version control service and API."""

import asyncio
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.git_versioning import (
    configure_remote,
    drain_pending_git_tasks,
    flush_queued_git_syncs,
    get_diff,
    get_status,
    list_commits,
    pull_remote,
    push_remote,
    queue_project_git_sync,
    rollback_chapter,
    rollback_project,
    sync_and_commit,
)
from app.settings import settings as app_settings
from app.storage.models import (
    Chapter,
    Character,
    Note,
    Project,
    Volume,
    WorldInfo,
    WorldInfoEntry,
)
from app.storage.repos import (
    chapter_repo,
    character_repo,
    note_repo,
    project_repo,
    volume_repo,
    world_info_entry_repo,
    world_info_repo,
)


@pytest.fixture
def git_repos_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repos_dir = tmp_path / "git-repos"
    repos_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_settings, "git_repos_dir", repos_dir)
    return repos_dir


async def _seed_chinese_project(session: AsyncSession) -> dict[str, str]:
    project = Project(
        title="星海纪元",
        description="一部科幻史诗小说",
        genre="科幻",
    )
    await project_repo.create(session, project)

    volume = Volume(
        project_id=project.id,
        title="第一卷 启航",
        order=0,
    )
    await volume_repo.create(session, volume)

    chapter1 = Chapter(
        project_id=project.id,
        volume_id=volume.id,
        title="序章 群星低语",
        content="第一行：星舰缓缓驶离港口。\n第二行：远方传来微弱的信号。",
        word_count=28,
        order=0,
    )
    chapter2 = Chapter(
        project_id=project.id,
        volume_id=volume.id,
        title="第一章 跃迁失败",
        content="跃迁引擎发出一声沉闷的轰鸣。",
        word_count=14,
        order=1,
    )
    await chapter_repo.create(session, chapter1)
    await chapter_repo.create(session, chapter2)

    character = Character(
        project_id=project.id,
        name="林渊",
        description="经验丰富的星舰舰长，沉着冷静，擅长临机决断。",
    )
    await character_repo.create(session, character)

    world_info = WorldInfo(
        project_id=project.id,
        name="星际联邦设定",
        description="核心世界观",
    )
    await world_info_repo.create(session, world_info)

    entry = WorldInfoEntry(
        world_info_id=world_info.id,
        uid=1,
        name="曲速引擎",
        content="通过折叠空间实现超光速航行。",
        order=0,
    )
    await world_info_entry_repo.create(session, entry)

    note = Note(
        project_id=project.id,
        title="剧情大纲",
        content="第一卷主线围绕未知信号展开。",
    )
    await note_repo.create(session, note)

    await session.flush()
    return {
        "project_id": project.id,
        "volume_id": volume.id,
        "chapter1_id": chapter1.id,
        "chapter2_id": chapter2.id,
        "character_id": character.id,
        "world_info_id": world_info.id,
        "entry_id": entry.id,
        "note_id": note.id,
    }


@pytest.mark.asyncio
async def test_sync_creates_local_repo_with_chinese_filenames_and_quotepath_false(
    session: AsyncSession,
    git_repos_dir: Path,
) -> None:
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]

    commit = await sync_and_commit(
        project_id,
        source="manual",
        action="create",
        chapter_id=ids["chapter1_id"],
        chapter_title="序章 群星低语",
        summary="初始化项目与章节",
        session=session,
    )
    assert commit is not None
    assert commit.source == "manual"
    assert commit.action == "create"
    assert commit.chapter_id == ids["chapter1_id"]
    assert commit.chapter_title == "序章 群星低语"

    repo_dir = git_repos_dir / project_id
    assert (repo_dir / ".git").is_dir()

    # Verify core.quotepath=false
    proc = await asyncio.create_subprocess_exec(
        "git",
        "config",
        "--get",
        "core.quotepath",
        cwd=str(repo_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    assert stdout.decode("utf-8").strip() == "false"

    # Verify numbered Chinese UTF-8 Markdown files exist
    chapter_file = repo_dir / "chapters" / "001_第一卷 启航" / "001_序章 群星低语.md"
    assert chapter_file.is_file()
    assert "星舰缓缓驶离港口" in chapter_file.read_text(encoding="utf-8")

    # Verify settings & notes are materialized
    assert list((repo_dir / "settings" / "characters").glob("*.md"))
    assert list((repo_dir / "settings" / "world_info").glob("*.md"))
    assert list((repo_dir / "notes").glob("*.md"))

    # Verify no remote configured by default
    status_info = await get_status(project_id)
    assert status_info.initialized is True
    assert status_info.remote_url is None
    assert status_info.commit_count == 1
    assert status_info.has_changes is False

    # Re-syncing without changes should be a no-op
    noop = await sync_and_commit(project_id, source="manual", action="sync", session=session)
    assert noop is None


@pytest.mark.asyncio
async def test_commit_history_diff_and_single_chapter_rollback(
    session: AsyncSession,
    git_repos_dir: Path,
) -> None:
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]
    chapter1_id = ids["chapter1_id"]

    c1 = await sync_and_commit(
        project_id,
        source="manual",
        action="create",
        chapter_id=chapter1_id,
        chapter_title="序章 群星低语",
        session=session,
    )
    assert c1 is not None

    # Agent edits chapter1
    chapter1 = await chapter_repo.get_by_id(session, chapter1_id)
    assert chapter1 is not None
    chapter1.content = "第一行：星舰缓缓驶离港口。\n第二行：Agent 误删了原信号并改写了剧情。"
    chapter1.word_count = len(chapter1.content)
    session.add(chapter1)
    await session.flush()

    c2 = await sync_and_commit(
        project_id,
        source="agent",
        action="edit",
        chapter_id=chapter1_id,
        chapter_title=chapter1.title,
        session=session,
    )
    assert c2 is not None
    assert c2.source == "agent"
    assert c2.action == "edit"

    # Check line-level diff between c1 and c2
    diff = await get_diff(project_id, from_commit=c1.sha, to_commit=c2.sha, chapter_id=chapter1_id)
    assert diff.files
    all_lines = [line for f in diff.files for h in f.hunks for line in h.lines]
    assert any(line.type == "delete" and "远方传来微弱的信号" in line.content for line in all_lines)
    assert any(line.type == "add" and "Agent 误删了原信号" in line.content for line in all_lines)

    # Agent deletes chapter1
    await chapter_repo.delete(session, chapter1)
    await session.flush()
    c3 = await sync_and_commit(
        project_id,
        source="agent",
        action="delete",
        chapter_id=chapter1_id,
        chapter_title="序章 群星低语",
        session=session,
    )
    assert c3 is not None
    assert await chapter_repo.get_by_id(session, chapter1_id) is None

    # Chapter history should include all 3 commits for chapter1
    ch_commits = await list_commits(project_id, chapter_id=chapter1_id)
    assert len(ch_commits) >= 3

    # Rollback deleted chapter1 back to c1!
    restored, restore_commit = await rollback_chapter(
        session, project_id, commit=c1.sha, chapter_id=chapter1_id
    )
    assert restored.id == chapter1_id
    assert "远方传来微弱的信号" in restored.content
    assert restore_commit is not None
    assert restore_commit.action == "restore"

    # Confirm DB has the restored chapter
    db_chapter = await chapter_repo.get_by_id(session, chapter1_id)
    assert db_chapter is not None
    assert "远方传来微弱的信号" in db_chapter.content


@pytest.mark.asyncio
async def test_full_project_rollback_restores_chapters_settings_and_notes(
    session: AsyncSession,
    git_repos_dir: Path,
) -> None:
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]

    c1 = await sync_and_commit(
        project_id, source="manual", action="sync", summary="初始完整快照", session=session
    )
    assert c1 is not None

    # Mutate everything: delete chapter2, edit character, delete note
    ch2 = await chapter_repo.get_by_id(session, ids["chapter2_id"])
    assert ch2 is not None
    await chapter_repo.delete(session, ch2)

    char = await character_repo.get_by_id(session, ids["character_id"])
    assert char is not None
    char.description = "被破坏的角色简介"
    session.add(char)

    note = await note_repo.get_by_id(session, ids["note_id"])
    assert note is not None
    await note_repo.delete(session, note)
    await session.flush()

    c2 = await sync_and_commit(
        project_id, source="agent", action="edit", summary="大改测试", session=session
    )
    assert c2 is not None
    assert await chapter_repo.get_by_id(session, ids["chapter2_id"]) is None
    assert await note_repo.get_by_id(session, ids["note_id"]) is None

    # Rollback entire project to c1
    counts, restore_commit = await rollback_project(session, project_id, commit=c1.sha)
    assert counts["chapters"] == 2
    assert counts["characters"] == 1
    assert counts["notes"] == 1
    assert restore_commit is not None
    assert restore_commit.action == "rollback_project"

    # Verify DB state matches c1
    restored_ch2 = await chapter_repo.get_by_id(session, ids["chapter2_id"])
    assert restored_ch2 is not None
    assert "跃迁引擎" in restored_ch2.content

    restored_char = await character_repo.get_by_id(session, ids["character_id"])
    assert restored_char is not None
    assert "经验丰富的星舰舰长" in restored_char.description

    restored_note = await note_repo.get_by_id(session, ids["note_id"])
    assert restored_note is not None
    assert "第一卷主线" in restored_note.content


@pytest.mark.asyncio
async def test_optional_remote_configure_push_and_pull(
    session: AsyncSession,
    git_repos_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]

    c1 = await sync_and_commit(project_id, source="manual", action="sync", session=session)
    assert c1 is not None

    # Create a local bare repo to act as remote
    bare_dir = tmp_path / "remote.git"
    bare_dir.mkdir()
    proc = await asyncio.create_subprocess_exec(
        "git",
        "init",
        "--bare",
        cwd=str(bare_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert proc.returncode == 0

    # Local/private remotes are rejected by default (SSRF protection)
    with pytest.raises(ValueError):
        await configure_remote(project_id, url=str(bare_dir))
    with pytest.raises(ValueError):
        await configure_remote(project_id, url="http://127.0.0.1:8080/repo.git")
    with pytest.raises(ValueError):
        await configure_remote(project_id, url="http://169.254.169.254/latest/meta-data/")

    # Opt-in allows local bare repo for self-hosted/testing workflows
    monkeypatch.setattr(app_settings, "git_allow_private_remotes", True)

    remote_info = await configure_remote(project_id, url=str(bare_dir))
    assert remote_info.configured is True
    assert remote_info.url == str(bare_dir)

    push_res = await push_remote(project_id)
    assert push_res.success is True

    # Pull when already up-to-date succeeds cleanly
    pull_res = await pull_remote(session, project_id)
    assert pull_res.success is True

    # Clear remote
    cleared = await configure_remote(project_id, url=None)
    assert cleared.configured is False
    assert cleared.url is None


@pytest.mark.asyncio
async def test_whole_project_diff_and_dash_lines_and_safe_paths(
    session: AsyncSession,
    git_repos_dir: Path,
) -> None:
    from app.git_versioning.service import _resolve_safe_repo_path

    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]

    # Include a line starting with '-- ' to verify diff parser doesn't confuse it with '--- ' header
    ch1 = await chapter_repo.get_by_id(session, ids["chapter1_id"])
    assert ch1 is not None
    ch1.content = "开篇。\n-- 分隔线文本\n结尾。"
    session.add(ch1)
    await session.flush()

    c1 = await sync_and_commit(project_id, source="manual", action="sync", session=session)
    assert c1 is not None

    ch1.content = "开篇。\n新内容。\n结尾。"
    session.add(ch1)
    await session.flush()

    c2 = await sync_and_commit(project_id, source="agent", action="edit", session=session)
    assert c2 is not None

    # Whole-project diff (without chapter_id) must show changed files and exclude manifest
    project_diff = await get_diff(project_id, from_commit=c1.sha, to_commit=c2.sha)
    assert len(project_diff.files) >= 1
    assert all(f.path != ".openfic-manifest.json" for f in project_diff.files)
    deleted_lines = [
        line.content
        for f in project_diff.files
        for h in f.hunks
        for line in h.lines
        if line.type == "delete"
    ]
    assert "-- 分隔线文本" in deleted_lines

    # Path traversal and symlink checks
    repo_dir = git_repos_dir / project_id
    with pytest.raises(ValueError):
        _resolve_safe_repo_path(repo_dir, "../../etc/passwd")
    with pytest.raises(ValueError):
        _resolve_safe_repo_path(repo_dir, ".git/config")


@pytest.mark.asyncio
async def test_queued_async_git_sync_runs_and_drains_cleanly(
    session: AsyncSession,
    git_repos_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "git_auto_sync_enabled", True)
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]

    # Patch create_session in service so background task reads our test session
    import app.git_versioning.service as git_service

    async def _fake_sync_and_commit(pid: str, **kwargs):
        return await git_service._orig_sync_and_commit(pid, session=session, **kwargs)  # type: ignore[attr-defined]

    monkeypatch.setattr(git_service, "_orig_sync_and_commit", git_service.sync_and_commit, raising=False)
    monkeypatch.setattr(git_service, "sync_and_commit", _fake_sync_and_commit)

    queue_project_git_sync(
        session,
        project_id,
        source="manual",
        action="create",
        chapter_id=ids["chapter1_id"],
        chapter_title="序章 群星低语",
    )
    flush_queued_git_syncs(session)
    await drain_pending_git_tasks()

    commits = await list_commits(project_id)
    assert len(commits) == 1
    assert commits[0].chapter_title == "序章 群星低语"


@pytest.mark.asyncio
async def test_project_git_api_endpoints_end_to_end(
    client: AsyncClient,
    session: AsyncSession,
    git_repos_dir: Path,
) -> None:
    ids = await _seed_chinese_project(session)
    project_id = ids["project_id"]
    chapter1_id = ids["chapter1_id"]

    # 1. Status before init
    resp = await client.get(f"/api/v1/projects/{project_id}/git/status")
    assert resp.status_code == 200
    assert resp.json()["initialized"] is False

    # 2. Manual sync
    resp = await client.post(
        f"/api/v1/projects/{project_id}/git/sync",
        json={"summary": "首次提交"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["committed"] is True
    sha1 = body["commit"]["sha"]

    # 3. Edit chapter & sync again
    ch1 = await chapter_repo.get_by_id(session, chapter1_id)
    assert ch1 is not None
    ch1.content = "修改后的正文内容。"
    ch1.word_count = len(ch1.content)
    session.add(ch1)
    await session.flush()

    resp = await client.post(
        f"/api/v1/projects/{project_id}/git/sync",
        json={"summary": "第二次提交"},
    )
    assert resp.status_code == 200
    sha2 = resp.json()["commit"]["sha"]

    # 4. List commits
    resp = await client.get(f"/api/v1/projects/{project_id}/git/commits")
    assert resp.status_code == 200
    commits = resp.json()["commits"]
    assert len(commits) == 2

    # 5. Diff between sha1 and sha2
    resp = await client.get(
        f"/api/v1/projects/{project_id}/git/diff",
        params={"from_commit": sha1, "to_commit": sha2, "chapter_id": chapter1_id},
    )
    assert resp.status_code == 200
    diff_data = resp.json()
    assert len(diff_data["files"]) >= 1

    # 6. Rollback chapter via API
    resp = await client.post(
        f"/api/v1/projects/{project_id}/git/rollback/chapter",
        json={"commit": sha1, "chapter_id": chapter1_id},
    )
    assert resp.status_code == 200
    assert resp.json()["chapter_id"] == chapter1_id

    # 7. Remote get (default unconfigured)
    resp = await client.get(f"/api/v1/projects/{project_id}/git/remote")
    assert resp.status_code == 200
    assert resp.json()["configured"] is False
