# Controller memory growth (#2111): measured cause and proposed fix

Investigation for issue #2488. Date: 2026-12-16. Base: `release/v4.6` at `6dc061fa`.
This report changes no production code. The fix goes back to the main factory as #2111, or as a narrower issue.

## Human review summary

**Goal.** Find the cause of the controller memory growth in #2111, and measure it.

**Result.** In this test, most of the growth comes from one place: the parse caches of the two cost readers.

- Both caches (`claude_cost_reader.py` and `codex_cost_reader.py`) use the file's size and modification time in the cache key.
- A session file that grows gets a new cache entry on each read. Each entry holds every parsed event of that file version.
- The caches stop at 512 entries each. At that limit they held 1,950 MB (80% of the 2,435 MB growth). Growth after that is slower (see "Conclusion").
- With the cost readers short-circuited, memory stayed at about 248 MB for 65 minutes.
- `MALLOC_ARENA_MAX=2` and a periodic `malloc_trim(0)` did not help. The 80% that I counted is live Python objects in the caches. The other 20% is not identified.

**Main limit.** The harness grows the session files faster than a real campaign does. The cause is shown. The growth rate (about 6 GB per hour at the start) is not the rate in #2111 (about 275 MB per hour). See "Limits".

**Human action.** None now. CV1 reviews. The Leader decides whether to file the fix. **Target:** `release/v4.6`, one file.

## What was measured

- **Controller:** `release/v4.6` at `6dc061fa`, Python 3.14.4, uvicorn 0.48.0, glibc 2.43. Host: 8 cores, 39 GB.
- **Instance:** a disposable controller per configuration, with its own scratch `HOME`, working directory, database, port (18831 to 18834) and fake operator key. Sign-in was off. `TEST_INSTANCE=true` turned off the dispatch scheduler, relay cleanup and GitHub access.
- **Database:** a scratch database with 1 team (4 slots), 1 scope, 150 work items, 1 live campaign and 211 audit events. All data is fake.
- **Session files:** 16 synthetic files per instance (about 240 MB). Two Claude Code workspaces and two Codex workspaces each have 1 active file (30 MB) and 3 old files (10 MB).
- **Load, every 5 seconds, same in every configuration:**
  - six factory reads: overview, work items, campaigns, campaign health, campaign snapshot, team summary;
  - one cost read (`/harness/cost`), which calls `read_claude_usage` and `read_codex_usage` as `campaign_cost_service._read` does;
  - one append to each of the four active session files (about 7 KB on average) (as live agent sessions do).
- **Sampling:** RSS, `RssAnon`, `RssFile`, `Pss_Anon` (from `smaps_rollup`) and `VmHWM` every 30 seconds.
- **Time:** 65 minutes per configuration. The four configurations ran at the same time (780 load cycles each, 0 request errors).
- **Guard:** the sampler stops its own instance (by recorded PID) if RSS passes 3.5 GB or host `MemAvailable` drops below 5 GB. It fired once (the tracemalloc run).

Configurations: **a** default; **b** `MALLOC_ARENA_MAX=2`; **c** b plus `malloc_trim(0)` every 60 seconds from a harness thread; **d** the default, with both cost readers replaced by a function that returns an empty report (harness only).

## RSS over time (MB)

| Minute | a default | b arena=2 | c arena=2 + trim | d readers off |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 170.9 | 170.7 | 170.5 | 170.7 |
| 5 | 696.5 | 693.6 | 692.8 | 232.9 |
| 10 | 1201.2 | 1195.8 | 1197.8 | 237.2 |
| 15 | 1693.8 | 1688.3 | 1667.0 | 240.9 |
| 20 | 2241.3 | 2235.3 | 2239.3 | 242.5 |
| 30 | 2395.7 | 2387.3 | 2360.9 | 246.9 |
| 40 | 2574.0 | 2561.4 | 2561.0 | 247.6 |
| 50 | 2560.5 | 2569.4 | 2499.2 | 247.7 |
| 60 | 2690.1 | 2685.7 | 2630.5 | 247.6 |
| 65 | 2690.1 | 2686.4 | 2630.6 | 247.6 |

At minute 65:

| | a | b | c | d |
| --- | ---: | ---: | ---: | ---: |
| RSS (MB) | 2690.1 | 2686.4 | 2630.6 | 247.6 |
| `RssAnon` (MB) | 2661.4 | 2657.9 | 2602.0 | 219.1 |
| `RssFile` (MB) | 17.2 | 17.0 | 17.2 | 17.0 |
| `VmHWM` (MB) | 2690.1 | 2686.4 | 2676.3 | 247.6 |
| Growth after minute 30 (MB per hour) | 511 | 519 | 468 | 1.2 |

Findings:

- a, b and c are within 2.2% of each other. `MALLOC_ARENA_MAX=2` changed nothing (b is 0.1% below a). The periodic trim gave back 59 MB at the end (2.2%).
- The growth is anonymous memory. File-backed memory stayed at about 17 MB.
- d grew by 62 MB in the first 5 minutes (start-up) and then by 1.2 MB per hour. The six factory reads, and SQLite, do not grow in this test.

## Where the memory is

### The caches, measured in the process

A run of 30 minutes (run e, configuration a plus a harness route) measured the deep size of both `_FACTS_CACHE` dictionaries every 5 minutes. The route counts every object that the cache reaches, each once.

| Minute | RSS (MB) | Claude cache (MB) | Codex cache (MB) | Entries (each) | Caches / RSS growth over 248 MB |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 5 | 717 | 187 | 296 | 134 | 103% |
| 10 | 1226 | 365 | 571 | 255 | 96% |
| 15 | 1784 | 546 | 859 | 377 | 91% |
| 20 | 2355 | 733 | 1139 | 498 | 89% |
| 25 | 2683 | 769 | 1182 | 512 | 80% |

At minute 25 both caches are full (512 entries each) and hold 1,950 MB of 2,435 MB growth (80%). The 248 MB baseline is the idle figure from configuration d, so the first ratios are only approximate. The rest at minute 25 (485 MB, 20%) is not explained by the cache objects. I did not find what holds it (see "Conclusion").

### One entry

One entry is the parsed event list for one version of one file. The product's own `_facts` function, run once under `tracemalloc` on a 30 MB file:

| Reader | Events | Retained | Peak while parsing |
| --- | ---: | ---: | ---: |
| Claude Code (`claude_cost_reader._facts`) | 2,660 | 1.45 MB | 1.74 MB |
| Codex (`codex_cost_reader._facts`) | 5,314 | 2.32 MB | 2.48 MB |

The size is proportional to the file. The guard on file size is `MAX_BYTES` (256 MB), so one entry for a file at the limit is about 12 MB (Claude) or 20 MB (Codex). 512 entries of that size would hold several GB.

### Why the cache fills

In both readers `_facts` uses this key (`claude_cost_reader.py:273` and `codex_cost_reader.py:252`):

```python
key = (str(path), identity, session_id, workspaces)   # identity = (st_dev, st_ino, st_size, st_mtime_ns)
```

A session file that a live agent writes changes `st_size` and `st_mtime_ns` on every write. Each read after a write is a new key, so the whole file is parsed again and a new entry is kept. The old entries stay until 512 are reached. The eviction is first in, first out (`pop(next(iter(...)))`).

In this test, 4 active files gave 4 new entries per 5-second cycle. The caches were full after 21 minutes.

### The tracemalloc run

A run with the product's own `memory_diagnostics` (`MEMORY_DIAGNOSTICS_ENABLED=true`, interval 120 s) was stopped by the guard after 6.5 minutes at 4,210 MB RSS. `tracemalloc` itself adds much memory. The log has 3 samples.

Each sample lists the 20 lines with the largest growth since the previous sample (`compare_to(previous, "lineno")`). It is not the total of traced memory. The sum of the 20 lines is 164 to 197 MB per sample.

Top lines, last sample (the first sample shows the same lines with similar sizes):

| Line | Growth (MB) | Blocks | What it is |
| --- | ---: | ---: | --- |
| `stdlib/json/decoder.py:361` | 79.3 | 1,237,766 | `json.loads` result objects |
| `codex_cost_reader.py:294` | 33.3 | 864,129 | the `gained` dict of each event |
| `codex_cost_reader.py:300` | 15.5 | 225,918 | `events.append((at, model, gained))` |
| `codex_cost_reader.py:352` | 10.3 | 225,918 | the datetime of each event |
| `claude_cost_reader.py:308` | 9.0 | 118,202 | `messages.append(...)` |
| `claude_cost_reader.py:359` | 7.3 | 120,186 | the `tokens` dict of each message |
| `claude_cost_reader.py:366` | 5.5 | 120,186 | the datetime of each message |

These are the lines that #2111 names (294, 300, 352). This suggests that the "158 MB traced" in #2111 is one such list of top growth. I cannot confirm it, because I do not have the trial's log. A list of this kind shows growth between two samples, so it is far smaller than the memory that the cache holds.

The growth of 180 MB per 2-minute sample in the log is what the entry sizes predict: 24 cycles × (2 × 1.45 + 2 × 2.32 MB) = 181 MB.

## Conclusion

**Cause 1 (measured, about 80% of the growth).** The parse caches of `claude_cost_reader.py` and `codex_cost_reader.py` keep one full entry for every version of every growing session file. Evidence:

- d (readers off) is flat, and a, b and c grow by 2.4 GB.
- The deep size of the two caches is 1,950 MB at the limit, and it follows RSS growth from 5 to 25 minutes (80 to 103%).
- The entry sizes (1.45 and 2.32 MB) match the growth rate of the `tracemalloc` samples.
- `MALLOC_ARENA_MAX=2` and `malloc_trim(0)` do not change the result.

**Cause 2 (not found, about 20% of the growth at the limit: 485 MB).** This memory is anonymous. It is not in the cache objects that I counted, and `malloc_trim(0)` returned only 59 MB of it. Likely places are the fragmentation of Python's own allocator after the many short-lived parse objects, and the growth of old entries. I did not measure either. I did not use `memray`.

**After the caches are full.** RSS still grows by about 500 MB per hour in a, b and c. Each new entry replaces an old one, but the active files get larger (about 5 MB, or 18%, in the hour). That explains up to about 350 MB per hour. An entry is proportional to the file, so the limit of 512 entries is not a limit on bytes.

## Proposed fix (for #2111)

Files:

- `backend/app/services/claude_cost_reader.py` (`_facts`, the cache constants);
- `backend/app/services/codex_cost_reader.py` (the same);
- `backend/tests/agent_teams/test_claude_cost_reader.py` and `test_codex_cost_reader.py`.

Approach, in order:

1. **One entry for each file, not each version.** Key the cache with `(str(path), session_id, workspaces)`. Keep the `identity` inside the value. If the identity is different, replace the entry. The number of entries then equals the number of session files that are read. This alone removes cause 1: a 30 MB file costs about 1.5 MB once, instead of 1.5 MB for each version.
2. **Bound the cache in bytes.** Count events (or an estimate of 600 bytes per event) and evict the least recently used entries above a budget (for example 64 MB). A file above the budget is read without caching, as the readers did before #1565.
3. **Optional: read only appended bytes.** When the file has the same `st_dev` and `st_ino` and a larger `st_size`, parse from the old size and keep the parser state (`previous` and `model` for Codex, `seen` and `owner` for Claude). This stops the repeated parse of the whole file. It needs care for a line that was still being written. Do it only if step 1 leaves too much CPU use.
4. **Optional: store events compactly** (an integer time and tuples, not a datetime and a dict). This cuts the 540 bytes per event by more than half.

Tests (behaviour only):

- After 50 appends and 50 reads of one file, the cache holds 1 entry for it, and the totals equal the totals of a fresh read of the final file (both readers).
- A file that does not change is parsed once for repeated reads (count the `json.loads` calls with a monkeypatch).
- A file above the byte budget is read, but not kept.
- Two sessions in two files keep two entries, and a read of one does not evict the other.

Check after the fix: repeat configurations a and d from "How to repeat" for 65 minutes. The aim is that a stays within a few hundred MB of d after the first 10 minutes.

Not recommended: `MALLOC_ARENA_MAX=2` or a periodic `malloc_trim(0)`. In this test they gave 0.1% and 2.2%.

## Limits

- **The growth rate is not calibrated.** In the harness, four files grow and are read every 5 seconds, so 4 new versions are made in each cycle. The first 5 minutes gave about 100 MB per minute. #2111 reports about 275 MB per hour. The mechanism is the same, and the entry sizes explain the growth. A real campaign makes fewer versions per hour, or has fewer growing files. I could not measure how many.
- **Synthetic content.** The files have random text of the right size. Real sessions have different sizes of event and different numbers of events per MB.
- **Not the real cost path.** `campaign_cost_service._read` needs an OS user (`harness_agent_user`) and a live pane for each session. A harness-only route calls the same two reader functions with a scratch home. The campaign snapshot code that calls the cost service was not reached, so how often a real controller reads the files is not measured.
- **`TEST_INSTANCE=true` turns off some services**: the dispatch scheduler, relay cleanup, the installation runner, the revocation sweep and the Supervisor session reconcile. A real controller runs them. Their share of growth is not measured. The title of #2111 says the growth is mostly native. This test does not rule out other, smaller causes in the services that were off.
- **Small seed:** 150 work items, 1 campaign, 1 team.
- **Four runs at the same time on a shared host,** one run for each configuration. CPU use was not separated. Host `MemAvailable` stayed above 10 GB.
- **The tracemalloc run is short.** The guard stopped it after 6.5 minutes (3 samples). The log shows growth between samples and not total traced memory.
- **Run e (cache size) has two defects.** (1) The leftover load script of the stopped tracemalloc run sent requests to its port for up to about 17 minutes. The extra requests were reads only. (2) My `/harness/cachebytes` route built a large set of object ids in the process, so `VmHWM` of run e (3,510 MB) is not a controller figure. The RSS of run e is about 5% above run a at the same minutes. The cache sizes are still valid, because they are counted inside the process.

## How to repeat

Use a scratch directory outside the git tree and a scratch `HOME`. Never use a real home or database.

```bash
S=<scratch dir>; BACKEND=<repo>/backend
uv venv $S/venv && uv pip install --python $S/venv/bin/python -r $BACKEND/requirements.txt
mkdir -p $S/tmpl/home
env HOME=$S/tmpl/home BACKEND=$BACKEND $S/venv/bin/python -I gen_sessions.py $S/tmpl/home $S/tmpl/ws   # about 1 minute
# seed.db: the scratch database of the seed script. routes.json: see below.
./run_config.sh a default ""  18831 3900     # default
./run_config.sh b default 2   18832 3900     # MALLOC_ARENA_MAX=2
./run_config.sh c trim    2   18833 3900     # MALLOC_ARENA_MAX=2 plus malloc_trim(0)
./run_config.sh d noreader "" 18834 3900     # cost readers short-circuited
# tracemalloc: ./run_config.sh t default "" 18831 1800 MEMORY_DIAGNOSTICS_ENABLED=true MEMORY_DIAGNOSTICS_INTERVAL_SECONDS=120
```

`run_config.sh` stops its instance by the recorded PID and checks that the port is free. The results are in `$S/run_<name>/rss.csv`.

`routes.json` has `routes` (the six paths of the load, with campaign 1 and team 1) and `headers` (`x-synth-city-operator-token: fake-operator-key`).

The seed script (226 lines, not printed) fills a scratch database after `init_db()`: 1 team with 4 slots and 1 scope, 150 work items in 10 states, 1 live campaign (selector `label:seed-v1`), about 211 audit events and 100 context keys. The harness replaces the GitHub client by an offline fake (`FakeGithub` below), because a test instance refuses GitHub requests.

## Appendix: harness files

These files are kept outside the repository. Fake content only.

### `run_config.sh`

```bash
#!/usr/bin/env bash
# usage: run_config.sh NAME MODE ARENA PORT SECONDS [EXTRA_ENV...]
# One disposable controller. NAME: a|b|c|d. MODE: default|trim|noreader. ARENA: "" or a MALLOC_ARENA_MAX value.
# Everything lives in $S/run_NAME. The instance is stopped by its recorded PID only.
set -u
S=<scratch dir>
BACKEND=<repo>/backend
NAME=$1 MODE=$2 ARENA=$3 PORT=$4 SECONDS_TOTAL=$5
shift 5
I=$S/run_$NAME
mkdir -p "$I/db" "$I/cwd"
if [ ! -d "$I/home" ]; then
  cp -a "$S/tmpl/home" "$I/home"
  sed -i "s#$S/tmpl/home#$I/home#g" "$I/home/manifest.json"
  cp "$S/seed.db" "$I/db/synth_city.db"
fi
if (ss -ltn "sport = :$PORT" | grep -q LISTEN); then echo "port $PORT is busy"; exit 2; fi
cd "$I/cwd"
ENVV=(HOME="$I/home" HARNESS_HOME="$I/home" BACKEND="$BACKEND" HARNESS_MODE="$MODE"
      DATABASE_URL="sqlite+aiosqlite:///$I/db/synth_city.db" TEST_INSTANCE=true
      TEST_INSTANCE_ROOT="$I" TEST_INSTANCE_TOKEN=fake-instance-token OPERATOR_TOKEN=fake-operator-key
      MEMORY_DIAGNOSTICS_ENABLED=false)
[ -n "$ARENA" ] && ENVV+=(MALLOC_ARENA_MAX="$ARENA")
for extra in "$@"; do ENVV+=("$extra"); done
env "${ENVV[@]}" "$S/venv/bin/python" -m uvicorn harness_app:app --app-dir "$S" --host 127.0.0.1 --port "$PORT" \
  --log-level warning > "$I/server.log" 2>&1 &
PID=$!
echo "$PID" > "$I/pid"
for _ in $(seq 1 60); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/health" && break
  sleep 1
done
echo "[$NAME] started pid=$PID port=$PORT mode=$MODE arena=${ARENA:-default}"
"$S/venv/bin/python" "$S/sample.py" "$PID" "$I/rss.csv" "$SECONDS_TOTAL" &
SAMPLER=$!
"$S/venv/bin/python" "$S/load.py" "$PORT" "$I/home" "$SECONDS_TOTAL" > "$I/load.out" 2>&1
wait "$SAMPLER"
curl -s "http://127.0.0.1:$PORT/harness/cache" > "$I/cache.json"
kill -TERM "$PID" 2>/dev/null
for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 1; done
kill -0 "$PID" 2>/dev/null && kill -KILL "$PID"
(ss -ltn "sport = :$PORT" | grep -q LISTEN) && echo "[$NAME] port $PORT STILL BUSY" || echo "[$NAME] stopped, port $PORT free"
```

### `harness_app.py`

```python
"""Disposable-controller harness. The product app plus /harness routes. Run from a scratch cwd, never from the repo.

env: BACKEND (repo backend dir), HARNESS_HOME (scratch agent home), HARNESS_MODE = default | trim | noreader
"""
import asyncio
import ctypes
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.environ["BACKEND"])
from app.main import app  # noqa: E402
from app.services import campaign_cost_service as cost  # noqa: E402
from app.services.claude_cost_reader import CostReport, read_claude_usage, ClaudeMember  # noqa: E402
from app.services.codex_cost_reader import read_codex_usage, CodexMember  # noqa: E402

MODE = os.environ.get("HARNESS_MODE", "default")
HOME = Path(os.environ["HARNESS_HOME"])
MANIFEST = json.loads((HOME / "manifest.json").read_text())
EMPTY = CostReport(prices_as_of=None, members=[], unattributed=[], members_priced=0, members_total=0, unlisted=[])
calls = {"cost": 0}

def _members():
    out = []
    for n, item in enumerate(MANIFEST["active"]):
        out.append((ClaudeMember if item["provider"] == "claude" else CodexMember)(
            str(n), item["cwd"], item["session"], "claude-code" if item["provider"] == "claude" else "codex-cli"))
    return out

def _read_all():
    """The same two reader calls campaign_cost_service._read makes, over the scratch home and this user."""
    members = _members()
    start = datetime.now(timezone.utc) - timedelta(days=3)
    end = datetime.now(timezone.utc) + timedelta(days=1)
    claude = cost.read_claude_usage(start, end, members, home=HOME, uid=os.getuid())
    codex = cost.read_codex_usage(start, end, members, codex_home=HOME / ".codex", uid=os.getuid())
    return claude, codex

if MODE == "noreader":  # configuration (d): the harness short-circuits both readers
    cost.read_claude_usage = lambda *a, **k: EMPTY
    cost.read_codex_usage = lambda *a, **k: EMPTY

class FakeGithub:
    """Offline stand-in for the GitHub client, as in the tests: the campaign's label lists every seeded item."""

    def __init__(self, issues):
        self.issues = issues

    async def list_label_issues(self, owner, repo, label):
        return self.issues if label == "seed-v1" else []

    async def list_milestones(self, owner, repo):
        return []

    async def list_milestone_issues(self, owner, repo, milestone):
        return []

    async def get_pull(self, owner, repo, number):
        from app.services.github_client import GithubClientResponseError
        raise GithubClientResponseError("Pull request details are not seeded")

def _install_fake_github():
    import sqlite3
    from app.api.v1 import factory as factory_routes
    db = sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1])
    rows = db.execute("select issue_number, issue_title, issue_url, dispatch_status from github_work_items").fetchall()
    db.close()
    factory_routes.github_client = FakeGithub([
        {"number": n, "title": t, "html_url": u, "state": "closed" if st in {"merged", "completed", "cancelled"} else "open",
         "labels": [{"name": "seed-v1"}]} for n, t, u, st in rows])

_install_fake_github()

@app.get("/harness/cost")
async def harness_cost():
    claude, codex = await asyncio.to_thread(_read_all)  # campaign_cost also reads in a worker thread
    calls["cost"] += 1
    return {"claude_members": len(claude.members), "codex_members": len(codex.members),
            "unattributed": len(claude.unattributed) + len(codex.unattributed), "calls": calls["cost"]}

@app.get("/harness/cache")
async def harness_cache():
    from app.services import claude_cost_reader, codex_cost_reader
    return {"claude_cache": len(claude_cost_reader._FACTS_CACHE), "codex_cache": len(codex_cost_reader._FACTS_CACHE)}

def _deep_size(root):
    """Bytes of every object reachable from root (tuples, lists, dicts, sets, str, int, datetime). Each object once."""
    seen, stack, total = set(), [root], 0
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        total += sys.getsizeof(obj)
        if isinstance(obj, dict):
            stack.extend(obj.keys())
            stack.extend(obj.values())
        elif isinstance(obj, (tuple, list, set, frozenset)):
            stack.extend(obj)
    return total

@app.get("/harness/cachebytes")
async def harness_cachebytes():
    from app.services import claude_cost_reader, codex_cost_reader
    def measure():
        return {"claude_cache_mb": round(_deep_size(dict(claude_cost_reader._FACTS_CACHE)) / 1048576, 1),
                "codex_cache_mb": round(_deep_size(dict(codex_cost_reader._FACTS_CACHE)) / 1048576, 1),
                "claude_entries": len(claude_cost_reader._FACTS_CACHE), "codex_entries": len(codex_cost_reader._FACTS_CACHE)}
    return await asyncio.to_thread(measure)

# The product mounts the built frontend at "/", which would answer first. Put the harness routes before it.
_mine = [r for r in app.router.routes if getattr(r, "path", "").startswith("/harness")]
app.router.routes[:] = _mine + [r for r in app.router.routes if r not in _mine]

if MODE == "trim":  # configuration (c): a periodic malloc_trim(0), every 60 seconds, from a daemon thread
    libc = ctypes.CDLL("libc.so.6")

    def _trim():
        while True:
            time.sleep(60)
            libc.malloc_trim(0)

    threading.Thread(target=_trim, daemon=True, name="harness-trim").start()
```

### `load.py`

```python
"""Repeatable campaign-like load for one disposable controller.

usage: load.py PORT HOME SECONDS
Every 5 s: the factory read routes in routes.json, GET /harness/cost, and an append to each active session file.
"""
import json
import random
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

port, home, seconds = int(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
cfg = json.loads((Path(__file__).parent / "routes.json").read_text())
manifest = json.loads((home / "manifest.json").read_text())
rnd = random.Random(port)
state = {"at": datetime.now(timezone.utc), "cum": {}}
stats = {"ticks": 0, "errors": 0, "appended": 0}

def get(path):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=cfg.get("headers", {}))
    try:
        with urllib.request.urlopen(request, timeout=120) as reply:
            reply.read()
            return reply.status
    except Exception:
        stats["errors"] += 1
        return 0

def append(item):
    state["at"] += timedelta(seconds=5)
    stamp = state["at"].isoformat()
    text = "".join(rnd.choice("abcdefghij klmnopqrstuvwxyz\n") for _ in range(4000))
    rows = []
    if item["provider"] == "claude":
        rows.append({"type": "assistant", "sessionId": item["session"], "cwd": item["cwd"], "timestamp": stamp,
                     "message": {"id": f"msg_{uuid.uuid4().hex}", "model": "claude-sonnet-5-5",
                                 "content": [{"type": "text", "text": text}],
                                 "usage": {"input_tokens": 300, "output_tokens": 900,
                                           "cache_creation_input_tokens": 100, "cache_read_input_tokens": 40000}}})
        rows.append({"type": "user", "sessionId": item["session"], "cwd": item["cwd"], "timestamp": stamp,
                     "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
    else:
        total = state["cum"].setdefault(item["path"], 10_000_000)
        state["cum"][item["path"]] = total + 5000
        rows.append({"type": "event_msg", "timestamp": stamp, "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": total + 5000, "cached_input_tokens": total, "output_tokens": 1000}}}})
        rows.append({"type": "response_item", "timestamp": stamp, "payload": {"type": "message", "text": text}})
    data = "".join(json.dumps(row) + "\n" for row in rows)
    with open(item["path"], "a") as out:
        out.write(data)
    stats["appended"] += len(data)

end = time.time() + seconds
while time.time() < end:
    tick = time.time()
    for path in cfg["routes"]:
        get(path)
    get("/harness/cost")
    for item in manifest["active"]:
        append(item)
    stats["ticks"] += 1
    time.sleep(max(0.0, 5 - (time.time() - tick)))
print(json.dumps(stats))
```

### `sample.py`

```python
"""Sample one process: RSS every 30 s to a CSV. Stops at the time limit or when the process ends.

usage: sample.py PID OUT.csv SECONDS
Guard: it sends SIGTERM to this one PID (never another) if its RSS passes 3.5 GB or host MemAvailable drops below 5 GB.
"""
import os
import signal
import sys
import time

pid, out, seconds = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
RSS_LIMIT, AVAIL_LIMIT = 3.5 * 1024**3, 5 * 1024**3

def kv(path):
    values = {}
    with open(path) as handle:
        for line in handle:
            name, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                values[name] = int(parts[0]) * (1024 if len(parts) > 1 else 1)
    return values

start, guard = time.time(), ""
with open(out, "w") as csv:
    csv.write("elapsed_s,rss_mb,anon_mb,file_mb,pss_anon_mb,hwm_mb,threads,mem_available_mb\n")
    while time.time() - start < seconds:
        try:
            status, roll = kv(f"/proc/{pid}/status"), kv(f"/proc/{pid}/smaps_rollup")
        except OSError:
            guard = "process ended"
            break
        avail = kv("/proc/meminfo")["MemAvailable"]
        mb = lambda value: round(value / 1048576, 1)
        csv.write(f"{round(time.time() - start)},{mb(status['VmRSS'])},{mb(status.get('RssAnon', 0))},"
                  f"{mb(status.get('RssFile', 0))},{mb(roll.get('Pss_Anon', 0))},{mb(status['VmHWM'])},"
                  f"{status.get('Threads', 0) // 1},{mb(avail)}\n")
        csv.flush()
        if status["VmRSS"] > RSS_LIMIT or avail < AVAIL_LIMIT:
            guard = f"GUARD stop: rss={mb(status['VmRSS'])} MB, available={mb(avail)} MB"
            os.kill(pid, signal.SIGTERM)
            break
        time.sleep(30)
    csv.write(f"# {guard or 'time limit'}\n")
```

### `gen_sessions.py`

```python
"""Make synthetic Claude Code and Codex session files under a scratch home. Fake content only.

usage: gen_sessions.py HOME WORKSPACE_ROOT
Layout: 2 Claude workspaces and 2 Codex workspaces. Each has 1 active file (30 MB) and 3 old files (10 MB).
"""
import json
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.environ["BACKEND"])
from app.utils.path_utils import convert_path_to_folder_name  # noqa: E402

HOME, ROOT = Path(sys.argv[1]), Path(sys.argv[2])
rnd = random.Random(2488)
NOW = datetime.now(timezone.utc)
MODEL_CLAUDE, MODEL_CODEX = "claude-sonnet-5-5", "gpt-6.1-terra"

def blob(n):
    return "".join(rnd.choice("abcdefghij klmnopqrstuvwxyz\n") for _ in range(n))

def claude_rows(session, cwd, size, start):
    at, total = start, 0
    while total < size:
        for kind in ("user", "assistant", "assistant", "user"):
            at += timedelta(seconds=3)
            row = {"type": kind, "sessionId": session, "cwd": cwd, "timestamp": at.isoformat(),
                   "message": {"role": kind, "content": [{"type": "text", "text": blob(rnd.randint(1500, 9000))}]}}
            if kind == "assistant":
                row["message"].update(id=f"msg_{uuid.uuid4().hex}", model=MODEL_CLAUDE, usage={
                    "input_tokens": rnd.randint(5, 900), "output_tokens": rnd.randint(50, 3000),
                    "cache_creation_input_tokens": rnd.randint(0, 5000),
                    "cache_read_input_tokens": rnd.randint(1000, 90000)})
            line = json.dumps(row) + "\n"
            total += len(line)
            yield line

def codex_rows(session, cwd, size, start):
    yield json.dumps({"type": "session_meta", "timestamp": start.isoformat(),
                      "payload": {"id": session, "cwd": cwd}}) + "\n"
    at, total, cum = start, 0, {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    while total < size:
        at += timedelta(seconds=4)
        rows = [{"type": "turn_context", "timestamp": at.isoformat(), "payload": {"model": MODEL_CODEX}},
                {"type": "response_item", "timestamp": at.isoformat(),
                 "payload": {"type": "message", "text": blob(rnd.randint(1500, 9000))}}]
        gain = rnd.randint(1000, 20000)
        cum["input_tokens"] += gain
        cum["cached_input_tokens"] += rnd.randint(0, gain)
        cum["output_tokens"] += rnd.randint(10, 2000)
        rows.append({"type": "event_msg", "timestamp": at.isoformat(), "payload": {
            "type": "token_count", "info": {"total_token_usage": dict(cum)}}})
        for row in rows:
            line = json.dumps(row) + "\n"
            total += len(line)
            yield line

def write(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as out:
        out.writelines(lines)
    os.chmod(path, 0o600)

manifest = {"active": []}
for index, provider in enumerate(("claude", "claude", "codex", "codex")):
    cwd = str(ROOT / f"ws{index}")
    Path(cwd).mkdir(parents=True, exist_ok=True)
    for age in range(4):
        active = age == 0
        size = (30 if active else 10) * 1_048_576
        session = str(uuid.uuid4())
        start = NOW - timedelta(hours=2 + 6 * age)
        if provider == "claude":
            path = HOME / ".claude" / "projects" / convert_path_to_folder_name(cwd) / f"{session}.jsonl"
            write(path, claude_rows(session, cwd, size, start))
        else:
            day = start.date()
            path = (HOME / ".codex" / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
                    / f"rollout-{start:%Y-%m-%dT%H-%M-%S}-{session}.jsonl")
            write(path, codex_rows(session, cwd, size, start))
        if active:
            manifest["active"].append({"provider": provider, "path": str(path), "session": session, "cwd": cwd})
(HOME / "manifest.json").write_text(json.dumps(manifest))
print(json.dumps({"files": sum(1 for _ in HOME.rglob("*.jsonl")),
                  "bytes": sum(p.stat().st_size for p in HOME.rglob("*.jsonl"))}))
```
