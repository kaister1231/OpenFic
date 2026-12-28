# -*- coding: utf-8 -*-
"""Per-project local Git version control service.

Maintains an independent, local-only Git repository per OpenFic project under
``settings.git_repos_dir / project_id``. All Git operations run asynchronously
via ``asyncio.create_subprocess_exec`` and are serialized per project using an
``asyncio.Lock`` outside of SQLite write transactions so they never block API
requests or interfere with SQLite WAL concurrency.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from app.core.errors import NotFoundError
from app.settings import settings
from app.storage.models.chapter import Chapter
from app.storage.models.chapter_collaboration import ChapterCollaboration
from app.storage.models.chapter_summary import ChapterSummary
from app.storage.models.character import Character, CharacterRelationship
from app.storage.models.document_collaboration import DocumentCollaboration
from app.storage.models.llm_audit_log import LLMAuditLog
from app.storage.models.note import Note, NoteCategory
from app.storage.models.project import Project
from app.storage.models.retrieval_chapter_index_state import RetrievalChapterIndexState
from app.storage.models.volume import Volume
from app.storage.models.world_info import WorldInfo
from app.storage.models.world_info_entry import WorldInfoEntry

MANIFEST_FILENAME = ".openfic-manifest.json"
PROJECT_META_FILENAME = "project.json"
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_PENDING_GIT_SYNCS_KEY = "_pending_git_syncs"

_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_COMMIT_REF_RE = re.compile(r"^[A-Za-z0-9._/~^-]{1,128}$")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"
)

_project_locks: dict[str, asyncio.Lock] = {}
_background_tasks: set[asyncio.Task[None]] = set()


class GitUnavailableError(RuntimeError):
    """Raised when the git executable is not available on the host."""


class GitCommandError(RuntimeError):
    """Raised when a git command exits with a non-zero status."""

    def __init__(self, message: str, *, stderr: str = "", returncode: int = 1) -> None:
        super().__init__(message)
        self.stderr = stderr
        self.returncode = returncode


@dataclass(frozen=True)
class PendingGitSync:
    project_id: str
    source: str = "manual"
    action: str = "sync"
    summary: str = ""
    chapter_id: str | None = None
    chapter_title: str | None = None


@dataclass(frozen=True)
class GitCommitInfo:
    sha: str
    short_sha: str
    message: str
    body: str
    author: str
    timestamp: str
    source: str = "manual"
    action: str = "sync"
    chapter_id: str | None = None
    chapter_title: str | None = None
    files_changed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class GitStatusInfo:
    git_available: bool
    initialized: bool
    repo_path: str
    branch: str
    head_commit: GitCommitInfo | None
    commit_count: int
    has_changes: bool
    remote_name: str | None
    remote_url: str | None


@dataclass(frozen=True)
class GitDiffLine:
    type: str  # "context" | "add" | "delete"
    content: str
    old_line: int | None
    new_line: int | None


@dataclass(frozen=True)
class GitDiffHunk:
    header: str
    old_start: int
    old_lines: int
    new_start: int
    new_lines: int
    lines: list[GitDiffLine]


@dataclass(frozen=True)
class GitDiffFile:
    path: str
    old_path: str | None
    status: str  # "modified" | "added" | "deleted" | "renamed"
    additions: int
    deletions: int
    hunks: list[GitDiffHunk]


@dataclass(frozen=True)
class GitDiffResult:
    from_commit: str
    to_commit: str
    files: list[GitDiffFile]
    patch: str


@dataclass(frozen=True)
class GitRemoteInfo:
    name: str
    url: str | None
    configured: bool


@dataclass(frozen=True)
class GitRemoteActionResult:
    success: bool
    message: str
    output: str
    synced_to_db: bool = False


@dataclass
class _ProjectSnapshot:
    project_id: str
    title: str
    description: str | None
    volumes: list[dict[str, Any]]
    chapters: list[dict[str, Any]]
    characters: list[dict[str, Any]]
    character_relationships: list[dict[str, Any]]
    world_info: dict[str, Any] | None
    world_info_entries: list[dict[str, Any]]
    note_categories: list[dict[str, Any]]
    notes: list[dict[str, Any]]


def _get_project_lock(project_id: str) -> asyncio.Lock:
    lock = _project_locks.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _project_locks[project_id] = lock
    return lock


def _validate_project_id(project_id: str) -> str:
    if not _SAFE_PROJECT_ID_RE.match(project_id):
        raise ValueError(f"无效的项目 ID: {project_id}")
    return project_id


def _validate_remote_name(name: str) -> str:
    cleaned = name.strip()
    if not _SAFE_REMOTE_NAME_RE.match(cleaned) or cleaned.startswith("-"):
        raise ValueError(f"无效的 remote 名称: {name}")
    return cleaned


_SCP_REMOTE_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9._-]{2,}|\[[0-9a-fA-F:]+\]):(?!//|:).+$"
)
_FORBIDDEN_REMOTE_PREFIXES = ("ext::", "fd::")


def _is_non_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _validate_remote_host_not_private(host: str) -> None:
    cleaned_host = host.strip().strip("[]").lower()
    if not cleaned_host or cleaned_host in ("localhost", "localhost.localdomain"):
        raise ValueError("不允许配置指向本机或内网地址的 Git Remote")
    if _is_non_public_ip(cleaned_host):
        raise ValueError("不允许配置指向本机或内网地址的 Git Remote")
    try:
        infos = socket.getaddrinfo(cleaned_host, None, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_non_public_ip(str(sockaddr[0])):
            raise ValueError("不允许配置解析至本机或内网地址的 Git Remote")


def _validate_remote_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Remote URL 不能为空")
    if cleaned.startswith("-") or any(ch in cleaned for ch in ("\n", "\r", "\x00")):
        raise ValueError("无效的 Remote URL")
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in _FORBIDDEN_REMOTE_PREFIXES):
        raise ValueError("不允许使用该 Git Remote 协议")

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "file":
        if settings.git_allow_private_remotes:
            return cleaned
        raise ValueError(
            "仅支持 https/http/ssh/git 协议的公开 Remote URL（如需使用本地或内网仓库请开启 git_allow_private_remotes）"
        )
    if scheme in ("https", "http", "ssh", "git") and parsed.netloc:
        if not parsed.hostname:
            raise ValueError("无效的 Remote URL：缺少主机名")
        if not settings.git_allow_private_remotes:
            _validate_remote_host_not_private(parsed.hostname)
        return cleaned

    scp_match = _SCP_REMOTE_RE.match(cleaned)
    if scp_match:
        if not settings.git_allow_private_remotes:
            _validate_remote_host_not_private(scp_match.group(1))
        return cleaned

    if settings.git_allow_private_remotes and not scheme:
        return cleaned

    raise ValueError(
        "仅支持 https/http/ssh/git 协议的公开 Remote URL（如需使用本地或内网仓库请开启 git_allow_private_remotes）"
    )


def _resolve_safe_repo_path(repo_dir: Path, rel_path: str) -> Path:
    """Resolve a relative path strictly inside repo_dir, rejecting traversal and symlinks."""
    if not rel_path or "\x00" in rel_path:
        raise ValueError(f"非法的仓库内路径: {rel_path!r}")
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise ValueError(f"不允许绝对路径: {rel_path}")
    parts = candidate.parts
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError(f"非法的仓库内路径: {rel_path}")

    repo_root = repo_dir.resolve()
    current = repo_root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"仓库内不允许符号链接路径: {rel_path}")
    resolved = current.resolve()
    if repo_root not in resolved.parents:
        raise ValueError(f"路径越界: {rel_path}")
    return resolved


def _validate_commit_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_COMMIT_REF_RE.match(cleaned):
        raise ValueError(f"无效的 Git 提交引用: {ref}")
    return cleaned


def _repo_dir_for_project(project_id: str) -> Path:
    safe_id = _validate_project_id(project_id)
    base = settings.git_repos_dir.resolve()
    repo_dir = (base / safe_id).resolve()
    if base not in repo_dir.parents:
        raise ValueError("非法的项目仓库路径")
    return repo_dir


def _sanitize_filename(name: str, fallback: str = "untitled", max_len: int = 60) -> str:
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", name or "").strip()
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(". ")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or fallback


def _count_words(text: str) -> int:
    if not text:
        return 0
    chinese_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    text_without_chinese = re.sub(r"[\u4e00-\u9fff]", " ", text)
    english_count = len([w for w in text_without_chinese.split() if w.strip()])
    return chinese_count + english_count


def is_git_available() -> bool:
    return shutil.which("git") is not None


async def _run_git(
    repo_dir: Path,
    *args: str,
    check: bool = True,
    timeout: float = 60.0,
) -> tuple[int, str, str]:
    if not is_git_available():
        raise GitUnavailableError("系统未安装 git，无法执行版本管理操作")

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C.UTF-8")

    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(repo_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise GitCommandError(f"git {' '.join(args)} 执行超时", returncode=-1) from exc

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    returncode = proc.returncode if proc.returncode is not None else 1
    if check and returncode != 0:
        raise GitCommandError(
            stderr.strip() or f"git {' '.join(args)} 执行失败 (exit={returncode})",
            stderr=stderr,
            returncode=returncode,
        )
    return returncode, stdout, stderr


async def _ensure_repo_unlocked(project_id: str) -> Path:
    repo_dir = _repo_dir_for_project(project_id)
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_dir = repo_dir / ".git"
    if not git_dir.exists():
        rc, _, _ = await _run_git(repo_dir, "init", "-b", "main", check=False)
        if rc != 0:
            await _run_git(repo_dir, "init", check=True)
            await _run_git(repo_dir, "symbolic-ref", "HEAD", "refs/heads/main", check=False)

    # Always enforce UTF-8 non-escaped paths for Chinese filenames, disable symlinks, and set local identity
    await _run_git(repo_dir, "config", "core.quotepath", "false", check=True)
    await _run_git(repo_dir, "config", "core.symlinks", "false", check=True)
    await _run_git(repo_dir, "config", "i18n.commitEncoding", "utf-8", check=True)
    await _run_git(repo_dir, "config", "i18n.logOutputEncoding", "utf-8", check=True)
    await _run_git(repo_dir, "config", "user.name", "OpenFic", check=True)
    await _run_git(repo_dir, "config", "user.email", "openfic@local", check=True)

    gitignore_path = repo_dir / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text(".DS_Store\nThumbs.db\n*.tmp\n", encoding="utf-8")

    return repo_dir


async def ensure_repo(project_id: str) -> Path:
    async with _get_project_lock(project_id):
        return await _ensure_repo_unlocked(project_id)


async def _load_project_snapshot(
    session: AsyncSession,
    project_id: str,
) -> _ProjectSnapshot | None:
    project = await session.get(Project, project_id)
    if project is None:
        return None

    volumes = list(
        (
            await session.execute(
                select(Volume)
                .where(col(Volume.project_id) == project_id)
                .order_by(col(Volume.order), col(Volume.created_at))
            )
        )
        .scalars()
        .all()
    )
    chapters = list(
        (
            await session.execute(
                select(Chapter)
                .where(col(Chapter.project_id) == project_id)
                .order_by(col(Chapter.order), col(Chapter.created_at))
            )
        )
        .scalars()
        .all()
    )
    characters = list(
        (
            await session.execute(
                select(Character)
                .where(col(Character.project_id) == project_id)
                .order_by(col(Character.created_at), col(Character.id))
            )
        )
        .scalars()
        .all()
    )
    character_relationships = list(
        (
            await session.execute(
                select(CharacterRelationship)
                .where(col(CharacterRelationship.project_id) == project_id)
                .order_by(col(CharacterRelationship.id))
            )
        )
        .scalars()
        .all()
    )
    world_info = (
        await session.execute(
            select(WorldInfo).where(col(WorldInfo.project_id) == project_id)
        )
    ).scalar_one_or_none()
    world_info_entries: list[WorldInfoEntry] = []
    if world_info is not None:
        world_info_entries = list(
            (
                await session.execute(
                    select(WorldInfoEntry)
                    .where(col(WorldInfoEntry.world_info_id) == world_info.id)
                    .order_by(col(WorldInfoEntry.order), col(WorldInfoEntry.uid))
                )
            )
            .scalars()
            .all()
        )
    note_categories = list(
        (
            await session.execute(
                select(NoteCategory)
                .where(col(NoteCategory.project_id) == project_id)
                .order_by(col(NoteCategory.created_at), col(NoteCategory.id))
            )
        )
        .scalars()
        .all()
    )
    notes = list(
        (
            await session.execute(
                select(Note)
                .where(col(Note.project_id) == project_id)
                .order_by(col(Note.created_at), col(Note.id))
            )
        )
        .scalars()
        .all()
    )

    return _ProjectSnapshot(
        project_id=project.id,
        title=project.title,
        description=project.description,
        volumes=[
            {
                "id": v.id,
                "title": v.title,
                "description": v.description,
                "order": v.order,
            }
            for v in volumes
        ],
        chapters=[
            {
                "id": c.id,
                "volume_id": c.volume_id,
                "title": c.title,
                "content": c.content,
                "word_count": c.word_count,
                "order": c.order,
            }
            for c in chapters
        ],
        characters=[
            {
                "id": ch.id,
                "name": ch.name,
                "description": ch.description,
                "is_favorited": ch.is_favorited,
                "image_path": ch.image_path,
                "graph_x": ch.graph_x,
                "graph_y": ch.graph_y,
            }
            for ch in characters
        ],
        character_relationships=[
            {
                "id": rel.id,
                "source_character_id": rel.source_character_id,
                "target_character_id": rel.target_character_id,
                "name": rel.name,
                "description": rel.description or "",
            }
            for rel in character_relationships
        ],
        world_info=(
            {
                "id": world_info.id,
                "name": world_info.name,
                "description": world_info.description,
            }
            if world_info is not None
            else None
        ),
        world_info_entries=[
            {
                "id": e.id,
                "uid": e.uid,
                "name": e.name,
                "order": e.order,
                "content": e.content,
                "token_count": e.token_count,
                "is_enabled": e.is_enabled,
            }
            for e in world_info_entries
        ],
        note_categories=[
            {
                "id": cat.id,
                "parent_id": cat.parent_id,
                "title": cat.title,
            }
            for cat in note_categories
        ],
        notes=[
            {
                "id": n.id,
                "category_id": n.category_id,
                "title": n.title,
                "content": n.content,
                "is_locked": n.is_locked,
                "is_hidden": n.is_hidden,
            }
            for n in notes
        ],
    )


def _write_snapshot_to_worktree(repo_dir: Path, snapshot: _ProjectSnapshot) -> dict[str, Any]:
    """Materialize a project snapshot into UTF-8 Markdown files and manifest."""
    for managed_dir in ("chapters", "settings", "notes"):
        target = repo_dir / managed_dir
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
    for managed_file in (PROJECT_META_FILENAME, MANIFEST_FILENAME):
        target_file = repo_dir / managed_file
        if target_file.is_symlink():
            target_file.unlink()

    used_paths: set[str] = set()

    def _unique_rel_path(directory: str, stem: str, item_id: str, ext: str = ".md") -> str:
        candidate = f"{directory}/{stem}{ext}" if directory else f"{stem}{ext}"
        if candidate in used_paths:
            candidate = (
                f"{directory}/{stem}_{item_id[:6]}{ext}"
                if directory
                else f"{stem}_{item_id[:6]}{ext}"
            )
        used_paths.add(candidate)
        return candidate

    def _write_text(rel_path: str, content: str) -> None:
        full_path = _resolve_safe_repo_path(repo_dir, rel_path)
        full_path.parent.mkdir(parents=True, exist_ok=True)
        if full_path.is_symlink():
            full_path.unlink()
        full_path.write_text(content, encoding="utf-8", newline="\n")

    # Project metadata
    project_meta = {
        "id": snapshot.project_id,
        "title": snapshot.title,
        "description": snapshot.description,
    }
    _write_text(
        PROJECT_META_FILENAME,
        json.dumps(project_meta, ensure_ascii=False, indent=2) + "\n",
    )

    # Volumes & Chapters (sequentially numbered UTF-8 Markdown files)
    volume_dirs: dict[str, str] = {}
    manifest_volumes: list[dict[str, Any]] = []
    chapters_by_volume: dict[str, list[dict[str, Any]]] = {}
    for ch in snapshot.chapters:
        chapters_by_volume.setdefault(ch["volume_id"], []).append(ch)
    for ch_list in chapters_by_volume.values():
        ch_list.sort(key=lambda item: (item["order"], item["id"]))

    manifest_chapters: list[dict[str, Any]] = []
    for vol_idx, vol in enumerate(snapshot.volumes, start=1):
        vol_dir_name = f"{vol_idx:03d}_{_sanitize_filename(vol['title'], f'volume_{vol_idx}')}"
        vol_rel_dir = f"chapters/{vol_dir_name}"
        volume_dirs[vol["id"]] = vol_rel_dir
        manifest_volumes.append(
            {
                "id": vol["id"],
                "title": vol["title"],
                "description": vol["description"],
                "order": vol["order"],
                "dir": vol_rel_dir,
            }
        )
        for ch_idx, ch in enumerate(chapters_by_volume.get(vol["id"], []), start=1):
            stem = f"{ch_idx:03d}_{_sanitize_filename(ch['title'], f'chapter_{ch_idx}')}"
            rel_path = _unique_rel_path(vol_rel_dir, stem, ch["id"])
            _write_text(rel_path, ch["content"])
            manifest_chapters.append(
                {
                    "id": ch["id"],
                    "volume_id": ch["volume_id"],
                    "title": ch["title"],
                    "order": ch["order"],
                    "word_count": ch["word_count"],
                    "path": rel_path,
                }
            )

    # Characters
    manifest_characters: list[dict[str, Any]] = []
    for idx, ch in enumerate(snapshot.characters, start=1):
        stem = f"{idx:03d}_{_sanitize_filename(ch['name'], f'character_{idx}')}"
        rel_path = _unique_rel_path("settings/characters", stem, ch["id"])
        _write_text(rel_path, ch["description"])
        manifest_characters.append(
            {
                "id": ch["id"],
                "name": ch["name"],
                "is_favorited": ch["is_favorited"],
                "image_path": ch["image_path"],
                "graph_x": ch["graph_x"],
                "graph_y": ch["graph_y"],
                "path": rel_path,
            }
        )

    if snapshot.character_relationships:
        _write_text(
            "settings/character_relationships.json",
            json.dumps(snapshot.character_relationships, ensure_ascii=False, indent=2) + "\n",
        )

    # World info entries
    manifest_world_entries: list[dict[str, Any]] = []
    for idx, entry in enumerate(snapshot.world_info_entries, start=1):
        stem = f"{idx:03d}_{_sanitize_filename(entry['name'], f'entry_{idx}')}"
        rel_path = _unique_rel_path("settings/world_info", stem, entry["id"])
        _write_text(rel_path, entry["content"])
        manifest_world_entries.append(
            {
                "id": entry["id"],
                "uid": entry["uid"],
                "name": entry["name"],
                "order": entry["order"],
                "token_count": entry["token_count"],
                "is_enabled": entry["is_enabled"],
                "path": rel_path,
            }
        )

    # Notes
    manifest_notes: list[dict[str, Any]] = []
    for idx, note in enumerate(snapshot.notes, start=1):
        stem = f"{idx:03d}_{_sanitize_filename(note['title'], f'note_{idx}')}"
        rel_path = _unique_rel_path("notes", stem, note["id"])
        _write_text(rel_path, note["content"])
        manifest_notes.append(
            {
                "id": note["id"],
                "category_id": note["category_id"],
                "title": note["title"],
                "is_locked": note["is_locked"],
                "is_hidden": note["is_hidden"],
                "path": rel_path,
            }
        )

    manifest: dict[str, Any] = {
        "version": 1,
        "project": project_meta,
        "volumes": manifest_volumes,
        "chapters": manifest_chapters,
        "characters": manifest_characters,
        "character_relationships": snapshot.character_relationships,
        "world_info": snapshot.world_info,
        "world_info_entries": manifest_world_entries,
        "note_categories": snapshot.note_categories,
        "notes": manifest_notes,
    }
    _write_text(
        MANIFEST_FILENAME,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )
    return manifest


def _format_commit_message(
    *,
    source: str,
    action: str,
    summary: str = "",
    chapter_id: str | None = None,
    chapter_title: str | None = None,
) -> tuple[str, str]:
    source_labels = {
        "manual": "Manual",
        "agent": "Agent",
        "rollback": "Rollback",
        "sync": "Sync",
        "pull": "Pull",
    }
    action_labels = {
        "create": "Create chapter",
        "edit": "Edit chapter",
        "delete": "Delete chapter",
        "restore": "Restore chapter",
        "move": "Move chapter",
        "reorder": "Reorder chapters",
        "rollback_project": "Restore project",
        "update_settings": "Update settings",
        "update_note": "Update note",
        "sync": "Sync project snapshot",
    }
    tag = source_labels.get(source, source.capitalize() or "Sync")
    verb = action_labels.get(action, action or "Update")
    if summary.strip():
        subject = f"[{tag}] {summary.strip()}"
    elif chapter_title:
        subject = f"[{tag}] {verb}: {chapter_title}"
    else:
        subject = f"[{tag}] {verb}"

    trailers = [
        f"Source: {source}",
        f"Action: {action}",
    ]
    if chapter_id:
        trailers.append(f"Chapter-Id: {chapter_id}")
    if chapter_title:
        trailers.append(f"Chapter-Title: {chapter_title}")
    if summary.strip():
        trailers.append(f"Summary: {summary.strip()}")

    return subject, "\n".join(trailers)


def _parse_commit_trailers(body: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in body.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key_norm = key.strip().lower()
        if key_norm in {"source", "action", "chapter-id", "chapter-title", "summary"}:
            result[key_norm] = value.strip()
    return result


async def _parse_git_log(
    repo_dir: Path,
    extra_args: list[str],
) -> list[GitCommitInfo]:
    record_sep = "\x1e"
    field_sep = "\x1f"
    fmt = f"{record_sep}%H{field_sep}%h{field_sep}%s{field_sep}%b{field_sep}%an{field_sep}%aI{field_sep}"
    rc, stdout, _ = await _run_git(
        repo_dir,
        "log",
        f"--format={fmt}",
        "--name-only",
        *extra_args,
        check=False,
    )
    if rc != 0 or not stdout.strip():
        return []

    commits: list[GitCommitInfo] = []
    for raw_record in stdout.split(record_sep):
        if not raw_record.strip():
            continue
        parts = raw_record.split(field_sep)
        if len(parts) < 7:
            continue
        sha, short_sha, subject, body, author, timestamp = parts[:6]
        files_block = parts[6]
        files_changed = [
            line.strip()
            for line in files_block.splitlines()
            if line.strip() and line.strip() != MANIFEST_FILENAME
        ]
        trailers = _parse_commit_trailers(body)
        commits.append(
            GitCommitInfo(
                sha=sha.strip(),
                short_sha=short_sha.strip(),
                message=subject.strip(),
                body=body.strip(),
                author=author.strip(),
                timestamp=timestamp.strip(),
                source=trailers.get("source", "manual"),
                action=trailers.get("action", "sync"),
                chapter_id=trailers.get("chapter-id"),
                chapter_title=trailers.get("chapter-title"),
                files_changed=files_changed,
            )
        )
    return commits


async def _has_commits(repo_dir: Path) -> bool:
    rc, _, _ = await _run_git(repo_dir, "rev-parse", "--verify", "HEAD", check=False)
    return rc == 0


async def _current_branch(repo_dir: Path) -> str:
    rc, stdout, _ = await _run_git(
        repo_dir, "symbolic-ref", "--short", "HEAD", check=False
    )
    if rc == 0 and stdout.strip():
        return stdout.strip()
    return "main"


async def _read_manifest_at_commit(repo_dir: Path, commit_ref: str) -> dict[str, Any]:
    ref = _validate_commit_ref(commit_ref)
    rc, stdout, stderr = await _run_git(
        repo_dir, "show", f"{ref}:{MANIFEST_FILENAME}", check=False
    )
    if rc != 0:
        raise NotFoundError(f"提交 {commit_ref} 中不存在项目快照清单: {stderr.strip()}")
    data = json.loads(stdout)
    if not isinstance(data, dict):
        raise ValueError("项目快照清单格式无效")
    return data


async def _read_file_at_commit(repo_dir: Path, commit_ref: str, rel_path: str) -> str:
    ref = _validate_commit_ref(commit_ref)
    rc, stdout, stderr = await _run_git(
        repo_dir, "show", f"{ref}:{rel_path}", check=False
    )
    if rc != 0:
        raise NotFoundError(f"提交 {commit_ref} 中不存在文件 {rel_path}: {stderr.strip()}")
    return stdout


async def sync_and_commit(
    project_id: str,
    *,
    source: str = "manual",
    action: str = "sync",
    summary: str = "",
    chapter_id: str | None = None,
    chapter_title: str | None = None,
    session: AsyncSession | None = None,
) -> GitCommitInfo | None:
    """Sync project DB state to its local Git repo and commit if changed."""
    _validate_project_id(project_id)

    async with _get_project_lock(project_id):
        # Load snapshot in a short read-only DB session and close it BEFORE git I/O
        if session is not None:
            snapshot = await _load_project_snapshot(session, project_id)
        else:
            from app.storage.database import create_session

            read_session = await create_session()
            try:
                snapshot = await _load_project_snapshot(read_session, project_id)
            finally:
                await read_session.close()

        if snapshot is None:
            return None

        repo_dir = await _ensure_repo_unlocked(project_id)
        _write_snapshot_to_worktree(repo_dir, snapshot)

        _, status_out, _ = await _run_git(repo_dir, "status", "--porcelain", check=True)
        if not status_out.strip():
            return None

        await _run_git(repo_dir, "add", "-A", check=True)
        subject, body = _format_commit_message(
            source=source,
            action=action,
            summary=summary,
            chapter_id=chapter_id,
            chapter_title=chapter_title,
        )
        await _run_git(repo_dir, "commit", "-m", subject, "-m", body, check=True)
        commits = await _parse_git_log(repo_dir, ["-n", "1"])
        return commits[0] if commits else None


def queue_project_git_sync(
    session: AsyncSession,
    project_id: str,
    *,
    source: str = "manual",
    action: str = "sync",
    summary: str = "",
    chapter_id: str | None = None,
    chapter_title: str | None = None,
) -> None:
    """Queue a post-commit async Git sync on the SQLAlchemy session."""
    if not settings.git_auto_sync_enabled or not isinstance(session.info, dict):
        return
    pending = session.info.setdefault(_PENDING_GIT_SYNCS_KEY, [])
    if isinstance(pending, list):
        pending.append(
            PendingGitSync(
                project_id=project_id,
                source=source,
                action=action,
                summary=summary,
                chapter_id=chapter_id,
                chapter_title=chapter_title,
            )
        )


def discard_queued_git_syncs(session: AsyncSession) -> None:
    if isinstance(session.info, dict):
        session.info.pop(_PENDING_GIT_SYNCS_KEY, None)


async def _run_background_sync(item: PendingGitSync) -> None:
    try:
        await sync_and_commit(
            item.project_id,
            source=item.source,
            action=item.action,
            summary=item.summary,
            chapter_id=item.chapter_id,
            chapter_title=item.chapter_title,
        )
    except Exception as exc:
        logger.warning(
            f"Background git sync failed for project {item.project_id}: {exc}"
        )


def flush_queued_git_syncs(session: AsyncSession) -> None:
    """Schedule queued Git syncs AFTER the SQLite transaction has committed."""
    if not isinstance(session.info, dict):
        return
    pending = session.info.pop(_PENDING_GIT_SYNCS_KEY, None)
    if not isinstance(pending, list) or not pending:
        return
    if not settings.git_auto_sync_enabled or not is_git_available():
        return

    # Coalesce multiple events for the same project in one commit, keeping latest metadata
    by_project: dict[str, PendingGitSync] = {}
    for item in pending:
        if isinstance(item, PendingGitSync):
            by_project[item.project_id] = item

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    for item in by_project.values():
        task = loop.create_task(_run_background_sync(item))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def drain_pending_git_tasks() -> None:
    """Await all currently scheduled background Git sync tasks."""
    while _background_tasks:
        tasks = list(_background_tasks)
        await asyncio.gather(*tasks, return_exceptions=True)


async def delete_project_repo(project_id: str) -> None:
    """Remove a project's local Git repository directory if it exists."""
    try:
        repo_dir = _repo_dir_for_project(project_id)
    except ValueError:
        return
    async with _get_project_lock(project_id):
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)


async def get_status(project_id: str) -> GitStatusInfo:
    repo_dir = _repo_dir_for_project(project_id)
    available = is_git_available()
    initialized = available and (repo_dir / ".git").exists()
    if not initialized:
        return GitStatusInfo(
            git_available=available,
            initialized=False,
            repo_path=str(repo_dir),
            branch="main",
            head_commit=None,
            commit_count=0,
            has_changes=False,
            remote_name=None,
            remote_url=None,
        )

    async with _get_project_lock(project_id):
        branch = await _current_branch(repo_dir)
        has_head = await _has_commits(repo_dir)
        head_commit: GitCommitInfo | None = None
        commit_count = 0
        if has_head:
            commits = await _parse_git_log(repo_dir, ["-n", "1"])
            head_commit = commits[0] if commits else None
            rc, count_out, _ = await _run_git(
                repo_dir, "rev-list", "--count", "HEAD", check=False
            )
            if rc == 0 and count_out.strip().isdigit():
                commit_count = int(count_out.strip())

        _, status_out, _ = await _run_git(repo_dir, "status", "--porcelain", check=False)
        remote_info = await _get_remote_unlocked(repo_dir, "origin")

        return GitStatusInfo(
            git_available=available,
            initialized=True,
            repo_path=str(repo_dir),
            branch=branch,
            head_commit=head_commit,
            commit_count=commit_count,
            has_changes=bool(status_out.strip()),
            remote_name=remote_info.name if remote_info.configured else None,
            remote_url=remote_info.url,
        )


async def list_commits(
    project_id: str,
    *,
    chapter_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[GitCommitInfo]:
    repo_dir = _repo_dir_for_project(project_id)
    if not is_git_available() or not (repo_dir / ".git").exists():
        return []

    safe_limit = max(1, min(limit, 200))
    safe_offset = max(0, offset)

    async with _get_project_lock(project_id):
        if not await _has_commits(repo_dir):
            return []

        if not chapter_id:
            return await _parse_git_log(
                repo_dir,
                [f"--skip={safe_offset}", f"-n{safe_limit}"],
            )

        # Single-chapter history: combine commits mentioning Chapter-Id trailer
        # AND commits touching the chapter's current file path (with --follow).
        candidate_shas: list[str] = []
        seen: set[str] = set()

        def _add_commits(items: list[GitCommitInfo], store: dict[str, GitCommitInfo]) -> None:
            for item in items:
                if item.sha not in seen:
                    seen.add(item.sha)
                    candidate_shas.append(item.sha)
                    store[item.sha] = item

        commit_map: dict[str, GitCommitInfo] = {}

        # 1. Current path via manifest (tracks edits & renames via --follow)
        manifest_path = repo_dir / MANIFEST_FILENAME
        chapter_rel_path: str | None = None
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                for ch in manifest.get("chapters", []):
                    if ch.get("id") == chapter_id and isinstance(ch.get("path"), str):
                        chapter_rel_path = ch["path"]
                        break
            except Exception:
                chapter_rel_path = None

        if chapter_rel_path:
            path_commits = await _parse_git_log(
                repo_dir, ["--follow", "--", chapter_rel_path]
            )
            verified_path_commits: list[GitCommitInfo] = []
            for item in path_commits:
                if item.chapter_id == chapter_id:
                    verified_path_commits.append(item)
                    continue
                matched = False
                for ref in (item.sha, f"{item.sha}^"):
                    try:
                        commit_manifest = await _read_manifest_at_commit(repo_dir, ref)
                    except Exception:
                        continue
                    if any(
                        ch.get("id") == chapter_id
                        for ch in (commit_manifest.get("chapters") or [])
                    ):
                        matched = True
                        break
                if matched:
                    verified_path_commits.append(item)
            _add_commits(verified_path_commits, commit_map)

        # 2. Trailer match (catches deletions and rollbacks even if file is currently gone)
        grep_commits = await _parse_git_log(
            repo_dir, [f"--grep=Chapter-Id: {chapter_id}", "--fixed-strings"]
        )
        _add_commits(grep_commits, commit_map)

        if not commit_map:
            return []

        # Preserve reverse chronological order from git rev-list
        rc, rev_out, _ = await _run_git(repo_dir, "rev-list", "HEAD", check=False)
        order_index = {
            sha.strip(): idx for idx, sha in enumerate(rev_out.splitlines()) if sha.strip()
        }
        ordered = sorted(
            commit_map.values(),
            key=lambda c: order_index.get(c.sha, 10**9),
        )
        return ordered[safe_offset : safe_offset + safe_limit]


def _parse_unified_diff(patch: str) -> list[GitDiffFile]:
    files: list[GitDiffFile] = []
    current_file: dict[str, Any] | None = None
    current_hunk: dict[str, Any] | None = None
    old_line = 0
    new_line = 0

    def _flush_hunk() -> None:
        nonlocal current_hunk
        if current_file is not None and current_hunk is not None:
            current_file["hunks"].append(
                GitDiffHunk(
                    header=current_hunk["header"],
                    old_start=current_hunk["old_start"],
                    old_lines=current_hunk["old_lines"],
                    new_start=current_hunk["new_start"],
                    new_lines=current_hunk["new_lines"],
                    lines=current_hunk["lines"],
                )
            )
        current_hunk = None

    def _flush_file() -> None:
        nonlocal current_file
        _flush_hunk()
        if current_file is not None:
            files.append(
                GitDiffFile(
                    path=current_file["path"],
                    old_path=current_file["old_path"],
                    status=current_file["status"],
                    additions=current_file["additions"],
                    deletions=current_file["deletions"],
                    hunks=current_file["hunks"],
                )
            )
        current_file = None

    for raw_line in patch.splitlines():
        if raw_line.startswith("diff --git "):
            _flush_file()
            rest = raw_line[len("diff --git ") :]
            old_p = None
            new_p = rest
            if " b/" in rest:
                a_part, b_part = rest.split(" b/", 1)
                old_p = a_part[2:] if a_part.startswith("a/") else a_part
                new_p = b_part
            current_file = {
                "path": new_p,
                "old_path": old_p if old_p != new_p else None,
                "status": "modified",
                "additions": 0,
                "deletions": 0,
                "hunks": [],
            }
            continue

        if current_file is None:
            continue

        if raw_line.startswith("new file mode "):
            current_file["status"] = "added"
            continue
        if raw_line.startswith("deleted file mode "):
            current_file["status"] = "deleted"
            continue
        if raw_line.startswith("rename from "):
            current_file["status"] = "renamed"
            current_file["old_path"] = raw_line[len("rename from ") :]
            continue
        if raw_line.startswith("rename to "):
            current_file["status"] = "renamed"
            current_file["path"] = raw_line[len("rename to ") :]
            continue
        if current_hunk is None and (
            raw_line.startswith("--- ") or raw_line.startswith("+++ ")
        ):
            continue

        hunk_match = _HUNK_HEADER_RE.match(raw_line)
        if hunk_match:
            _flush_hunk()
            old_start = int(hunk_match.group(1))
            old_count = int(hunk_match.group(2) or "1")
            new_start = int(hunk_match.group(3))
            new_count = int(hunk_match.group(4) or "1")
            old_line = old_start
            new_line = new_start
            current_hunk = {
                "header": raw_line,
                "old_start": old_start,
                "old_lines": old_count,
                "new_start": new_start,
                "new_lines": new_count,
                "lines": [],
            }
            continue

        if current_hunk is None:
            continue

        if raw_line.startswith("+"):
            current_file["additions"] += 1
            current_hunk["lines"].append(
                GitDiffLine(
                    type="add",
                    content=raw_line[1:],
                    old_line=None,
                    new_line=new_line,
                )
            )
            new_line += 1
        elif raw_line.startswith("-"):
            current_file["deletions"] += 1
            current_hunk["lines"].append(
                GitDiffLine(
                    type="delete",
                    content=raw_line[1:],
                    old_line=old_line,
                    new_line=None,
                )
            )
            old_line += 1
        elif raw_line.startswith(" "):
            current_hunk["lines"].append(
                GitDiffLine(
                    type="context",
                    content=raw_line[1:],
                    old_line=old_line,
                    new_line=new_line,
                )
            )
            old_line += 1
            new_line += 1

    _flush_file()
    return files


async def _resolve_commit_sha(repo_dir: Path, ref: str) -> str:
    clean_ref = _validate_commit_ref(ref)
    rc, stdout, stderr = await _run_git(
        repo_dir, "rev-parse", "--verify", f"{clean_ref}^{{commit}}", check=False
    )
    if rc != 0:
        raise NotFoundError(f"找不到 Git 提交: {ref} ({stderr.strip()})")
    return stdout.strip()


async def get_diff(
    project_id: str,
    *,
    from_commit: str | None = None,
    to_commit: str | None = None,
    commit: str | None = None,
    chapter_id: str | None = None,
    file_path: str | None = None,
) -> GitDiffResult:
    repo_dir = _repo_dir_for_project(project_id)
    if not is_git_available() or not (repo_dir / ".git").exists():
        raise NotFoundError("该项目尚未初始化本地 Git 仓库")

    async with _get_project_lock(project_id):
        if commit:
            to_sha = await _resolve_commit_sha(repo_dir, commit)
            rc, parent_out, _ = await _run_git(
                repo_dir, "rev-parse", "--verify", f"{to_sha}^", check=False
            )
            from_sha = parent_out.strip() if rc == 0 else EMPTY_TREE_SHA
        elif from_commit and to_commit:
            from_sha = await _resolve_commit_sha(repo_dir, from_commit)
            to_sha = await _resolve_commit_sha(repo_dir, to_commit)
        else:
            raise ValueError("必须提供 commit 或同时提供 from_commit 和 to_commit")

        pathspecs: list[str] = []
        if file_path:
            cleaned_path = file_path.strip().lstrip("/")
            if ".." in Path(cleaned_path).parts or cleaned_path.startswith("-"):
                raise ValueError("非法的文件路径")
            pathspecs.append(cleaned_path)
        elif chapter_id:
            for ref in (from_sha, to_sha):
                if ref == EMPTY_TREE_SHA:
                    continue
                try:
                    manifest = await _read_manifest_at_commit(repo_dir, ref)
                except Exception:
                    continue
                for ch in manifest.get("chapters", []):
                    if ch.get("id") == chapter_id and isinstance(ch.get("path"), str):
                        if ch["path"] not in pathspecs:
                            pathspecs.append(ch["path"])

        args = ["diff", "--unified=3", "-M", from_sha, to_sha, "--"]
        if pathspecs:
            args.extend(pathspecs)
        else:
            args.extend([".", f":(exclude){MANIFEST_FILENAME}"])

        _, patch, _ = await _run_git(repo_dir, *args, check=True)
        parsed_files = _parse_unified_diff(patch)
        return GitDiffResult(
            from_commit=from_sha,
            to_commit=to_sha,
            files=parsed_files,
            patch=patch,
        )


async def _invalidate_chapter_collaboration(
    session: AsyncSession, chapter_ids: list[str]
) -> None:
    if not chapter_ids:
        return
    rows = list(
        (
            await session.execute(
                select(ChapterCollaboration).where(
                    col(ChapterCollaboration.chapter_id).in_(chapter_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return
    evictions = session.info.setdefault("collaboration_evictions", [])
    for row in rows:
        evictions.append(f"{row.chapter_id}:{row.epoch}")
    await session.execute(
        delete(ChapterCollaboration).where(
            col(ChapterCollaboration.chapter_id).in_(chapter_ids)
        )
    )


async def _invalidate_document_collaboration(
    session: AsyncSession, entity_type: str, entity_ids: list[str]
) -> None:
    if not entity_ids:
        return
    rows = list(
        (
            await session.execute(
                select(DocumentCollaboration).where(
                    col(DocumentCollaboration.entity_type) == entity_type,
                    col(DocumentCollaboration.entity_id).in_(entity_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return
    evictions = session.info.setdefault("collaboration_evictions", [])
    for row in rows:
        room = f"{row.entity_type}:{row.entity_id}:{row.epoch}"
        if room not in evictions:
            evictions.append(room)
    await session.execute(
        delete(DocumentCollaboration).where(
            col(DocumentCollaboration.entity_type) == entity_type,
            col(DocumentCollaboration.entity_id).in_(entity_ids),
        )
    )


async def _refresh_project_and_volume_stats(
    session: AsyncSession, project_id: str
) -> None:
    volumes = list(
        (
            await session.execute(
                select(Volume).where(col(Volume.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    chapters = list(
        (
            await session.execute(
                select(Chapter).where(col(Chapter.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    counts_by_vol: dict[str, int] = {}
    total_words = 0
    for ch in chapters:
        counts_by_vol[ch.volume_id] = counts_by_vol.get(ch.volume_id, 0) + 1
        total_words += ch.word_count

    now = datetime.now(UTC)
    for vol in volumes:
        vol.chapter_count = counts_by_vol.get(vol.id, 0)
        vol.updated_at = now
        session.add(vol)

    project = await session.get(Project, project_id)
    if project is not None:
        project.chapter_count = len(chapters)
        project.word_count = total_words
        project.updated_at = now
        session.add(project)


async def rollback_chapter(
    session: AsyncSession,
    project_id: str,
    *,
    commit: str,
    chapter_id: str,
) -> tuple[Chapter, GitCommitInfo | None]:
    """Restore a single chapter from a specified Git commit safely back into DB."""
    repo_dir = _repo_dir_for_project(project_id)
    if not is_git_available() or not (repo_dir / ".git").exists():
        raise NotFoundError("该项目尚未初始化本地 Git 仓库")

    # Step 1: Read target chapter data from Git under lock (no DB write open yet)
    async with _get_project_lock(project_id):
        target_sha = await _resolve_commit_sha(repo_dir, commit)
        manifest = await _read_manifest_at_commit(repo_dir, target_sha)
        target_entry = next(
            (ch for ch in manifest.get("chapters", []) if ch.get("id") == chapter_id),
            None,
        )
        if target_entry is None:
            raise NotFoundError(f"提交 {target_sha[:7]} 中不包含章节 {chapter_id}")
        content = await _read_file_at_commit(repo_dir, target_sha, target_entry["path"])
        vol_entry = next(
            (
                v
                for v in manifest.get("volumes", [])
                if v.get("id") == target_entry.get("volume_id")
            ),
            None,
        )

    # Step 2: Apply restore safely inside SQLite/PostgreSQL transaction
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError(f"项目不存在: {project_id}")

    now = datetime.now(UTC)
    existing = await session.get(Chapter, chapter_id)
    title = str(target_entry.get("title") or "未命名章节")
    word_count = _count_words(content)

    if existing is not None and existing.project_id == project_id:
        existing.title = title
        existing.content = content
        existing.word_count = word_count
        existing.updated_at = now
        session.add(existing)
        restored_chapter = existing
    else:
        target_volume_id = str(target_entry.get("volume_id") or "")
        volume = await session.get(Volume, target_volume_id) if target_volume_id else None
        if volume is None or volume.project_id != project_id:
            if vol_entry is not None:
                existing_vols = list(
                    (
                        await session.execute(
                            select(Volume).where(col(Volume.project_id) == project_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                max_vol_order = max((v.order for v in existing_vols), default=0)
                volume = Volume(
                    id=str(vol_entry["id"]),
                    project_id=project_id,
                    title=str(vol_entry.get("title") or "正文"),
                    description=vol_entry.get("description"),
                    order=max_vol_order + 1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(volume)
                await session.flush()
            else:
                first_vol = (
                    await session.execute(
                        select(Volume)
                        .where(col(Volume.project_id) == project_id)
                        .order_by(col(Volume.order))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if first_vol is None:
                    first_vol = Volume(
                        project_id=project_id,
                        title="正文",
                        order=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(first_vol)
                    await session.flush()
                volume = first_vol

        vol_chapters = list(
            (
                await session.execute(
                    select(Chapter).where(col(Chapter.volume_id) == volume.id)
                )
            )
            .scalars()
            .all()
        )
        used_orders = {ch.order for ch in vol_chapters}
        desired_order = (
            int(target_entry["order"])
            if target_entry.get("order") is not None
            else 1
        )
        if desired_order in used_orders:
            desired_order = max(used_orders, default=0) + 1

        restored_chapter = Chapter(
            id=chapter_id,
            project_id=project_id,
            volume_id=volume.id,
            title=title,
            content=content,
            word_count=word_count,
            order=desired_order,
            created_at=now,
            updated_at=now,
        )
        session.add(restored_chapter)

    await _invalidate_chapter_collaboration(session, [chapter_id])
    await session.flush()
    await _refresh_project_and_volume_stats(session, project_id)
    await session.commit()

    # Publish collaboration evictions after commit
    if isinstance(session.info, dict) and session.info.get("collaboration_evictions"):
        from app.collaboration.service import publish_committed_updates

        await publish_committed_updates(session)

    # Step 3: Record a forward rollback commit in Git
    new_commit = await sync_and_commit(
        project_id,
        source="rollback",
        action="restore",
        summary=f"Restore chapter '{title}' to {target_sha[:7]}",
        chapter_id=chapter_id,
        chapter_title=title,
        session=session,
    )
    return restored_chapter, new_commit


async def _apply_manifest_to_db(
    session: AsyncSession,
    project_id: str,
    manifest: dict[str, Any],
    file_contents: dict[str, str],
) -> dict[str, int]:
    """Safely reconcile full project DB state to match a manifest + file contents."""
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError(f"项目不存在: {project_id}")

    now = datetime.now(UTC)
    proj_meta = manifest.get("project") or {}
    if isinstance(proj_meta.get("title"), str) and proj_meta["title"].strip():
        project.title = proj_meta["title"].strip()
    if "description" in proj_meta:
        project.description = proj_meta["description"]
    project.updated_at = now
    session.add(project)

    # 1. Reconcile chapters & volumes carefully respecting unique constraints
    existing_chapters = list(
        (
            await session.execute(
                select(Chapter).where(col(Chapter.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    existing_chapter_map = {ch.id: ch for ch in existing_chapters}
    target_chapters = manifest.get("chapters") or []
    target_chapter_ids = {str(ch["id"]) for ch in target_chapters}

    removed_chapter_ids = [
        cid for cid in existing_chapter_map if cid not in target_chapter_ids
    ]
    await _invalidate_chapter_collaboration(
        session, list(existing_chapter_map.keys())
    )
    if removed_chapter_ids:
        await session.execute(
            delete(RetrievalChapterIndexState).where(
                col(RetrievalChapterIndexState.chapter_id).in_(removed_chapter_ids)
            )
        )
        await session.execute(
            delete(ChapterSummary).where(
                col(ChapterSummary.chapter_id).in_(removed_chapter_ids)
            )
        )
        await session.execute(
            update(LLMAuditLog)
            .where(col(LLMAuditLog.chapter_id).in_(removed_chapter_ids))
            .values(chapter_id=None)
        )
        await session.execute(
            delete(Chapter).where(col(Chapter.id).in_(removed_chapter_ids))
        )
        await session.flush()

    # Temporarily shift surviving chapter orders to negative values to avoid unique constraint collisions
    for idx, ch in enumerate(existing_chapters, start=1):
        if ch.id in target_chapter_ids:
            ch.order = -(100000 + idx)
            session.add(ch)
    await session.flush()

    # Reconcile volumes
    existing_volumes = list(
        (
            await session.execute(
                select(Volume).where(col(Volume.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    existing_volume_map = {v.id: v for v in existing_volumes}
    target_volumes = manifest.get("volumes") or []
    target_volume_ids = {str(v["id"]) for v in target_volumes}

    for idx, vol in enumerate(existing_volumes, start=1):
        vol.order = -(100000 + idx)
        session.add(vol)
    await session.flush()

    for vol_idx, vol_data in enumerate(target_volumes, start=1):
        vid = str(vol_data["id"])
        order = (
            int(vol_data["order"])
            if vol_data.get("order") is not None
            else vol_idx
        )
        if vid in existing_volume_map:
            vol = existing_volume_map[vid]
            vol.title = str(vol_data.get("title") or "正文")
            vol.description = vol_data.get("description")
            vol.order = order
            vol.updated_at = now
            session.add(vol)
        else:
            session.add(
                Volume(
                    id=vid,
                    project_id=project_id,
                    title=str(vol_data.get("title") or "正文"),
                    description=vol_data.get("description"),
                    order=order,
                    created_at=now,
                    updated_at=now,
                )
            )
    await session.flush()

    # Upsert chapters
    for ch_idx, ch_data in enumerate(target_chapters, start=1):
        cid = str(ch_data["id"])
        content = file_contents.get(str(ch_data["path"]), "")
        title = str(ch_data.get("title") or "未命名章节")
        order = (
            int(ch_data["order"])
            if ch_data.get("order") is not None
            else ch_idx
        )
        word_count = _count_words(content)
        if cid in existing_chapter_map:
            ch = existing_chapter_map[cid]
            ch.volume_id = str(ch_data["volume_id"])
            ch.title = title
            ch.content = content
            ch.word_count = word_count
            ch.order = order
            ch.updated_at = now
            session.add(ch)
        else:
            session.add(
                Chapter(
                    id=cid,
                    project_id=project_id,
                    volume_id=str(ch_data["volume_id"]),
                    title=title,
                    content=content,
                    word_count=word_count,
                    order=order,
                    created_at=now,
                    updated_at=now,
                )
            )
    await session.flush()

    # Remove volumes no longer in target snapshot (after chapters moved/deleted)
    removed_volume_ids = [
        vid for vid in existing_volume_map if vid not in target_volume_ids
    ]
    if removed_volume_ids:
        await session.execute(
            delete(ChapterSummary).where(
                col(ChapterSummary.volume_id).in_(removed_volume_ids)
            )
        )
        await session.execute(
            delete(Volume).where(col(Volume.id).in_(removed_volume_ids))
        )
        await session.flush()

    # 2. Reconcile characters
    existing_chars = list(
        (
            await session.execute(
                select(Character).where(col(Character.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    existing_char_map = {c.id: c for c in existing_chars}
    target_chars = manifest.get("characters") or []
    target_char_ids = {str(c["id"]) for c in target_chars}
    await _invalidate_document_collaboration(
        session, "character", list(set(existing_char_map.keys()) | target_char_ids)
    )
    removed_char_ids = [cid for cid in existing_char_map if cid not in target_char_ids]
    if removed_char_ids:
        await session.execute(
            delete(CharacterRelationship).where(
                col(CharacterRelationship.source_character_id).in_(removed_char_ids)
                | col(CharacterRelationship.target_character_id).in_(removed_char_ids)
            )
        )
        await session.execute(
            delete(Character).where(col(Character.id).in_(removed_char_ids))
        )
    for c_data in target_chars:
        cid = str(c_data["id"])
        desc = file_contents.get(str(c_data["path"]), "")
        if cid in existing_char_map:
            ch_obj = existing_char_map[cid]
            ch_obj.name = str(c_data.get("name") or "")
            ch_obj.description = desc
            ch_obj.is_favorited = bool(c_data.get("is_favorited", False))
            ch_obj.updated_at = now
            session.add(ch_obj)
        else:
            session.add(
                Character(
                    id=cid,
                    project_id=project_id,
                    name=str(c_data.get("name") or ""),
                    description=desc,
                    is_favorited=bool(c_data.get("is_favorited", False)),
                    image_path=c_data.get("image_path"),
                    graph_x=c_data.get("graph_x"),
                    graph_y=c_data.get("graph_y"),
                    created_at=now,
                    updated_at=now,
                )
            )
    await session.flush()

    # Reconcile character relationships if recorded in manifest
    if "character_relationships" in manifest:
        await session.execute(
            delete(CharacterRelationship).where(
                col(CharacterRelationship.project_id) == project_id
            )
        )
        await session.flush()
        for rel_data in manifest.get("character_relationships") or []:
            src_id = str(rel_data.get("source_character_id") or "")
            dst_id = str(rel_data.get("target_character_id") or "")
            if src_id in target_char_ids and dst_id in target_char_ids and src_id != dst_id:
                if src_id > dst_id:
                    src_id, dst_id = dst_id, src_id
                session.add(
                    CharacterRelationship(
                        id=str(rel_data["id"]),
                        project_id=project_id,
                        source_character_id=src_id,
                        target_character_id=dst_id,
                        name=str(rel_data.get("name") or ""),
                        description=str(rel_data.get("description") or ""),
                    )
                )

    # 3. Reconcile world info entries
    target_world_info = manifest.get("world_info")
    world_info = (
        await session.execute(
            select(WorldInfo).where(col(WorldInfo.project_id) == project_id)
        )
    ).scalar_one_or_none()
    if target_world_info is not None:
        if world_info is None:
            world_info = WorldInfo(
                id=str(target_world_info["id"]),
                project_id=project_id,
                name=str(target_world_info.get("name") or "世界观"),
                description=str(target_world_info.get("description") or ""),
                created_at=now,
                updated_at=now,
            )
            session.add(world_info)
            await session.flush()
        else:
            world_info.name = str(target_world_info.get("name") or world_info.name)
            world_info.description = str(target_world_info.get("description") or "")
            world_info.updated_at = now
            session.add(world_info)

        existing_entries = list(
            (
                await session.execute(
                    select(WorldInfoEntry).where(
                        col(WorldInfoEntry.world_info_id) == world_info.id
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_entry_map = {e.id: e for e in existing_entries}
        target_entries = manifest.get("world_info_entries") or []
        target_entry_ids = {str(e["id"]) for e in target_entries}
        await _invalidate_document_collaboration(
            session,
            "world_entry",
            list(set(existing_entry_map.keys()) | target_entry_ids),
        )
        removed_entry_ids = [
            eid for eid in existing_entry_map if eid not in target_entry_ids
        ]
        if removed_entry_ids:
            await session.execute(
                delete(WorldInfoEntry).where(col(WorldInfoEntry.id).in_(removed_entry_ids))
            )
        for idx, e_data in enumerate(target_entries, start=1):
            eid = str(e_data["id"])
            content = file_contents.get(str(e_data["path"]), "")
            if eid in existing_entry_map:
                entry = existing_entry_map[eid]
                entry.name = str(e_data.get("name") or "")
                entry.content = content
                entry.order = (
                    int(e_data["order"])
                    if e_data.get("order") is not None
                    else idx
                )
                entry.uid = int(e_data.get("uid") or idx)
                entry.token_count = int(e_data.get("token_count") or 0)
                entry.is_enabled = bool(e_data.get("is_enabled", True))
                entry.updated_at = now
                session.add(entry)
            else:
                session.add(
                    WorldInfoEntry(
                        id=eid,
                        world_info_id=world_info.id,
                        uid=int(e_data.get("uid") or idx),
                        name=str(e_data.get("name") or ""),
                        order=(
                            int(e_data["order"])
                            if e_data.get("order") is not None
                            else idx
                        ),
                        content=content,
                        token_count=int(e_data.get("token_count") or 0),
                        is_enabled=bool(e_data.get("is_enabled", True)),
                        created_at=now,
                        updated_at=now,
                    )
                )
    elif world_info is not None:
        existing_entries = list(
            (
                await session.execute(
                    select(WorldInfoEntry).where(
                        col(WorldInfoEntry.world_info_id) == world_info.id
                    )
                )
            )
            .scalars()
            .all()
        )
        if existing_entries:
            await _invalidate_document_collaboration(
                session, "world_entry", [e.id for e in existing_entries]
            )
            await session.execute(
                delete(WorldInfoEntry).where(
                    col(WorldInfoEntry.world_info_id) == world_info.id
                )
            )
        await session.delete(world_info)

    # 4. Reconcile note categories & notes
    existing_cats = list(
        (
            await session.execute(
                select(NoteCategory).where(col(NoteCategory.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    existing_cat_map = {c.id: c for c in existing_cats}
    target_cats = manifest.get("note_categories") or []
    target_cat_ids = {str(c["id"]) for c in target_cats}

    # First insert missing categories with parent_id=None, then set parent_id
    for cat_data in target_cats:
        cid = str(cat_data["id"])
        if cid not in existing_cat_map:
            new_cat = NoteCategory(
                id=cid,
                project_id=project_id,
                parent_id=None,
                title=str(cat_data.get("title") or ""),
                created_at=now,
                updated_at=now,
            )
            session.add(new_cat)
            existing_cat_map[cid] = new_cat
    await session.flush()

    for cat_data in target_cats:
        cid = str(cat_data["id"])
        cat_obj = existing_cat_map[cid]
        cat_obj.title = str(cat_data.get("title") or "")
        parent_id = cat_data.get("parent_id")
        cat_obj.parent_id = parent_id if parent_id in target_cat_ids else None
        cat_obj.updated_at = now
        session.add(cat_obj)
    await session.flush()

    existing_notes = list(
        (
            await session.execute(
                select(Note).where(col(Note.project_id) == project_id)
            )
        )
        .scalars()
        .all()
    )
    existing_note_map = {n.id: n for n in existing_notes}
    target_notes = manifest.get("notes") or []
    target_note_ids = {str(n["id"]) for n in target_notes}
    await _invalidate_document_collaboration(
        session, "note", list(set(existing_note_map.keys()) | target_note_ids)
    )
    removed_note_ids = [nid for nid in existing_note_map if nid not in target_note_ids]
    if removed_note_ids:
        await session.execute(delete(Note).where(col(Note.id).in_(removed_note_ids)))

    for n_data in target_notes:
        nid = str(n_data["id"])
        content = file_contents.get(str(n_data["path"]), "")
        cat_id = n_data.get("category_id")
        safe_cat_id = cat_id if cat_id in target_cat_ids else None
        if nid in existing_note_map:
            note = existing_note_map[nid]
            note.category_id = safe_cat_id
            note.title = str(n_data.get("title") or "")
            note.content = content
            note.is_locked = bool(n_data.get("is_locked", False))
            note.is_hidden = bool(n_data.get("is_hidden", False))
            note.updated_at = now
            session.add(note)
        else:
            session.add(
                Note(
                    id=nid,
                    project_id=project_id,
                    category_id=safe_cat_id,
                    title=str(n_data.get("title") or ""),
                    content=content,
                    is_locked=bool(n_data.get("is_locked", False)),
                    is_hidden=bool(n_data.get("is_hidden", False)),
                    created_at=now,
                    updated_at=now,
                )
            )
    await session.flush()

    removed_cat_ids = [cid for cid in existing_cat_map if cid not in target_cat_ids]
    if removed_cat_ids:
        await session.execute(
            update(NoteCategory)
            .where(col(NoteCategory.id).in_(removed_cat_ids))
            .values(parent_id=None)
        )
        await session.execute(
            delete(NoteCategory).where(col(NoteCategory.id).in_(removed_cat_ids))
        )

    await session.flush()
    await _refresh_project_and_volume_stats(session, project_id)
    return {
        "volumes": len(target_volumes),
        "chapters": len(target_chapters),
        "characters": len(target_chars),
        "world_info_entries": len(manifest.get("world_info_entries") or []),
        "notes": len(target_notes),
    }


async def rollback_project(
    session: AsyncSession,
    project_id: str,
    *,
    commit: str,
) -> tuple[dict[str, int], GitCommitInfo | None]:
    """Restore the entire project state in DB to match a specified Git commit."""
    repo_dir = _repo_dir_for_project(project_id)
    if not is_git_available() or not (repo_dir / ".git").exists():
        raise NotFoundError("该项目尚未初始化本地 Git 仓库")

    # Step 0a: Resolve target commit SHA BEFORE any pre-rollback snapshot advances HEAD
    async with _get_project_lock(project_id):
        target_sha = await _resolve_commit_sha(repo_dir, commit)

    # Step 0b: Preserve any uncommitted DB edits (e.g. notes/settings) before overwriting DB
    await sync_and_commit(
        project_id,
        source="manual",
        action="sync",
        summary=f"Auto-snapshot before project rollback to {target_sha[:7]}",
        session=session,
    )

    # Step 1: Read manifest and all content files from Git under lock
    file_contents: dict[str, str] = {}
    async with _get_project_lock(project_id):
        manifest = await _read_manifest_at_commit(repo_dir, target_sha)
        all_paths = [
            str(item["path"])
            for section in ("chapters", "characters", "world_info_entries", "notes")
            for item in (manifest.get(section) or [])
            if isinstance(item.get("path"), str)
        ]
        for rel_path in all_paths:
            file_contents[rel_path] = await _read_file_at_commit(
                repo_dir, target_sha, rel_path
            )

    # Step 2: Apply restore to DB in a single transaction
    stats = await _apply_manifest_to_db(session, project_id, manifest, file_contents)
    await session.commit()

    if isinstance(session.info, dict) and session.info.get("collaboration_evictions"):
        from app.collaboration.service import publish_committed_updates

        await publish_committed_updates(session)

    # Step 3: Record forward rollback commit in Git
    new_commit = await sync_and_commit(
        project_id,
        source="rollback",
        action="rollback_project",
        summary=f"Restore project to {target_sha[:7]}",
        session=session,
    )
    return stats, new_commit


async def _get_remote_unlocked(repo_dir: Path, name: str = "origin") -> GitRemoteInfo:
    rc, stdout, _ = await _run_git(
        repo_dir, "remote", "get-url", name, check=False
    )
    if rc == 0 and stdout.strip():
        return GitRemoteInfo(name=name, url=stdout.strip(), configured=True)
    return GitRemoteInfo(name=name, url=None, configured=False)


async def get_remote(project_id: str, *, name: str = "origin") -> GitRemoteInfo:
    remote_name = _validate_remote_name(name)
    repo_dir = _repo_dir_for_project(project_id)
    if not is_git_available() or not (repo_dir / ".git").exists():
        return GitRemoteInfo(name=remote_name, url=None, configured=False)
    async with _get_project_lock(project_id):
        return await _get_remote_unlocked(repo_dir, remote_name)


async def configure_remote(
    project_id: str,
    *,
    url: str | None,
    name: str = "origin",
) -> GitRemoteInfo:
    remote_name = _validate_remote_name(name)
    async with _get_project_lock(project_id):
        repo_dir = await _ensure_repo_unlocked(project_id)
        existing = await _get_remote_unlocked(repo_dir, remote_name)
        if url is None or not url.strip():
            if existing.configured:
                await _run_git(repo_dir, "remote", "remove", remote_name, check=True)
            return GitRemoteInfo(name=remote_name, url=None, configured=False)

        clean_url = _validate_remote_url(url)
        if existing.configured:
            await _run_git(
                repo_dir, "remote", "set-url", remote_name, clean_url, check=True
            )
        else:
            await _run_git(
                repo_dir, "remote", "add", remote_name, clean_url, check=True
            )
        return GitRemoteInfo(name=remote_name, url=clean_url, configured=True)


async def push_remote(
    project_id: str,
    *,
    name: str = "origin",
) -> GitRemoteActionResult:
    """Manually push the local branch to the configured remote (never automatic)."""
    remote_name = _validate_remote_name(name)
    async with _get_project_lock(project_id):
        repo_dir = await _ensure_repo_unlocked(project_id)
        remote_info = await _get_remote_unlocked(repo_dir, remote_name)
        if not remote_info.configured or not remote_info.url:
            raise ValueError(f"尚未配置名为 {remote_name} 的 Git Remote")
        _validate_remote_url(remote_info.url)
        if not await _has_commits(repo_dir):
            raise ValueError("当前仓库暂无提交，请先同步快照后再推送")

        branch = await _current_branch(repo_dir)
        rc, stdout, stderr = await _run_git(
            repo_dir, "push", "-u", remote_name, branch, check=False, timeout=120.0
        )
        output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
        if rc != 0:
            raise GitCommandError(
                f"推送失败: {output or f'exit={rc}'}", stderr=stderr, returncode=rc
            )
        return GitRemoteActionResult(
            success=True,
            message=f"已推送分支 {branch} 至 {remote_name}",
            output=output,
        )


async def pull_remote(
    session: AsyncSession,
    project_id: str,
    *,
    name: str = "origin",
) -> GitRemoteActionResult:
    """Manually pull from the configured remote and sync changes back to DB."""
    remote_name = _validate_remote_name(name)
    manifest: dict[str, Any] | None = None
    file_contents: dict[str, str] = {}

    async with _get_project_lock(project_id):
        repo_dir = await _ensure_repo_unlocked(project_id)
        remote_info = await _get_remote_unlocked(repo_dir, remote_name)
        if not remote_info.configured or not remote_info.url:
            raise ValueError(f"尚未配置名为 {remote_name} 的 Git Remote")
        _validate_remote_url(remote_info.url)

        branch = await _current_branch(repo_dir)
        before_head = None
        if await _has_commits(repo_dir):
            _, before_out, _ = await _run_git(repo_dir, "rev-parse", "HEAD", check=False)
            before_head = before_out.strip() or None

        rc, stdout, stderr = await _run_git(
            repo_dir,
            "pull",
            "--ff-only",
            remote_name,
            branch,
            check=False,
            timeout=120.0,
        )
        output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
        if rc != 0:
            raise GitCommandError(
                f"拉取失败: {output or f'exit={rc}'}", stderr=stderr, returncode=rc
            )

        after_head = None
        if await _has_commits(repo_dir):
            _, after_out, _ = await _run_git(repo_dir, "rev-parse", "HEAD", check=False)
            after_head = after_out.strip() or None

        if after_head and after_head != before_head:
            try:
                manifest = await _read_manifest_at_commit(repo_dir, after_head)
                for section in ("chapters", "characters", "world_info_entries", "notes"):
                    for item in manifest.get(section) or []:
                        rel_path = item.get("path")
                        if isinstance(rel_path, str):
                            _resolve_safe_repo_path(repo_dir, rel_path)
                            file_contents[rel_path] = await _read_file_at_commit(
                                repo_dir, after_head, rel_path
                            )
            except Exception:
                if before_head:
                    await _run_git(repo_dir, "reset", "--hard", before_head, check=False)
                raise

    synced_to_db = False
    if manifest is not None:
        await _apply_manifest_to_db(session, project_id, manifest, file_contents)
        await session.commit()
        if isinstance(session.info, dict) and session.info.get("collaboration_evictions"):
            from app.collaboration.service import publish_committed_updates

            await publish_committed_updates(session)
        synced_to_db = True

    return GitRemoteActionResult(
        success=True,
        message=(
            "已从远端拉取更新并同步到数据库"
            if synced_to_db
            else "当前已是最新版本"
        ),
        output=output,
        synced_to_db=synced_to_db,
    )
