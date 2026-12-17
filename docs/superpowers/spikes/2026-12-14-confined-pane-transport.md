# S0 spike report: a confined tmux pane transport

Candidate A is the prototype for the reduced-evidence S0 review. It separates capture and input, binds both to one pane, and treats watcher resize as a no-op. The Director’s decision defines the accepted verification scope. [Reduced-evidence decision](https://github.com/albiexai/synth-city/issues/2319#issuecomment-7716398063)

## Design inspection

| Candidate | Reach and evidence |
| --- | --- |
| A. Capture and send keys | Snapshot and output pipe setup target the pane ID and PID captured at open. Each operation checks the recorded process start time and asks tmux to act only while the pane ID, PID, and live state match. The pipe setup also checks that the pane has no existing pipe. |
| B. Control mode | A control-mode client exchanges server commands and receives output for its session. A product design would have to own the command channel, filter output by pane, and verify client lifecycle and size behavior. This comparison is based on design inspection. |

Candidate A requests `capture-pane` for the snapshot and `pipe-pane` for live output. Writes use `send-keys -H` for literal bytes and fixed tmux key names for supported special keys. A server-side condition binds each command to the live pane. Writes also require normal pane mode. A private `-L` server name, its own temporary socket directory, and `-f /dev/null` apply to every harness command. The environment is built from fixed values for `PATH`, `SHELL`, `LC_ALL`, and `TERM` plus the private `TMUX_TMPDIR`.

## Verification

| Check | Result |
| --- | --- |
| Eight mocked checks | Passed. They cover invalid target selectors, stale identity before snapshot and between snapshot operations, a live identity condition on snapshot and pipe setup, setup cleanup, literal input arguments, and an isolated subprocess environment. |
| Harmless routing on tmux 3.4 | Passed. A fixed text marker reached the bound pane's live output and snapshot. Its neighbor and both panes in a second session retained their text. |
| Watcher resize on the same private server | Passed. The pane layout and reported dimensions were identical after the resize call. |

```bash
python3 -B -m unittest discover -s scripts/spikes/confined-pane -p test_relay_a.py -v
python3 -B scripts/spikes/confined-pane/run_checks.py
```

## Evidence limits

- The tests cover the reviewed command paths and a finite set of benign inputs. Adversarial input handling, terminal-renderer behavior, and input split across frames remain open for the S5 design.
- The mock checks exercise stale identity and the server-side conditions. Production needs an explicit rule for server restarts, reused pane IDs, and races across process inspection and stream setup or teardown. S5 also needs to connect the bound pane to the live user and session authority.
- The private routing fixture uses `cat`. Full-screen redraw fidelity, latency under load, long-lived stream handling, and multiple watchers sharing one pane output pipe remain open.
- S5 stays gated on V1’s acceptance of the revised S0 report. The prototype supplies evidence for the design decision and has no production integration.
