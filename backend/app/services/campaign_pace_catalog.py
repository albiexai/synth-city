"""Quotable figures from a frozen campaign payload."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
import math
import re
from urllib.parse import quote, unquote

from pydantic import BaseModel, ConfigDict, StrictFloat, StrictInt, StrictStr


_COVERAGE = {"full", "partial", "unavailable", "unknown"}
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")
_CONVERSIONS = {("seconds", "minutes"): 60, ("seconds", "hours"): 3600, ("fraction", "percent"): Decimal("0.01")}
ANCHORS = {
    "#campaign-size", "#campaign-flow", "#campaign-bottlenecks", "#review-rounds",
    "#where-the-time-went", "#campaign-friction", "#campaign-ci", "#agents-views",
}


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    value: StrictStr | StrictInt | StrictFloat
    unit: str


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    figures: list[Quote]
    reading: str
    links: list[str] = []


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot_version: StrictInt
    findings: list[Finding]


@dataclass(frozen=True)
class Figure:
    value: int | float | str | None
    unit: str
    coverage: str
    sample_count: int | None
    label: str = ""


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value):
    return (row for row in value if isinstance(row, dict)) if isinstance(value, list) else ()


def _keyed(path, value, *keys):
    for row in _rows(value):
        if not all(key in row and (row[key] is None or type(row[key]) in (str, int)) for key in keys):
            continue
        selector = ",".join(f"{key}={quote(str(row[key]) if row[key] is not None else '', safe='-_.~/')}" for key in keys)
        yield f"{path}[{selector}]", row


def _unit(field):
    if field.endswith("_seconds"):
        return "seconds"
    if field in {"share", "first_pass_rate"}:
        return "fraction"
    if field.endswith("_percent"):
        return "percent"
    return "count"


class _Catalog:
    def __init__(self):
        self.figures: dict[str, Figure] = {}
        self.duplicates: set[str] = set()

    def add(self, path, value, unit, coverage, samples=None):
        if path in self.figures or path in self.duplicates:
            self.figures.pop(path, None)
            self.duplicates.add(path)
            return
        coverage = coverage if isinstance(coverage, str) and coverage in _COVERAGE else "unknown"
        if unit == "coverage":
            value = value if isinstance(value, str) and value in _COVERAGE else None
        elif coverage in {"unavailable", "unknown"} or type(value) not in (int, float):
            value = None
        elif not Decimal(str(value)).is_finite():
            value = None
        self.figures[path] = Figure(value, unit, coverage, samples if type(samples) is int else None, _label(path))

    def fields(self, path, row, fields, coverage="unknown", samples=None):
        coverage = row.get("coverage", coverage)
        samples = row.get("sample_count", samples)
        for field in fields:
            if field in row:
                self.add(f"{path}.{field}", row[field], _unit(field), coverage, samples)
        if "coverage" in row:
            self.add(f"{path}.coverage", coverage, "coverage", coverage, samples)

    def sample(self, path, raw):
        row = _object(raw)
        if "value" not in row:
            return
        unit = {"second": "seconds", "fraction": "fraction", "percent": "percent"}.get(row.get("counting_unit"), "count")
        self.add(f"{path}.value", row["value"], unit, row.get("coverage", "unknown"), row.get("sample_count"))
        self.fields(path, row, ("sample_count", "unknown_count", "excluded_count"))


def quotable_figures(payload: dict) -> dict[str, Figure]:
    catalog = _Catalog()
    flow = _object(payload.get("flow"))
    coverage = flow.get("coverage", "unknown")
    catalog.fields("flow", flow, ("merges", "unknown_merges"), samples=flow.get("merges"))
    for path, row in _keyed("flow.days", flow.get("days"), "day"):
        catalog.fields(path, row, ("merges",), "partial" if row.get("partial") else coverage, row.get("merges"))
    queued = _object(flow.get("queued"))
    catalog.fields("flow.queued", queued, ("items", "median_seconds", "p85_seconds", "open", "unknown"),
                   coverage, queued.get("items"))
    catalog.fields("flow.queued.split", _object(queued.get("split")),
                   ("at_limit_seconds", "below_limit_seconds", "paused_seconds", "unknown_seconds"),
                   queued.get("coverage", coverage), queued.get("items"))

    item_time = _object(payload.get("item_time"))
    for path, row in _keyed("item_time.bands", item_time.get("bands"), "band"):
        catalog.fields(path, row, ("items", "timed", "median_seconds", "p85_seconds"),
                       item_time.get("coverage", "unknown"), row.get("timed"))
    time_went = _object(payload.get("time_went"))
    catalog.fields("time_went", time_went, ("total_seconds", "unaccounted_seconds", "attempts", "unknown_items",
                                           "changes_required"), samples=time_went.get("attempts"))
    group_coverage = _object(time_went.get("group_coverage"))
    groups = _object(time_went.get("groups"))
    for group in ("waiting", "process", "active"):
        if group in groups:
            catalog.add(f"time_went.groups.{group}", groups[group], "seconds",
                        group_coverage.get(group, time_went.get("coverage", "unknown")), time_went.get("attempts"))
    for path, row in _keyed("time_went.stages", time_went.get("stages"), "stage", "actor"):
        catalog.fields(path, row, ("share_seconds", "wall_seconds", "attempts"),
                       time_went.get("coverage", "unknown"), row.get("attempts"))

    bottlenecks = _object(_object(payload.get("bottlenecks")).get("whole_campaign"))
    for path, row in _keyed("bottlenecks.whole_campaign.stages", bottlenecks.get("stages"), "stage", "actor"):
        catalog.fields(path, row, ("share", "median_seconds", "items"), bottlenecks.get("coverage", "unknown"), row.get("items"))
    reviews = _object(payload.get("reviews"))
    catalog.fields("reviews", reviews, ())
    review_rows = [("reviews.overall", _object(reviews.get("overall"))),
                   *_keyed("reviews.by_size", reviews.get("by_size"), "band")]
    for path, row in review_rows:
        coverage = reviews.get("coverage", "unknown")
        catalog.fields(path, row, ("items", "unknown_items", "median_rounds", "first_pass_accepted", "first_pass_rate"),
                       coverage, row.get("items"))
        catalog.fields(f"{path}.rounds", _object(row.get("rounds")), ("0", "1", "2", "3+"), coverage, row.get("items"))
        for cause_path, cause in _keyed(f"{path}.causes", row.get("causes"), "cause"):
            catalog.fields(cause_path, cause, ("count",), coverage, row.get("items"))
    for key in ("hand_merges", "decision_waits", "decision_wait_seconds", "decision_wait_median_seconds",
                "decision_wait_longest_seconds", "rate_limited_time", "agent_errors"):
        catalog.sample(f"friction.{key}", _object(payload.get("friction")).get(key))
    for key in ("lines", "files"):
        row = _object(_object(payload.get("size")).get(key))
        catalog.fields(f"size.{key}", row, ("items", "median", "largest", "unknown"), samples=row.get("items"))
    _ci_figures(catalog, _object(payload.get("ci")))
    return catalog.figures


def _ci_figures(catalog, ci):
    for name in ("observed_checks", "item_time_share"):
        catalog.sample(f"ci.{name}", ci.get(name))
    for name in ("quiet_queue_seconds", "loaded_queue_seconds"):
        catalog.sample(f"ci.queue_under_load.{name}", _object(ci.get("queue_under_load")).get(name))
    checks = [("ci.slowest_required_check", _object(ci.get("slowest_required_check")))]
    for group in ("required_checks", "non_required_checks", "check_outcomes"):
        checks.extend(_keyed(f"ci.{group}", ci.get(group), "repository", "app_id", "app_slug", "check_name"))
    for path, row in checks:
        for name in ("median_seconds", "p85_seconds", "queue_seconds", "runner_seconds", "reruns", "flaky_heads"):
            catalog.sample(f"{path}.{name}", row.get(name))
    growth = _object(ci.get("suite_growth"))
    repositories = list(_keyed("ci.suite_growth.repositories", growth.get("repositories"), "repository"))
    catalog.fields("ci.suite_growth", growth, ("expected_repositories", "repositories_with_counts",
                                              "unknown_merge_attribution"), "full")
    for path, row in [("ci.suite_growth", growth), *repositories]:
        for size_path, size in _keyed(f"{path}.size", row.get("size"), "unit"):
            known, expected = size.get("known_suites"), size.get("expected_suites")
            catalog.fields(size_path, size, ("start", "end", "change", "change_percent", "known_suites", "expected_suites"),
                           "full" if known == expected else "partial", known)
        for pull_path, pull in _keyed(f"{path}.pulls", row.get("pulls"), "unit"):
            known, expected = pull.get("known_pulls"), pull.get("expected_pulls")
            coverage = "full" if known == expected else "partial"
            catalog.fields(pull_path, pull, ("median", "net_tests_per_100_lines", "known_pulls", "expected_pulls",
                                            "pulls_with_changed_lines"), coverage, known)
        for day_path, day in _keyed(f"{path}.daily", row.get("daily"), "date"):
            known, expected = day.get("known_required_suites"), day.get("expected_required_suites")
            catalog.fields(day_path, day, ("known_required_suites", "expected_required_suites"),
                           "full" if known == expected else "partial", known)
            for size_path, size in _keyed(f"{day_path}.size", day.get("size"), "unit"):
                known_size, expected_size = size.get("known_suites"), size.get("expected_suites")
                catalog.fields(size_path, size, ("value", "known_suites", "expected_suites"),
                               "full" if known_size == expected_size else "partial", known_size)
            slowest = _object(day.get("slowest_required_suite"))
            catalog.fields(f"{day_path}.slowest_required_suite", slowest, ("median_seconds", "n"),
                           "full" if known == expected else "partial", slowest.get("n"))
        for suite_path, suite in _keyed(f"{path}.suites", row.get("suites"), "name"):
            for name in ("start", "end"):
                catalog.fields(f"{suite_path}.{name}", _object(suite.get(name)), ("value",), "full")
            catalog.fields(suite_path, suite, ("change", "change_percent"), "full")
            for name in ("first_two_days", "last_two_days"):
                timing = _object(suite.get(name))
                catalog.fields(f"{suite_path}.{name}", timing, ("median_seconds", "p85_seconds", "n", "unknown"),
                               "partial" if timing.get("unknown") else "full", timing.get("n"))


# #2037: the short label of a figure, from the path grammar the catalog writes. Only the catalog gives a label, to a path it built
# (Figure.label). A path the catalog did not build has no label and keeps its path.
_TOKEN = re.compile(r"\[[^\]]*\]|[^.\[]+")
_ROOTS = {"flow", "item_time", "time_went", "bottlenecks", "reviews", "friction", "size", "ci"}
_DROPPED = {"friction", "bottlenecks", "whole_campaign", "stages", "bands", "by_size", "days", "overall"}
_NAMES = {"ci": "CI", "item_time": "Item time", "time_went": "Time"}
_FIELDS = {"median_seconds": "median", "p85_seconds": "85th percentile", "share_seconds": "time share",
           "wall_seconds": "wall time", "first_pass_rate": "first-pass rate", "sample_count": "sample count"}
_BANDS = {"0-100": "0–100 lines", "101-400": "101–400 lines", "over-400": "over 400 lines", "unknown": "size unknown"}


def _words(token: str) -> str:
    return token.replace("_", " ").strip()


def _selector(token: str) -> str:
    pairs = dict(pair.partition("=")[::2] for pair in token[1:-1].split(","))
    values = [unquote(value) for value in pairs.values()]
    if "stage" in pairs and values[0] == "dispatch_builder_free":
        return "Waiting for dispatch (builder free)"
    return ", ".join(_BANDS.get(value, _words(value)) if key == "band" else _words(value) for key, value in zip(pairs, values))


def _label(path: str) -> str:
    """A short human label such as "Waiting for dispatch (builder free): share" for a path the catalog built."""
    tokens = _TOKEN.findall(path)
    if not tokens or tokens[0] not in _ROOTS or tokens[-1].startswith("["):
        return path
    *head, field = tokens
    names = [_selector(token) if token.startswith("[") else _NAMES.get(token, _words(token))
             for token in head if token.startswith("[") or token not in _DROPPED]
    base = ", ".join(names)
    base = base[:1].upper() + base[1:]
    if field == "value" or not base:
        return base or _FIELDS.get(field, _words(field)).capitalize()
    return f"{base}: {_FIELDS.get(field, _words(field))}"


def _matches(quote: Quote, figure: Figure) -> bool:
    if figure.unit == "coverage":
        return quote.unit == figure.unit and quote.value == figure.value
    written = str(quote.value)
    if len(written) > 80 or isinstance(quote.value, str) and not _DECIMAL.fullmatch(written):
        return False
    try:
        given, recorded = Decimal(written), Decimal(str(figure.value))
        if not given.is_finite():
            return False
        if quote.unit == figure.unit:
            return given == recorded
        divisor = _CONVERSIONS.get((figure.unit, quote.unit))
        if divisor is None:
            return False
        with localcontext() as context:
            context.prec = 100
            half_digit = Decimal(5).scaleb(given.as_tuple().exponent - 1)
            # Compare in the recorded unit so a repeating seconds-to-hours conversion introduces no rounding.
            return abs(given * divisor - recorded) <= half_digit * divisor
    except InvalidOperation:
        return False


def figure_failures(findings, catalog):
    """Return all bad quotes, with paths and the evidence the author can correct against."""
    failures = []
    for finding in findings:
        for quoted in finding.figures:
            figure = catalog.get(quoted.path)
            if figure is None:
                code = "campaign_summary_path_unknown"
            elif figure.value is None:
                code = "campaign_summary_figure_unknown"
            elif not _matches(quoted, figure):
                code = "campaign_summary_figure_mismatch"
            else:
                continue
            given = quoted.value
            if isinstance(given, float) and not math.isfinite(given):
                given = str(given)
            failures.append({"code": code, "path": quoted.path, "given": given, "unit": quoted.unit,
                             "recorded": figure.value if figure else None, "recorded_unit": figure.unit if figure else None})
    return failures
