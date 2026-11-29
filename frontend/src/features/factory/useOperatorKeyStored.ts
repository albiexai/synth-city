import { useSyncExternalStore } from "react";
import { getOperatorToken, subscribeOperatorToken } from "@/features/agent-teams/operatorAuth";

// #1535: a control that only a Director can use shows while a Director key is stored, and follows the key when the
// person enters or clears it elsewhere on the page.
export function useOperatorKeyStored(): boolean {
  return useSyncExternalStore(subscribeOperatorToken, () => getOperatorToken() !== null, () => false);
}
