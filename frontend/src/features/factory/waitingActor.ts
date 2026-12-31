import type { WaitingActor, WorkHeadReview, WorkProjection } from "@/types/factory";

// #513: the plain name of who a work item waits for. The API value `operator`
// stays in the data; people read Director.
export function waitingActorLabel(actor: string): string {
  if (actor === "leader") return "Leader";
  if (actor === "operator") return "Director";
  if (actor === "ci") return "CI";
  if (actor === "controller") return "the controller";
  return actor;
}

const SAID_BY_SUMMARY = [
  "dependency_hold", "other_factory_label",
  "queued_low_disk", "queued_low_memory", "queued_host_unread", // #3451: the host holds new work
];

// #2140: the API value `unknown` is never shown as an actor. The owner and the verifier are named when the API names them.
export function waitingSentence(waiting: WaitingActor): string {
  // Their summary says what the item waits for.
  if (SAID_BY_SUMMARY.includes(waiting.reason_code)) return waiting.summary;
  if (waiting.actor === "unknown") return `Not determined: ${waiting.summary}`;
  const name = waiting.name ? ` (${waiting.name})` : "";
  return `Waiting for ${waitingActorLabel(waiting.actor)}${name}: ${waiting.summary}`;
}

/** The dependency reason of the item has the same text, with links. */
export function saysDependency(work: WorkProjection): boolean {
  return Boolean(work.dependencies) && work.waiting?.reason_code === "dependency_hold";
}

export function securityReviewSentence(reviews?: WorkHeadReview[]): string | null {
  const review = reviews?.find((fact) => fact.review_kind === "security");
  if (!review) return null;
  const reviewer = review.reviewer_name ? ` by ${review.reviewer_name}` : "";
  if (review.verdict === "accepted") return `Security review accepted${reviewer}.`;
  return `Security review${reviewer} requested changes.`;
}
