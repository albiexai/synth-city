"""Private fixture extension and independent, anonymous v4.4.3 read oracle."""

import json
import os
import sqlite3
import stat
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

ORIGIN = "http://127.0.0.1:18783"
TEAM, CAMPAIGN = 1, 2902
SELECTOR = "milestone:Sample app 2.0"


def require(condition, reason):
    if not condition:
        raise SystemExit(f"Campaign journey: {reason}")


def fixture_file(root, name):
    path = root / name
    entry = path.lstat()
    require(stat.S_ISREG(entry.st_mode) and entry.st_uid == os.getuid() and entry.st_nlink == 1,
            "refusing a linked, non-owned or non-regular fixture file")
    return path


def seed(root):
    # This hook runs only during stock seed creation in our empty mktemp
    # root; the server has not yet started or read the offline GitHub fixture.
    require(os.environ.get("TEST_INSTANCE") == "1" and os.environ.get("TEST_INSTANCE_ROOT") == str(root)
            and os.environ.get("SYNTH_CITY_URL") == ORIGIN and Path.cwd() == root / "run",
            "seed hook is not running inside the isolated launcher")
    path = fixture_file(root, "campaign-backlog.json")
    data = json.loads(path.read_text())
    sample, = [r for r in data["repositories"] if (r["owner"], r["repo"]) == ("example-org", "sample-app")]
    milestone, = sample["milestones"]
    require(sample["available"] is False and sample["issues"] == [] and milestone["title"] == "Sample app 2.0",
            "unexpected base backlog; use the v4.4.3 stock seed")
    sample["available"] = True
    # #104 has a real merged Work row; #105 is queued. #106 has no Work
    # row: it contributes to the denominator but not the Work page total.
    # #107 is closed as a duplicate, not delivered. #101 is outside scope.
    for number, title, state, reason in (
        (104, "Rename the sync command", "closed", "completed"),
        (105, "Add keyboard shortcuts", "open", None),
        (106, "Document the release", "open", None),
        (107, "Duplicate release note", "closed", "duplicate"),
    ):
        sample["issues"].append(dict(number=number, title=title, state=state, state_reason=reason,
                                     labels=[], milestone=milestone))
    path.write_text(json.dumps(data))
    # Add just one campaign, tied to the same current team lifetime as the
    # stock finished campaign. Never replace/modify existing rows.
    database = fixture_file(root, "deck-e2e.db")
    with sqlite3.connect(database.as_uri() + "?mode=rw", uri=True) as db:
        db.execute("PRAGMA foreign_keys=ON")
        inserted = db.execute("""
            INSERT INTO campaigns (id, team_context_key, preset_id, selector, status, started_at, created_at)
            SELECT ?, c.team_context_key, c.preset_id, ?, 'active', c.finished_at, c.finished_at
            FROM campaigns c JOIN factory_context_keys k ON c.team_context_key=k.context_key
            WHERE c.id=2901 AND c.status='finished' AND c.preset_id=?
            AND k.key_kind='team' AND k.numeric_id=c.preset_id AND k.retired_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM campaigns WHERE status IN ('active', 'finishing'))
        """, (CAMPAIGN, SELECTOR, TEAM))
        require(inserted.rowcount == 1, "unexpected campaign seed or team lifetime")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


http = build_opener(ProxyHandler({}), NoRedirect())


def get(path):
    try:
        with http.open(ORIGIN + path, timeout=8) as response:
            return json.load(response)
    except HTTPError as exc:
        # Never echo controller payloads or privately configured metadata.
        raise SystemExit(f"Anonymous GET {path} returned HTTP {exc.code}") from None


def probe(root, version):
    health = get("/health")
    instance = health.get("test_instance")
    require(health.get("version") == version and isinstance(instance, dict) and instance.get("root") == str(root),
            "refusing a controller that does not match the local checkout and private root")
    summary = get(f"/api/v1/agent-teams/presets/{TEAM}/summary")["campaign"]
    require(summary["campaign_status"] == "active" and summary["backlog_state"] == "available",
            "active offline backlog not available")

    factory = "/api/v1/factory"
    live = get(f"{factory}/campaigns?status=live")["campaigns"]
    require(len(live) == 1 and live[0]["id"] == CAMPAIGN and live[0]["team"]["id"] == TEAM
            and live[0]["selector"] == SELECTOR, "live discovery did not return the seeded scope")
    scoped = get(f"{factory}/work-items?campaign_id={CAMPAIGN}")
    all_time = get(f"{factory}/work-items")
    campaign = scoped["campaign"]
    done, scope, closed = (summary[k] for k in ("done_count", "in_scope_count", "closed_without_delivery_count"))
    require((done, scope, closed) == (1, 3, 1), "summary did not classify the merged, open and duplicate issues")
    require((campaign["id"], campaign["selector"], campaign["done"], campaign["in_scope"])
            == (CAMPAIGN, SELECTOR, done, scope), "team summary and campaign-scoped Work disagree")
    items = {i["item"]["issue_number"]: i["item"]["id"] for i in scoped["items"]}
    outside = [i["item"]["id"] for i in all_time["items"] if i["item"]["issue_number"] == 101]
    require(set(items) == {104, 105} and scoped["total"] == 2 and len(outside) == 1
            and all_time["total"] > scope and all_time.get("campaign") is None,
            "fixture does not distinguish campaign scope, tracked Work and all time")
    attention = [i["item"]["id"] for i in all_time["items"] if i["category"] == "attention"]
    require(len(attention) > 0 and not set(attention).intersection(items.values()),
            "expected attention items outside the active campaign")
    reminders = get(f"{factory}/overview")["reminder_attention"]
    release, = [r for r in reminders if r["kind"] == "workspace_release"]
    detail, = [r["item"] for r in all_time["items"] if r["item"]["id"] == release["work_item_id"]]
    require(detail["issue_number"] == release["issue_number"] != detail["id"],
            "fixture must distinguish the GitHub issue from the item that needs attention")
    print(json.dumps(dict(team=TEAM, done=done, scope=scope, closed=closed, selector=campaign["selector"],
                          allTime=all_time["total"], mergedItem=items[104], outsideItem=outside[0],
                          reminderIssue=release["issue_number"], reminderTitle=detail["issue_title"],
                          campaignItems=sorted(items.values()), attentionItems=attention)))


if __name__ == "__main__":
    mode, supplied_root = sys.argv[1:]
    root = Path(supplied_root)
    require(root.resolve(strict=True) == root and root.parent == Path("/tmp") and root.is_dir()
            and root.stat().st_uid == os.getuid() and stat.S_IMODE(root.stat().st_mode) == 0o700,
            "refusing a non-private or non-temporary root")
    for marker in (".deck-e2e-root", ".mobile-campaign-fixture"):
        fixture_file(root, marker)
    version = (Path(__file__).resolve().parents[3] / "VERSION").read_text().strip()
    require(tuple(map(int, version.split("."))) >= (4, 4, 3), "requires v4.4.3 or later")
    if mode == "--seed":
        seed(root)
    elif mode == "--probe":
        probe(root, version)
    else:
        raise SystemExit("Expected --seed or --probe")
