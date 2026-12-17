import type { WaitingActor, WorkHeadReview } from "@/types/factory";

// #513: the plain name of who a work item waits for. The API value `operator`
// stays in the data; people read Director.
export function waitingActorLabel(actor: string): string {
  if (actor === "leader") return "Leader";
  if (actor === "operator") return "Director";
  if (actor === "ci") return "CI";
  if (actor === "controller") return "the controller";
  return actor;
}

// #2140: the API value `unknown` is never shown as an actor. The owner and the verifier are named when the API names them.
export function waitingSentence(waiting: WaitingActor): string {
  if (waiting.actor === "unknown") return `Not determined: ${waiting.summary}`;
  const name = waiting.name ? ` (${waiting.name})` : "";
  return `Waiting for ${waitingActorLabel(waiting.actor)}${name}: ${waiting.summary}`;
}

export function securityReviewSentence(reviews?: WorkHeadReview[]): string | null {
  const review = reviews?.find((fact) => fact.review_kind === "security");
  if (!review) return null;
  const reviewer = review.reviewer_name ? ` by ${review.reviewer_name}` : "";
  if (review.verdict === "accepted") return `Security review accepted${reviewer}.`;
  return `Security review${reviewer} requested changes.`;
}
