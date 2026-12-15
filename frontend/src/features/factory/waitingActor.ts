import type { WaitingActor } from "@/types/factory";

// #513: the plain name of who a work item waits for. The API value `operator`
// stays in the data; people read Director.
export function waitingActorLabel(actor: string): string {
  if (actor === "leader") return "Leader";
  if (actor === "operator") return "Director";
  if (actor === "ci") return "CI";
  return actor;
}

// #2140: the API value `unknown` is never shown as an actor. The owner and the verifier are named when the API names them.
export function waitingSentence(waiting: WaitingActor): string {
  if (waiting.actor === "unknown") return `Not determined: ${waiting.summary}`;
  const name = waiting.name ? ` (${waiting.name})` : "";
  return `Waiting for ${waitingActorLabel(waiting.actor)}${name}: ${waiting.summary}`;
}
