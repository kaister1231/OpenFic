import type { GitCommit, GitDiffFile } from "@/lib/project-git.types";

export function formatGitSourceLabel(source: string): string {
  switch (source) {
    case "agent":
      return "Agent";
    case "rollback":
      return "回滚";
    case "remote":
      return "远端拉取";
    case "manual":
    default:
      return "手动";
  }
}

export function formatGitActionLabel(action: string): string {
  switch (action) {
    case "create":
      return "新建";
    case "edit":
      return "编辑";
    case "delete":
      return "删除";
    case "restore":
      return "恢复";
    case "rollback_project":
      return "整库回滚";
    case "move":
      return "移动";
    case "reorder":
      return "排序";
    case "pull":
      return "拉取";
    case "sync":
    default:
      return "同步";
  }
}

export function summarizeDiffStats(files: GitDiffFile[]): {
  fileCount: number;
  additions: number;
  deletions: number;
} {
  return files.reduce(
    (acc, file) => ({
      fileCount: acc.fileCount + 1,
      additions: acc.additions + file.additions,
      deletions: acc.deletions + file.deletions,
    }),
    { fileCount: 0, additions: 0, deletions: 0 },
  );
}

export function resolveDiffQueryParams(
  selectedCommitSha: string | null,
  compareBaseSha: string | null,
  chapterId: string | null,
): {
  commit?: string;
  fromCommit?: string;
  toCommit?: string;
  chapterId?: string | null;
} | null {
  if (!selectedCommitSha) return null;
  if (compareBaseSha && compareBaseSha !== selectedCommitSha) {
    return {
      fromCommit: compareBaseSha,
      toCommit: selectedCommitSha,
      chapterId: chapterId || undefined,
    };
  }
  return {
    commit: selectedCommitSha,
    chapterId: chapterId || undefined,
  };
}

export function resolveRollbackChapterId(
  filterChapterId: string | null,
  selectedCommit: GitCommit | null,
): string | null {
  if (filterChapterId) return filterChapterId;
  return selectedCommit?.chapter_id ?? null;
}
