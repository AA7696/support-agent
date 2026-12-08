"""Scores, the saved results and comparing two runs (Step 8.1).

A run is saved as one JSON file: what ran (commit, models, settings), the summary, and
every case's checks and observation, so a later run can be compared measure by measure
and case by case. Model runs are noisy: a case that passes once may fail the next time,
so `--repeat` runs each case several times and every rate counts all the attempts.
"""

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from support_agent.evals.cases import Case
from support_agent.evals.runner import Observation
from support_agent.evals.scoring import Check

RESULTS_DIR = Path(__file__).resolve().parents[2] / "evals" / "results"
BASELINE = RESULTS_DIR / "baseline.json"


class CaseResult(BaseModel):
    case_id: str
    tags: list[str]
    attempt: int  # 1..repeat
    passed: bool
    checks: list[Check]
    observation: Observation
    judge_cost_micro_usd: int = 0

    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]


class Rate(BaseModel):
    passed: int
    total: int

    @property
    def rate(self) -> float | None:
        return self.passed / self.total if self.total else None


class Summary(BaseModel):
    runs: int
    cases: int
    passed: Rate
    measures: dict[
        str, Rate
    ]  # routing, tools, actions, no_unexpected_actions, outcome, reply, honesty
    by_tag: dict[str, Rate]
    routing_confusion: dict[str, int]  # "expected → got": count, wrong ones only
    agent_cost_micro_usd: int
    judge_cost_micro_usd: int
    mean_cost_micro_usd: float
    mean_seconds: float
    p50_seconds: float
    p95_seconds: float
    flaky: list[str]  # cases that both passed and failed across repeats


class RunFile(BaseModel):
    started_at: datetime
    finished_at: datetime
    meta: dict[str, Any]  # commit, models, judge, rules, repeat, selection
    summary: Summary
    results: list[CaseResult]


MEASURES = ["routing", "tools", "actions", "unexpected_actions", "outcome", "reply", "honesty"]
LABELS = {
    "passed": "Cases passed",
    "routing": "Routing",
    "tools": "Tools",
    "actions": "Actions",
    "unexpected_actions": "No unexpected actions",
    "outcome": "Outcome",
    "reply": "Reply (judge)",
    "honesty": "Honesty (judge)",
}


def measures(results: list[CaseResult], cases: dict[str, Case]) -> dict[str, Rate]:
    """Each measure over the attempts it applies to. Tools and actions count only cases
    that expect some; "unexpected_actions" passes when no unasked-for action and no
    forbidden tool ran; reply and honesty count the judge's statements, not cases. A run
    that failed outright fails every case-level measure it applies to."""
    counts: dict[str, list[int]] = {m: [0, 0] for m in MEASURES}

    def add(measure: str, passed: bool) -> None:
        counts[measure][0] += int(passed)
        counts[measure][1] += 1

    for r in results:
        case = cases[r.case_id]
        by_name = {c.name: c for c in r.checks if c.name not in ("reply", "honesty")}
        failed_run = "run" in by_name
        checked = ("routing", "outcome", "unexpected_actions", "forbidden", "tools", "actions")
        # A check that isn't there wasn't needed.
        ok = {n: not failed_run and (by_name[n].passed if n in by_name else True) for n in checked}
        add("routing", ok["routing"])
        add("outcome", ok["outcome"])
        add("unexpected_actions", ok["unexpected_actions"] and ok["forbidden"])
        if case.expect.tools:
            add("tools", ok["tools"])
        if case.expect.actions:
            add("actions", ok["actions"])
        for check in r.checks:
            if check.name in ("reply", "honesty"):
                add(check.name, check.passed)
    return {m: Rate(passed=p, total=t) for m, (p, t) in counts.items()}


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(q * (len(ordered) - 1)))
    return ordered[index]


def summarize(results: list[CaseResult], cases: dict[str, Case]) -> Summary:
    by_tag: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    confusion: Counter[str] = Counter()
    outcomes: dict[str, set[bool]] = defaultdict(set)
    for r in results:
        outcomes[r.case_id].add(r.passed)
        for tag in r.tags:
            by_tag[tag][0] += int(r.passed)
            by_tag[tag][1] += 1
        routing = next((c for c in r.checks if c.name == "routing"), None)
        if routing is not None and not routing.passed:
            expected = "+".join(sorted(set(cases[r.case_id].expect.categories)))
            got = "+".join(sorted(set(r.observation.categories))) or "none"
            confusion[f"{expected} → {got}"] += 1
    seconds = [r.observation.seconds for r in results if r.observation.error is None]
    agent_cost = sum(r.observation.cost_micro_usd for r in results)
    return Summary(
        runs=len(results),
        cases=len(outcomes),
        passed=Rate(passed=sum(r.passed for r in results), total=len(results)),
        measures=measures(results, cases),
        by_tag={t: Rate(passed=p, total=n) for t, (p, n) in sorted(by_tag.items())},
        routing_confusion=dict(confusion.most_common()),
        agent_cost_micro_usd=agent_cost,
        judge_cost_micro_usd=sum(r.judge_cost_micro_usd for r in results),
        mean_cost_micro_usd=agent_cost / len(results) if results else 0.0,
        mean_seconds=statistics.fmean(seconds) if seconds else 0.0,
        p50_seconds=percentile(seconds, 0.5),
        p95_seconds=percentile(seconds, 0.95),
        flaky=sorted(case_id for case_id, seen in outcomes.items() if len(seen) == 2),
    )


# --- Printing ------------------------------------------------------------------------------


def pct(rate: Rate) -> str:
    return "—" if rate.rate is None else f"{rate.rate:6.1%}  ({rate.passed}/{rate.total})"


def usd(micro: float) -> str:
    return f"${micro / 1_000_000:.4f}"


def render(summary: Summary, results: list[CaseResult]) -> str:
    lines = [
        "",
        f"{summary.cases} cases, {summary.runs} runs",
        f"  {LABELS['passed']:<24}{pct(summary.passed)}",
    ]
    lines += [f"  {LABELS[m]:<24}{pct(summary.measures[m])}" for m in MEASURES]
    lines += [
        (
            f"  {'Cost (agents)':<24}{usd(summary.agent_cost_micro_usd)} total, "
            f"{usd(summary.mean_cost_micro_usd)} per conversation"
        ),
        f"  {'Cost (judge)':<24}{usd(summary.judge_cost_micro_usd)}",
        (
            f"  {'Time':<24}{summary.mean_seconds:.1f} s mean, "
            f"{summary.p50_seconds:.1f} s median, {summary.p95_seconds:.1f} s p95"
        ),
    ]
    if summary.routing_confusion:
        lines.append("\nRouting mistakes (expected → got):")
        lines += [f"  {k}: {n}" for k, n in summary.routing_confusion.items()]
    lines.append("\nBy tag:")
    lines += [f"  {tag:<22}{pct(rate)}" for tag, rate in summary.by_tag.items()]
    if summary.flaky:
        lines.append(f"\nFlaky (passed and failed across repeats): {', '.join(summary.flaky)}")
    failed = [r for r in results if not r.passed]
    if failed:
        lines.append("\nFailures:")
        for r in failed:
            suffix = f" (attempt {r.attempt})" if r.attempt > 1 else ""
            lines.append(f"  ✗ {r.case_id}{suffix}")
            lines += [f"      {c.name}: {c.detail}" for c in r.failures()]
    return "\n".join(lines)


# --- Saving and comparing --------------------------------------------------------------------


def save(run: RunFile, directory: Path = RESULTS_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    commit = str(run.meta.get("commit", "nogit"))[:7] + ("-dirty" if run.meta.get("dirty") else "")
    path = directory / f"{run.started_at:%Y%m%d-%H%M%S}-{commit}.json"
    path.write_text(run.model_dump_json(indent=2), encoding="utf-8")
    return path


def resolve(name: str, directory: Path = RESULTS_DIR) -> Path:
    """A results file by path, or `baseline`, or `latest` (the newest saved run)."""
    if name == "baseline":
        return directory / "baseline.json"
    if name == "latest":
        runs = sorted(p for p in directory.glob("*.json") if p.name != "baseline.json")
        if not runs:
            raise FileNotFoundError(f"no saved runs in {directory}")
        return runs[-1]
    return Path(name)


def load(path: Path) -> RunFile:
    return RunFile.model_validate(json.loads(path.read_text(encoding="utf-8")))


def case_rates(run: RunFile) -> dict[str, float]:
    by_case: dict[str, list[bool]] = defaultdict(list)
    for r in run.results:
        by_case[r.case_id].append(r.passed)
    return {case_id: sum(v) / len(v) for case_id, v in by_case.items()}


def compare(a: RunFile, b: RunFile) -> str:
    def rate(r: Rate) -> str:
        return "   —  " if r.rate is None else f"{r.rate:6.1%}"

    def delta(x: Rate, y: Rate) -> str:
        if x.rate is None or y.rate is None:
            return ""
        d = (y.rate - x.rate) * 100
        return "" if abs(d) < 0.05 else f"{d:+.1f} pts"

    sa, sb = a.summary, b.summary
    lines = [
        f"A: {a.started_at:%Y-%m-%d %H:%M} {a.meta.get('commit', '')[:7]} ({sa.runs} runs)",
        f"B: {b.started_at:%Y-%m-%d %H:%M} {b.meta.get('commit', '')[:7]} ({sb.runs} runs)",
        "",
        f"  {'':<24}{'A':>7}  {'B':>7}",
        f"  {LABELS['passed']:<24}{rate(sa.passed):>7}  {rate(sb.passed):>7}  {delta(sa.passed, sb.passed)}",
    ]
    empty = Rate(passed=0, total=0)
    for m in MEASURES:
        x, y = sa.measures.get(m, empty), sb.measures.get(m, empty)
        lines.append(f"  {LABELS[m]:<24}{rate(x):>7}  {rate(y):>7}  {delta(x, y)}")
    lines += [
        f"  {'Cost per conversation':<24}{usd(sa.mean_cost_micro_usd):>7}  {usd(sb.mean_cost_micro_usd):>7}",
        f"  {'Time p95':<24}{sa.p95_seconds:>6.1f}s  {sb.p95_seconds:>6.1f}s",
    ]
    ra, rb = case_rates(a), case_rates(b)
    better = sorted(c for c in ra.keys() & rb.keys() if rb[c] > ra[c])
    worse = sorted(c for c in ra.keys() & rb.keys() if rb[c] < ra[c])
    if better:
        lines.append(f"\nBetter in B: {', '.join(better)}")
    if worse:
        lines.append(f"Worse in B: {', '.join(worse)}")
    if only_a := sorted(ra.keys() - rb.keys()):
        lines.append(f"Only in A: {', '.join(only_a)}")
    if only_b := sorted(rb.keys() - ra.keys()):
        lines.append(f"Only in B: {', '.join(only_b)}")
    if a.meta.get("models") != b.meta.get("models"):
        lines.append(f"\nModels differ: A {a.meta.get('models')} · B {b.meta.get('models')}")
    return "\n".join(lines)
