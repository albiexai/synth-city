// #513: the plain name of who a work item waits for. The API value `operator`
// stays in the data; people read Director.
// #2140: `ci` and `verifier` are actors too. An actor that was not determined never prints as "unknown".
export function waitingActorLabel(actor: string): string {
  if (actor === "leader") return "Leader";
  if (actor === "operator") return "Director";
  if (actor === "ci") return "CI";
  if (actor === "unknown") return "Not determined";
  return actor;
}

/** The sentence for a waiting item: "Waiting for owner B4: summary", or "Not determined: summary". */
export function waitingPhrase(waiting: { actor: string; summary: string; name?: string | null }): string {
  if (waiting.actor === "unknown") return `${waitingActorLabel(waiting.actor)}: ${waiting.summary}`;
  const name = waiting.name ? ` ${waiting.name}` : "";
  return `Waiting for ${waitingActorLabel(waiting.actor)}${name}: ${waiting.summary}`;
}
