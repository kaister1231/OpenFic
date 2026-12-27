# -*- coding: utf-8 -*-
"""Project Git Version Control Router."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas.project_git import (
    GitCommitListResponse,
    GitCommitResponse,
    GitDiffFileResponse,
    GitDiffHunkResponse,
    GitDiffLineResponse,
    GitDiffResponse,
    GitRemoteActionRequest,
    GitRemoteActionResponse,
    GitRemoteConfigRequest,
    GitRemoteResponse,
    GitRollbackChapterRequest,
    GitRollbackChapterResponse,
    GitRollbackProjectRequest,
    GitRollbackProjectResponse,
    GitStatusResponse,
    GitSyncRequest,
    GitSyncResponse,
)
from app.core.errors import NotFoundError
from app.git_versioning import (
    GitCommandError,
    GitCommitInfo,
    GitUnavailableError,
    configure_remote,
    get_diff,
    get_remote,
    get_status,
    list_commits,
    pull_remote,
    push_remote,
    rollback_chapter,
    rollback_project,
    sync_and_commit,
)
from app.storage.database import get_session
from app.storage.repos import project_repo

router = APIRouter(tags=["project-git"])


def _to_commit_response(commit: GitCommitInfo | None) -> GitCommitResponse | None:
    if commit is None:
        return None
    return GitCommitResponse(
        sha=commit.sha,
        short_sha=commit.short_sha,
        message=commit.message,
        body=commit.body,
        author=commit.author,
        timestamp=commit.timestamp,
        source=commit.source,
        action=commit.action,
        chapter_id=commit.chapter_id,
        chapter_title=commit.chapter_title,
        files_changed=list(commit.files_changed),
    )


async def _ensure_project_exists(session: AsyncSession, project_id: str) -> None:
    project = await project_repo.get_by_id(session, project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"项目不存在: {project_id}",
        )


@router.get(
    "/projects/{project_id}/git/status",
    response_model=GitStatusResponse,
    summary="获取项目本地 Git 仓库状态",
)
async def get_project_git_status(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GitStatusResponse:
    await _ensure_project_exists(session, project_id)
    try:
        info = await get_status(project_id)
        return GitStatusResponse(
            git_available=info.git_available,
            initialized=info.initialized,
            repo_path=info.repo_path,
            branch=info.branch,
            head_commit=_to_commit_response(info.head_commit),
            commit_count=info.commit_count,
            has_changes=info.has_changes,
            remote_name=info.remote_name,
            remote_url=info.remote_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/projects/{project_id}/git/sync",
    response_model=GitSyncResponse,
    summary="手动同步项目到本地 Git 仓库并提交",
)
async def sync_project_git(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    data: GitSyncRequest | None = None,
) -> GitSyncResponse:
    await _ensure_project_exists(session, project_id)
    try:
        commit = await sync_and_commit(
            project_id,
            source="manual",
            action="sync",
            summary=data.summary if data else "",
            session=session,
        )
        return GitSyncResponse(
            committed=commit is not None,
            commit=_to_commit_response(commit),
        )
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/projects/{project_id}/git/commits",
    response_model=GitCommitListResponse,
    summary="查看项目或单章的 Git 提交历史",
)
async def list_project_git_commits(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    chapter_id: Annotated[str | None, Query(description="可选，按章节 ID 过滤提交")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> GitCommitListResponse:
    await _ensure_project_exists(session, project_id)
    try:
        commits = await list_commits(
            project_id,
            chapter_id=chapter_id,
            limit=limit,
            offset=offset,
        )
        return GitCommitListResponse(
            commits=[
                resp
                for c in commits
                if (resp := _to_commit_response(c)) is not None
            ]
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/projects/{project_id}/git/diff",
    response_model=GitDiffResponse,
    summary="查看单次提交或任意两次提交之间的行级 Diff",
)
async def get_project_git_diff(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    commit: Annotated[str | None, Query(description="单次提交 SHA（与其父提交对比）")] = None,
    from_commit: Annotated[str | None, Query(description="起始提交 SHA")] = None,
    to_commit: Annotated[str | None, Query(description="目标提交 SHA")] = None,
    chapter_id: Annotated[str | None, Query(description="可选，仅对比指定章节")] = None,
    file_path: Annotated[str | None, Query(description="可选，仅对比指定文件路径")] = None,
) -> GitDiffResponse:
    await _ensure_project_exists(session, project_id)
    try:
        result = await get_diff(
            project_id,
            from_commit=from_commit,
            to_commit=to_commit,
            commit=commit,
            chapter_id=chapter_id,
            file_path=file_path,
        )
        return GitDiffResponse(
            from_commit=result.from_commit,
            to_commit=result.to_commit,
            patch=result.patch,
            files=[
                GitDiffFileResponse(
                    path=f.path,
                    old_path=f.old_path,
                    status=f.status,
                    additions=f.additions,
                    deletions=f.deletions,
                    hunks=[
                        GitDiffHunkResponse(
                            header=h.header,
                            old_start=h.old_start,
                            old_lines=h.old_lines,
                            new_start=h.new_start,
                            new_lines=h.new_lines,
                            lines=[
                                GitDiffLineResponse(
                                    type=line.type,
                                    content=line.content,
                                    old_line=line.old_line,
                                    new_line=line.new_line,
                                )
                                for line in h.lines
                            ],
                        )
                        for h in f.hunks
                    ],
                )
                for f in result.files
            ],
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/projects/{project_id}/git/rollback/chapter",
    response_model=GitRollbackChapterResponse,
    summary="将单个章节一键回滚到指定提交",
)
async def rollback_project_chapter(
    project_id: str,
    data: GitRollbackChapterRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GitRollbackChapterResponse:
    await _ensure_project_exists(session, project_id)
    try:
        chapter, new_commit = await rollback_chapter(
            session,
            project_id,
            commit=data.commit,
            chapter_id=data.chapter_id,
        )
        return GitRollbackChapterResponse(
            chapter_id=chapter.id,
            chapter_title=chapter.title,
            word_count=chapter.word_count,
            commit=_to_commit_response(new_commit),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/projects/{project_id}/git/rollback/project",
    response_model=GitRollbackProjectResponse,
    summary="将整个项目一键回滚到指定提交",
)
async def rollback_entire_project(
    project_id: str,
    data: GitRollbackProjectRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GitRollbackProjectResponse:
    await _ensure_project_exists(session, project_id)
    try:
        counts, new_commit = await rollback_project(
            session,
            project_id,
            commit=data.commit,
        )
        return GitRollbackProjectResponse(
            restored_counts=counts,
            commit=_to_commit_response(new_commit),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/projects/{project_id}/git/remote",
    response_model=GitRemoteResponse,
    summary="获取项目可选 Git Remote 配置",
)
async def get_project_git_remote(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Query(min_length=1, max_length=64)] = "origin",
) -> GitRemoteResponse:
    await _ensure_project_exists(session, project_id)
    try:
        info = await get_remote(project_id, name=name)
        return GitRemoteResponse(
            name=info.name,
            url=info.url,
            configured=info.configured,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.put(
    "/projects/{project_id}/git/remote",
    response_model=GitRemoteResponse,
    summary="配置或清除项目可选 Git Remote",
)
async def set_project_git_remote(
    project_id: str,
    data: GitRemoteConfigRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GitRemoteResponse:
    await _ensure_project_exists(session, project_id)
    try:
        info = await configure_remote(project_id, url=data.url, name=data.name)
        return GitRemoteResponse(
            name=info.name,
            url=info.url,
            configured=info.configured,
        )
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/projects/{project_id}/git/push",
    response_model=GitRemoteActionResponse,
    summary="手动推送项目本地 Git 仓库至已配置的 Remote",
)
async def push_project_git(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    data: GitRemoteActionRequest | None = None,
) -> GitRemoteActionResponse:
    await _ensure_project_exists(session, project_id)
    try:
        result = await push_remote(project_id, name=data.name if data else "origin")
        return GitRemoteActionResponse(
            success=result.success,
            message=result.message,
            output=result.output,
            synced_to_db=result.synced_to_db,
        )
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/projects/{project_id}/git/pull",
    response_model=GitRemoteActionResponse,
    summary="手动从已配置的 Remote 拉取更新并同步到数据库",
)
async def pull_project_git(
    project_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    data: GitRemoteActionRequest | None = None,
) -> GitRemoteActionResponse:
    await _ensure_project_exists(session, project_id)
    try:
        result = await pull_remote(
            session, project_id, name=data.name if data else "origin"
        )
        return GitRemoteActionResponse(
            success=result.success,
            message=result.message,
            output=result.output,
            synced_to_db=result.synced_to_db,
        )
    except GitUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        )
    except (ValueError, GitCommandError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
