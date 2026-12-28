export interface GitCommit {
  sha: string;
  short_sha: string;
  message: string;
  body: string;
  author: string;
  timestamp: string;
  source: string;
  action: string;
  chapter_id: string | null;
  chapter_title: string | null;
  files_changed: string[];
}

export interface GitStatus {
  git_available: boolean;
  initialized: boolean;
  repo_path: string;
  branch: string;
  head_commit: GitCommit | null;
  commit_count: number;
  has_changes: boolean;
  remote_name: string | null;
  remote_url: string | null;
}

export interface GitSyncResponse {
  committed: boolean;
  commit: GitCommit | null;
}

export interface GitCommitListResponse {
  commits: GitCommit[];
}

export interface GitDiffLine {
  type: "add" | "delete" | "context";
  content: string;
  old_line: number | null;
  new_line: number | null;
}

export interface GitDiffHunk {
  header: string;
  old_start: number;
  old_lines: number;
  new_start: number;
  new_lines: number;
  lines: GitDiffLine[];
}

export interface GitDiffFile {
  path: string;
  old_path: string | null;
  status: string;
  additions: number;
  deletions: number;
  hunks: GitDiffHunk[];
}

export interface GitDiffResult {
  from_commit: string;
  to_commit: string;
  files: GitDiffFile[];
  patch: string;
}

export interface GitRollbackChapterResponse {
  chapter_id: string;
  chapter_title: string;
  word_count: number;
  commit: GitCommit | null;
}

export interface GitRollbackProjectResponse {
  restored_counts: Record<string, number>;
  commit: GitCommit | null;
}

export interface GitRemoteInfo {
  name: string;
  url: string | null;
  configured: boolean;
}

export interface GitRemoteActionResponse {
  success: boolean;
  message: string;
  output: string;
  synced_to_db: boolean;
}
