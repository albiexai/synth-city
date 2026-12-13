# CC Bridge (legacy route)

::: info Replaced by Live sessions (Agent Bridge)
**CC Bridge** was the original Claude Code-only name for the terminal bridge. The product feature is now **[Live sessions (Agent Bridge)](/features/agent-bridge)**, which discovers and streams tmux sessions across all supported harnesses over a WebSocket PTY relay (`tmux attach-session`).
:::

The frontend keeps `/cc-bridge` as a compatibility alias to `/agent-bridge`, and the backend keeps `/api/v1/cc-bridge/*` for existing callers (documented in the [CC Bridge API](/api/cc-bridge)).

For current UI behavior, keyboard controls, team lanes, image attachments, and cross-user terminal setup, see **[Live sessions (Agent Bridge)](/features/agent-bridge)**.
