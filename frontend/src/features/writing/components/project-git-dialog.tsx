import {
  Badge,
  Button,
  Callout,
  Dialog,
  Flex,
  IconButton,
  SegmentedControl,
  Text,
  TextField,
} from "@radix-ui/themes";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  CloudDownload,
  CloudUpload,
  GitBranch,
  History,
  LoaderCircle,
  RefreshCw,
  RotateCcw,
  X,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { toast } from "sonner";

import "./project-git-dialog.css";

import type { ChapterListItem } from "@/lib/chapter.types";
import {
  configureProjectGitRemote,
  fetchProjectGitCommits,
  fetchProjectGitDiff,
  fetchProjectGitRemote,
  fetchProjectGitStatus,
  pullProjectGitRemote,
  pushProjectGitRemote,
  rollbackEntireProject,
  rollbackProjectChapter,
  syncProjectGit,
} from "@/lib/project-git-api";

import {
  formatGitActionLabel,
  formatGitSourceLabel,
  resolveDiffQueryParams,
  resolveRollbackChapterId,
  summarizeDiffStats,
} from "../lib/project-git-helpers";

interface ProjectGitDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectId: string;
  chapters: ChapterListItem[];
  currentChapterId?: string | null;
}

type DialogTab = "history" | "remote";

export function ProjectGitDialog({
  open,
  onOpenChange,
  projectId,
  chapters,
  currentChapterId = null,
}: ProjectGitDialogProps) {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<DialogTab>("history");
  const [filterChapterId, setFilterChapterId] = useState<string>("");
  const [selectedCommitSha, setSelectedCommitSha] = useState<string | null>(null);
  const [compareBaseSha, setCompareBaseSha] = useState<string>("");
  const [isSyncing, setIsSyncing] = useState(false);
  const [isRollingBack, setIsRollingBack] = useState(false);
  const [remoteUrlInput, setRemoteUrlInput] = useState("");
  const [isRemoteBusy, setIsRemoteBusy] = useState(false);
  const [remoteOutput, setRemoteOutput] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setFilterChapterId(currentChapterId ?? "");
    setCompareBaseSha("");
    setRemoteOutput(null);
  }, [open, currentChapterId]);

  const statusQuery = useQuery({
    queryKey: ["project-git-status", projectId],
    queryFn: () => fetchProjectGitStatus(projectId),
    enabled: open && Boolean(projectId),
  });

  const commitsQuery = useQuery({
    queryKey: ["project-git-commits", projectId, filterChapterId],
    queryFn: () =>
      fetchProjectGitCommits(projectId, {
        chapterId: filterChapterId || null,
        limit: 80,
      }),
    enabled: open && Boolean(projectId),
  });

  const remoteQuery = useQuery({
    queryKey: ["project-git-remote", projectId],
    queryFn: () => fetchProjectGitRemote(projectId),
    enabled: open && Boolean(projectId),
  });

  useEffect(() => {
    if (remoteQuery.data) {
      setRemoteUrlInput(remoteQuery.data.url ?? "");
    }
  }, [remoteQuery.data]);

  const commits = useMemo(() => commitsQuery.data?.commits ?? [], [commitsQuery.data?.commits]);

  useEffect(() => {
    if (commits.length === 0) {
      setSelectedCommitSha(null);
      return;
    }
    if (!selectedCommitSha || !commits.some((c) => c.sha === selectedCommitSha)) {
      setSelectedCommitSha(commits[0].sha);
    }
  }, [commits, selectedCommitSha]);

  const selectedCommit = useMemo(
    () => commits.find((c) => c.sha === selectedCommitSha) ?? null,
    [commits, selectedCommitSha],
  );

  const diffParams = useMemo(
    () =>
      resolveDiffQueryParams(selectedCommitSha, compareBaseSha || null, filterChapterId || null),
    [selectedCommitSha, compareBaseSha, filterChapterId],
  );

  const diffQuery = useQuery({
    queryKey: [
      "project-git-diff",
      projectId,
      diffParams?.commit ?? "",
      diffParams?.fromCommit ?? "",
      diffParams?.toCommit ?? "",
      diffParams?.chapterId ?? "",
    ],
    queryFn: () => fetchProjectGitDiff(projectId, diffParams!),
    enabled: open && activeTab === "history" && Boolean(diffParams),
  });

  const diffStats = useMemo(
    () => summarizeDiffStats(diffQuery.data?.files ?? []),
    [diffQuery.data?.files],
  );

  const rollbackTargetChapterId = useMemo(
    () => resolveRollbackChapterId(filterChapterId || null, selectedCommit),
    [filterChapterId, selectedCommit],
  );

  const invalidateProjectData = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["project-git-status", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["project-git-commits", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["project-git-diff", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["project-git-remote", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["volumes", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["chapters"] }),
      queryClient.invalidateQueries({ queryKey: ["project", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["characters", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["world-info", projectId] }),
      queryClient.invalidateQueries({ queryKey: ["notes", projectId] }),
    ]);
  };

  const handleManualSync = async () => {
    setIsSyncing(true);
    try {
      const result = await syncProjectGit(projectId, "手动同步快照");
      if (result.committed) {
        toast.success(`已提交新快照 ${result.commit?.short_sha ?? ""}`);
      } else {
        toast.info("当前项目与本地 Git 仓库已一致，无新变更");
      }
      await invalidateProjectData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "同步失败");
    } finally {
      setIsSyncing(false);
    }
  };

  const handleRollbackChapter = async () => {
    if (!selectedCommit || !rollbackTargetChapterId) return;
    const confirmed = window.confirm(
      `确认将该章节回滚到提交 ${selectedCommit.short_sha}？系统会自动写入数据库并生成一条新的恢复提交。`,
    );
    if (!confirmed) return;

    setIsRollingBack(true);
    try {
      const result = await rollbackProjectChapter(
        projectId,
        selectedCommit.sha,
        rollbackTargetChapterId,
      );
      toast.success(`已回滚章节「${result.chapter_title}」`);
      await invalidateProjectData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "单章回滚失败");
    } finally {
      setIsRollingBack(false);
    }
  };

  const handleRollbackProject = async () => {
    if (!selectedCommit) return;
    const confirmed = window.confirm(
      `确认将整个项目（所有章节、角色、世界书与笔记）回滚到提交 ${selectedCommit.short_sha}？当前内容会被覆盖，并生成一条新的恢复提交。`,
    );
    if (!confirmed) return;

    setIsRollingBack(true);
    try {
      const result = await rollbackEntireProject(projectId, selectedCommit.sha);
      toast.success(`整库回滚完成（恢复 ${result.restored_counts.chapters ?? 0} 章节）`);
      await invalidateProjectData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "项目回滚失败");
    } finally {
      setIsRollingBack(false);
    }
  };

  const handleSaveRemote = async (clear = false) => {
    setIsRemoteBusy(true);
    setRemoteOutput(null);
    try {
      const targetUrl = clear ? null : remoteUrlInput.trim() || null;
      const info = await configureProjectGitRemote(projectId, targetUrl);
      setRemoteUrlInput(info.url ?? "");
      toast.success(info.configured ? "已保存 Remote 配置" : "已清除 Remote 配置");
      await invalidateProjectData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存 Remote 失败");
    } finally {
      setIsRemoteBusy(false);
    }
  };

  const handlePush = async () => {
    setIsRemoteBusy(true);
    setRemoteOutput(null);
    try {
      const result = await pushProjectGitRemote(projectId);
      setRemoteOutput(result.output || result.message);
      toast.success(result.message);
    } catch (error) {
      const msg = error instanceof Error ? error.message : "Push 失败";
      setRemoteOutput(msg);
      toast.error(msg);
    } finally {
      setIsRemoteBusy(false);
    }
  };

  const handlePull = async () => {
    setIsRemoteBusy(true);
    setRemoteOutput(null);
    try {
      const result = await pullProjectGitRemote(projectId);
      setRemoteOutput(result.output || result.message);
      toast.success(result.message);
      if (result.synced_to_db) {
        await invalidateProjectData();
      }
    } catch (error) {
      const msg = error instanceof Error ? error.message : "Pull 失败";
      setRemoteOutput(msg);
      toast.error(msg);
    } finally {
      setIsRemoteBusy(false);
    }
  };

  return (
    <Dialog.Root
      open={open}
      onOpenChange={onOpenChange}
    >
      <Dialog.Content
        className="project-git-dialog"
        aria-describedby={undefined}
      >
        <div className="project-git-dialog__header">
          <div className="project-git-dialog__header-left">
            <GitBranch size={18} />
            <Dialog.Title
              size="4"
              style={{ margin: 0 }}
            >
              Git 版本管理
            </Dialog.Title>
            {statusQuery.data && (
              <Flex
                gap="2"
                align="center"
              >
                <Badge
                  color="gray"
                  variant="soft"
                >
                  {statusQuery.data.branch}
                </Badge>
                <Badge
                  color="blue"
                  variant="soft"
                >
                  {statusQuery.data.commit_count} 次提交
                </Badge>
              </Flex>
            )}
          </div>

          <div className="project-git-dialog__header-actions">
            <SegmentedControl.Root
              size="1"
              value={activeTab}
              onValueChange={(value) => setActiveTab(value as DialogTab)}
            >
              <SegmentedControl.Item value="history">
                <Flex
                  align="center"
                  gap="1"
                >
                  <History size={13} />
                  <span>历史与 Diff</span>
                </Flex>
              </SegmentedControl.Item>
              <SegmentedControl.Item value="remote">
                <span>Remote 设置</span>
              </SegmentedControl.Item>
            </SegmentedControl.Root>

            <Button
              size="1"
              variant="soft"
              disabled={isSyncing}
              onClick={handleManualSync}
            >
              {isSyncing ? (
                <LoaderCircle
                  size={13}
                  className="animate-spin"
                />
              ) : (
                <RefreshCw size={13} />
              )}
              立即同步
            </Button>

            <Dialog.Close>
              <IconButton
                variant="ghost"
                color="gray"
                size="1"
                aria-label="关闭"
              >
                <X size={16} />
              </IconButton>
            </Dialog.Close>
          </div>
        </div>

        {activeTab === "history" ? (
          <>
            <div className="project-git-dialog__toolbar">
              <Flex
                align="center"
                gap="3"
                wrap="wrap"
              >
                <Flex
                  align="center"
                  gap="2"
                >
                  <Text
                    size="1"
                    color="gray"
                  >
                    范围
                  </Text>
                  <select
                    className="project-git-dialog__select"
                    value={filterChapterId}
                    onChange={(event) => {
                      setFilterChapterId(event.target.value);
                      setCompareBaseSha("");
                    }}
                  >
                    <option value="">整个项目</option>
                    {chapters.map((chapter) => (
                      <option
                        key={chapter.id}
                        value={chapter.id}
                      >
                        {chapter.title}
                      </option>
                    ))}
                  </select>
                </Flex>

                <Flex
                  align="center"
                  gap="2"
                >
                  <Text
                    size="1"
                    color="gray"
                  >
                    对比基准
                  </Text>
                  <select
                    className="project-git-dialog__select"
                    value={compareBaseSha}
                    onChange={(event) => setCompareBaseSha(event.target.value)}
                  >
                    <option value="">父提交（默认）</option>
                    {commits.map((commit) => (
                      <option
                        key={commit.sha}
                        value={commit.sha}
                      >
                        {commit.short_sha} · {commit.message.slice(0, 28)}
                      </option>
                    ))}
                  </select>
                </Flex>
              </Flex>

              {selectedCommit && (
                <Flex
                  align="center"
                  gap="2"
                >
                  {rollbackTargetChapterId && (
                    <Button
                      size="1"
                      variant="soft"
                      color="amber"
                      disabled={isRollingBack}
                      onClick={handleRollbackChapter}
                    >
                      <RotateCcw size={13} />
                      回滚单章至此提交
                    </Button>
                  )}
                  <Button
                    size="1"
                    variant="soft"
                    color="red"
                    disabled={isRollingBack}
                    onClick={handleRollbackProject}
                  >
                    <RotateCcw size={13} />
                    回滚整个项目
                  </Button>
                </Flex>
              )}
            </div>

            <div className="project-git-dialog__body">
              <div className="project-git-dialog__commits">
                {commitsQuery.isLoading ? (
                  <div className="project-git-dialog__empty">加载提交历史中…</div>
                ) : commits.length === 0 ? (
                  <div className="project-git-dialog__empty">
                    暂无提交记录，点击右上角「立即同步」初始化本地 Git 快照。
                  </div>
                ) : (
                  commits.map((commit) => {
                    const isActive = commit.sha === selectedCommitSha;
                    return (
                      <button
                        key={commit.sha}
                        type="button"
                        className={`project-git-dialog__commit-item ${
                          isActive ? "project-git-dialog__commit-item--active" : ""
                        }`}
                        onClick={() => setSelectedCommitSha(commit.sha)}
                      >
                        <div className="project-git-dialog__commit-meta">
                          <Flex
                            gap="1"
                            align="center"
                          >
                            <Badge
                              size="1"
                              variant="soft"
                              color={
                                commit.source === "agent"
                                  ? "violet"
                                  : commit.source === "rollback"
                                    ? "amber"
                                    : "blue"
                              }
                            >
                              {formatGitSourceLabel(commit.source)}
                            </Badge>
                            <Badge
                              size="1"
                              variant="outline"
                              color="gray"
                            >
                              {formatGitActionLabel(commit.action)}
                            </Badge>
                          </Flex>
                          <span className="project-git-dialog__commit-sha">{commit.short_sha}</span>
                        </div>
                        <div className="project-git-dialog__commit-message">{commit.message}</div>
                        <div className="project-git-dialog__commit-time">
                          {new Date(commit.timestamp).toLocaleString()}
                        </div>
                      </button>
                    );
                  })
                )}
              </div>

              <div className="project-git-dialog__diff-pane">
                <div className="project-git-dialog__diff-header">
                  {selectedCommit ? (
                    <>
                      <Flex
                        direction="column"
                        gap="1"
                      >
                        <Text
                          size="2"
                          weight="medium"
                        >
                          {selectedCommit.message}
                        </Text>
                        <Text
                          size="1"
                          color="gray"
                        >
                          {diffQuery.data?.from_commit
                            ? `${diffQuery.data.from_commit.slice(0, 7)} → ${diffQuery.data.to_commit.slice(0, 7)}`
                            : selectedCommit.short_sha}
                        </Text>
                      </Flex>
                      <Flex
                        gap="2"
                        align="center"
                      >
                        <Badge
                          color="gray"
                          variant="soft"
                        >
                          {diffStats.fileCount} 个文件
                        </Badge>
                        <Badge
                          color="green"
                          variant="soft"
                        >
                          +{diffStats.additions}
                        </Badge>
                        <Badge
                          color="red"
                          variant="soft"
                        >
                          -{diffStats.deletions}
                        </Badge>
                      </Flex>
                    </>
                  ) : (
                    <Text
                      size="2"
                      color="gray"
                    >
                      选择左侧提交查看行级 Diff
                    </Text>
                  )}
                </div>

                <div className="project-git-dialog__diff-scroll">
                  {diffQuery.isLoading ? (
                    <div className="project-git-dialog__empty">加载 Diff 中…</div>
                  ) : !diffQuery.data || diffQuery.data.files.length === 0 ? (
                    <div className="project-git-dialog__empty">所选范围无文本差异。</div>
                  ) : (
                    diffQuery.data.files.map((file) => (
                      <div
                        key={file.path}
                        className="project-git-dialog__diff-file"
                      >
                        <div className="project-git-dialog__diff-file-header">
                          <span>{file.path}</span>
                          <Flex gap="2">
                            <Text
                              size="1"
                              color="green"
                            >
                              +{file.additions}
                            </Text>
                            <Text
                              size="1"
                              color="red"
                            >
                              -{file.deletions}
                            </Text>
                          </Flex>
                        </div>
                        {file.hunks.map((hunk, hunkIdx) => (
                          <div key={`${file.path}-${hunkIdx}`}>
                            <div className="project-git-dialog__diff-hunk">{hunk.header}</div>
                            <table className="project-git-dialog__diff-table">
                              <tbody>
                                {hunk.lines.map((line, lineIdx) => (
                                  <tr
                                    key={`${hunkIdx}-${lineIdx}`}
                                    className={
                                      line.type === "add"
                                        ? "project-git-dialog__diff-line--add"
                                        : line.type === "delete"
                                          ? "project-git-dialog__diff-line--delete"
                                          : undefined
                                    }
                                  >
                                    <td className="project-git-dialog__diff-lineno">
                                      {line.old_line ?? ""}
                                    </td>
                                    <td className="project-git-dialog__diff-lineno">
                                      {line.new_line ?? ""}
                                    </td>
                                    <td className="project-git-dialog__diff-sign">
                                      {line.type === "add"
                                        ? "+"
                                        : line.type === "delete"
                                          ? "-"
                                          : " "}
                                    </td>
                                    <td className="project-git-dialog__diff-code">
                                      {line.content}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        ))}
                      </div>
                    ))
                  )}
                </div>
              </div>
            </div>
          </>
        ) : (
          <div className="project-git-dialog__remote-panel">
            <Callout.Root
              color="gray"
              variant="soft"
            >
              <Callout.Icon>
                <AlertCircle size={16} />
              </Callout.Icon>
              <Callout.Text>
                项目 Git 仓库默认纯本地运行，不会自动推送或拉取。你可以可选地配置一个 Remote（如私有
                Git 仓库），并通过下方按钮手动执行 Push / Pull。
              </Callout.Text>
            </Callout.Root>

            {statusQuery.data?.repo_path && (
              <Flex
                direction="column"
                gap="1"
              >
                <Text
                  size="1"
                  color="gray"
                >
                  本地仓库路径
                </Text>
                <Text
                  size="2"
                  style={{ fontFamily: "monospace", wordBreak: "break-all" }}
                >
                  {statusQuery.data.repo_path}
                </Text>
              </Flex>
            )}

            <Flex
              direction="column"
              gap="2"
            >
              <Text
                size="2"
                weight="medium"
              >
                Remote URL (origin)
              </Text>
              <TextField.Root
                placeholder="例如 https://github.com/your-org/novel-backup.git 或本地裸仓库路径"
                value={remoteUrlInput}
                onChange={(event) => setRemoteUrlInput(event.target.value)}
              />
              <Flex gap="2">
                <Button
                  size="2"
                  disabled={isRemoteBusy}
                  onClick={() => handleSaveRemote(false)}
                >
                  保存 Remote
                </Button>
                <Button
                  size="2"
                  variant="soft"
                  color="gray"
                  disabled={isRemoteBusy || !remoteQuery.data?.configured}
                  onClick={() => handleSaveRemote(true)}
                >
                  清除 Remote
                </Button>
              </Flex>
            </Flex>

            <Flex
              gap="2"
              pt="2"
            >
              <Button
                size="2"
                variant="soft"
                color="blue"
                disabled={isRemoteBusy || !remoteQuery.data?.configured}
                onClick={handlePush}
              >
                <CloudUpload size={15} />
                手动 Push
              </Button>
              <Button
                size="2"
                variant="soft"
                color="green"
                disabled={isRemoteBusy || !remoteQuery.data?.configured}
                onClick={handlePull}
              >
                <CloudDownload size={15} />
                手动 Pull 并同步数据库
              </Button>
            </Flex>

            {remoteOutput && <div className="project-git-dialog__output">{remoteOutput}</div>}
          </div>
        )}
      </Dialog.Content>
    </Dialog.Root>
  );
}
