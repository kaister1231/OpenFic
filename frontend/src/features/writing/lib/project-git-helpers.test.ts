import { describe, expect, it } from "vitest";

import type { GitCommit, GitDiffFile } from "@/lib/project-git.types";

import {
  formatGitActionLabel,
  formatGitSourceLabel,
  resolveDiffQueryParams,
  resolveRollbackChapterId,
  summarizeDiffStats,
} from "./project-git-helpers";

describe("project-git-helpers", () => {
  it("formats git source and action labels", () => {
    expect(formatGitSourceLabel("agent")).toBe("Agent");
    expect(formatGitSourceLabel("manual")).toBe("手动");
    expect(formatGitSourceLabel("rollback")).toBe("回滚");
    expect(formatGitActionLabel("delete")).toBe("删除");
    expect(formatGitActionLabel("rollback_project")).toBe("整库回滚");
  });

  it("summarizes diff file additions and deletions", () => {
    const files: GitDiffFile[] = [
      {
        path: "chapters/001_第一卷/001_序章.md",
        old_path: null,
        status: "modified",
        additions: 5,
        deletions: 2,
        hunks: [],
      },
      {
        path: "notes/001_大纲.md",
        old_path: null,
        status: "added",
        additions: 10,
        deletions: 0,
        hunks: [],
      },
    ];
    expect(summarizeDiffStats(files)).toEqual({
      fileCount: 2,
      additions: 15,
      deletions: 2,
    });
  });

  it("resolves single-commit vs two-commit diff query params", () => {
    expect(resolveDiffQueryParams(null, null, null)).toBeNull();
    expect(resolveDiffQueryParams("abc1234", null, "ch-1")).toEqual({
      commit: "abc1234",
      chapterId: "ch-1",
    });
    expect(resolveDiffQueryParams("def5678", "abc1234", null)).toEqual({
      fromCommit: "abc1234",
      toCommit: "def5678",
      chapterId: undefined,
    });
    expect(resolveDiffQueryParams("abc1234", "abc1234", null)).toEqual({
      commit: "abc1234",
      chapterId: undefined,
    });
  });

  it("resolves rollback chapter id from filter or commit metadata", () => {
    const commit: GitCommit = {
      sha: "abcdef123456",
      short_sha: "abcdef1",
      message: "[agent:edit] 序章",
      body: "",
      author: "OpenFic",
      timestamp: "2026-12-27T00:00:00Z",
      source: "agent",
      action: "edit",
      chapter_id: "ch-from-commit",
      chapter_title: "序章",
      files_changed: [],
    };
    expect(resolveRollbackChapterId("ch-filter", commit)).toBe("ch-filter");
    expect(resolveRollbackChapterId(null, commit)).toBe("ch-from-commit");
    expect(resolveRollbackChapterId(null, null)).toBeNull();
  });
});
