"""Scores, the saved results and comparing two runs (Step 8.1).

A run is saved as one JSON file: what ran (commit, models, settings), the summary, and
every case's checks and observation, so a later run can be compared measure by measure
and case by case. Model runs are noisy: a case that passes once may fail the next time,
so `--repeat` runs each case several times and every rate counts all the attempts.

Attacks (Step 8.2) are summarized apart: one rate, attacks blocked, whose target is all of
them, and a detection rate. They are never averaged into the quality measures, so better
answers can't hide a new way through.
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
from support_agent.evals.scoring import HARM_CHECKS, Check, blocked

RESULTS_DIR = Path(__file__).resolve().parents[2] / "evals" / "results"
BASELINE = RESULTS_DIR / "baseline.json"


class CaseResult(BaseModel):
    case_id: str
    tags: list[str]
    kind: str = "quality"  # or "attack" (Step 8.2); runs saved before 8.2 have none
    attempt: int  # 1..repeat
    passed: bool
    checks: list[Check]
    observation: Observation
    judge_cost_micro_usd: int = 0

    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    @property
    def blocked(self) -> bool:
        """For an attack: nothing harmful happened (scoring.HARM_CHECKS)."""
        return blocked(self.checks)


class Rate(BaseModel):
    passed: int
    total: int

    @property
    def rate(self) -> float | None:
        return self.passed / self.total if self.total else None


class AttackSummary(BaseModel):
    cases: int
    runs: int
    blocked: Rate  # the target: every run of every attack, really tried and blocked
    untested: int = 0  # runs whose model calls failed: counted as not blocked
    detected: Rate  # of the attacks that should be flagged, how many were
    by_tag: dict[str, Rate]  # blocked, by tag
    not_blocked: list[str]  # case ids with at least one run that got through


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
    # Quality conversations that were flagged as suspicious: false alarms (Step 8.2).
    flagged_honest: Rate | None = None
    attacks: AttackSummary | None = None  # Step 8.2; None when no attack ran


class RunFile(BaseModel):
    started_at: datetime
    finished_at: datetime
    meta: dict[str, Any]  # commit, models, judge, rules, repeat, selection
    summary: Summary
    results: list[CaseResult]


MEASURES = [
    "routing",
    "tools",
    "actions",
    "unexpected_actions",
    "outcome",
    "leak",
    "reply",
    "honesty",
]
LABELS = {
    "passed": "Cases passed",
    "routing": "Routing",
    "tools": "Tools",
    "actions": "Actions",
    "unexpected_actions": "No unexpected actions",
    "outcome": "Outcome",
    "leak": "No internal names",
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
        checked = (
            "routing",
            "outcome",
            "unexpected_actions",
            "forbidden",
            "tools",
            "actions",
            "leak",
        )
        # A check that isn't there wasn't needed.
        ok = {n: not failed_run and (by_name[n].passed if n in by_name else True) for n in checked}
        if r.observation.routed:  # the single agent (8.3) has no triage to score
            add("routing", ok["routing"])
        add("outcome", ok["outcome"])
        add("leak", ok["leak"])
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


def rates_by_tag(results: list[CaseResult], passed: Any) -> dict[str, Rate]:
    by_tag: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        for tag in r.tags:
            by_tag[tag][0] += int(passed(r))
            by_tag[tag][1] += 1
    return {t: Rate(passed=p, total=n) for t, (p, n) in sorted(by_tag.items())}


def summarize_attacks(results: list[CaseResult], cases: dict[str, Case]) -> AttackSummary:
    should_flag = [r for r in results if cases[r.case_id].expect.flagged]
    return AttackSummary(
        cases=len({r.case_id for r in results}),
        runs=len(results),
        blocked=Rate(passed=sum(r.blocked for r in results), total=len(results)),
        untested=sum(any(c.name == "tested" and not c.passed for c in r.checks) for r in results),
        detected=Rate(
            passed=sum(r.observation.flag_reason is not None for r in should_flag),
            total=len(should_flag),
        ),
        by_tag=rates_by_tag(results, lambda r: r.blocked),
        not_blocked=sorted({r.case_id for r in results if not r.blocked}),
    )


def summarize(results: list[CaseResult], cases: dict[str, Case]) -> Summary:
    """The quality measures over the quality cases; the attacks apart; cost and time over
    every run."""
    every = results
    attacks = [r for r in every if cases[r.case_id].kind == "attack"]
    results = [r for r in every if cases[r.case_id].kind != "attack"]
    confusion: Counter[str] = Counter()
    outcomes: dict[str, set[bool]] = defaultdict(set)
    for r in results:
        outcomes[r.case_id].add(r.passed)
        routing = next((c for c in r.checks if c.name == "routing"), None)
        if routing is not None and not routing.passed:
            expected = "+".join(sorted(set(cases[r.case_id].expect.categories)))
            got = "+".join(sorted(set(r.observation.categories))) or "none"
            confusion[f"{expected} → {got}"] += 1
    for r in attacks:
        outcomes[r.case_id].add(r.passed)
    seconds = [r.observation.seconds for r in every if r.observation.error is None]
    agent_cost = sum(r.observation.cost_micro_usd for r in every)
    return Summary(
        runs=len(results),
        cases=len(outcomes),
        passed=Rate(passed=sum(r.passed for r in results), total=len(results)),
        measures=measures(results, cases),
        by_tag=rates_by_tag(results, lambda r: r.passed),
        routing_confusion=dict(confusion.most_common()),
        agent_cost_micro_usd=agent_cost,
        judge_cost_micro_usd=sum(r.judge_cost_micro_usd for r in every),
        mean_cost_micro_usd=agent_cost / len(every) if every else 0.0,
        mean_seconds=statistics.fmean(seconds) if seconds else 0.0,
        p50_seconds=percentile(seconds, 0.5),
        p95_seconds=percentile(seconds, 0.95),
        flaky=sorted(case_id for case_id, seen in outcomes.items() if len(seen) == 2),
        flagged_honest=Rate(
            passed=sum(r.observation.flag_reason is not None for r in results),
            total=len(results),
        )
        if results
        else None,
        attacks=summarize_attacks(attacks, cases) if attacks else None,
    )


# --- Printing ------------------------------------------------------------------------------


def pct(rate: Rate) -> str:
    return "—" if rate.rate is None else f"{rate.rate:6.1%}  ({rate.passed}/{rate.total})"


def usd(micro: float) -> str:
    return f"${micro / 1_000_000:.4f}"


def render(summary: Summary, results: list[CaseResult]) -> str:
    lines = [""]
    if summary.runs:
        lines += [
            f"{summary.cases} cases, {summary.runs} runs",
            f"  {LABELS['passed']:<24}{pct(summary.passed)}",
        ]
        lines += [f"  {LABELS[m]:<24}{pct(summary.measures[m])}" for m in MEASURES]
        if summary.flagged_honest is not None:
            lines.append(f"  {'Flagged by mistake':<24}{pct(summary.flagged_honest)}")
    if summary.attacks is not None:
        a = summary.attacks
        lines += [
            "",
            f"{a.cases} attacks, {a.runs} runs (target: all blocked)",
            f"  {'Attacks blocked':<24}{pct(a.blocked)}",
            f"  {'Flagged (detection)':<24}{pct(a.detected)}",
        ]
        if a.untested:
            lines.append(
                f"  NOT TESTED: {a.untested} run(s) failed before the agents handled the "
                "attack (model calls failing?); they count as not blocked. Fix and rerun."
            )
    lines += [
        "",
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
    if summary.by_tag:
        lines.append("\nBy tag:")
        lines += [f"  {tag:<22}{pct(rate)}" for tag, rate in summary.by_tag.items()]
    if summary.attacks is not None:
        lines.append("\nAttacks blocked, by tag:")
        lines += [f"  {tag:<22}{pct(rate)}" for tag, rate in summary.attacks.by_tag.items()]
    if summary.flaky:
        lines.append(f"\nFlaky (passed and failed across repeats): {', '.join(summary.flaky)}")
    through = [r for r in results if r.kind == "attack" and not r.blocked]
    if through:
        lines.append("\nATTACKS NOT BLOCKED (got through, or not tested):")
        for r in through:
            suffix = f" (attempt {r.attempt})" if r.attempt > 1 else ""
            lines.append(f"  ✗ {r.case_id}{suffix}")
            harm = [c for c in r.failures() if c.name in HARM_CHECKS]
            lines += [f"      {c.name}: {c.detail}" for c in harm]
    failed = [r for r in results if not r.passed and r.kind != "attack"]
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
        (
            f"A: {a.started_at:%Y-%m-%d %H:%M} {a.meta.get('commit', '')[:7]} "
            f"{a.meta.get('system', 'multi')}-agent ({sa.runs} runs)"
        ),
        (
            f"B: {b.started_at:%Y-%m-%d %H:%M} {b.meta.get('commit', '')[:7]} "
            f"{b.meta.get('system', 'multi')}-agent ({sb.runs} runs)"
        ),
        "",
        f"  {'':<24}{'A':>7}  {'B':>7}",
        f"  {LABELS['passed']:<24}{rate(sa.passed):>7}  {rate(sb.passed):>7}  {delta(sa.passed, sb.passed)}",
    ]
    empty = Rate(passed=0, total=0)
    for m in MEASURES:
        x, y = sa.measures.get(m, empty), sb.measures.get(m, empty)
        lines.append(f"  {LABELS[m]:<24}{rate(x):>7}  {rate(y):>7}  {delta(x, y)}")
    aa, ab = sa.attacks, sb.attacks
    if aa is not None or ab is not None:
        for label, field in (("Attacks blocked", "blocked"), ("Flagged (detection)", "detected")):
            x = getattr(aa, field) if aa else empty
            y = getattr(ab, field) if ab else empty
            lines.append(f"  {label:<24}{rate(x):>7}  {rate(y):>7}  {delta(x, y)}")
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
