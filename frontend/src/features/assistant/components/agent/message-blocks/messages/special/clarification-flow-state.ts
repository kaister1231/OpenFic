import type {
  AgentMessage,
  ClarificationAnswerItem,
  ClarificationOption,
  ClarificationQuestion,
} from "../../../../../../../lib/agent.types";

export const CUSTOM_CLARIFICATION_ANSWER = "__custom__";

const RECOMMENDED_MARKER_RE = /[(（[【]\s*(?:推荐|recommended)\s*[)）\]】]/gi;

function normalizeClarificationOptionText(label: string): string {
  return label.replace(RECOMMENDED_MARKER_RE, "").replace(/\s+/g, " ").trim().toLowerCase();
}

export function sanitizeClarificationOptions(
  options: readonly ClarificationOption[] | undefined,
): ClarificationOption[] {
  if (!Array.isArray(options) || options.length === 0) return [];

  const deduped: ClarificationOption[] = [];
  const seenIndices = new Map<string, number>();

  for (const option of options) {
    if (!option || typeof option.label !== "string") continue;
    const label = option.label.trim();
    const normalized = normalizeClarificationOptionText(label);
    if (!normalized) continue;

    const trimmedDescription =
      typeof option.description === "string" ? option.description.trim() : "";
    const cleaned: ClarificationOption = trimmedDescription
      ? { label, description: trimmedDescription }
      : { label };

    const existingIndex = seenIndices.get(normalized);
    if (existingIndex === undefined) {
      seenIndices.set(normalized, deduped.length);
      deduped.push(cleaned);
    } else if (!deduped[existingIndex].description && cleaned.description) {
      deduped[existingIndex] = cleaned;
    }
  }

  return deduped;
}

export function sanitizeClarificationQuestions(
  questions: readonly ClarificationQuestion[] | undefined,
): ClarificationQuestion[] {
  if (!Array.isArray(questions) || questions.length === 0) return [];

  return questions.map((question) => ({
    ...question,
    options: sanitizeClarificationOptions(question.options),
  }));
}

export type ClarificationAnswers = Record<number, string>;
export type ClarificationCustomAnswers = Record<number, string>;

export type { ClarificationAnswerItem };

export interface ClarificationPromptData {
  actionId: string;
  questions: ClarificationQuestion[];
}

type ClarificationMessageSource = Pick<AgentMessage, "questions" | "payload" | "correlationId">;

export function getClarificationPromptData(
  message: ClarificationMessageSource,
): ClarificationPromptData {
  const actionId =
    typeof message.payload?.action_id === "string"
      ? message.payload.action_id
      : (message.correlationId ?? "");

  return {
    actionId,
    questions: sanitizeClarificationQuestions(message.questions),
  };
}

export function getClarificationPromptKey(prompt: ClarificationPromptData): string {
  const questionSignature = prompt.questions
    .map((question) => `${question.title}:${question.options.length}`)
    .join("|");

  return `${prompt.actionId}:${questionSignature}`;
}

function resolveClarificationAnswer(
  answers: ClarificationAnswers,
  customAnswers: ClarificationCustomAnswers,
  index: number,
): string | undefined {
  const selected = answers[index];
  if (!selected) return undefined;
  if (selected !== CUSTOM_CLARIFICATION_ANSWER) return selected;

  const customAnswer = customAnswers[index]?.trim();
  return customAnswer || undefined;
}

export function isClarificationStepComplete(
  questions: ClarificationQuestion[],
  answers: ClarificationAnswers,
  customAnswers: ClarificationCustomAnswers,
  stepIndex: number,
): boolean {
  if (!questions[stepIndex]) return false;
  return Boolean(resolveClarificationAnswer(answers, customAnswers, stepIndex));
}

export function canSubmitClarificationAnswers(
  questions: ClarificationQuestion[],
  answers: ClarificationAnswers,
  customAnswers: ClarificationCustomAnswers,
): boolean {
  if (questions.length === 0) return false;
  return questions.every((_, index) =>
    isClarificationStepComplete(questions, answers, customAnswers, index),
  );
}

export function buildClarificationAnswerItems(
  questions: ClarificationQuestion[],
  answers: ClarificationAnswers,
  customAnswers: ClarificationCustomAnswers,
): ClarificationAnswerItem[] | null {
  if (!canSubmitClarificationAnswers(questions, answers, customAnswers)) return null;

  return questions.map((question, index) => {
    const answer = resolveClarificationAnswer(answers, customAnswers, index) ?? "";
    return { question: question.title, answer };
  });
}
