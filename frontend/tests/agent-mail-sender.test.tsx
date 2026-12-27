import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ConversationsTab } from "../src/features/agent-mail/ConversationsTab";
import { buildConversations } from "../src/features/agent-mail/conversations";
import { ThreadDialog } from "../src/features/agent-mail/ThreadDialog";
import { ComposeDialog } from "../src/features/agent-mail/ComposeDialog";
import { LEGACY_SENDER_LABEL, senderKind, senderName } from "../src/features/agent-mail/utils";
import type { MailMemberResponse, MailMessageResponse } from "../src/types/agentMail";

vi.mock("../src/features/agent-mail/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/features/agent-mail/api")>();
  return { ...actual, fetchAgentMailThread: vi.fn() };
});
import { fetchAgentMailThread } from "../src/features/agent-mail/api";

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

const MEMBERS = [
  { id: 2, display_name: "B1 Backend" },
  { id: 3, display_name: "L1 Leader" },
] as MailMemberResponse[];

function message(id: number, overrides: Partial<MailMessageResponse>): MailMessageResponse {
  return {
    id, kind: "message", sender_name: "", recipient_member_id: 2, subject: `Subject ${id}`,
    body_markdown: `Body ${id}`, is_stale: false, created_at: "2026-10-13T08:00:00Z", ...overrides,
  } as MailMessageResponse;
}

const BY_TYPE = {
  deck: message(1, { sender_type: "system", sender_name: "Deck" }),
  director: message(2, { sender_type: "director", sender_name: "Director" }),
  agent: message(3, { sender_type: "member", sender_member_id: 3, sender_name: "L1 Leader" }),
  legacy: message(4, { sender_type: "legacy", sender_name: LEGACY_SENDER_LABEL }),
  external: message(5, { sender_type: "external_actor", sender_actor_kind: "external_tool", sender_name: "Supervisor (v3.1)" }),
  unknown: message(6, { sender_type: undefined, sender_name: "Director" }),
};

describe("ComposeDialog delivery warning", () => {
  const cannotWakeMember = (wakeReason: string | null) => ({
    id: 9, display_name: "B9 Backend", repo_name: "repo", wake_methods: [],
    agent_status: {
      session_state: "online", activity_state: "idle", activity_reason: null,
      wake_state: "cannot_wake", wake_reason: wakeReason, idle_since: null,
      checked_at: "2026-10-13T08:00:00Z", valid_until: "2999-01-01T00:00:00Z",
    },
  }) as unknown as MailMemberResponse;

  it("names the full product name first when the recipient cannot be woken", async () => {
    render(<ComposeDialog open members={[cannotWakeMember("wake_target_unbound")]} preset={{ recipient_member_id: 9, kind: "message" }} onOpenChange={() => {}} onSend={vi.fn()} />);
    expect(await screen.findByText(/Albiex Synth City cannot nudge this session/)).toBeInTheDocument();
  });

});

describe("senderName and senderKind", () => { // invariant
  it("reads the label only from sender_type and sender_name, and names the service as Albiex Synth City", () => {
    expect(LEGACY_SENDER_LABEL).toBe("Albiex Synth City or Director (recorded before v3.1)");
    expect(senderName(message(99, { sender_type: "legacy" }), MEMBERS)).toBe("Albiex Synth City or Director (recorded before v3.1)");
    expect(senderName(BY_TYPE.deck, MEMBERS)).toBe("Albiex Synth City");
    expect(senderName(BY_TYPE.director, MEMBERS)).toBe("Director");
    expect(senderName(BY_TYPE.agent, MEMBERS)).toBe("L1 Leader");
    expect(senderName(BY_TYPE.legacy, MEMBERS)).toBe(LEGACY_SENDER_LABEL);
    expect(senderName(BY_TYPE.external, MEMBERS)).toBe("Supervisor (v3.1)");
    expect(senderName(message(7, { sender_type: "system", sender_name: "Director" }), MEMBERS)).toBe("Albiex Synth City");
    expect([BY_TYPE.deck, BY_TYPE.director, BY_TYPE.agent, BY_TYPE.legacy, BY_TYPE.external, BY_TYPE.unknown].map(senderKind))
      .toEqual(["deck", "director", "agent", "legacy", "external", "unknown"]);
  });

  it("never shows Director for an unknown sender, and falls back for a sender with no name", () => {
    expect(senderName(BY_TYPE.unknown, MEMBERS)).toBe("Unknown sender");
    expect(senderName(message(8, { sender_type: "future_type", sender_name: "Director" }), MEMBERS)).toBe("Unknown sender");
    expect(senderName(message(9, { sender_type: "legacy" }), MEMBERS)).toBe(LEGACY_SENDER_LABEL);
    expect(senderName(message(10, { sender_type: "external_actor" }), MEMBERS)).toBe("External actor");
    expect(senderName(message(11, { sender_type: "member" }), MEMBERS)).toBe("Unknown sender");
    expect(senderName(message(12, { sender_type: "member", sender_member_id: 99 }), MEMBERS)).toBe("Member 99");
  });
});

const NOOP = vi.fn();

function renderRequests(messages: MailMessageResponse[], search = "") {
  return render(
    <ConversationsTab
      conversations={buildConversations(messages, MEMBERS)} members={MEMBERS} loading={false} search={search}
      chip="all" team="" recipientMemberId={null} messageCount={messages.length}
      onSearchChange={NOOP} onChipChange={NOOP} onClearRecipient={NOOP} onOpenThread={NOOP}
    />,
  );
}

describe("Conversations list", () => {
  it("finds a message by its sender label in the search", () => {
    renderRequests(Object.values(BY_TYPE), "synth");
    expect(screen.getByText("Subject 1")).toBeInTheDocument();
    expect(screen.queryByText("Subject 2")).not.toBeInTheDocument();
  });
});

describe("Thread dialog", () => {
  it("shows the label and icon of each sender type in the thread, and no icon for an agent", async () => {
    const labels = [
      ["deck", "Albiex Synth City", /Sent by Synth City, not by an agent/],
      ["director", "Director", /Sent by the Director/],
      ["legacy", LEGACY_SENDER_LABEL, /Recorded before sender types existed/],
      ["unknown", "Unknown sender", /The sender is not known/],
    ] as const;
    for (const [key, name, icon] of labels) {
      const root = BY_TYPE[key];
      vi.mocked(fetchAgentMailThread).mockResolvedValue({ root, replies: [] } as never);
      const view = render(<ThreadDialog message={root} members={MEMBERS} open onOpenChange={NOOP} onChanged={async () => undefined} />);
      const dialog = await screen.findByRole("dialog");
      await within(dialog).findByText(`Body ${root.id}`);
      expect(within(dialog).getByText(name)).toBeInTheDocument();
      expect(within(dialog).getByRole("img", { name: icon })).toBeInTheDocument();
      expect(dialog.textContent).toContain(`From ${name} to B1 Backend`);
      view.unmount();
    }
    const agent = BY_TYPE.agent;
    vi.mocked(fetchAgentMailThread).mockResolvedValue({ root: agent, replies: [] } as never);
    render(<ThreadDialog message={agent} members={MEMBERS} open onOpenChange={NOOP} onChanged={async () => undefined} />);
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Body 3");
    expect(dialog.textContent).toContain("From L1 Leader to B1 Backend");
    expect(within(dialog).queryAllByRole("img", { name: /^Sent by/ })).toHaveLength(0);
  });
});
