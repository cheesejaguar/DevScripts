#!/usr/bin/env python3
"""Acceptance test: no GitHub Actions cron in this repo fires inside Shabbat.

Windows (end exclusive), judged in UTC against both offsets:
  PST: Sat 00:00 UTC to Sun 05:30 UTC
  PDT: Fri 23:00 UTC to Sun 04:30 UTC

A cron is unsafe if any fire from 2026-01-01 through 18 months later lands
in either window. Stdlib only (no croniter). Also checks that any reusable
Shabbat guard workflow's inline script matches .github/shabbat/guard.sh
when both exist.

Exit 0 if all scheduled crons are safe (or there are none). Exit 1 otherwise.
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wiring import (
    EMPTY, env_clock_problems, field_value, gated, job_fields, mapping, names, runs_git_push,
    step_fields, workflow_yaml_supported,
)

# Walk up from this file to the repo root (look for .git or .github).
HERE = Path(__file__).resolve().parent


def repo_root() -> Path:
    candidates = [HERE, *HERE.parents, Path.cwd(), *Path.cwd().parents]
    for p in candidates:
        if (p / ".github" / "workflows").is_dir():
            return p
    for p in candidates:
        if (p / ".git").exists():
            return p
    return Path.cwd()


ROOT = repo_root()
WF_DIR = ROOT / ".github" / "workflows"

PST_START = (5, 0 * 60 + 0)  # Sat 00:00, weekday Mon=0
PST_END = (6, 5 * 60 + 30)  # Sun 05:30
PDT_START = (4, 23 * 60 + 0)  # Fri 23:00
PDT_END = (6, 4 * 60 + 30)  # Sun 04:30

LONG_START = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
LONG_END = LONG_START + timedelta(days=int(18 * 30.44) + 2)

# Quoted or unquoted 5-field cron after `cron:`.
CRON_RE = re.compile(
    r"""(?m)^\s*-?\s*cron\s*:\s*(?:['\"]([^'\"]+)['\"]|([0-9*,/\-]+(?:\s+[0-9A-Za-z*,/\-]+){4}))""",
    re.IGNORECASE,
)
SCHEDULE_RE = re.compile(r"(?m)^\s*schedule\s*:")

DOW_NAMES = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}
MON_NAMES = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _token(value: str, names: dict[str, int] | None) -> int:
    v = value.strip().lower()
    if names and v in names:
        return names[v]
    return int(v)


def parse_field(field: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int]:
    out: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        stepped = False
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = int(step_s)
            part = part.strip() or "*"
            stepped = True
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _token(a, names), _token(b, names)
        else:
            # `22/1` means 22 through the field max, not only 22 (POSIX/GitHub cron).
            start = _token(part, names)
            end = hi if stepped else start
        if start > end:
            # wrap, e.g. fri-sun in some crons; handle linearly only if no wrap
            vals = list(range(start, hi + 1, step)) + list(range(lo, end + 1, step))
        else:
            vals = list(range(start, end + 1, step))
        for v in vals:
            if lo <= v <= hi:
                out.add(v)
    return out


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"expected 5-field cron, got {len(parts)}: {expr!r}")
    minute = parse_field(parts[0], 0, 59)
    hour = parse_field(parts[1], 0, 23)
    dom = parse_field(parts[2], 1, 31)
    month = parse_field(parts[3], 1, 12, MON_NAMES)
    dow_raw = parse_field(parts[4], 0, 7, DOW_NAMES)
    dow = {0 if d == 7 else d for d in dow_raw}
    dom_star = parts[2] == "*"
    dow_star = parts[4] == "*"
    return minute, hour, dom, month, dow, dom_star, dow_star


def cron_dow(dt: datetime) -> int:
    # datetime.weekday(): Mon=0 ... Sun=6. Cron: Sun=0 ... Sat=6.
    return (dt.weekday() + 1) % 7


def matches(dt: datetime, parsed: tuple) -> bool:
    minute, hour, dom, month, dow, dom_star, dow_star = parsed
    if dt.minute not in minute or dt.hour not in hour or dt.month not in month:
        return False
    day_ok = dt.day in dom
    dow_ok = cron_dow(dt) in dow
    if dom_star and dow_star:
        return True
    if (not dom_star) and (not dow_star):
        return day_ok or dow_ok
    if not dom_star:
        return day_ok
    return dow_ok


def in_window(dt: datetime, start: tuple[int, int], end: tuple[int, int]) -> bool:
    key = (dt.weekday(), dt.hour * 60 + dt.minute)
    return start <= key < end


def fires_in_range(expr: str, start: datetime, end: datetime) -> list[datetime]:
    parsed = parse_cron(expr)
    minute, hour, _dom, month, _dow, _ds, _ws = parsed
    hits: list[datetime] = []
    # Iterate candidate minutes only.
    day = start.date()
    last = end.date()
    while day < last:
        if day.month in month:
            for h in hour:
                for m in minute:
                    dt = datetime(day.year, day.month, day.day, h, m, tzinfo=timezone.utc)
                    if start <= dt < end and matches(dt, parsed):
                        hits.append(dt)
        day += timedelta(days=1)
    return hits


def extract_crons(text: str) -> list[str]:
    if not SCHEDULE_RE.search(text or ""):
        return []
    crons: list[str] = []
    # Prefer a YAML parse so unquoted `cron: 17 5 * * 6` is not missed.
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None  # type: ignore
    if yaml is not None:
        try:
            docs = list(yaml.safe_load_all(text))
        except Exception:
            docs = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            on = doc.get("on")
            # YAML 1.1 may parse a bare `on:` key as boolean true.
            if on is True:
                on = doc.get("true") or doc.get("True") or on
            if not isinstance(on, dict):
                continue
            schedule = on.get("schedule")
            if not schedule:
                continue
            if isinstance(schedule, dict):
                schedule = [schedule]
            for item in schedule:
                if isinstance(item, dict) and item.get("cron") is not None:
                    crons.append(str(item["cron"]).strip())
                elif isinstance(item, str):
                    crons.append(item.strip())
        if crons:
            return crons
    found: list[str] = []
    for m in CRON_RE.finditer(text or ""):
        expr = (m.group(1) or m.group(2) or "").strip()
        if expr:
            found.append(expr)
    return found


def describe(dt: datetime) -> str:
    return dt.strftime("%a %Y-%m-%d %H:%M UTC")


def strip_script(text: str) -> str:
    """Normalize a bash script for comparison (drop comments and blank lines)."""
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        lines.append(" ".join(s.split()))
    return "\n".join(lines)


GUARD_BLOCK = re.compile(
    r"^[ \t]*# BEGIN SHABBAT_GUARD[ \t]*\n(.*?)^[ \t]*# END SHABBAT_GUARD[ \t]*$",
    re.M | re.S,
)


def guard_sync_ok() -> list[str]:
    """If a reusable guard workflow inlines the script, it must match guard.sh."""
    errors: list[str] = []
    guard = ROOT / ".github" / "shabbat" / "guard.sh"
    if not guard.is_file():
        return errors
    src = strip_script(guard.read_text())
    for wf in sorted(WF_DIR.glob("*.yml")) + sorted(WF_DIR.glob("*.yaml")):
        text = wf.read_text()
        if "BEGIN SHABBAT_GUARD" not in text:
            continue
        chunks = GUARD_BLOCK.findall(text)
        if not chunks:
            errors.append(f"{wf.name}: found BEGIN SHABBAT_GUARD but no matching END")
            continue
        for i, chunk in enumerate(chunks, 1):
            # Unindent common YAML run-block indent
            lines = [ln[2:] if ln.startswith("  ") else ln for ln in chunk.splitlines()]
            # keep unindenting while all nonempty lines share a 2-space prefix
            body = "\n".join(lines)
            while True:
                nonempty = [ln for ln in body.splitlines() if ln.strip()]
                if nonempty and all(ln.startswith("  ") for ln in nonempty):
                    body = "\n".join(ln[2:] if ln.startswith("  ") else ln for ln in body.splitlines())
                else:
                    break
            if strip_script(body) != src:
                errors.append(
                    f"{wf.name} inline block {i} does not match .github/shabbat/guard.sh"
                )
    return errors



GUARD_WORKFLOW = "./.github/workflows/shabbat-guard.yml"
HOSTED_RUNNER = re.compile(r"(?:ubuntu|windows|macos)-(?:latest|[0-9.]+)(?:-arm)?")
STEP_GUARD = "steps.recheck.outputs.proceed == 'true'"


def _needs_guard(job, predecessor):
    return gated(job, f"needs.{predecessor}.outputs.proceed == 'true'")


def _empty_permissions(fields):
    return re.fullmatch(r"\{\s*}", field_value(fields, "permissions")) is not None


def check_workflow_wiring(wf: Path) -> list[str]:
    """Check runner and dependency gates for event-triggered workflows."""
    rel = f".github/workflows/{wf.name}"
    workflow = mapping(wf.read_text().splitlines())
    jobs = job_fields(workflow)
    if wf.name == "shabbat-guard.yml":
        problems = []
        for name, job in jobs.items():
            if not HOSTED_RUNNER.fullmatch(field_value(job, "runs-on")):
                problems.append(f"{rel}: reusable guard job {name!r} must run on a hosted runner")
            if not (_empty_permissions(job) or ("permissions" not in job
                                                and _empty_permissions(workflow))):
                problems.append(f"{rel}: reusable guard job {name!r} must set permissions: {{}}")
        return problems
    if not names(workflow, "on") - {"workflow_call", "workflow_dispatch", ""}:
        return []

    problems = []
    callers = {
        name for name, job in jobs.items() if field_value(job, "uses") == GUARD_WORKFLOW
    }
    dependencies = {name: names(job, "needs") for name, job in jobs.items()}
    recheck_jobs = []
    for name, job in jobs.items():
        label = f"{rel}: job {name!r}"
        if name in callers:
            if not _empty_permissions(job):
                problems.append(f"{label} (guard caller) must set permissions: {{}}")
            continue
        runners = names(job, "runs-on")
        # Groups and dynamic labels may route to self-hosted runners.
        if any(not HOSTED_RUNNER.fullmatch(runner) for runner in runners):
            if ("shabbat-guard" not in callers or "shabbat-guard" not in dependencies[name]
                    or not _needs_guard(job, "shabbat-guard")):
                problems.append(
                    f"{label} must depend on the hosted shabbat-guard caller and gate its "
                    "job-level if on needs.shabbat-guard.outputs.proceed == 'true'"
                )

        steps = step_fields(job)
        if not steps and field_value(job, "uses"):
            problems.append(f"{label} uses a reusable workflow and cannot recheck on its runner")
            continue
        if not steps or field_value(steps[0], "id") != "recheck":
            problems.append(f"{label} must start with an on-runner recheck step (id: recheck)")
            continue
        recheck_jobs.append(name)
        if field_value(steps[0], "shell") != "bash":
            problems.append(f"{label} recheck step must set shell: bash")
        for index, step in enumerate(steps, start=1):
            if index > 1 and not gated(step, STEP_GUARD):
                problems.append(f"{label} step {index} must require {STEP_GUARD}")
            script = field_value(step, "run")
            step_id = field_value(step, "id")
            if step_id == "recheck" or step_id.startswith("recheck-"):
                # main() requires recheck steps to be exactly the sync-checked guard
                # block, whose guard.sh body (eval of its own date output) is trusted.
                # Anything outside the block in a recheck step is still scanned here.
                script = GUARD_BLOCK.sub("", script)
            if not runs_git_push(script):
                continue
            previous = steps[index - 2] if index > 1 else {}
            previous_id = field_value(previous, "id")
            if not previous_id.startswith("recheck-"):
                problems.append(
                    f"{label} step {index} runs git push and must be immediately "
                    "preceded by a fresh recheck step (id: recheck-*)"
                )
                continue
            if field_value(previous, "shell") != "bash":
                problems.append(f"{label} {previous_id} before git push must set shell: bash")
            fresh_guard = f"steps.{previous_id}.outputs.proceed == 'true'"
            if not gated(step, fresh_guard):
                problems.append(f"{label} step {index} runs git push and must require {fresh_guard}")

    for source in recheck_jobs:
        dependents = [name for name, needs in dependencies.items() if source in needs]
        if dependents:
            outputs = mapping(jobs[source].get("outputs", EMPTY).lines)
            if not re.fullmatch(r"\$\{\{\s*steps\.recheck\.outputs\.proceed\s*}}",
                                field_value(outputs, "proceed")):
                problems.append(
                    f"{rel}: job {source!r} has dependents {dependents} and must "
                    "publish outputs.proceed from steps.recheck.outputs.proceed"
                )
        for name in dependents:
            if not _needs_guard(jobs[name], source):
                problems.append(
                    f"{rel}: job {name!r} needs {source!r} and must require "
                    f"needs.{source}.outputs.proceed == 'true'"
                )
    return problems


def main() -> int:
    if not WF_DIR.is_dir():
        print(f"No {WF_DIR}; nothing to check.")
        return 0
    problems: list[str] = []
    checked = 0
    print(f"Repo root: {ROOT}")
    print(f"Scanning {WF_DIR}")
    files = sorted(set(list(WF_DIR.glob("*.yml")) + list(WF_DIR.glob("*.yaml"))))
    for wf in files:
        crons = extract_crons(wf.read_text())
        if not crons:
            continue
        rel = f".github/workflows/{wf.name}"
        for expr in crons:
            checked += 1
            try:
                hits = fires_in_range(expr, LONG_START, LONG_END)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{rel}: cron {expr!r} failed to expand: {e}")
                continue
            pst = [h for h in hits if in_window(h, PST_START, PST_END)]
            pdt = [h for h in hits if in_window(h, PDT_START, PDT_END)]
            if pst or pdt:
                sample = pst[:3] or pdt[:3]
                problems.append(
                    f"{rel}: cron `{expr}` has {len(pst)} PST and {len(pdt)} PDT "
                    f"in-window fires (e.g. {describe(sample[0])})"
                )
            else:
                print(f"SAFE  {rel}  cron `{expr}`  fires_18m={len(hits)}")
    guard_path = ROOT / ".github" / "shabbat" / "guard.sh"
    guard = strip_script(guard_path.read_text()) if guard_path.is_file() else None
    if guard is None:
        problems.append("Missing .github/shabbat/guard.sh")
    problems.extend(guard_sync_ok())
    for wf in files:
        rel = f".github/workflows/{wf.name}: "
        text = wf.read_text()
        workflow = mapping(text.splitlines())
        jobs = job_fields(workflow)
        for label in env_clock_problems(text, workflow, jobs):
            problems.append(rel + f"{label} env cannot be verified free of SHABBAT_GUARD_NOW")
        # Container, service and $GITHUB_ENV writes can pin the clock too, so any mention
        # outside the sync-checked guard blocks fails closed.
        if re.search("SHABBAT_GUARD_NOW", GUARD_BLOCK.sub("", text), re.I):
            problems.append(rel + "SHABBAT_GUARD_NOW may only appear inside the Shabbat guard block")
        if not workflow_yaml_supported(text, workflow, jobs):
            problems.append(rel + "unsupported YAML form for the Shabbat check")
            continue

        wiring_errors = check_workflow_wiring(wf)
        for name, job in jobs.items():
            for step in step_fields(job):
                step_id = field_value(step, "id")
                if step_id == "recheck" or step_id.startswith("recheck-"):
                    try:
                        run = field_value(step, "run")
                    except (ValueError, KeyError):
                        run = ""
                    label = f"{rel}job {name!r} step {step_id!r}"
                    begin = "# BEGIN SHABBAT_GUARD\n"
                    end = "# END SHABBAT_GUARD\n"
                    body = run[len(begin):-len(end)]
                    if "BEGIN SHABBAT_GUARD" not in run and "END SHABBAT_GUARD" not in run:
                        wiring_errors.append(f"{label} must contain the Shabbat guard markers")
                    elif (not run.startswith(begin) or not run.endswith(end)
                          or "BEGIN SHABBAT_GUARD" in body or "END SHABBAT_GUARD" in body
                          or strip_script(body) != guard):
                        wiring_errors.append(f"{label} must be exactly the Shabbat guard block")
        if wiring_errors:
            details = " | ".join(error.removeprefix(rel) for error in wiring_errors)
            problems.append(rel + details)
    if problems:
        print()
        print("UNSAFE / failed checks:")
        for p in problems:
            print(f"  - {p}")
        print(f"{len(problems)} problem(s), {checked} cron(s) checked")
        return 1
    print()
    print(f"All {checked} scheduled cron(s) are outside the PST and PDT Shabbat windows.")
    return 0


def _self_check_extract() -> list[str]:
    """Guard against the quoted-only regex hole (unquoted YAML crons)."""
    failures = []
    sample = """
name: x
on:
  schedule:
    - cron: 17 5 * * 6
    - cron: "17 5 * * 1-5"
"""
    got = extract_crons(sample)
    if "17 5 * * 6" not in got or "17 5 * * 1-5" not in got:
        failures.append(f"extract_crons missed unquoted/quoted crons: {got!r}")
    # `22/1` in the hour field is 22 and 23; Fri 23:00 UTC is the PDT window start.
    if 23 not in parse_field("22/1", 0, 23):
        failures.append("parse_field failed to expand 22/1 through the field max")
    hits = fires_in_range("0 22/1 * * 5", LONG_START, datetime(2026, 3, 31, tzinfo=timezone.utc))
    pdt = [h for h in hits if in_window(h, PDT_START, PDT_END)]
    if not pdt:
        failures.append("expected 0 22/1 * * 5 to flag Fri 23:00 UTC in the PDT window")

    return failures


def _self_check_wiring() -> list[str]:
    """Negative fixtures: a deploy job and a plain hosted job must not skip recheck."""
    import tempfile
    from unittest.mock import patch

    failures = []
    deploy_no_recheck = """
name: pages
on:
  schedule:
    - cron: "17 5 * * 1"
jobs:
  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
  build:
    needs: shabbat-guard
    if: needs.shabbat-guard.outputs.proceed == 'true'
    runs-on: ubuntu-latest
    outputs:
      proceed: ${{ steps.recheck.outputs.proceed }}
    steps:
      - id: recheck
        shell: bash
        run: echo proceed=true
      - if: steps.recheck.outputs.proceed == 'true'
        run: echo build
  deploy:
    needs: build
    if: needs.build.outputs.proceed == 'true'
    runs-on: ubuntu-latest
    steps:
      - id: deployment
        uses: actions/deploy-pages@v5
"""
    plain_hosted_no_recheck = """
name: cleanup
on:
  schedule:
    - cron: "0 3 * * 1-5"
jobs:
  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
  cleanup:
    needs: shabbat-guard
    if: needs.shabbat-guard.outputs.proceed == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - run: echo delete branches
"""

    def _problems(src: str, name: str) -> list[str]:
        with tempfile.TemporaryDirectory() as td:
            wf = Path(td) / name
            wf.write_text(src)
            return check_workflow_wiring(wf)

    deploy_probs = _problems(deploy_no_recheck, "pages.yml")
    if not any("deploy" in p and "recheck" in p for p in deploy_probs):
        failures.append(
            "wiring check missed negative fixture: deploy job with no recheck: "
            f"{deploy_probs!r}"
        )
    plain_probs = _problems(plain_hosted_no_recheck, "clear_old_branches.yml")
    if not any("cleanup" in p and "recheck" in p for p in plain_probs):
        failures.append(
            "wiring check missed negative fixture: plain hosted job with no recheck: "
            f"{plain_probs!r}"
        )

    # A work job that merely mentions shabbat-guard.yml and has a step-level
    # uses: must not be treated as the guard caller.
    mention_not_caller = """
name: pages
on:
  schedule:
    - cron: "17 5 * * 1"
jobs:
  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
  build:
    needs: shabbat-guard
    if: needs.shabbat-guard.outputs.proceed == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - run: echo see .github/workflows/shabbat-guard.yml
"""
    mention_probs = _problems(mention_not_caller, "pages.yml")
    if not any("build" in p and "recheck" in p for p in mention_probs):
        failures.append(
            "wiring check missed work job that mentions shabbat-guard.yml "
            f"but is not the caller: {mention_probs!r}"
        )

    # Push immediately after a fresh recheck, but not gated on its output.
    push_ungated = """
name: pages
on:
  schedule:
    - cron: "17 5 * * 1"
jobs:
  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
  build:
    needs: shabbat-guard
    if: needs.shabbat-guard.outputs.proceed == 'true'
    runs-on: ubuntu-latest
    steps:
      - id: recheck
        shell: bash
        run: echo proceed=true
      - id: recheck-before-push
        if: steps.recheck.outputs.proceed == 'true'
        shell: bash
        run: echo proceed=true
      - if: steps.recheck.outputs.proceed == 'true'
        run: |
          git push
"""
    push_probs = _problems(push_ungated, "pages.yml")
    if not any("git push" in p and "recheck-before-push" in p for p in push_probs):
        failures.append(
            "wiring check missed git push not gated on the fresh recheck: "
            f"{push_probs!r}"
        )

    uses_work = """
name: pages
on:
  schedule:
    - cron: "17 5 * * 1"
jobs:
  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
  work:
    needs: shabbat-guard
    if: needs.shabbat-guard.outputs.proceed == 'true'
    uses: org/repo/.github/workflows/other.yml
"""
    uses_probs = _problems(uses_work, "pages.yml")
    if not any("work" in p and "uses" in p for p in uses_probs):
        failures.append(
            "wiring check missed job-level uses: work job: "
            f"{uses_probs!r}"
        )

    guard = "steps.recheck.outputs.proceed == 'true'"
    push_guard = "steps.recheck-before-push.outputs.proceed == 'true'"
    job_guard = "needs.shabbat-guard.outputs.proceed == 'true'"
    caller = """  shabbat-guard:
    uses: ./.github/workflows/shabbat-guard.yml
    permissions: {}
"""
    work_job = """  fixture-work:
    runs-on: ubuntu-latest
    steps:
      - id: recheck
        shell: bash
        run: echo "proceed=true" >> "$GITHUB_OUTPUT"
"""
    work_step = f"""      - if: {guard}
        run: echo work
"""
    unguarded_job = """  fixture-work:
    runs-on: ubuntu-latest
    steps:
      - run: echo work
"""
    workflow = "name: wiring-fixture\non: push\njobs:\n"

    def expect(label, src, *, problem_for=None, name="fixture.yml"):
        problems = _problems(src, name)
        if problem_for is None:
            if problems:
                failures.append(f"{label}: expected no wiring problems, got {problems!r}")
        elif not any(problem_for in problem for problem in problems):
            failures.append(f"{label}: expected a problem naming {problem_for}, got {problems!r}")

    with patch.dict(sys.modules, {"yaml": None}):
        # Include the caller so expression cases exercise the existing wiring path.
        gated = {
            "simple": guard,
            "expression wrapper": "${{ " + guard + " }}",
            "folded strip": f">-\n          github.event_name == 'push' &&\n          {guard}",
            "folded": f">\n          {guard}",
            "literal": f"|\n          github.event_name == 'push' &&\n          {guard}",
            "literal strip": f"|-\n          {guard}",
            "plain continuation": f"github.event_name == 'push' &&\n          {guard}",
            "parenthesized disjunction": f"(a || b) && {guard}",
            "always conjunction": f"always() && {guard}",
            "double quoted": f'"{guard}"',
            "single quoted": "'" + guard.replace("'", "''") + "'",
            "trailing comment": f"{guard} # || always()",
        }
        ungated = {
            "left disjunction": f"a || {guard}",
            "right disjunction": f"{guard} || a",
            "always": "always()",
            "not cancelled": "${{ !cancelled() }}",
            "success disjunction": f"success() || {guard}",
            "negation": "${{ !(" + guard + ") }}",
            "inequality": "steps.recheck.outputs.proceed != 'false'",
            "false comparison": "steps.recheck.outputs.proceed == 'false'",
            "wrong step": "steps.other.outputs.proceed == 'true'",
            "guard inside a string": "contains('steps.recheck.outputs.proceed == ''true''', github.ref)",
            "guard inside a comment": f"always() # {guard}",
            "folded disjunction": f">-\n          ({guard}\n          || always())",
        }
        for expected_gated, cases in ((True, gated), (False, ungated)):
            for label, expr in cases.items():
                expect(
                    f"A step {label} ({'gated' if expected_gated else 'ungated'})",
                    workflow + caller + work_job + f"      - if: {expr}\n        run: echo work\n",
                    problem_for=None if expected_gated else "fixture-work",
                )

        self_hosted_job = work_job.replace("runs-on: ubuntu-latest", "runs-on: self-hosted")
        for label, expr, problem_for in (
            ("folded conjunction", f">-\n      github.repository == 'x' &&\n      {job_guard}", None),
            ("disjunction", f"{job_guard} || always()", "fixture-work"),
        ):
            job = self_hosted_job.replace(
                "    steps:", f"    needs: shabbat-guard\n    if: {expr}\n    steps:"
            )
            expect(f"A job {label}", workflow + caller + job + work_step, problem_for=problem_for)

        push_recheck = f"""      - id: recheck-before-push
        if: {guard}
        shell: bash
        run: echo "proceed=true" >> "$GITHUB_OUTPUT"
"""
        for label, expr, problem_for in (
            ("fresh recheck conjunction", f"{guard} && {push_guard}", None),
            ("fresh recheck bypass", f"{guard} && ({push_guard} || always())", "fixture-work"),
        ):
            expect(
                f"A push {label}",
                workflow + caller + work_job + push_recheck + f"      - if: {expr}\n        run: git push\n",
                problem_for=problem_for,
            )

        for trigger in (
            "\n  push:",
            "\n  pull_request:",
            "\n  pull_request_target:",
            "\n  issues:",
            " [push, pull_request]",
            " push",
            " [workflow_dispatch, issue_comment]",
        ):
            expect(
                f"B event trigger {trigger.strip()!r}",
                f"name: wiring-fixture\non:{trigger}\njobs:\n" + unguarded_job,
                problem_for="fixture-work",
            )

        two_events = workflow.replace("on: push", "on:\n  push:\n  pull_request:")
        good_push = f"      - if: {guard} && {push_guard}\n        run: git push\n"
        expect("B guarded push and pull_request", two_events + work_job + push_recheck + good_push)
        expect(
            "B push recheck is not adjacent",
            two_events + work_job + push_recheck + work_step + good_push,
            problem_for="fixture-work",
        )
        expect(
            "B push reuses first recheck",
            workflow + work_job + f"      - if: {guard}\n        run: git push\n",
            problem_for="fixture-work",
        )
        expect(
            "B recheck is missing bash shell",
            workflow + work_job.replace("        shell: bash\n", "") + work_step,
            problem_for="fixture-work",
        )
        expect(
            "B later step is ungated",
            workflow + work_job + "      - run: echo work\n",
            problem_for="fixture-work",
        )
        for trigger in ("workflow_dispatch", "workflow_call"):
            expect(
                f"B {trigger}-only exemption",
                workflow.replace("on: push", f"on: {trigger}")
                + "# Mentions shabbat-guard.yml without calling it.\n" + unguarded_job,
            )
        expect(
            "B reusable guard exemption",
            workflow.replace("on: push", "on: workflow_call\npermissions: {}") + unguarded_job,
            name="shabbat-guard.yml",
        )
        expect(
            "B self-hosted push without caller or needs",
            workflow + self_hosted_job + work_step,
            problem_for="fixture-work",
        )
        wired_job = self_hosted_job.replace(
            "    steps:", f"    needs: shabbat-guard\n    if: {job_guard}\n    steps:"
        )
        expect("B fully wired self-hosted push", workflow + caller + wired_job + work_step)
        expect(
            "B self-hosted push has caller but does not need it",
            workflow + caller + wired_job.replace("    needs: shabbat-guard\n", "") + work_step,
            problem_for="fixture-work",
        )
        expect(
            "B self-hosted caller without empty permissions",
            workflow + caller.replace("    permissions: {}\n", "") + wired_job + work_step,
            problem_for="shabbat-guard",
        )

    for operator in ("<", ">", "<=", ">="):
        expect(
            f"Comparison {operator} preserves the recheck gate",
            workflow + work_job
            + f"      - if: (github.run_number {operator} 0) && {guard}\n        run: echo work\n",
        )

    for command in (
        "git -C dir push",
        "if true; then git push; fi",
        "true && git push",
        "false || git push",
    ):
        expect(
            f"Push needs a fresh recheck for {command!r}",
            workflow + work_job + f"      - if: {guard}\n        run: |\n          {command}\n",
            problem_for="immediately preceded",
        )
        expect(
            f"Fresh recheck permits {command!r}",
            workflow + work_job + push_recheck
            + f"      - if: {guard} && {push_guard}\n        run: |\n          {command}\n",
        )
    for command in (
        'echo "git push disabled"',
        '# git push',
        'echo "disabled; git push"',
        '# disabled; git push',
        'echo disabled # comment; git push',
    ):
        expect(
            f"Push mention is inert in {command!r}",
            workflow + work_job + f"      - if: {guard}\n        run: |\n          {command}\n",
        )

    return failures


def _self_check_main() -> list[str]:
    """Exercise the real scanner against a temporary workflows directory."""
    from contextlib import redirect_stdout
    from io import StringIO
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    workflow = """name: scanner-fixture
on: push
jobs:
  first:
    runs-on: ubuntu-latest
    steps:
      - run: echo work
"""
    failures = []
    with TemporaryDirectory() as td:
        workflows = Path(td)
        (workflows / "unguarded.yml").write_text(
            workflow + workflow[workflow.index("  first:"):].replace("first:", "second:")
        )
        (workflows / "unguarded.yaml").write_text(workflow)
        (workflows / "manual.yml").write_text(workflow.replace("on: push", "on: workflow_dispatch"))
        output = StringIO()
        with patch.object(sys.modules[__name__], "WF_DIR", workflows), redirect_stdout(output):
            status = main()
        if status != 1:
            failures.append(f"C main scan: expected exit 1 for event workflows, got {status}")
        for name in ("unguarded.yml", "unguarded.yaml", "manual.yml"):
            count = sum(f".github/workflows/{name}:" in line for line in output.getvalue().splitlines())
            expected = int(name != "manual.yml")
            if count != expected:
                failures.append(f"C main scan: expected {expected} problem line(s) for {name}, got {count}")
    recheck = workflow.replace(
        "      - run: echo work",
        '      - id: recheck\n        shell: bash\n        run: echo "proceed=true" >> "$GITHUB_OUTPUT"',
    )
    unsupported = "unsupported YAML form for the Shabbat check"
    cases = [
        ("unmarked recheck", recheck, "must contain the Shabbat guard markers", True),
        (
            "unmarked fresh recheck in a manual workflow",
            recheck.replace("on: push", "on: workflow_dispatch").replace("id: recheck", "id: recheck-push"),
            "must contain the Shabbat guard markers",
            True,
        ),
        (
            "flow jobs",
            "name: scanner-fixture\non: push\njobs: {first: {runs-on: ubuntu-latest}}\n",
            unsupported,
            True,
        ),
        ("escaped on key", workflow.replace("on:", r'"o\x6e":'), unsupported, True),
    ]
    try:
        import yaml
    except ImportError:
        pass
    else:
        cases.extend((
            ("PyYAML job mismatch", workflow.replace("first:", r'"f\x69rst":'), unsupported, False),
            ("PyYAML trigger mismatch", workflow.replace("on: push", r'on: ["p\x75sh"]'), unsupported, False),
        ))

    for label, src, diagnostic, without_yaml in cases:
        with TemporaryDirectory() as td:
            root = Path(td)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "fixture.yml").write_text(src)
            output = StringIO()
            with (patch.multiple(sys.modules[__name__], ROOT=root, WF_DIR=workflows),
                  patch.dict(sys.modules, {"yaml": None} if without_yaml else {}),
                  redirect_stdout(output)):
                status = main()
        if status != 1 or diagnostic not in output.getvalue():
            failures.append(f"C {label}: expected exit 1 with {diagnostic!r}, got exit {status}")
    return failures


def _self_check_hardening() -> list[str]:
    """Exercise guard integrity, clock overrides, and indirect push detection."""
    from contextlib import redirect_stdout
    from io import StringIO
    from tempfile import TemporaryDirectory
    from textwrap import indent
    from unittest.mock import patch

    failures = []
    indirect_pushes = ("sh -c 'git push'", "bash -c 'git push'", "$GIT push", "${GIT} push")
    positive_scripts = indirect_pushes + (
        "/bin/bash -c 'git push'",
        "bash -lc 'git push'",
        "sh -ec 'git push'",
        "sh -c \"bash -c 'git push'\"",
        '"$GIT" push',
        '"${GIT}" -C dir push',
        "GIT=git; $GIT push",
        "GIT=\"git\"; $GIT push",
        "export GIT=git; $GIT push",
        "$(command -v git) push",
        "`which git` push",
        "git-push",
        'eval "git push"',
        'eval "$CMD"',
        "env bash -c 'git push'",
        "env -u X git push",
        "timeout 30 git push",
        "xargs git push",
        'bash -c "$CMD"',
        'bash -c "$(cat x)"',
        "echo 'git push' | sh",
        "sh -s",
        '"$(git push)"',
        'echo "$(git push)"',
        "$DIR/$GIT push",
        "git -c 'alias.send=push' send",
        "bash --rcfile settings -o errexit -c 'git push'",
    )
    negative_scripts = (
        "echo \"sh -c 'git push'\"",
        'echo "git push disabled"',
        "# bash -c 'git push'",
        "bash -c 'echo hi'",
        'bash -c "echo $HOME"',
        "sh script.sh",
        "$GIT status",
        "${GIT} -C dir status",
        "GIT=git; $GIT status",
        "$RUNNER_TEMP/tool build",
        "git status",
        "git config --get remote.origin.url",
        "sudo apt-get install git",
        'GIT="echo"; "$GIT" push',
        "export GIT=/bin/echo; $GIT push",
    )
    for expected, scripts in ((True, positive_scripts), (False, negative_scripts)):
        for script in scripts:
            detected = runs_git_push(script)
            if detected != expected:
                failures.append(
                    f"LS-175 runs_git_push({script!r}): expected {expected}, got {detected}"
                )

    workflow = "name: checker-hardening-fixture\non: push\njobs:\n"
    guard = "steps.recheck.outputs.proceed == 'true'"
    push_guard = "steps.recheck-before-push.outputs.proceed == 'true'"
    work_job = """  fixture-work:
    runs-on: ubuntu-latest
    steps:
      - name: Recheck Shabbat
        id: recheck
        shell: bash
        run: echo proceed=true
"""
    push_recheck = f"""      - id: recheck-before-push
        if: {guard}
        shell: bash
        run: echo proceed=true
"""
    with TemporaryDirectory() as td:
        fixture = Path(td) / "fixture.yml"
        for command in indirect_pushes:
            fixture.write_text(
                workflow + work_job + f"      - if: {guard}\n        run: |\n          {command}\n"
            )
            problems = check_workflow_wiring(fixture)
            if not any("immediately preceded" in problem for problem in problems):
                failures.append(
                    f"LS-175 wiring for {command!r}: expected 'immediately preceded', got {problems!r}"
                )
            fixture.write_text(
                workflow + work_job + push_recheck
                + f"      - if: {guard} && {push_guard}\n        run: |\n          {command}\n"
            )
            problems = check_workflow_wiring(fixture)
            if problems:
                failures.append(
                    f"LS-175 fresh recheck for {command!r}: expected no wiring problems, got {problems!r}"
                )

    guard_source = (HERE / "guard.sh").read_bytes()
    body = guard_source.decode().split("\n", 1)[1]
    block = "# BEGIN SHABBAT_GUARD\n" + body + "# END SHABBAT_GUARD\n"
    run = "        run: |\n" + indent(block, " " * 10)
    recheck = work_job.replace("        run: echo proceed=true\n", run)
    work_step = f"      - if: {guard}\n        run: echo work\n"
    clean = workflow + recheck + work_step
    clean_push = (
        workflow + recheck + push_recheck.replace("        run: echo proceed=true\n", run)
        + f"      - if: {guard} && {push_guard}\n        run: git push\n"
    )
    exact = ("must be exactly the Shabbat guard block",)
    env_error = ("SHABBAT_GUARD_NOW", "env")
    cases = [
        ("clean push workflow", clean, ()),
        ("clean fresh recheck before git push", clean_push, ()),
        ("post-guard output override", clean.replace(
            run, run + '          echo "proceed=true" >> "$GITHUB_OUTPUT"\n'
        ), exact),
        ("pre-guard side effect", clean.replace(
            run, run.replace("          # BEGIN", "          curl -X POST https://example.invalid/hook\n"
                             "          # BEGIN")
        ), exact),
        ("keep-chomp blank line after END", clean.replace(
            run, run.replace("run: |", "run: |+") + "\n"
        ), exact),
        ("second guard block", clean.replace(run, run + indent(block, " " * 10)), exact),
        ("modified guard body", clean.replace("          set -euo pipefail\n", ""), exact),
        ("guard markers missing", clean.replace(run, "        run: echo proceed=true\n"),
         ("must contain the Shabbat guard markers",)),
        (
            "fresh recheck with trailing command",
            clean_push.replace(run + f"      - if: {guard} && {push_guard}",
                               run + f"          echo extra\n      - if: {guard} && {push_guard}"),
            exact,
        ),
    ]
    env_locations = (
        ("workflow", "jobs:\n", 0),
        ("job", "    steps:\n", 4),
        ("recheck step", "        shell: bash\n", 8),
    )
    clean_with_env = clean
    clean_with_empty_env = clean
    for level, before, spaces in env_locations:
        prefix = " " * spaces
        clean_with_env = clean_with_env.replace(
            before, f"{prefix}env:\n{prefix}  GH_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}\n" + before
        )
        clean_with_empty_env = clean_with_empty_env.replace(before, f"{prefix}env: {{}}\n" + before)
        for label, value in (
            ("env pin", "\n  SHABBAT_GUARD_NOW: '2026-12-14 10:00:00'"),
            ("quoted mixed-case env pin", '\n  "Shabbat_Guard_Now": fixed'),
            ("escaped env key", "\n" + r'  "SHABBAT_GUARD_NO\x57": fixed'),
            ("inline env pin", " {SHABBAT_GUARD_NOW: fixed}"),
            ("unrelated inline env", " {GH_TOKEN: fixed}"),
            ("env expression", " ${{ fromJSON(inputs.vars) }}"),
        ):
            env = indent(f"env:{value}\n", prefix)
            cases.append((f"{label} ({level})", clean.replace(before, env + before), env_error))

    cases.extend((
        ("ordinary block env at all levels", clean_with_env, ()),
        ("empty flow env at all levels", clean_with_empty_env, ()),
        ("env merge key", clean.replace(
            "jobs:\n", "env:\n  CLOCK: &clock {SHABBAT_GUARD_NOW: fixed}\n  <<: *clock\njobs:\n"
        ), env_error),
        ("manual workflow env pin", clean.replace(
            "on: push\n", "on: workflow_dispatch\nenv:\n  SHABBAT_GUARD_NOW: fixed\n"
        ), env_error),
        ("missing guard source", clean, ("guard.sh",)),
    ))

    with TemporaryDirectory() as td:
        root = Path(td)
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        guard_path = root / ".github" / "shabbat" / "guard.sh"
        guard_path.parent.mkdir()
        guard_path.write_bytes(guard_source)
        fixture = workflows / "fixture.yml"
        for label, src, diagnostics in cases:
            if label == "missing guard source":
                guard_path.unlink()
            fixture.write_text(src)
            output = StringIO()
            with (patch.multiple(sys.modules[__name__], ROOT=root, WF_DIR=workflows),
                  redirect_stdout(output)):
                status = main()
            expected = int(bool(diagnostics))
            report = output.getvalue()
            problem_lines = [line for line in report.splitlines() if line.startswith("  - ")]
            if status != expected or (
                diagnostics and not any(all(term in line for term in diagnostics) for line in problem_lines)
            ):
                wanted = " with " + " and ".join(map(repr, diagnostics)) if diagnostics else ""
                failures.append(f"LS-174 {label}: expected exit {expected}{wanted}, got exit {status}"
                                + (f" ({' | '.join(problem_lines)})" if problem_lines else ""))
    return failures


def _self_check_review() -> list[str]:
    """Second-pass review findings: stray clock references and here-document scripts."""
    from contextlib import redirect_stdout
    from io import StringIO
    from tempfile import TemporaryDirectory
    from textwrap import indent
    from unittest.mock import patch

    failures = []
    push_scripts = (
        "bash <<EOF\ngit push\nEOF",
        "bash <<'EOF'\nls\nEOF",
        "bash <<< 'git push'",
        "echo 'git push' | bash > log",
        "echo 'git push' | bash 2> err",
        "cat <<EOF\n$(git push)\nEOF",
        "cat <<EOF\nnever terminated\n",
    )
    inert_scripts = (
        "cat <<EOF\ngit push\nEOF",
        "cat <<'EOF'\n$(git push)\nEOF",
        "python3 - <<'PY'\nprint(\"(\")\nx = '\nPY\nls",
        "cat <<-EOF\n\tgit push\n\tEOF\ngit status",
        "bash script.sh > log",
    )
    for expected, scripts in ((True, push_scripts), (False, inert_scripts)):
        for script in scripts:
            detected = runs_git_push(script)
            if detected != expected:
                failures.append(f"LS-175 review runs_git_push({script!r}): expected {expected}, got {detected}")

    guard_source = (HERE / "guard.sh").read_bytes()
    block = "# BEGIN SHABBAT_GUARD\n" + guard_source.decode().split("\n", 1)[1] + "# END SHABBAT_GUARD\n"
    run = "        run: |\n" + indent(block, " " * 10)
    guard = "steps.recheck.outputs.proceed == 'true'"
    clean = (
        "name: review-fixture\non: push\njobs:\n  work:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - name: Recheck Shabbat\n        id: recheck\n        shell: bash\n" + run
        + f"      - if: {guard}\n        run: echo work\n"
    )
    fake_block = "          # BEGIN SHABBAT_GUARD\n" + indent(guard_source.decode().split("\n", 1)[1], " " * 10) \
        + "          # END SHABBAT_GUARD\n"
    cases = [
        ("clean workflow", clean, ()),
        ("job container env pin", clean.replace(
            "    steps:\n", "    container:\n      image: ubuntu\n      env:\n        SHABBAT_GUARD_NOW: fixed\n    steps:\n", 1
        ), ("SHABBAT_GUARD_NOW",)),
        ("service env pin", clean.replace(
            "    steps:\n", "    services:\n      db:\n        image: x\n        env:\n          Shabbat_Guard_Now: fixed\n    steps:\n", 1
        ), ("SHABBAT_GUARD_NOW",)),
        ("GITHUB_ENV clock pin in a later step", clean + (
            f"      - if: {guard}\n        run: echo \"SHABBAT_GUARD_NOW=2026-01-05 12:00:00\" >> \"$GITHUB_ENV\"\n"
        ), ("SHABBAT_GUARD_NOW",)),
        ("clock named in a comment", clean.replace("jobs:\n", "# SHABBAT_GUARD_NOW pin\njobs:\n", 1),
         ("SHABBAT_GUARD_NOW",)),
    ]
    with TemporaryDirectory() as td:
        root = Path(td)
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (root / ".github" / "shabbat").mkdir()
        (root / ".github" / "shabbat" / "guard.sh").write_bytes(guard_source)
        fixture = workflows / "fixture.yml"
        for label, src, diagnostics in cases:
            fixture.write_text(src)
            output = StringIO()
            with (patch.multiple(sys.modules[__name__], ROOT=root, WF_DIR=workflows),
                  redirect_stdout(output)):
                status = main()
            lines = [line for line in output.getvalue().splitlines() if line.startswith("  - ")]
            expected = int(bool(diagnostics))
            if status != expected or (diagnostics and not any(
                    all(term in line for term in diagnostics) for line in lines)):
                failures.append(f"LS-174 review {label}: expected exit {expected} with {diagnostics!r}, "
                                f"got exit {status} ({' | '.join(lines)})")

        # A guard-block lookalike in a non-recheck step is scanned for pushes like any other step.
        lookalike = clean.replace(
            f"      - if: {guard}\n        run: echo work\n",
            f"      - id: not-a-recheck\n        if: {guard}\n        run: |\n" + fake_block,
        )
        fixture.write_text(lookalike)
        problems = check_workflow_wiring(fixture)
        if not any("immediately preceded" in problem for problem in problems):
            failures.append(
                f"LS-175 review: guard-block lookalike in a non-recheck step must be scanned, got {problems!r}"
            )
    return failures


def _self_check_scotty_r1() -> list[str]:
    """Exercise shell push detection and decoded workflow clock overrides."""
    from contextlib import nullcontext, redirect_stdout
    from io import StringIO
    from tempfile import TemporaryDirectory
    from textwrap import indent
    from unittest.mock import patch

    failures = []
    script_cases = (
        ("M1", True, (
            "2>&1 git push",
            ">/dev/null git push",
            ">/dev/null 2>&1 git push",
            "A=1 >/dev/null git push",
            "&>/dev/null git push",
            "git 2>&1 push",
            "git push >/dev/null",
        )),
        ("M1", False, (
            "2>&1 git status",
            ">/dev/null git status",
            "git status 2>&1",
            "echo 'git push' > /tmp/x",
        )),
        ("M2", True, (
            "echo 'git push' | bash -",
            "echo 'git push' | sh -",
            "echo 'git push' | bash -s --",
            "echo 'git push' | bash /dev/stdin",
            "echo 'git push' | bash /dev/fd/0",
            "echo 'git push' | bash /proc/self/fd/0",
            "echo 'git push' | bash -s",
            "sh /dev/stdin <<EOF\ngit push\nEOF",
            "bash -s <<EOF\ngit push\nEOF",
            "bash -xs <<EOF\ngit push\nEOF",
            "sh -s",
        )),
        ("M2", False, (
            "bash -c 'echo hi' 2>&1",
            "echo x | bash script.sh",
            "bash script.sh > log",
            "curl x | bash -c 'echo hi'",
        )),
        ("M3", True, (
            "$SH -c 'git push'",
            "$SHELL -c 'git push'",
            "$SHELL <<< 'git push'",
            "echo 'git push' | $SHELL",
            '"${SH:-bash}" -c \'git push\'',
            "${GIT:-git} push",
            "${GIT:-/usr/bin/git} push",
            "CMD='git push'; $CMD",
            "GIT='git push'; $GIT",
            "SH=bash; $SH -c 'git push'",
            "A=git; B=push; $A $B",
            "git $SUB",
            "git ${SUB:-push}",
            "SUB=push; git $SUB",
        )),
        ("M3", False, (
            "$GIT status",
            "${GIT} -C dir status",
            "GIT=git; $GIT status",
            "$RUNNER_TEMP/tool build",
            "${GIT:-git} status",
            "$DIR/tool status",
            'git -C "$dir" status',
            'git commit -m "$msg"',
            "FOO=$(git status)",
        )),
        ("M4", True, (
            "git $'push'",
            'git $"push"',
            r"git $'\x70ush'",
            "$'git' push",
            r"$'\x67it' push",
            "git -C dir $'push'",
            "bash -c $'git push'",
            r"bash -c $'echo hi\ngit push'",
        )),
        ("M4", False, (
            "git $'status'",
            'git $"status"',
            r"git commit -m $'a\nb'",
        )),
    )
    for issue, expected, scripts in script_cases:
        for script in scripts:
            detected = runs_git_push(script)
            if detected != expected:
                failures.append(f"{issue} runs_git_push({script!r}): expected {expected}, got {detected}")

    guard_source = (HERE / "guard.sh").read_bytes()
    block = "# BEGIN SHABBAT_GUARD\n" + guard_source.decode().split("\n", 1)[1] + "# END SHABBAT_GUARD\n"
    run = "        run: |\n" + indent(block, " " * 10)
    guard = "steps.recheck.outputs.proceed == 'true'"
    clean = (
        "name: scotty-r1-fixture\non: push\njobs:\n  work:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - id: recheck\n        shell: bash\n" + run
    )
    fresh = f"      - id: recheck-before-push\n        if: {guard}\n        shell: bash\n" + run
    escaped_key = r'"SHABBAT_GUARD_NO\x57"'
    container = "    container:\n      image: ubuntu\n"
    services = "    services:\n      db:\n        image: postgres\n"
    container_block = container + f"      env:\n        {escaped_key}: x\n"
    services_block = services + f"        env:\n          {escaped_key}: x\n"
    env_cases = (
        ("container block env", container_block, True),
        ("container flow env", container + f"      env: {{{escaped_key}: x}}\n", True),
        ("container split-line key", container + '      env:\n        ? "SHABBAT_GUARD_NO\\\n'
         + r'          \x57"' + "\n        : x\n", True),
        ("service block env", services_block, True),
        ("container env anchor and merge", f"x-env: &e {{{escaped_key}: x}}\n", True),
        ("container ordinary env", container + "      env:\n        ORDINARY_KEY: x\n", False),
        ("container empty env", container + "      env: {}\n", False),
    )
    try:
        import yaml
    except ImportError:
        yaml = None

    with TemporaryDirectory() as td:
        root = Path(td)
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (root / ".github" / "shabbat").mkdir()
        (root / ".github" / "shabbat" / "guard.sh").write_bytes(guard_source)
        fixture = workflows / "fixture.yml"
        for issue, script in (("M1", "2>&1 git push"), ("M2", "bash -"),
                              ("M3", "${GIT:-git} push"), ("M4", "git $'push'")):
            fixture.write_text(clean + f"      - if: {guard}\n        run: |\n          {script}\n")
            problems = check_workflow_wiring(fixture)
            if not any("immediately preceded" in problem for problem in problems):
                failures.append(f"{issue} wiring ({script!r}): expected 'immediately preceded', got {problems!r}")
            fixture.write_text(
                clean + fresh + f"      - if: {guard} && steps.recheck-before-push.outputs.proceed == 'true'\n"
                f"        run: |\n          {script}\n"
            )
            problems = check_workflow_wiring(fixture)
            if problems:
                failures.append(f"{issue} wiring ({script!r}) with fresh recheck: expected no problems, got {problems!r}")

        for blocked in (False, True):
            if not blocked and yaml is None:
                continue
            cases = env_cases if not blocked else (env_cases[0], env_cases[3], *env_cases[-2:])
            for label, env, forbidden in cases:
                if label == "container env anchor and merge":
                    src = env + clean.replace("    steps:\n", container + "      env:\n        <<: *e\n    steps:\n", 1)
                else:
                    src = clean.replace("    steps:\n", env + "    steps:\n", 1)
                fixture.write_text(src)
                output = StringIO()
                yaml_context = patch.dict(sys.modules, {"yaml": None}) if blocked else nullcontext()
                with (yaml_context, patch.multiple(sys.modules[__name__], ROOT=root, WF_DIR=workflows),
                      redirect_stdout(output)):
                    status = main()
                lines = [line for line in output.getvalue().splitlines() if line.startswith("  - ")]
                expected = int(forbidden)
                if status != expected or (forbidden and not any(
                    "SHABBAT_GUARD_NOW" in line and "env" in line for line in lines
                )):
                    mode = "without PyYAML" if blocked else "with PyYAML"
                    diagnostic = " with SHABBAT_GUARD_NOW and env on one diagnostic line" if forbidden else ""
                    failures.append(f"M5 {label} {mode}: expected exit {expected}{diagnostic}, "
                                    f"got exit {status} with {lines!r}")
    return failures


def _self_check_scotty_r1_review() -> list[str]:
    """Review of the M5 fix: flow-style container and services mappings without PyYAML."""
    from contextlib import redirect_stdout
    from io import StringIO
    from tempfile import TemporaryDirectory
    from textwrap import indent
    from unittest.mock import patch

    failures = []
    guard_source = (HERE / "guard.sh").read_bytes()
    block = "# BEGIN SHABBAT_GUARD\n" + guard_source.decode().split("\n", 1)[1] + "# END SHABBAT_GUARD\n"
    run = "        run: |\n" + indent(block, " " * 10)
    clean = (
        "name: scotty-r1-review\non: push\njobs:\n  work:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - id: recheck\n        shell: bash\n" + run
    )
    key = r'"SHABBAT_GUARD_NO\x57"'
    cases = (
        ("container flow mapping with escaped key",
         f"    container: {{image: ubuntu, env: {{{key}: x}}}}\n", True),
        ("services flow mapping with escaped key",
         f"    services: {{db: {{image: postgres, env: {{{key}: x}}}}}}\n", True),
        ("container image string", "    container: ubuntu:22.04\n", False),
    )
    with TemporaryDirectory() as td:
        root = Path(td)
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (root / ".github" / "shabbat").mkdir()
        (root / ".github" / "shabbat" / "guard.sh").write_bytes(guard_source)
        fixture = workflows / "fixture.yml"
        for blocked in (False, True):
            for label, extra, forbidden in cases:
                fixture.write_text(clean.replace("    steps:\n", extra + "    steps:\n", 1))
                output = StringIO()
                with (patch.dict(sys.modules, {"yaml": None} if blocked else {}),
                      patch.multiple(sys.modules[__name__], ROOT=root, WF_DIR=workflows),
                      redirect_stdout(output)):
                    status = main()
                lines = [line for line in output.getvalue().splitlines() if line.startswith("  - ")]
                expected = int(forbidden)
                if status != expected or (forbidden and not any(
                        "SHABBAT_GUARD_NOW" in line and "env" in line for line in lines)):
                    mode = "without PyYAML" if blocked else "with PyYAML"
                    failures.append(f"M5 review {label} {mode}: expected exit {expected}, got exit {status} with {lines!r}")
    return failures


if __name__ == "__main__":
    self_check_failures = (
        _self_check_extract() + _self_check_wiring() + _self_check_main() + _self_check_hardening()
        + _self_check_review() + _self_check_scotty_r1()
        + _self_check_scotty_r1_review()
    )
    for failure in self_check_failures:
        print(f"FAIL self-check: {failure}")
    main_status = main()
    raise SystemExit(1 if self_check_failures or main_status else 0)
