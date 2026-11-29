// #1565 (item 11): a stage's actor ``member:N`` is a Mail member id. The snapshot names each one (its team slot's
// display name); without a name it reads "Member #N", never the raw key. Any other actor is shown as recorded.
export type ActorLabels = Readonly<Record<string, string>>;
const MEMBER = /^member:([1-9]\d*)$/;

export function actorText(actor: string, labels?: ActorLabels | null): string {
  const member = MEMBER.exec(actor);
  if (!member) return actor;
  return labels?.[actor] ?? `Member #${member[1]}`;
}

export const isMemberActor = (actor: string) => MEMBER.test(actor);
