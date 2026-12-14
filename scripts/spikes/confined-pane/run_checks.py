"""Check S0 routing with harmless text on a private tmux server."""

import time

from harness import Server
from relay_a import Relay, open_relay

_MARKER = b"s0-private-routing-fixture"


def wait_for_marker(relay: Relay) -> None:
    deadline = time.monotonic() + 5
    output = bytearray()
    while time.monotonic() < deadline:
        output.extend(relay.read())
        if _MARKER in output:
            return
        time.sleep(0.02)
    raise AssertionError("the harmless marker did not reach the output stream")


def main() -> None:
    with Server() as server:
        target = server.new_session("fixture-target")
        same_session = server.split(target)
        other_session = server.new_session("fixture-neighbor")
        neighbors = [same_session, other_session, server.split(other_session)]
        neighbor_text = [server.pane_text(pane) for pane in neighbors]
        layout = server.pane_layout()

        relay = open_relay(server, target)
        try:
            assert _MARKER not in relay.snapshot(), "the target already has the marker"
            relay.write(_MARKER + b"\r")
            wait_for_marker(relay)
            assert _MARKER in relay.snapshot(), "the marker is absent from the bound snapshot"
            assert neighbor_text == [server.pane_text(pane) for pane in neighbors], "neighbor output changed"
            assert layout == server.pane_layout(), "the layout changed during typing"

            relay.resize(41, 101)
            assert layout == server.pane_layout(), "watcher resize changed the pane layout"
        finally:
            relay.close()

    print("Target routing, live output, bound snapshot, neighbor output, pane layout, and watcher resize passed.")


if __name__ == "__main__":
    main()
