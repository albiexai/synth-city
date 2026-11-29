export const BOTTLENECK_EVIDENCE_LABEL = "Bottleneck evidence as selected";

const EVIDENCE_MARKER = "<!-- synth-city:ask-evidence:v1 -->\n";
const QUESTION_MARKER = "<!-- synth-city:ask-question:v1 -->\n";
const QUOTE = "> ";
const isMarked = (text: string) => text.startsWith(EVIDENCE_MARKER) || text.startsWith(QUESTION_MARKER);

// The existing Ask field travels through Mail as Markdown. Quote even blank evidence
// lines so a blank line can separate the optional question without changing the evidence.
export function formatAskQuestion(question: string, selectedEvidence?: string): string {
  const text = question.trim();
  if (selectedEvidence === undefined) return isMarked(text) ? QUESTION_MARKER + text : text;
  const evidence = selectedEvidence.split("\n").map((line) => QUOTE + line).join("\n");
  return EVIDENCE_MARKER + evidence + (text ? "\n\n" + text : "");
}

export function readAskQuestion(value: string | null): { evidence: string | null; question: string } {
  const text = value ?? "";
  const plain = { evidence: null, question: text };
  if (text.startsWith(QUESTION_MARKER)) {
    const unescaped = text.slice(QUESTION_MARKER.length);
    return isMarked(unescaped) ? { evidence: null, question: unescaped } : plain;
  }
  if (!text.startsWith(EVIDENCE_MARKER)) return plain;

  const message = text.slice(EVIDENCE_MARKER.length);
  const separator = message.indexOf("\n\n");
  const quoted = (separator === -1 ? message : message.slice(0, separator)).split("\n");
  // Recognize complete generated evidence, leaving unframed and malformed stored questions verbatim.
  if (!/^> Top bottleneck [1-9]\d* of the live campaign page$/.test(quoted[0])
    || !quoted[1]?.startsWith("> Window: ") || !quoted.at(-1)?.startsWith("> Coverage: ")
    || !quoted.every((line) => line.startsWith(QUOTE))) return plain;
  return {
    evidence: quoted.map((line) => line.slice(QUOTE.length)).join("\n"),
    question: separator === -1 ? "" : message.slice(separator + 2),
  };
}
