import { describe, expect, it } from "vite-plus/test";

import {
  getClarificationPromptData,
  sanitizeClarificationOptions,
} from "./clarification-flow-state";

describe("sanitizeClarificationOptions", () => {
  it("filters empty, whitespace-only, and marker-only options", () => {
    const result = sanitizeClarificationOptions([
      { label: "", description: "" },
      { label: "   ", description: "whitespace" },
      { label: "(推荐)", description: "" },
      { label: "（推荐）", description: "" },
      { label: "[推荐]", description: "only marker" },
      { label: "【推荐】", description: "" },
      { label: "(Recommended)", description: "" },
      { label: " (推荐) (Recommended) ", description: "" },
      { label: "  第一人称 (推荐)  ", description: "  代入感更强  " },
    ]);

    expect(result).toEqual([
      {
        label: "第一人称 (推荐)",
        description: "代入感更强",
      },
    ]);
  });

  it("deduplicates options by normalized text and prefers entries with description", () => {
    const result = sanitizeClarificationOptions([
      { label: "正式", description: "" },
      { label: "轻松 (推荐)", description: "轻松幽默" },
      { label: "正式 (推荐)", description: "正式严肃的风格" },
      { label: "轻松（推荐）", description: "另一段描述" },
      { label: "  正式  ", description: "更晚的描述" },
    ]);

    expect(result).toEqual([
      { label: "正式 (推荐)", description: "正式严肃的风格" },
      { label: "轻松 (推荐)", description: "轻松幽默" },
    ]);
  });

  it("returns empty array when all historical options are invalid recommendation markers", () => {
    const prompt = getClarificationPromptData({
      correlationId: "action-1",
      questions: [
        {
          title: "请选择方向",
          description: "历史脏数据",
          options: [
            { label: "(推荐)", description: "" },
            { label: "(推荐)", description: "" },
          ],
        },
      ],
    });

    expect(prompt.actionId).toBe("action-1");
    expect(prompt.questions).toEqual([
      {
        title: "请选择方向",
        description: "历史脏数据",
        options: [],
      },
    ]);
  });
});
