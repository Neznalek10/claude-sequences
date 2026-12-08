"""The overview printed before a run: what will run, roughly how long it takes, how many tokens
it uses and what it may cost. It only informs. Nothing in a run waits for it or changes because
of it.

Numbers come from, in this order: earlier runs of the same sequence (a line per run in
`history.jsonl` in the content home), an `estimate:` the sequence author put on the step, and
built-in defaults measured on small runs."""

import hashlib
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from . import content, variants

HISTORY_FILE = "history.jsonl"
KEEP_RUNS = 20
METRICS = ("seconds", "tokens_in", "tokens_out", "cost")
DEFAULTS = {  # one attempt of a Claude step, measured on small build-app runs
    "opus": {"seconds": 50, "tokens_in": 250_000, "tokens_out": 5_000, "cost": 0.30},
    "sonnet": {"seconds": 30, "tokens_in": 170_000, "tokens_out": 3_000, "cost": 0.10},
    "haiku": {"seconds": 15, "tokens_in": 170_000, "tokens_out": 3_000, "cost": 0.01},
}
COMMAND_SECONDS = 10
INTERACTIVE_SECONDS = 600  # a conversation with the person at the keyboard
GUESS = (0.5, 3.0)
FEW = (0.5, 2.0)
RECORDED = ("done", "blocked", "awaiting_approval")


def history_path() -> Path | None:
    home = content.home()
    return home / HISTORY_FILE if home else None


def number(value) -> float:
    """A usable amount from a history line or an estimate: anything odd or absurd counts as 0."""
    try:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1e12
        return float(value) if ok else 0.0
    except (OverflowError, ValueError):
        return 0.0


def step_record(st: dict, kind: str, model: str) -> dict:
    return {"kind": kind, "model": model, "attempts": int(number(st.get("attempts"))), "cost": round(number(st.get("cost")), 4),
            "tokens_in": int(number(st.get("tokens_in"))), "tokens_out": int(number(st.get("tokens_out"))),
            "seconds": round(number(st.get("seconds")), 1)}


def record_run(seq: dict, state: dict, run_dir: Path, kind_of, model_of) -> None:
    """Appends what this run used, so the next plan can use it. Only the numbers are stored,
    never the brief. A resumed run writes its line again and the newer line replaces the older."""
    path = history_path()
    if path is None or state.get("status") not in RECORDED:
        return
    steps = {s["id"]: step_record(state["steps"][s["id"]], kind_of(s), model_of(s) if kind_of(s) == "claude" else "")
             for s in seq["steps"]
             if state["steps"][s["id"]].get("status") == "done" and state["steps"][s["id"]].get("attempts")
             and kind_of(s) != "interactive"}  # what a person types and thinks is not a number to plan with
    run_id = f"{run_dir.name}-{hashlib.sha1(str(run_dir).encode()).hexdigest()[:10]}"
    line = {"v": 1, "sequence": seq["name"], "run": run_id, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": state["status"], "steps": steps}
    lost_newline = False
    try:
        with path.open("rb") as f:
            f.seek(-1, 2)
            lost_newline = f.read(1) != b"\n"  # an earlier line that lost its newline must not swallow this one
    except OSError:  # no file yet, or an empty one
        pass
    with path.open("a") as f:
        f.write(("\n" if lost_newline else "") + json.dumps(line) + "\n")


def load_history(name: str) -> list[dict]:
    """The latest runs of this sequence, oldest first. A damaged line is skipped."""
    path = history_path()
    if path is None or not path.is_file():
        return []
    runs: dict[str, dict] = {}
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")  # one damaged byte must only cost its own line
    except OSError:
        return []
    for raw in text.splitlines():
        try:
            line = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(line, dict) and line.get("sequence") == name and isinstance(line.get("steps"), dict) \
                and isinstance(line.get("run"), str):
            runs.pop(line["run"], None)
            runs[line["run"]] = line
    return list(runs.values())[-KEEP_RUNS:]


def from_history(step_id: str, history: list[dict]) -> tuple[dict, dict, dict, int] | None:
    rows = [h["steps"][step_id] for h in history if isinstance(h["steps"].get(step_id), dict)]
    if not rows:
        return None
    typical = {m: statistics.median(number(r.get(m)) for r in rows) for m in METRICS}
    if len(rows) >= 3:
        low = {m: min(number(r.get(m)) for r in rows) for m in METRICS}
        high = {m: max(number(r.get(m)) for r in rows) for m in METRICS}
    else:
        low = {m: v * FEW[0] for m, v in typical.items()}
        high = {m: v * FEW[1] for m, v in typical.items()}
    return typical, low, high, len(rows)


def guess(step: dict, kind: str, model: str) -> tuple[dict, dict, dict, str]:
    if kind in ("claude", "interactive"):
        base = dict(DEFAULTS[next((k for k in DEFAULTS if k in model.lower()), "sonnet")])
        if kind == "interactive":
            base["seconds"] = INTERACTIVE_SECONDS
    else:
        base = {"seconds": COMMAND_SECONDS, "tokens_in": 0, "tokens_out": 0, "cost": 0.0}
    basis = "default"
    given = step.get("estimate")
    if isinstance(given, dict):
        base = dict(base)
        for key, metric, scale in (("minutes", "seconds", 60), ("tokens_in", "tokens_in", 1), ("tokens_out", "tokens_out", 1),
                                   ("cost_usd", "cost", 1)):
            if key in given:
                base[metric] = number(given[key]) * scale
        basis = "file"
    low, high = (FEW if basis == "file" else GUESS)
    return base, {m: v * low for m, v in base.items()}, {m: v * high for m, v in base.items()}, basis


def makespan(times: list[float], width: int) -> float:
    """When `times` finish if at most `width` run at once, longest first."""
    slots = [0.0] * max(1, min(width, len(times)))
    for seconds in sorted(times, reverse=True):
        slots[slots.index(min(slots))] += seconds
    return max(slots)


def estimate(seq: dict, steps: list[dict], history: list[dict], *, kind_of, model_of, params: dict, budget: float,
             worst: dict, pause_at: float | None = None) -> dict:
    """The plan for `steps` (all of them for a new run, the unfinished ones for a resume)."""
    rows = []
    sums = {"typical": dict.fromkeys(METRICS, 0.0), "low": dict.fromkeys(METRICS, 0.0), "high": dict.fromkeys(METRICS, 0.0)}
    sources = set()
    notes = []
    worst_cost = 0.0
    groups: list[list[dict]] = []
    last_parallel = False
    for step in steps:
        joined = bool(step.get("parallel")) and last_parallel
        last_parallel = bool(step.get("parallel"))
        kind = kind_of(step)
        row = {"id": step["id"], "kind": kind, "model": model_of(step) if kind in ("claude", "interactive") else "", "title": step.get("title", "")}
        cond = step.get("when")
        if cond is not None and not variants.uses_shell(cond) and not variants.holds(cond, params, lambda _c: True):
            row["skipped"] = f"skipped: {variants.describe_when(cond)} is false"
            rows.append(row)
            continue
        if kind == "wait":
            row["note"] = "waits for you"
            rows.append(row)
            notes.append(f"{step['id']}: the run stops for your approval here (not counted in the time).")
            continue
        found = from_history(step["id"], history)
        if found:
            typical, low, high, n = found
            row["basis"] = f"{n} earlier run{'s' if n != 1 else ''}"
            sources.add("history")
        else:
            typical, low, high, how = guess(step, kind, row["model"])
            row["basis"] = "from the sequence file" if how == "file" else "rough default"
            sources.add(how)
        row.update({m: typical[m] for m in METRICS})
        row["parallel"] = last_parallel
        for name, part in (("typical", typical), ("low", low), ("high", high)):
            for m in METRICS:
                sums[name][m] += part[m]
        if joined and groups:
            groups[-1].append({"typical": typical, "low": low, "high": high})
        else:
            groups.append([{"typical": typical, "low": low, "high": high}])
        if kind == "interactive":
            row["note"] = "you answer questions at the keyboard"
            notes.append(f"{step['id']}: Claude asks you questions here, so the run needs you at a terminal for about {fmt_duration(row['seconds'])}.")
        if cond is not None:
            row["note"] = (row.get("note", "") + "; " if row.get("note") else "") + f"only if {variants.describe_when(cond)}"
        if step.get("optional"):
            row["note"] = (row.get("note", "") + "; optional" if row.get("note") else "optional")
        worst_cost += worst.get(step["id"], 0.0)
        rows.append(row)
    worst_cost = min(worst_cost, budget)
    width = seq.get("max_parallel", 3)
    together = [r["id"] for r in rows if r.get("parallel")]
    if together:
        for name in sums:
            sums[name]["seconds"] = sum(makespan([g[name]["seconds"] for g in group], width) for group in groups)
        how = f"Steps run at the same time, up to {width}" if width > 1 else "Steps marked parallel run one at a time (max_parallel is 1)"
        notes.append(f"{how}: {', '.join(together)}. The time counts the longest path, tokens and cost count every step.")
    if sums["typical"]["cost"] > budget:
        notes.append(f"The expected cost is above the run budget of ${budget:.2f}. The run may stop as blocked when the budget runs out; raise it with --budget.")
    if "default" in sources:
        notes.append("Some numbers are rough defaults from small runs. They sharpen after each run of this sequence.")
    if any(variants.uses_shell(s.get("when")) for s in steps):
        notes.append("A step with a bash condition is counted as if it runs.")
    if pause_at is not None and pause_at < 100 and any(r["kind"] in ("claude", "interactive") and not r.get("skipped") for r in rows):
        notes.append(f"Before each Claude call the run waits for the reset if the 5-hour session is {pause_at:g} percent used or more.")
    basis = ("earlier runs of this sequence" if "history" in sources else "") + \
            (" and " if "history" in sources and sources - {"history"} else "") + \
            ("the sequence file's estimates" if "file" in sources else "") + \
            (" and " if "file" in sources and "default" in sources else "") + \
            ("built-in defaults" if "default" in sources else "")
    return {"sequence": seq["name"], "steps": rows, "total": sums["typical"], "low": sums["low"], "high": sums["high"],
            "worst_case_usd": round(worst_cost, 4), "budget_usd": budget, "basis": basis or "nothing to estimate", "notes": notes}


def fmt_duration(seconds: float) -> str:
    s = int(seconds + 0.5)
    if s < 90:
        return f"{s} s"
    minutes = int(s / 60 + 0.5)
    return f"{minutes} min" if minutes < 90 else f"{minutes // 60} h {minutes % 60:02d} min"


def fmt_tokens(n: float) -> str:
    return str(int(n)) if n < 1000 else f"{n / 1000:.0f}k" if n < 999_500 else f"{n / 1_000_000:.1f}M"


def render(plan: dict, heading: str = "Plan") -> str:
    ids = ", ".join(r["id"] for r in plan["steps"])
    basis = "Nothing to estimate: no step here uses time or tokens." if plan["basis"] == "nothing to estimate" \
        else f"Numbers from {plan['basis']}."
    budget_word = "run budget" if heading == "Plan" else "budget left"
    lines = [f"{heading} for {plan['sequence']}: {len(plan['steps'])} step{'s' if len(plan['steps']) != 1 else ''} ({ids})",
             basis, "",
             "| Step | Kind | Model | Time | Tokens in | Tokens out | Cost | Basis |", "|---|---|---|---|---|---|---|---|"]
    for r in plan["steps"]:
        title = " ".join(str(r["title"]).replace("|", "/").split())
        label = r["id"] + (f" ({title})" if title else "")
        if r.get("skipped"):
            lines.append(f"| {label} | {r['kind']} | | | | | | {r['skipped']} |")
        elif r["kind"] == "wait":
            lines.append(f"| {label} | approval | | you | | | | {r['note']} |")
        else:
            basis = r["basis"] + (f"; {r['note']}" if r.get("note") else "") + ("; parallel" if r.get("parallel") else "")
            lines.append(f"| {label} | {r['kind']} | {r['model'] or '-'} | {fmt_duration(r['seconds'])} | {fmt_tokens(r['tokens_in'])} | "
                         f"{fmt_tokens(r['tokens_out'])} | ${r['cost']:.2f} | {basis} |")
    t, lo, hi = plan["total"], plan["low"], plan["high"]
    used = (f"{fmt_tokens(t['tokens_in'])} tokens in (mostly cached input), {fmt_tokens(t['tokens_out'])} out"
            if t["tokens_in"] or t["tokens_out"] else "no tokens")
    lines += ["", f"Expected: {fmt_duration(t['seconds'])}, {used}, ${t['cost']:.2f}.",
              f"Likely range: {fmt_duration(lo['seconds'])} to {fmt_duration(hi['seconds'])}, ${lo['cost']:.2f} to ${hi['cost']:.2f}.",
              f"Worst case within the step caps: ${plan['worst_case_usd']:.2f} ({budget_word} ${plan['budget_usd']:.2f})."]
    if plan["notes"]:
        lines += ["", "Notes:"] + [f"- {n}" for n in plan["notes"]]
    lines += ["", "This is an estimate. It does not stop or change the run."]
    return "\n".join(lines) + "\n"
