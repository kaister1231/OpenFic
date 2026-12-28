# -*- coding: utf-8 -*-
"""Pydantic schemas for per-project Git version control APIs."""

from pydantic import BaseModel, Field


class GitCommitResponse(BaseModel):
    sha: str
    short_sha: str
    message: str
    body: str = ""
    author: str
    timestamp: str
    source: str = "manual"
    action: str = "sync"
    chapter_id: str | None = None
    chapter_title: str | None = None
    files_changed: list[str] = Field(default_factory=list)


class GitStatusResponse(BaseModel):
    git_available: bool
    initialized: bool
    repo_path: str
    branch: str
    head_commit: GitCommitResponse | None = None
    commit_count: int = 0
    has_changes: bool = False
    remote_name: str | None = None
    remote_url: str | None = None


class GitSyncRequest(BaseModel):
    summary: str = Field(default="", max_length=200)


class GitSyncResponse(BaseModel):
    committed: bool
    commit: GitCommitResponse | None = None


class GitCommitListResponse(BaseModel):
    commits: list[GitCommitResponse]


class GitDiffLineResponse(BaseModel):
    type: str
    content: str
    old_line: int | None = None
    new_line: int | None = None


class GitDiffHunkResponse(BaseModel):
    header: str
    old_start: int
    old_lines: int
    new_start: int
    new_lines: int
    lines: list[GitDiffLineResponse]


class GitDiffFileResponse(BaseModel):
    path: str
    old_path: str | None = None
    status: str
    additions: int
    deletions: int
    hunks: list[GitDiffHunkResponse]


class GitDiffResponse(BaseModel):
    from_commit: str
    to_commit: str
    files: list[GitDiffFileResponse]
    patch: str


class GitRollbackChapterRequest(BaseModel):
    commit: str = Field(min_length=4, max_length=128)
    chapter_id: str = Field(min_length=1, max_length=128)


class GitRollbackChapterResponse(BaseModel):
    chapter_id: str
    chapter_title: str
    word_count: int
    commit: GitCommitResponse | None = None


class GitRollbackProjectRequest(BaseModel):
    commit: str = Field(min_length=4, max_length=128)


class GitRollbackProjectResponse(BaseModel):
    restored_counts: dict[str, int]
    commit: GitCommitResponse | None = None


class GitRemoteConfigRequest(BaseModel):
    name: str = Field(default="origin", min_length=1, max_length=64)
    url: str | None = Field(default=None, max_length=1024)


class GitRemoteResponse(BaseModel):
    name: str
    url: str | None = None
    configured: bool


class GitRemoteActionRequest(BaseModel):
    name: str = Field(default="origin", min_length=1, max_length=64)


class GitRemoteActionResponse(BaseModel):
    success: bool
    message: str
    output: str = ""
    synced_to_db: bool = False
