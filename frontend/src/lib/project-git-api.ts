import { apiClient } from "./api-client";
import type {
  GitCommitListResponse,
  GitDiffResult,
  GitRemoteActionResponse,
  GitRemoteInfo,
  GitRollbackChapterResponse,
  GitRollbackProjectResponse,
  GitStatus,
  GitSyncResponse,
} from "./project-git.types";

export async function fetchProjectGitStatus(projectId: string): Promise<GitStatus> {
  const response = await apiClient.get<GitStatus>(`/projects/${projectId}/git/status`);
  return response.data;
}

export async function syncProjectGit(projectId: string, summary = ""): Promise<GitSyncResponse> {
  const response = await apiClient.post<GitSyncResponse>(`/projects/${projectId}/git/sync`, {
    summary,
  });
  return response.data;
}

export async function fetchProjectGitCommits(
  projectId: string,
  options?: { chapterId?: string | null; limit?: number; offset?: number },
): Promise<GitCommitListResponse> {
  const response = await apiClient.get<GitCommitListResponse>(
    `/projects/${projectId}/git/commits`,
    {
      params: {
        chapter_id: options?.chapterId || undefined,
        limit: options?.limit ?? 50,
        offset: options?.offset ?? 0,
      },
    },
  );
  return response.data;
}

export async function fetchProjectGitDiff(
  projectId: string,
  params: {
    commit?: string;
    fromCommit?: string;
    toCommit?: string;
    chapterId?: string | null;
    filePath?: string | null;
  },
): Promise<GitDiffResult> {
  const response = await apiClient.get<GitDiffResult>(`/projects/${projectId}/git/diff`, {
    params: {
      commit: params.commit || undefined,
      from_commit: params.fromCommit || undefined,
      to_commit: params.toCommit || undefined,
      chapter_id: params.chapterId || undefined,
      file_path: params.filePath || undefined,
    },
  });
  return response.data;
}

export async function rollbackProjectChapter(
  projectId: string,
  commit: string,
  chapterId: string,
): Promise<GitRollbackChapterResponse> {
  const response = await apiClient.post<GitRollbackChapterResponse>(
    `/projects/${projectId}/git/rollback/chapter`,
    { commit, chapter_id: chapterId },
  );
  return response.data;
}

export async function rollbackEntireProject(
  projectId: string,
  commit: string,
): Promise<GitRollbackProjectResponse> {
  const response = await apiClient.post<GitRollbackProjectResponse>(
    `/projects/${projectId}/git/rollback/project`,
    { commit },
  );
  return response.data;
}

export async function fetchProjectGitRemote(
  projectId: string,
  name = "origin",
): Promise<GitRemoteInfo> {
  const response = await apiClient.get<GitRemoteInfo>(`/projects/${projectId}/git/remote`, {
    params: { name },
  });
  return response.data;
}

export async function configureProjectGitRemote(
  projectId: string,
  url: string | null,
  name = "origin",
): Promise<GitRemoteInfo> {
  const response = await apiClient.put<GitRemoteInfo>(`/projects/${projectId}/git/remote`, {
    name,
    url,
  });
  return response.data;
}

export async function pushProjectGitRemote(
  projectId: string,
  name = "origin",
): Promise<GitRemoteActionResponse> {
  const response = await apiClient.post<GitRemoteActionResponse>(
    `/projects/${projectId}/git/push`,
    { name },
  );
  return response.data;
}

export async function pullProjectGitRemote(
  projectId: string,
  name = "origin",
): Promise<GitRemoteActionResponse> {
  const response = await apiClient.post<GitRemoteActionResponse>(
    `/projects/${projectId}/git/pull`,
    { name },
  );
  return response.data;
}
