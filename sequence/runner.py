"""Sequence runner. Reads a YAML sequence and runs each step as one fresh
`claude -p` call. State lives in a run folder on disk. The runner runs the
gates itself, retries a failed step with the failure attached, and stops
when attempts or the budget run out."""

import argparse
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from . import __version__, config, content, doctor, limits, plan, resources, variants
from .claude_bin import find_claude
from .gates import GATES, Ctx, load_features, run_gates, target_fingerprint

REPO = content.REPO
PLUGIN = "sequences"
DEFAULT_ALLOWED = ["Read", "Glob", "Grep", "Write", "Edit"]
DEFAULT_DENY = [
    "Bash(rm:*)", "Bash(sudo:*)", "Bash(git push:*)",
    "Bash(git reset --hard:*)", "Bash(git clean:*)",
]
DEFAULT_STEP_BUDGET = 2.0
COMMAND_KINDS = ("run", "python")
DEFAULT_COMMAND_TIMEOUT_MIN = 10
TAIL_LINES = 40
DEFAULT_LIMIT_BUFFER_MIN = 3.0
DEFAULT_PAUSE_AT = 90.0
MAX_LIMIT_WAITS = 12
WAIT_SLICE_S = 30
MAX_SCHEDULE_AHEAD = timedelta(days=30)
LIMITED = "limited"
DEFERRED = "deferred"
BUSY = "busy"
DEFAULT_SAME_FAILURE_LIMIT = 3
DEFAULT_MAX_PARALLEL = 3
MAX_PARALLEL = 16
PARALLEL_BARRED_GATES = ("checklist", "features_only", "target_unchanged")
EXIT_CODES = {"done": 0, "blocked": 1, "awaiting_approval": 3, "interrupted": 130}


def command_kind(step: dict) -> str | None:
    return next((k for k in COMMAND_KINDS if k in step), None)


def is_claude(step: dict) -> bool:
    return "wait" not in step and not command_kind(step)


def kind_of(step: dict) -> str:
    if "wait" in step:
        return "wait"
    if command_kind(step):
        return "command"
    return "interactive" if step.get("interactive") else "claude"


def out_var(step_id: str) -> str:
    return "SEQ_OUT_" + re.sub(r"\W", "_", step_id).upper()


def shorten(text: str, limit: int = 3000) -> str:
    """Keeps the start and the end: the end of command output holds the error."""
    return text if len(text) <= limit else text[:300] + "\n[...]\n" + text[-(limit - 310):]


def read_brief(run_dir: Path) -> str:
    with (run_dir / "brief.md").open(newline="") as f:
        text = f.read()
    return text[:-1] if text.endswith("\n") else text


def claude_for(seq: dict) -> str:
    """The claude binary, looked up only when the sequence has a step that calls it."""
    if not any(is_claude(s) for s in seq["steps"]):
        return ""
    claude = find_claude()
    if not (shutil.which(claude) or Path(claude).is_file()):
        raise ValueError(f"claude binary not found: {claude}")
    return claude


def validate(seq: dict) -> None:
    if not isinstance(seq, dict) or not seq.get("steps"):
        raise ValueError("sequence needs a non-empty `steps` list")
    seen: list[str] = []
    out_vars: set[str] = set()
    for s in seq["steps"]:
        if not isinstance(s, dict) or "id" not in s:
            raise ValueError("every step must be a mapping with an `id`")
        if not isinstance(s["id"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", s["id"]):
            raise ValueError(f"step id {s['id']!r} must start with a letter or digit and use only letters, digits, _ . -")
        if s["id"] in seen:
            raise ValueError(f"duplicate step id {s['id']}")
        kinds = [k for k in ("skill", "wait", *COMMAND_KINDS) if k in s]
        if len(kinds) + ("prompt" in s and not kinds) != 1:
            raise ValueError(f"step {s['id']} needs exactly one of `skill`, `prompt`, `wait`, `run` or `python`")
        kind = command_kind(s)
        if kind and (not isinstance(s[kind], str) or not s[kind].strip()):
            raise ValueError(f"step {s['id']}: `{kind}` must be a non-empty string")
        if kind:
            if out_var(s["id"]) in out_vars:
                raise ValueError(f"step {s['id']}: its output variable {out_var(s['id'])} is already used by another step")
            out_vars.add(out_var(s["id"]))
        if "timeout_min" in s:
            t = s["timeout_min"]
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 10080:
                raise ValueError(f"step {s['id']}: `timeout_min` must be a positive number, at most 10080 (a week)")
        if "retries" in s:
            retries = s["retries"]
            if not kind or not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 1000:
                raise ValueError(f"step {s['id']}: `retries` is a whole number from 0 to 1000 and only for `run` or `python` steps")
        freeze = s.get("freeze", [])
        if not isinstance(freeze, list) or any(not isinstance(f, str) or Path(f).name != f for f in freeze):
            raise ValueError(f"step {s['id']}: freeze must be a list of plain file names")
        for g in s.get("gate") or []:
            if not isinstance(g, dict) or len(g) != 1 or next(iter(g)) not in GATES:
                raise ValueError(f"step {s['id']} has an invalid gate entry: {g!r}")
        for d in s.get("depends_on", []):
            if d not in seen:
                raise ValueError(f"step {s['id']} depends on unknown or later step {d}")
        if s.get("on_fail") and s["on_fail"] not in seen + [s["id"]]:
            raise ValueError(f"step {s['id']} on_fail must name this or an earlier step")
        seen.append(s["id"])
    validate_parallel(seq)
    validate_interactive(seq)
    validate_values(seq)
    validate_variants(seq)


def batch_of(steps: list[dict], i: int) -> list[dict]:
    """The steps that run together with `steps[i]`: the unbroken run of `parallel: true` steps
    around it (just that step when it is not parallel)."""
    if not steps[i].get("parallel"):
        return [steps[i]]
    lo = i
    while lo > 0 and steps[lo - 1].get("parallel"):
        lo -= 1
    hi = i
    while hi + 1 < len(steps) and steps[hi + 1].get("parallel"):
        hi += 1
    return steps[lo:hi + 1]


def validate_interactive(seq: dict) -> None:
    """`interactive: true` hands the keyboard to Claude for the step, so a person can answer questions."""
    for s in seq["steps"]:
        if "interactive" not in s:
            continue
        if not isinstance(s["interactive"], bool):
            raise ValueError(f"step {s['id']}: `interactive` must be true or false")
        if not s["interactive"]:
            continue
        if "wait" in s or command_kind(s):
            raise ValueError(f"step {s['id']}: `interactive` is only for Claude steps (`skill` or `prompt`)")
        if s.get("parallel"):
            raise ValueError(f"step {s['id']}: an interactive step cannot be `parallel`")
        for key in ("max_turns", "max_budget_usd", "timeout_min"):
            if key in s:
                raise ValueError(f"step {s['id']}: an interactive step has no `{key}`: the person at the keyboard ends it")


def validate_parallel(seq: dict) -> None:
    """`max_parallel` and the steps marked `parallel: true`. Steps in one batch run at the same
    time, so they must not need each other, wait for a person, jump back, or use the files and
    checks that belong to one step at a time."""
    if "same_failure_limit" in seq:
        value = seq["same_failure_limit"]
        if isinstance(value, bool) or not isinstance(value, int) or not 2 <= value <= 50:
            raise ValueError("`same_failure_limit` must be a whole number from 2 to 50")
    resources.check(seq.get("resources"))
    for s in seq["steps"]:
        if "worktree" in s and not isinstance(s["worktree"], bool):
            raise ValueError(f"step {s['id']}: `worktree` must be true or false")
    if "max_parallel" in seq:
        value = seq["max_parallel"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PARALLEL:
            raise ValueError(f"`max_parallel` must be a whole number from 1 to {MAX_PARALLEL}")
    steps = seq["steps"]
    for i, s in enumerate(steps):
        if "parallel" not in s:
            continue
        if not isinstance(s["parallel"], bool):
            raise ValueError(f"step {s['id']}: `parallel` must be true or false")
        if not s["parallel"]:
            continue
        for key in ("wait", "on_fail", "freeze"):
            if key in s:
                raise ValueError(f"step {s['id']}: a parallel step cannot use `{key}`")
        for g in s.get("gate") or []:
            if isinstance(g, dict) and set(g) & set(PARALLEL_BARRED_GATES):
                raise ValueError(f"step {s['id']}: a parallel step cannot use the `{next(iter(set(g) & set(PARALLEL_BARRED_GATES)))}` gate")
        mates = {m["id"] for m in batch_of(steps, i)} - {s["id"]}
        for d in s.get("depends_on", []):
            if d in mates:
                raise ValueError(f"step {s['id']} depends on {d}, which runs at the same time: they cannot both be `parallel`")


def positive(value, whole: bool = False) -> bool:
    ok = isinstance(value, int if whole else (int, float)) and not isinstance(value, bool)
    return ok and 0 < value <= 1e12


def validate_values(seq: dict) -> None:
    """Types and ranges of the keys the runner does arithmetic or string work with, so a bad value
    in the file or in `--set` stops the run at load time instead of in the middle of it."""
    for key, whole in (("budget_usd", False), ("max_retries", True)):
        if key in seq and not positive(seq[key], whole):
            raise ValueError(f"`{key}` must be a positive {'whole number' if whole else 'number'}")
    names = [("model", seq)] + [("model", s) for s in seq["steps"]] + [("skill", s) for s in seq["steps"]]
    for key, holder in names:
        if key in holder and (not isinstance(holder[key], str) or not holder[key].strip()):
            raise ValueError(f"{'step ' + holder['id'] + ': ' if holder is not seq else ''}`{key}` must be a non-empty name")
    for s in seq["steps"]:
        for key, whole in (("max_turns", True), ("max_budget_usd", False)):
            if key in s and not positive(s[key], whole):
                raise ValueError(f"step {s['id']}: `{key}` must be a positive {'whole number' if whole else 'number'}")
        tools = s.get("allowed_tools")
        if "allowed_tools" in s and (not isinstance(tools, list) or not tools or any(not isinstance(t, str) or not t.strip() for t in tools)):
            raise ValueError(f"step {s['id']}: `allowed_tools` must be a non-empty list of tool names")
        if "loop" in s:
            loop = s["loop"]
            if not isinstance(loop, dict) or ("max_iterations" in loop and not positive(loop["max_iterations"], True)):
                raise ValueError(f"step {s['id']}: `loop` must be a mapping, and `max_iterations` a positive whole number")


def validate_variants(seq: dict) -> None:
    """Checks the keys that vary a sequence: parameters, instructions, prompts, conditions and so on."""
    names = set(variants.param_specs(seq))
    if "instructions" in seq and (not isinstance(seq["instructions"], str) or not seq["instructions"].strip()):
        raise ValueError("`instructions` must be non-empty text")
    doctor.check_shape(seq, names)
    for s in seq["steps"]:
        sid, claude = s["id"], is_claude(s)
        for key in ("prompt", "system"):
            if key in s:
                if not claude:
                    raise ValueError(f"step {sid}: `{key}` is only for Claude steps")
                if not isinstance(s[key], str) or not s[key].strip():
                    raise ValueError(f"step {sid}: `{key}` must be non-empty text")
        if "effort" in s and (not claude or s["effort"] not in variants.EFFORTS):
            raise ValueError(f"step {sid}: `effort` is for Claude steps and one of {', '.join(variants.EFFORTS)}")
        if "disallowed_tools" in s:
            tools = s["disallowed_tools"]
            if not claude or not isinstance(tools, list) or any(not isinstance(t, str) or not t.strip() for t in tools):
                raise ValueError(f"step {sid}: `disallowed_tools` is a list of tool patterns, for Claude steps")
        if "env" in s:
            env = s["env"]
            if not command_kind(s) or not isinstance(env, dict) or any(
                    not isinstance(k, str) or not variants.NAME.match(k) or k.startswith("SEQ_")
                    or not isinstance(v, (str, int, float, bool)) for k, v in env.items()):
                raise ValueError(f"step {sid}: `env` maps names (not starting SEQ_) to plain values, for `run` or `python` steps")
        if "when" in s:
            variants.check_when(s["when"], names, sid)
        if "optional" in s and (not isinstance(s["optional"], bool) or "wait" in s):
            raise ValueError(f"step {sid}: `optional` is true or false and not for approval steps")
        if "title" in s and (not isinstance(s["title"], str) or not s["title"].strip()):
            raise ValueError(f"step {sid}: `title` must be text")
        if "estimate" in s:
            est = s["estimate"]
            if not isinstance(est, dict) or set(est) - {"minutes", "tokens_in", "tokens_out", "cost_usd"} or any(
                    isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1e12 for v in est.values()):
                raise ValueError(f"step {sid}: `estimate` takes numbers (0 or more) for minutes, tokens_in, tokens_out and cost_usd")
    variants.check_templates(seq, names)


def sequence_path(name: str) -> Path:
    return Path(name) if name.endswith((".yaml", ".yml")) else content.find(f"sequences/{name}.yaml")


def check_budget(value: float | None) -> None:
    if value is not None and not 0 < value < math.inf:
        raise ValueError("budget must be a positive number")


def load_sequence(name: str, sets: list[str] | None = None) -> dict:
    """The sequence as the runner runs it: `--set` overrides, `defaults` and prompt files folded in."""
    path = sequence_path(name)
    seq = variants.prepare(variants.apply_overrides(yaml.safe_load(path.read_text()), sets), path.resolve().parent)
    validate(seq)
    return seq


def now() -> datetime:
    return datetime.now().astimezone()


def idle(seconds: float) -> None:
    time.sleep(seconds)


def parse_duration(text: str) -> timedelta:
    compact = text.strip().lower().replace(" ", "")
    parts = re.findall(r"(\d+(?:\.\d+)?)([hms])", compact)
    if not compact or "".join(n + u for n, u in parts) != compact:
        raise ValueError(f"bad duration {text!r}: use for example 45s, 90m, 2h or 1h30m")
    seconds = sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts)
    if not 0 < seconds < MAX_SCHEDULE_AHEAD.total_seconds():
        raise ValueError(f"bad duration {text!r}: must be more than 0 and less than 30 days")
    return timedelta(seconds=seconds)


def parse_at(text: str, current: datetime) -> datetime:
    """`HH:MM` is the next such local time (today if still ahead, else tomorrow). A full
    `YYYY-MM-DD HH:MM` is that local time and must be in the future."""
    text = text.strip()
    short = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if short:
        hour, minute = int(short[1]), int(short[2])
        if hour > 23 or minute > 59:
            raise ValueError(f"bad time {text!r}: hour 0 to 23, minute 0 to 59")
        due = current.replace(tzinfo=None, hour=hour, minute=minute, second=0, microsecond=0)
        if due.astimezone() <= current:
            due += timedelta(days=1)
        return due.astimezone()
    try:
        due = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"bad time {text!r}: use HH:MM or YYYY-MM-DD HH:MM (local time)") from None
    due = due.astimezone() if due.tzinfo is None else due
    if due <= current:
        raise ValueError(f"time {text!r} is in the past")
    if due - current > MAX_SCHEDULE_AHEAD:
        raise ValueError(f"time {text!r} is more than 30 days away")
    return due


def read_timing(args: argparse.Namespace, reason: str) -> dict:
    """The timing options of `run` or `resume`, checked, as keys for run.json."""
    out: dict = {}
    buffer = args.limit_buffer
    if buffer is not None:
        if not 0 <= buffer <= 240:
            raise ValueError("--limit-buffer must be between 0 and 240 minutes")
        out["limit_buffer_min"] = buffer
    if args.pause_at is not None:
        if not 0 < args.pause_at <= 100:
            raise ValueError("--pause-at must be more than 0 and at most 100 (percent)")
        out["pause_at"] = args.pause_at
    if args.at is not None:
        out["wait_until"] = parse_at(args.at, now()).isoformat()
    elif args.in_ is not None:
        out["wait_until"] = (now() + parse_duration(args.in_)).isoformat()
    if "wait_until" in out:
        out["wait_reason"] = reason
    if getattr(args, "now", False):
        out["clear_wait"] = True
    return out


def with_defaults(timing: dict, settings: dict) -> dict:
    """Timing from the command line, with the config file filling what was not given."""
    keys = ("pause_at", "limit_buffer_min", "model_overrides")
    return {**{k: settings[k] for k in keys if settings.get(k) not in (None, {})}, **timing}


def run_budget(args_budget: float | None, seq: dict, settings: dict) -> float | None:
    """The budget `run` starts with: --budget if given, else the sequence's own budget
    held under the config's cap. None leaves the choice to new_run."""
    if args_budget is not None or "budget_cap_usd" not in settings:
        return args_budget
    return min(seq.get("budget_usd", 6.0), settings["budget_cap_usd"])


def apply_timing(state: dict, timing: dict) -> None:
    timing = dict(timing)
    if timing.pop("clear_wait", False) or "wait_until" in timing:
        for key in ("wait_until", "wait_reason", "session"):  # the stored usage would only re-trigger the wait
            state.pop(key, None)
    state.update(timing)


def check_timing_state(state: dict) -> None:
    """Rejects a hand-edited run.json whose timing fields are unusable, with a clean error."""
    try:
        for key, ok in (("limit_buffer_min", lambda v: 0 <= v <= 240), ("pause_at", lambda v: 0 < v <= 100),
                        ("limit_waits", lambda v: v >= 0)):
            if key in state and (isinstance(state[key], bool) or not isinstance(state[key], (int, float)) or not ok(state[key])):
                raise ValueError(key)
        session = state.get("session")
        if session:
            used = session["used"]
            if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 1:
                raise ValueError("session")
            if datetime.fromisoformat(session["resets_at"]).tzinfo is None:
                raise ValueError("session")
        carried = state.get("limit_from")
        if carried is not None and not (isinstance(carried, dict) and isinstance(carried.get("step"), str)
                                        and isinstance(carried.get("dir"), str)):
            raise ValueError("limit_from")
        if not isinstance(state.get("after_limit", ""), str):
            raise ValueError("after_limit")
        variants.check_params_state(state.get("params", {}))
        sets = state.get("sets", [])
        if not isinstance(sets, list) or any(not isinstance(x, str) for x in sets):
            raise ValueError("sets")
        models = state.get("model_overrides", {})
        if not isinstance(models, dict) or any(not isinstance(k, str) or not k or not isinstance(v, str) or not v for k, v in models.items()):
            raise ValueError("model_overrides")
        for st in state["steps"].values():
            hits = st.get("limit_hits", 0)
            if isinstance(hits, bool) or not isinstance(hits, int) or hits < 0:
                raise ValueError("limit_hits")
    except (TypeError, KeyError, ValueError, AttributeError):
        raise ValueError("run.json has an unreadable timing field (limit_buffer_min, pause_at, limit_waits, session, limit_hits, limit_from, after_limit, model_overrides, params or sets)") from None


def stored_wait(state: dict) -> datetime | None:
    raw = state.get("wait_until")
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise ValueError("run.json has an unreadable wait_until") from None
    return when if when.tzinfo else when.astimezone()


def ensure_git(target: Path) -> None:
    if not (target / ".git").exists():
        subprocess.run(["git", "init", "-b", "main", "-q"], cwd=target, check=True)
    exclude = target / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if ".sequence/" not in text:
        exclude.write_text(text + ".sequence/\n")


def new_run(seq: dict, brief: str, target: Path, budget: float | None, source: str = "",
            params: dict | None = None, sets: list[str] | None = None) -> tuple[Path, dict]:
    check_budget(budget)
    if not brief.strip():
        raise ValueError("brief is empty")
    target.mkdir(parents=True, exist_ok=True)
    ensure_git(target)
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", str(seq["name"])).strip(".") or "run"
    run_dir = target / ".sequence" / "runs" / f"{datetime.now():%Y%m%dT%H%M%S}-{slug}"
    (run_dir / "steps").mkdir(parents=True)
    (run_dir / "brief.md").write_text(brief + "\n")
    state = {
        "name": seq["name"], "source": source or seq["name"], "target": str(target), "run_dir": str(run_dir),
        "budget_usd": seq.get("budget_usd", 6.0) if budget is None else budget, "total_cost": 0.0,
        "status": "running", "reason": "", "last_failure": "", "params": dict(params or {}), "sets": list(sets or []),
        "steps": {s["id"]: {"status": "pending", "attempts": 0, "cost": 0.0} for s in seq["steps"]},
    }
    save_state(run_dir, state)
    return run_dir, state


def save_state(run_dir: Path, state: dict) -> None:
    """Writes run.json through a temporary file, so a reader or a crash never sees half a file."""
    tmp = run_dir / f".run.json.{os.getpid()}.{threading.get_ident()}"
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, run_dir / "run.json")


def build_cmd(claude: str, seq: dict, step: dict, prompt: str, budget: float, overrides: dict | None = None) -> list[str]:
    model = step.get("model", seq.get("model", "sonnet"))
    cmd = [
        claude, "-p", prompt,
        "--model", (overrides or {}).get(model, model),
        "--output-format", "stream-json", "--verbose",
        "--setting-sources", "project",
        "--plugin-dir", str(content.plugin_dir()),
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
        "--max-turns", str(step.get("max_turns", 30)),
        "--max-budget-usd", f"{budget:.2f}",
    ]
    if step.get("effort"):
        cmd += ["--effort", step["effort"]]
    if step.get("system"):
        cmd += ["--append-system-prompt", step["system"]]
    return cmd + ["--allowedTools", *step.get("allowed_tools", DEFAULT_ALLOWED),
                  "--disallowedTools", *DEFAULT_DENY, *step.get("disallowed_tools", [])]


def build_interactive_cmd(claude: str, seq: dict, step: dict, prompt: str, overrides: dict | None = None) -> list[str]:
    """The command for a step the person talks to: the normal Claude screen, not print mode."""
    model = step.get("model", seq.get("model", "sonnet"))
    cmd = [claude, prompt, "--model", (overrides or {}).get(model, model),
           "--setting-sources", "project", "--plugin-dir", str(content.plugin_dir()), "--permission-mode", "acceptEdits"]
    if step.get("effort"):
        cmd += ["--effort", step["effort"]]
    if step.get("system"):
        cmd += ["--append-system-prompt", step["system"]]
    return cmd + ["--allowedTools", *step.get("allowed_tools", DEFAULT_ALLOWED),
                  "--disallowedTools", *DEFAULT_DENY, *step.get("disallowed_tools", [])]


def is_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def call_interactive(cmd: list[str], cwd: Path) -> dict:
    """Runs Claude on the person's terminal until they leave it. Ctrl+C belongs to Claude while it runs,
    so the runner ignores it meanwhile. Cost and tokens are not known."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        code = subprocess.run(cmd, cwd=cwd).returncode
    except OSError as e:
        return {"subtype": "error_start", "is_error": True, "total_cost_usd": 0.0, "result": f"could not start claude: {e}"}
    finally:
        signal.signal(signal.SIGINT, previous)
    return {"subtype": "success" if code == 0 else "error_exit", "is_error": code != 0, "total_cost_usd": 0.0,
            "result": f"the session ended with exit code {code}"}


def parse_stream(stdout: str) -> dict | None:
    """The `result` event of a stream-json run, with the last `rate_limit_event` attached
    as `rate_limit_info`. None when the run never printed a result."""
    result = info = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info")
        elif isinstance(event, dict) and event.get("type") == "result":
            result = event
    if result is not None and info is not None:
        result["rate_limit_info"] = info
    return result


LIVE: set = set()
LIVE_LOCK = threading.Lock()
STOP = threading.Event()


def track(proc: subprocess.Popen) -> None:
    with LIVE_LOCK:
        LIVE.add(proc)


def untrack(proc: subprocess.Popen) -> None:
    with LIVE_LOCK:
        LIVE.discard(proc)


def kill_live() -> None:
    """Kills every process a worker thread started, so an interrupted batch leaves nothing running."""
    with LIVE_LOCK:
        procs = list(LIVE)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def call_claude(cmd: list[str], cwd: Path, timeout_s: int, limits: dict | None = None) -> dict:
    try:
        proc = subprocess.Popen(resources.wrap(cmd, limits), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except OSError as e:  # for example a prompt too long for the command line
        return {"subtype": "error_start", "is_error": True, "total_cost_usd": 0.0, "result": f"could not start claude: {e}"}
    track(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return {"subtype": "timeout", "is_error": True, "total_cost_usd": 0.0, "result": f"timed out after {timeout_s}s"}
    except BaseException:
        kill_group(proc)
        raise
    finally:
        untrack(proc)
    result = parse_stream(stdout)
    if result is None:
        plain = "\n".join(line for line in stdout.splitlines() if not line.lstrip().startswith("{"))
        killed = f"[killed, probably over the memory cap of {limits['step_memory_gb']:g} GB] " \
            if limits and limits.get("step_memory_gb") and proc.returncode in (137, -9) else ""
        return {"subtype": "bad_output", "is_error": True, "total_cost_usd": 0.0, "result": killed + (stdout + stderr)[-500:],
                "limit_text": (plain + "\n" + stderr)[-500:]}
    return result


def template_context(step: dict, run_dir: Path, target: Path, attempt: int, params: dict | None, brief: str) -> dict:
    return {"brief": brief, "target": str(target), "run_dir": str(run_dir), "step": step["id"], "attempt": str(attempt),
            **(params or {})}


def param_env(params: dict | None) -> dict:
    return {f"SEQ_PARAM_{name.upper()}": value for name, value in (params or {}).items()}


def make_prompt(step: dict, run_dir: Path, target: Path, attempt: int, last_failure: str, after_limit: bool = False,
                params: dict | None = None, instructions: str = "", brief: str = "") -> str:
    ctx = template_context(step, run_dir, target, attempt, params, brief)
    own = variants.render(step["prompt"], ctx) if step.get("prompt") else ""
    shared = variants.render(instructions, ctx) if instructions else ""
    if step.get("skill"):
        head = f"/{PLUGIN}:{step['skill']} step={step['id']} attempt={attempt}\n"
    else:
        head = f"STEP {step['id']} attempt {attempt}. Do this:\n{own}\n\n"
    head += f"RUN_DIR: {run_dir}\nTARGET: {target}\nSTEP: {step['id']}\nATTEMPT: {attempt}\n"
    for name, value in (params or {}).items():
        head += f"PARAM {name}: {value}\n"
    if after_limit:
        head += ("RESUMING: the previous call stopped early because the Claude usage limit was reached. "
                 "Its work so far is in the target and the run folder. Check what exists and continue "
                 "where it stopped instead of starting over.\n")
    if last_failure:
        head += f"PREVIOUS FAILURES, fix these first:\n{last_failure}\n"
    if step.get("skill"):
        extra = "\n\n".join(t for t in (shared, own) if t.strip())
        if extra:
            head += f"ADDITIONAL INSTRUCTIONS:\n{extra}\n"
    elif shared:
        head += f"GENERAL INSTRUCTIONS:\n{shared}\n"
    return head


def cap_for(seq: dict, step: dict) -> int:
    loop = step.get("loop", {}).get("max_iterations")
    if loop:
        return loop
    if command_kind(step):
        if "retries" in step:
            return 1 + step["retries"]
        return seq.get("max_retries", 3) if step.get("on_fail") else 1
    return seq.get("max_retries", 3)


def tail_of(*paths: Path) -> str:
    text = ""
    for path in paths:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 20000))
            text += f.read().decode(errors="replace") + "\n"
    return "\n".join(text.strip().splitlines()[-TAIL_LINES:])


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def run_command(step: dict, kind: str, run_dir: Path, target: Path, sdir: Path, n: int, earlier: list[str],
                params: dict | None = None, limits: dict | None = None) -> dict:
    """Run a `run` (bash) or `python` step directly, with no Claude call. Output goes to files
    in the step folder, so a chatty command cannot fill memory, and a timeout kills the whole
    process group. `earlier` lists the steps before this one: only their outputs are exported."""
    result = {"subtype": "success", "is_error": False, "exit_code": 0, "total_cost_usd": 0.0, "result": ""}
    timeout_s = step.get("timeout_min", DEFAULT_COMMAND_TIMEOUT_MIN) * 60
    try:
        code = step[kind] if step[kind].endswith("\n") else step[kind] + "\n"
        script = sdir / ("command.sh" if kind == "run" else "code.py")
        script.write_text(code)
        argv = ["bash", "-e", "-o", "pipefail", str(script)] if kind == "run" else [sys.executable, str(script)]
        brief = read_brief(run_dir)
        ctx = template_context(step, run_dir, target, n, params, brief)
        own_env = {k: variants.render(variants.text_of(v), ctx) for k, v in (step.get("env") or {}).items()}
        env = {
            **os.environ, **own_env, **param_env(params), "SEQ_RUN_DIR": str(run_dir), "SEQ_TARGET": str(target),
            "SEQ_STEP": step["id"], "SEQ_ATTEMPT": str(n), "SEQ_BRIEF": brief,
        }
        for step_id in earlier:
            done = run_dir / "outputs" / f"{step_id}.txt"
            if done.is_file():
                env[out_var(step_id)] = str(done)
        if kind == "python":
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(target), os.environ.get("PYTHONPATH")]))
        with (sdir / "stdout.txt").open("wb") as out, (sdir / "stderr.txt").open("wb") as err:
            proc = subprocess.Popen(resources.wrap(argv, limits), cwd=target, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=err, start_new_session=True)
            track(proc)
            try:
                result["exit_code"] = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                kill_group(proc)
                result["exit_code"] = None
            except BaseException:
                kill_group(proc)
                raise
            finally:
                untrack(proc)
    except OSError as e:
        result.update(subtype="error_start", is_error=True, exit_code=None, result=f"could not start: {e}")
        return result
    if result["exit_code"] is None:
        result.update(subtype="timeout", is_error=True,
                      result=f"timed out after {timeout_s:g}s\n{tail_of(sdir / 'stdout.txt', sdir / 'stderr.txt')}")
    elif result["exit_code"] != 0:
        killed = f" (killed, probably over the memory cap of {limits['step_memory_gb']:g} GB)" \
            if limits and limits.get("step_memory_gb") and result["exit_code"] in (-9, -15, 137, 143) else ""
        result.update(subtype="error_exit", is_error=True,
                      result=f"exit {result['exit_code']}{killed}\n{tail_of(sdir / 'stdout.txt', sdir / 'stderr.txt')}")
    return result


def count_of(step: dict, st: dict) -> int:
    """What the attempt cap counts. A command step counts only its failures, so running again
    after a loop-back costs nothing. The loop still ends: every loop-back is caused by a
    failure, and failures are never reset (except by `resume`). A Claude call that only hit the
    usage limit does no work and fails no gate, so it does not count either."""
    return st.get("failures", 0) if command_kind(step) else st["attempts"] - st.get("limit_hits", 0)


def out_of_attempts(seq: dict, step: dict, st: dict) -> bool:
    return count_of(step, st) - st.get("cap_base", 0) >= cap_for(seq, step)


def token_counts(result: dict) -> tuple[int, int]:
    """Input tokens (fresh, cache writes and cache reads) and output tokens of one call."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return 0, 0

    def count(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf else 0

    return count("input_tokens") + count("cache_creation_input_tokens") + count("cache_read_input_tokens"), count("output_tokens")


def attempt(seq: dict, state: dict, run_dir: Path, step: dict, claude: str, save=None) -> str:
    """Runs one attempt: "ok", "failed", or LIMITED when Claude stopped on the usage limit
    (no gates run, the call does not count, `state["limit_reset"]` holds the reset time).
    `save` writes run.json; a parallel step passes it because its `state` is a private copy."""
    target = Path(state["target"])
    st = state["steps"][step["id"]]
    caps = state.get("resources")
    if (busy := wait_for_room(caps)):
        state["busy_reason"] = busy
        return BUSY
    st["attempts"] += 1
    n = st["attempts"]
    started = time.monotonic()
    (save or (lambda: save_state(run_dir, state)))()
    sdir = run_dir / "steps" / f"{step['id']}-{n}"
    sdir.mkdir(parents=True, exist_ok=True)
    carried = state.pop("limit_from", None)
    base = None
    if isinstance(carried, dict) and carried.get("step") == step["id"] and isinstance(carried.get("dir"), str):
        base = run_dir / "steps" / Path(carried["dir"]).name
    features = base / "features.json" if base and (base / "features.json").is_file() else run_dir / "features.json"
    if features.is_file():
        shutil.copy(features, sdir / "features.json")
    gates = list(step.get("gate") or [])
    if "freeze" not in step:
        gates.append({"frozen": True})
    for g in gates:
        if "checklist" in g:
            shutil.copy(content.find(g["checklist"]), run_dir / "checklist.yaml")
            if (run_dir / "results.json").is_file():
                shutil.move(run_dir / "results.json", sdir / "results-before.json")
    if any("target_unchanged" in g for g in gates):
        if base and (base / "target.txt").is_file():
            shutil.copy(base / "target.txt", sdir / "target.txt")
        else:
            (sdir / "target.txt").write_text(target_fingerprint(target))
    kind = command_kind(step)
    if kind:
        first_line = step[kind].strip().splitlines()[0][:100]
        with (run_dir / "changelog.md").open("a") as f:
            f.write(f"- runner: step {step['id']} attempt {n} runs {kind}: {first_line}\n")
        ids = [s["id"] for s in seq["steps"]]
        result = run_command(step, kind, run_dir, target, sdir, n, ids[:ids.index(step["id"])], state.get("params"), caps)
    else:
        params, brief = state.get("params") or {}, read_brief(run_dir)
        prompt = make_prompt(step, run_dir, target, n, state["last_failure"], state.pop("after_limit", None) == step["id"],
                             params, seq.get("instructions", ""), brief)
        (sdir / "prompt.md").write_text(prompt)
        budget = min(step.get("max_budget_usd", DEFAULT_STEP_BUDGET), state["budget_usd"] - state["total_cost"])
        call_step = step
        if step.get("system"):
            call_step = dict(step, system=variants.render(step["system"], template_context(step, run_dir, target, n, params, brief)))
        if step.get("interactive"):
            print(f"\nStep {step['id']}: Claude will talk to you now. Answer its questions. Type /exit when you are done.\n"
                  "If Claude asks whether you trust this folder (a new project), choose Yes.\n",
                  file=sys.stderr, flush=True)
            result = call_interactive(build_interactive_cmd(claude, seq, call_step, prompt, state.get("model_overrides")), target)
        else:
            result = call_claude(build_cmd(claude, seq, call_step, prompt, budget, state.get("model_overrides")), target, step.get("timeout_min", 20) * 60, caps)
    (sdir / "result.json").write_text(json.dumps(result, indent=2))
    cost = float(result.get("total_cost_usd") or 0)
    st["cost"] += cost
    state["total_cost"] += cost
    tokens_in, tokens_out = token_counts(result)
    st["tokens_in"] = st.get("tokens_in", 0) + tokens_in
    st["tokens_out"] = st.get("tokens_out", 0) + tokens_out
    st["seconds"] = round(st.get("seconds", 0.0) + time.monotonic() - started, 2)
    usage = limits.session_usage(result.get("rate_limit_info"))
    if usage:
        state["session"] = usage
    if not kind and limits.is_limit_result(result):
        reset = limits.limit_wait(result, now())
        st["limit_hits"] = st.get("limit_hits", 0) + 1
        state["after_limit"] = step["id"]
        state["limit_from"] = {"step": step["id"], "dir": f"{step['id']}-{n}"}  # the retry is checked against this call's start, not its partial state
        state["limit_reset"] = reset.isoformat() if reset else ""
        with (run_dir / "changelog.md").open("a") as f:
            f.write(f"- runner: step {step['id']} attempt {n} stopped by the usage limit (cost ${cost:.4f})\n")
        return LIMITED

    ctx = Ctx(run_dir, target, step["id"], n, step.get("skill"), sdir)
    failures = run_gates(ctx, ([] if kind or not step.get("skill") else [{"skill_used": True}]) + gates)
    if kind and result["subtype"] != "success":
        failures.insert(0, f"[{kind}] {result['result']}")
    elif result.get("subtype") != "success" and (failures or not step.get("skill")):  # a prompt step has no skill marker to prove its work
        failures.insert(0, f"[claude] step ended with {result.get('subtype')}: {str(result.get('result'))[:300]}")
    elif result.get("is_error") and not step.get("skill"):
        failures.insert(0, f"[claude] step reported an error: {str(result.get('result'))[:300]}")
    if any(f.startswith("[features_only]") for f in failures) and (sdir / "features.json").is_file():
        shutil.copy(sdir / "features.json", run_dir / "features.json")
    if any(f.startswith("[frozen]") for f in failures):
        for kept in (run_dir / "frozen").glob("*"):
            shutil.copy(kept, run_dir / kept.name)
    if not failures:
        for name in step.get("freeze", []):
            (run_dir / "frozen").mkdir(exist_ok=True)
            shutil.copy(run_dir / name, run_dir / "frozen" / name)
        if kind:
            (run_dir / "outputs").mkdir(exist_ok=True)
            kept = run_dir / "outputs" / f"{step['id']}.txt"
            kept.unlink(missing_ok=True)
            shutil.copy(sdir / "stdout.txt", kept)
    (sdir / "gate.log").write_text("\n".join(failures) or "all gates passed")
    verdict = "ok" if not failures else "failed"
    if kind and failures:
        st["failures"] = st.get("failures", 0) + 1
    with (run_dir / "changelog.md").open("a") as f:
        f.write(f"- runner: step {step['id']} attempt {n} {verdict} (cost ${cost:.4f})\n")
    if failures:
        with (run_dir / "errors.md").open("a") as f:
            f.write(f"## {step['id']} attempt {n}\n" + "\n".join(failures) + "\n\n")
    state["last_failure"] = shorten("\n".join(failures))
    sig = re.sub(r"\d+", "#", "\n".join(failures))
    if failures and sig == st.get("fail_sig"):
        st["fail_repeat"] = st.get("fail_repeat", 1) + 1
    else:
        st["fail_sig"], st["fail_repeat"] = (sig, 1) if failures else ("", 0)
    return "failed" if failures else "ok"


def wait_for_room(limits: dict | None) -> str:
    """Waits while the machine is too busy to start a step. Returns an empty string when there is room,
    else why it gave up (the run then stops as blocked and `resume` tries again)."""
    reason = resources.room(limits)
    if not reason:
        return ""
    deadline = time.monotonic() + limits["wait_min"] * 60
    print(f"waiting for room: {reason}", file=sys.stderr, flush=True)
    while True:
        if STOP.is_set():
            return "stopped"
        idle(5)
        reason = resources.room(limits)
        if not reason:
            return ""
        if time.monotonic() >= deadline:
            return f"the machine stayed too busy for {limits['wait_min']:g} minutes: {reason}"


def stuck_reason(seq: dict, step: dict, st: dict) -> str:
    """Why retrying is pointless: the step failed the same way several times in a row."""
    limit = seq.get("same_failure_limit", DEFAULT_SAME_FAILURE_LIMIT)
    if st.get("fail_repeat", 0) < limit:
        return ""
    return f"step {step['id']} failed the same way {st['fail_repeat']} times in a row, retrying will not help"


def fmt_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(iso)


def write_summary(seq: dict, state: dict, run_dir: Path) -> str:
    lines = [
        f"# Run summary: {state['name']}", "",
        f"Status: **{state['status']}**" + (f" ({state['reason']})" if state["reason"] else ""),
        f"Cost: ${state['total_cost']:.2f} of ${state['budget_usd']:.2f}",
    ]
    used = [state["steps"][s["id"]] for s in seq["steps"]]
    if any(st.get("seconds") or st.get("tokens_in") for st in used):
        lines.append(f"Used: {plan.fmt_duration(sum(st.get('seconds', 0) for st in used))}, "
                     f"{plan.fmt_tokens(sum(st.get('tokens_in', 0) for st in used))} tokens in, "
                     f"{plan.fmt_tokens(sum(st.get('tokens_out', 0) for st in used))} out")
    lines += [
        f"Target: {state['target']}", f"Run folder: {run_dir}", "",
        "| Step | Status | Attempts | Cost |", "|---|---|---|---|",
    ]
    for s in seq["steps"]:
        st = state["steps"][s["id"]]
        lines.append(f"| {s['id']} | {st['status']} | {st['attempts']} | ${st['cost']:.2f} |")
    if state.get("wait_until"):
        lines += ["", f"Held until {fmt_time(state['wait_until'])}: {state.get('wait_reason') or 'scheduled'}"
                  + ("" if state["status"] == "waiting" else ". `resume --now` skips the wait.")]
    if state.get("session"):
        lines += ["", f"Session usage: {state['session']['used']:.0%} of the 5-hour window, "
                  f"resets {fmt_time(state['session']['resets_at'])}"]
    try:
        feats = load_features(run_dir)
        lines += ["", f"Features: {len(feats)} total, {sum(f['built'] for f in feats)} built, {sum(f['passes'] for f in feats)} passing"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if state["status"] == "blocked" and state["last_failure"]:
        lines += ["", "Last failure:", "```", state["last_failure"], "```"]
    left = sorted(p.name for p in (run_dir / "worktrees").iterdir()) if (run_dir / "worktrees").is_dir() else []
    if left:
        lines += ["", "Git worktrees the parallel steps left on disk. Nothing was deleted. When you are done with this run, remove them with:",
                  *[f"    git -C {state['target']} worktree remove --force {run_dir / 'worktrees' / name}" for name in left]]
    if state["status"] in ("blocked", "awaiting_approval", "interrupted"):
        extra = {"awaiting_approval": " --approve", "blocked": " (add --budget N if the budget ran out)"}.get(state["status"], "")
        lines += ["", f"Resume: python -m sequence resume {run_dir}{extra}"]
    text = "\n".join(lines) + "\n"
    (run_dir / "summary.md").write_text(text)
    return text


def finish(seq: dict, state: dict, run_dir: Path, status: str, reason: str = "") -> str:
    state["status"], state["reason"] = status, reason
    save_state(run_dir, state)
    return status


def pause(seq: dict, state: dict, run_dir: Path, when: datetime, reason: str, quiet: bool) -> None:
    """Sleeps until `when`, in short slices so Ctrl+C and SIGTERM work at once. The wait is
    saved in run.json first, so a stopped runner picks it up again on `resume`. The clock is
    the wall clock, so a suspended laptop is on time when it wakes."""
    if when > now():
        state.update(status="waiting", wait_until=when.isoformat(), wait_reason=reason)
        save_state(run_dir, state)
        write_summary(seq, state, run_dir)
        if quiet:
            emit({"event": "waiting", "until": state["wait_until"], "reason": reason})
        else:
            print(f"waiting until {when.astimezone():%Y-%m-%d %H:%M:%S}: {reason}. Ctrl+C stops, `resume` continues.",
                  file=sys.stderr, flush=True)
        while (left := (when - now()).total_seconds()) > 0:
            idle(min(left, WAIT_SLICE_S))
    state.update(status="running")
    state.pop("wait_until", None)
    state.pop("wait_reason", None)
    save_state(run_dir, state)
    write_summary(seq, state, run_dir)


def wait_for_limit(seq: dict, state: dict, run_dir: Path, reset: datetime | None, why: str, quiet: bool,
                   hit: bool = True) -> str:
    """Stops all work until the usage limit resets plus the buffer, then goes on. Returns a
    reason when the run must stop instead (too many limit hits), else an empty string. Only
    a call that really hit the limit counts toward that cap: an early pause waits for a reset
    that is still ahead, and each one needs a Claude call first, so those are bounded already."""
    if hit:
        waits = state.get("limit_waits", 0)
        if waits >= MAX_LIMIT_WAITS:
            return f"usage limit hit {MAX_LIMIT_WAITS} times, giving up"
        state["limit_waits"] = waits + 1
    buffer = state.get("limit_buffer_min", DEFAULT_LIMIT_BUFFER_MIN)
    if reset:
        reset = reset.astimezone()
        when = reset + timedelta(minutes=buffer)
        reason = f"{why}, window resets {reset:%H:%M}, continuing {buffer:g} min later"
    else:
        when = now() + limits.UNKNOWN_RESET_WAIT
        reason = f"{why}, reset time unknown, trying again in {limits.UNKNOWN_RESET_WAIT.seconds // 60} min"
    pause(seq, state, run_dir, when, reason, quiet)
    state.pop("session", None)
    return ""


def session_due(state: dict) -> tuple[datetime, str] | None:
    """The 5-hour window is nearly used up and its reset is still ahead: when to stop for it."""
    session = state.get("session")
    if not session:
        return None
    if session["used"] < state.get("pause_at", DEFAULT_PAUSE_AT) / 100 and session.get("status") != "rejected":
        return None
    resets = datetime.fromisoformat(session["resets_at"])
    if resets <= now():
        return None
    return resets, f"session usage {session['used']:.0%}"


def prepare_resume(seq: dict, state: dict) -> None:
    """A blocked run gets fresh attempts for the step it stopped at. When that step sends
    failures back to an earlier one (`on_fail`), the fix runs first: re-checking unchanged
    work would only fail again."""
    steps = seq["steps"]
    index = {s["id"]: i for i, s in enumerate(steps)}
    state["limit_waits"] = 0
    for s in steps:
        st = state["steps"][s["id"]]
        for key in ("fail_repeat", "fail_sig", "merge_repeat", "merge_sig"):
            st.pop(key, None)
        if "wait" in s:
            continue
        stuck = state.get("status") == "blocked" and st["status"] == "failed"
        if stuck or out_of_attempts(seq, s, st):
            st["cap_base"] = count_of(s, st)
        back = s.get("on_fail")
        if stuck and back and back != s["id"]:
            for later in steps[index[back]:]:
                if "wait" not in later:
                    state["steps"][later["id"]]["status"] = "pending"


def tty_input(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise EOFError
    return input(prompt)


def answer_once(answer: str):
    """Answers the first approval step only; the next one waits again, so every approval
    step needs its own yes."""
    given = []

    def ask(_prompt: str) -> str:
        if given:
            raise EOFError
        given.append(answer)
        return answer

    return ask


def result_json(state: dict, run_dir: Path) -> dict:
    out = {
        "run_dir": str(run_dir), "status": state["status"], "reason": state["reason"],
        "total_cost": round(state["total_cost"], 4), "budget_usd": state["budget_usd"],
        "exit": EXIT_CODES.get(state["status"]),
    }
    if state.get("wait_until"):
        out["wait_until"], out["wait_reason"] = state["wait_until"], state.get("wait_reason", "")
    return out


def emit(obj: dict) -> None:
    print(json.dumps(obj), flush=True)


def _terminate(_signum, _frame):
    raise KeyboardInterrupt


def condition_ok(step: dict, state: dict, run_dir: Path) -> bool:
    """Evaluates a step's `when`. A `bash` condition runs in the target and holds on exit 0."""
    params = state.get("params") or {}

    def shell(cmd: str) -> bool:
        env = {**os.environ, **param_env(params), "SEQ_RUN_DIR": str(run_dir), "SEQ_TARGET": state["target"],
               "SEQ_STEP": step["id"], "SEQ_BRIEF": read_brief(run_dir)}
        try:
            proc = subprocess.Popen(["bash", "-c", cmd], cwd=state["target"], env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return False
        try:
            return proc.wait(timeout=60) == 0
        except subprocess.TimeoutExpired:
            kill_group(proc)
            return False
        except BaseException:
            kill_group(proc)
            raise

    return variants.holds(step["when"], params, shell)


def skip_optional(step: dict, state: dict, run_dir: Path) -> bool:
    """An optional step that ran out of attempts is skipped and the run goes on."""
    if not step.get("optional"):
        return False
    state["steps"][step["id"]]["status"] = "skipped"
    state["last_failure"] = ""
    with (run_dir / "changelog.md").open("a") as f:
        f.write(f"- runner: optional step {step['id']} used its attempts and was skipped\n")
    return True


class Worktree:
    """A step's own checkout of the target, on its own branch, so parallel steps never touch the same files."""

    def __init__(self, target: Path, path: Path, branch: str, base: str):
        self.target, self.path, self.branch, self.base = target, path, branch, base


def git_out(cwd: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout.strip()


def git_identity(cwd: Path) -> list[str]:
    if git_out(cwd, "config", "user.name", check=False) and git_out(cwd, "config", "user.email", check=False):
        return []
    return ["-c", "user.name=sequences", "-c", "user.email=sequences@localhost"]


def has_commit(target: Path) -> bool:
    return subprocess.run(["git", "-C", str(target), "rev-parse", "--verify", "-q", "HEAD"], capture_output=True).returncode == 0


def make_worktree(target: Path, run_dir: Path, step_id: str, n: int) -> Worktree:
    base = git_out(target, "rev-parse", "HEAD")
    while (run_dir / "worktrees" / f"{step_id}-{n}").exists() or \
            git_out(target, "rev-parse", "--verify", "-q", f"refs/heads/seqpar/{run_dir.name}/{step_id}-{n}", check=False):
        n += 1
    path = run_dir / "worktrees" / f"{step_id}-{n}"
    branch = f"seqpar/{run_dir.name}/{step_id}-{n}"
    git_out(target, "worktree", "add", "-q", "-b", branch, str(path), base)
    return Worktree(target, path, branch, base)


def multi_steps(batch: list[dict], steps: dict) -> bool:
    return sum(steps[s["id"]]["status"] != "skipped" for s in batch) > 1


def git_busy(target: Path) -> str:
    """Why the target must not be committed to now: a rebase, merge, cherry-pick or revert is half done."""
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        where = Path(git_out(target, "rev-parse", "--path-format=absolute", "--git-path", name))
        if where.exists():
            return f"the target is in the middle of a git operation ({name}); finish or abort it first"
    if git_out(target, "diff", "--name-only", "--diff-filter=U"):
        return "the target has files with unresolved merge conflicts"
    return ""


def snapshot_target(target: Path) -> None:
    """Earlier steps usually leave edits uncommitted. Parallel steps start from a commit, so save them first.
    The runner's own commits skip git hooks: they are bookkeeping, not the author's work."""
    if (busy := git_busy(target)):
        raise RuntimeError(busy)
    if git_out(target, "status", "--porcelain", "--untracked-files=all"):
        git_out(target, "add", "-A")
        try:
            git_out(target, *git_identity(target), "commit", "-q", "--no-verify", "-m", "Work done before the parallel steps")
        except RuntimeError:
            git_out(target, "reset", "-q", check=False)
            raise


def commit_leftovers(wt: Worktree, step_id: str) -> None:
    if git_out(wt.path, "status", "--porcelain"):
        git_out(wt.path, "add", "-A")
        git_out(wt.path, *git_identity(wt.path), "commit", "-q", "--no-verify", "-m", f"Parallel step {step_id}: work left uncommitted")


def merge_worktree(wt: Worktree, step_id: str) -> str:
    """Merges a finished step's branch into the target. Returns why it could not, or an empty string."""
    if int(git_out(wt.target, "rev-list", "--count", f"{wt.base}..{wt.branch}") or 0) == 0:
        return ""
    dirty = git_out(wt.target, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        return f"[merge] step {step_id} changed files, but the target has uncommitted changes, so its work cannot be merged:\n{dirty[:400]}"
    done = subprocess.run(["git", "-C", str(wt.target), *git_identity(wt.target), "merge", "--no-ff", "--no-verify", "-q", "-m",
                           f"Merge parallel step {step_id}", wt.branch], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if done.returncode == 0:
        return ""
    files = git_out(wt.target, "diff", "--name-only", "--diff-filter=U", check=False)
    git_out(wt.target, "merge", "--abort", check=False)
    return (f"[merge] step {step_id} conflicts with the work of the steps that ran at the same time in: {files or 'unknown files'}. "
            "Steps that run together must not edit the same files. The step runs again on top of the merged work.")


def run_batch(seq: dict, state: dict, run_dir: Path, claude: str, batch: list[dict], quiet: bool) -> str:
    """Runs a batch of `parallel: true` steps, at most `max_parallel` at the same time. A round is
    one attempt of every unfinished step; a step that fails is tried again in the next round.
    Each step works on a private copy of the run state, and its cost and usage are added to the
    run under a lock. Returns "" when every step is done or skipped, else why the run is blocked."""
    width = seq.get("max_parallel", DEFAULT_MAX_PARALLEL)
    lock = threading.Lock()
    steps = state["steps"]
    carry: dict[str, dict] = {}
    for s in batch:
        st = steps[s["id"]]
        for key in ("cost", "tokens_in", "tokens_out", "seconds", "failures", "limit_hits"):
            st.setdefault(key, 0)
        mine = state.get("after_limit") == s["id"]
        carry[s["id"]] = {"last_failure": state.get("last_failure", "") if st["attempts"] else "",
                          "after_limit": s["id"] if mine else None, "limit_from": state.get("limit_from") if mine else None}
        if s.get("when") is not None and st["status"] == "pending" and not st["attempts"] and not condition_ok(s, state, run_dir):
            st["status"] = "skipped"
            with (run_dir / "changelog.md").open("a") as f:
                f.write(f"- runner: step {s['id']} skipped, its condition is not met\n")
    if state.get("after_limit") in carry:
        state.pop("after_limit", None)
        state.pop("limit_from", None)
    save_state(run_dir, state)

    def save() -> None:
        with lock:
            for _ in range(5):
                try:
                    save_state(run_dir, state)
                    return
                except RuntimeError:  # a worker changed a step while it was written; the round's last save is complete
                    continue

    target = Path(state["target"])
    isolate = state.get("resources", {}).get("worktrees", True) and has_commit(target)
    launch_lock = threading.Lock()
    git_lock = threading.Lock()
    last_launch = [0.0]
    if isolate and multi_steps(batch, steps):
        try:
            snapshot_target(target)
        except RuntimeError as e:
            return f"cannot save the work done before the parallel steps: {e}"
    worktrees: dict[str, Worktree] = {}

    def work(step: dict, share: int, together: bool):
        if STOP.is_set():
            return DEFERRED
        caps = state.get("resources")
        with launch_lock:
            if caps and not resources.off():
                gap = caps["launch_gap_s"] - (time.monotonic() - last_launch[0])
                if gap > 0 and last_launch[0]:
                    idle(gap)
            if (busy := wait_for_room(caps)):
                carry[step["id"]]["error"] = busy
                return BUSY
            last_launch[0] = time.monotonic()
        with lock:
            view = dict(state)
            before, base = state.get("session"), state["total_cost"]
            if is_claude(step):
                if session_due(state):
                    return DEFERRED
                left = state["budget_usd"] - base
                if left < 0.05:
                    return "budget"
                view["budget_usd"] = base + left / share
            mine = carry[step["id"]]
            view["last_failure"] = mine["last_failure"]
            for key in ("after_limit", "limit_from"):
                if mine[key] is None:
                    view.pop(key, None)
                else:
                    view[key] = mine[key]
            view.pop("limit_reset", None)
        wt = None
        if isolate and together and step.get("worktree", True):
            with git_lock:
                try:
                    wt = make_worktree(target, run_dir, step["id"], steps[step["id"]]["attempts"] + 1)
                except (RuntimeError, OSError) as e:
                    carry[step["id"]]["error"] = f"cannot make a git worktree for step {step['id']}: {e}"
                    return "setup_error"
            view["target"] = str(wt.path)
        outcome = attempt(seq, view, run_dir, step, claude, save)
        if wt and outcome == "ok":
            try:
                commit_leftovers(wt, step["id"])
                worktrees[step["id"]] = wt
            except RuntimeError as e:
                carry[step["id"]]["error"] = f"cannot commit the work of step {step['id']}: {e}"
                outcome = "setup_error"
        with lock:
            state["total_cost"] += view["total_cost"] - base
            if view.get("session") is not before:
                state["session"] = view["session"]
            carry[step["id"]].update({"last_failure": view.get("last_failure", ""), "after_limit": view.get("after_limit"),
                                      "limit_from": view.get("limit_from"), "limit_reset": view.get("limit_reset", ""),
                                      "busy": view.get("busy_reason", "")})
        return outcome

    multi = multi_steps(batch, steps)
    STOP.clear()
    rounds = 0
    while True:
        rounds += 1
        if rounds > 500:
            return "a parallel batch did not finish after 500 rounds"
        todo = [s for s in batch if steps[s["id"]]["status"] not in ("done", "skipped")]
        if not todo:
            return ""
        for s in todo:
            if out_of_attempts(seq, s, steps[s["id"]]) and not skip_optional(s, state, run_dir):
                save_state(run_dir, state)
                return f"step {s['id']} used all {cap_for(seq, s)} attempts"
        todo = [s for s in todo if steps[s["id"]]["status"] != "skipped"]
        if not todo:
            save_state(run_dir, state)
            return ""
        if any(is_claude(s) for s in todo) and (soon := session_due(state)):
            blocked = wait_for_limit(seq, state, run_dir, soon[0], soon[1], quiet, hit=False)
            if blocked:
                return blocked
        share = max(1, min(width, sum(is_claude(s) for s in todo)))
        with ThreadPoolExecutor(max_workers=min(width, len(todo))) as pool:
            try:
                futures = [(s, pool.submit(work, s, share, multi)) for s in todo]
                outcomes = [(s, f.result()) for s, f in futures]
            except BaseException:
                STOP.set()
                kill_live()
                pool.shutdown(wait=True, cancel_futures=True)
                raise
        blocked, limited = "", []
        for s, outcome in outcomes:
            st = steps[s["id"]]
            if outcome == "ok" and s["id"] in worktrees:
                try:
                    problem = merge_worktree(worktrees.pop(s["id"]), s["id"])
                except RuntimeError as e:
                    problem = f"[merge] step {s['id']}: {e}"
                if problem:
                    outcome = "failed"
                    carry[s["id"]]["last_failure"] = shorten(problem)
                    sig = re.sub(r"\d+", "#", problem)
                    st["merge_repeat"] = st.get("merge_repeat", 0) + 1 if st.get("merge_sig") == sig else 1
                    st["merge_sig"], st["fail_sig"], st["fail_repeat"] = sig, sig, st["merge_repeat"]
                    if command_kind(s):
                        st["failures"] = st.get("failures", 0) + 1
                    with (run_dir / "errors.md").open("a") as f:
                        f.write(f"## {s['id']} attempt {st['attempts']}\n{problem}\n\n")
            if outcome in (BUSY, "setup_error"):
                blocked = blocked or carry[s["id"]].get("busy") or carry[s["id"]].get("error", "the batch could not start")
            elif outcome == "ok":
                st["status"] = "done"
            elif outcome == LIMITED:
                limited.append(s)
            elif outcome == "budget":
                blocked = blocked or "budget exhausted"
            elif outcome == "failed":
                st["status"] = "failed"
                if out_of_attempts(seq, s, st) and not skip_optional(s, state, run_dir):
                    blocked = blocked or f"step {s['id']} used all {cap_for(seq, s)} attempts"
                elif (stuck := stuck_reason(seq, s, st)) and not skip_optional(s, state, run_dir):
                    blocked = blocked or stuck
        state["last_failure"] = next((carry[s["id"]]["last_failure"] for s, o in reversed(outcomes) if o == "failed"), "")
        save_state(run_dir, state)
        if blocked:
            return blocked
        if limited:
            if state["budget_usd"] - state["total_cost"] < 0.05:
                return "budget exhausted"
            resets = [datetime.fromisoformat(carry[s["id"]]["limit_reset"]) for s in limited if carry[s["id"]].get("limit_reset")]
            blocked = wait_for_limit(seq, state, run_dir, max(resets) if resets else None, "usage limit reached", quiet)
            if blocked:
                return blocked
            save_state(run_dir, state)


def execute(seq: dict, state: dict, run_dir: Path, claude: str, input_fn=tty_input, quiet: bool = False) -> str:
    steps = seq["steps"]
    index = {s["id"]: i for i, s in enumerate(steps)}
    i = next((k for k, s in enumerate(steps) if state["steps"][s["id"]]["status"] not in ("done", "skipped")), len(steps))
    state["status"], state["reason"] = "running", ""
    state.pop("limit_reset", None)
    due = stored_wait(state)
    if due:
        pause(seq, state, run_dir, due, state.get("wait_reason") or "scheduled", quiet)
    while i < len(steps):
        step = steps[i]
        st = state["steps"][step["id"]]
        if step.get("parallel"):
            batch = batch_of(steps, i)
            reason = run_batch(seq, state, run_dir, claude, batch, quiet)
            if reason:
                return finish(seq, state, run_dir, "blocked", reason)
            i = index[batch[-1]["id"]] + 1
            save_state(run_dir, state)
            continue
        if step.get("when") is not None and st["status"] == "pending" and not st["attempts"] and not condition_ok(step, state, run_dir):
            st["status"] = "skipped"
            with (run_dir / "changelog.md").open("a") as f:
                f.write(f"- runner: step {step['id']} skipped, its condition is not met\n")
            save_state(run_dir, state)
            i += 1
            continue
        if "wait" in step:
            text = write_summary(seq, state, run_dir)
            if not quiet:
                print(text)
            try:
                answer = input_fn("Approve and finish? [y/N] ").strip().lower()
            except EOFError:
                return finish(seq, state, run_dir, "awaiting_approval", f"step {step['id']} needs a human")
            if answer != "y":
                return finish(seq, state, run_dir, "blocked", f"step {step['id']} not approved")
            st["status"] = "done"
            i += 1
            continue
        if step.get("interactive") and not is_terminal():
            return finish(seq, state, run_dir, "awaiting_approval", f"step {step['id']} needs you at a terminal: run `resume` there")
        if not command_kind(step) and not step.get("interactive") and state["budget_usd"] - state["total_cost"] < 0.05:
            return finish(seq, state, run_dir, "blocked", "budget exhausted")
        if out_of_attempts(seq, step, st):
            if skip_optional(step, state, run_dir):
                save_state(run_dir, state)
                i += 1
                continue
            return finish(seq, state, run_dir, "blocked", f"step {step['id']} used all {cap_for(seq, step)} attempts")
        if not command_kind(step) and (soon := session_due(state)):
            blocked = wait_for_limit(seq, state, run_dir, soon[0], soon[1], quiet, hit=False)
            if blocked:
                return finish(seq, state, run_dir, "blocked", blocked)
        outcome = attempt(seq, state, run_dir, step, claude)
        if outcome == BUSY:
            return finish(seq, state, run_dir, "blocked", state.pop("busy_reason", "the machine is too busy"))
        if outcome == LIMITED:
            raw = state.pop("limit_reset", "")
            if state["budget_usd"] - state["total_cost"] < 0.05:
                return finish(seq, state, run_dir, "blocked", "budget exhausted")
            blocked = wait_for_limit(seq, state, run_dir, datetime.fromisoformat(raw) if raw else None,
                                     "usage limit reached", quiet)
            if blocked:
                return finish(seq, state, run_dir, "blocked", blocked)
            save_state(run_dir, state)
            continue
        if outcome == "ok":
            st["status"] = "done"
            i += 1
        else:
            st["status"] = "failed"
            if out_of_attempts(seq, step, st) and skip_optional(step, state, run_dir):
                save_state(run_dir, state)
                i += 1
                continue
            if out_of_attempts(seq, step, st):
                save_state(run_dir, state)
                return finish(seq, state, run_dir, "blocked", f"step {step['id']} used all {cap_for(seq, step)} attempts")
            if (stuck := stuck_reason(seq, step, st)):
                save_state(run_dir, state)
                return finish(seq, state, run_dir, "blocked", stuck)
            back = index[step.get("on_fail", step["id"])]
            for s in steps[back:]:
                if s is not step:
                    state["steps"][s["id"]]["status"] = "pending"
            i = back
        save_state(run_dir, state)
    return finish(seq, state, run_dir, "done")


def list_sequences() -> str:
    found: dict[str, str] = {}
    for root in reversed(content.roots()):
        for p in sorted((root / "sequences").glob("*.yaml")):
            seq = yaml.safe_load(p.read_text())
            steps = [s for s in seq.get("steps") or [] if isinstance(s, dict)]
            label = f"{seq['name']}:"
            if seq.get("description"):
                label += f" {seq['description']}"
            if any(command_kind(s) for s in steps):
                label += " [runs commands]"
            try:
                names = list(variants.param_specs(seq))
            except ValueError:
                names = []
            if names:
                label += f" [params: {', '.join(names)}]"
            found[seq["name"]] = f"{label}\n    {p}"
    return "\n".join(found.values())


def add_variants(p: argparse.ArgumentParser) -> None:
    p.add_argument("--param", action="append", metavar="NAME=VALUE", help="a parameter of the sequence (repeatable)")
    p.add_argument("--set", action="append", metavar="[STEP/]KEY=VALUE",
                   help="override a top-level key or one step's key, for example --set build/model=opus (repeatable)")


def add_timing(p: argparse.ArgumentParser, resume: bool = False) -> None:
    when = p.add_mutually_exclusive_group()
    when.add_argument("--at", metavar="TIME", help="wait and start at TIME: HH:MM (next one) or YYYY-MM-DD HH:MM, local time")
    when.add_argument("--in", dest="in_", metavar="DURATION", help="wait this long first, for example 45s, 90m, 2h, 1h30m")
    if resume:
        when.add_argument("--now", action="store_true", help="skip a wait that is still pending")
    p.add_argument("--limit-buffer", type=float, metavar="MIN",
                   help="minutes to wait after the usage limit resets before going on (default 3)")
    p.add_argument("--pause-at", type=float, metavar="PERCENT",
                   help="stop before the next Claude call when the 5-hour session is this full, and wait for the reset (default 90)")


def model_name(seq: dict, step: dict, overrides: dict | None) -> str:
    model = step.get("model", seq.get("model", "sonnet"))
    return (overrides or {}).get(model, model)


def plan_for(seq: dict, state: dict, remaining: bool) -> dict:
    """The estimate for a whole new run, or for the steps a resumed run still has to do."""
    steps = [s for s in seq["steps"] if not remaining or state["steps"][s["id"]]["status"] not in ("done", "skipped")]
    overrides = state.get("model_overrides")
    worst = {s["id"]: s.get("max_budget_usd", DEFAULT_STEP_BUDGET) * cap_for(seq, s) for s in steps if is_claude(s)}
    left = state["budget_usd"] - (state["total_cost"] if remaining else 0)
    return plan.estimate(seq, steps, plan.load_history(seq["name"]), kind_of=kind_of,
                         model_of=lambda s: model_name(seq, s, overrides), params=state.get("params") or {},
                         budget=left, worst=worst, pause_at=state.get("pause_at", DEFAULT_PAUSE_AT))


def show_plan(seq: dict, state: dict, run_dir: Path, quiet: bool, remaining: bool = False) -> None:
    """Prints the overview of the run (and saves it as plan.md for a new run). It only informs: a
    problem here is reported and the run goes on."""
    try:
        data = plan_for(seq, state, remaining)
        text = plan.render(data, "Remaining plan" if remaining else "Plan")
        if not remaining:
            (run_dir / "plan.md").write_text(text)
        if quiet:
            emit({"event": "plan", **data})
        else:
            print(text, file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"plan unavailable: {e}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sequence")
    ap.add_argument("--version", action="version", version=f"sequence {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("brief")
    r.add_argument("--target", required=True)
    r.add_argument("--budget", type=float)
    r.add_argument("--skip-checks", action="store_true", help="start even when a check in the sequence's `needs` fails")
    add_variants(r)
    add_timing(r)
    r.add_argument("--json", action="store_true", help="print JSON lines (started, finished) instead of the summary")
    rs = sub.add_parser("resume")
    rs.add_argument("--budget", type=float, help="new total budget in USD")
    rs.add_argument("run_dir")
    add_timing(rs, resume=True)
    decide = rs.add_mutually_exclusive_group()
    decide.add_argument("--approve", action="store_true", help="say yes to the next approval step (only that one)")
    decide.add_argument("--reject", action="store_true", help="say no to the next approval step; the run stops as blocked")
    rs.add_argument("--json", action="store_true", help="print JSON lines (started, finished) instead of the summary")
    st = sub.add_parser("status")
    st.add_argument("run_dir")
    st.add_argument("--json", action="store_true", help="print the run state as JSON")
    pl = sub.add_parser("plan", help="show the time, token and cost overview of a sequence without running it")
    pl.add_argument("name")
    pl.add_argument("brief", nargs="?", default="")
    add_variants(pl)
    dr = sub.add_parser("doctor", help="check this machine for a sequence: limits and what the sequence needs (no tokens)")
    dr.add_argument("name")
    dr.add_argument("--target", default=".", help="the folder the run would work in (default: here)")
    add_variants(dr)
    sub.add_parser("list")
    args = ap.parse_args(argv)

    if args.cmd == "list":
        print(list_sequences())
        return 0
    try:
        if args.cmd == "status":
            if args.json:
                run_dir = Path(args.run_dir).resolve()
                emit(result_json(json.loads((run_dir / "run.json").read_text()), run_dir))
            else:
                print((Path(args.run_dir) / "summary.md").read_text())
            return 0
        settings = config.load()
        if args.cmd == "plan":
            seq = load_sequence(args.name, args.set)
            fake = {"steps": {s["id"]: {"status": "pending", "attempts": 0} for s in seq["steps"]}, "total_cost": 0.0,
                    "params": variants.resolve_params(seq, args.param), "model_overrides": settings.get("model_overrides", {}),
                    "budget_usd": run_budget(None, seq, settings) or seq.get("budget_usd", 6.0),
                    "pause_at": settings.get("pause_at", DEFAULT_PAUSE_AT)}
            try:
                text = plan.render(plan_for(seq, fake, remaining=False))
            except Exception as e:  # noqa: BLE001
                raise ValueError(f"cannot make the plan: {e}") from None
            print(text, end="")
            return 0
        if args.cmd == "doctor":
            seq = load_sequence(args.name, args.set)
            params = variants.resolve_params(seq, args.param)
            results = doctor.run_needs(seq, params, Path(args.target).expanduser().resolve())
            print(doctor.render(seq["name"], resources.merged(settings.get("resources"), seq.get("resources")), results), end="")
            return 1 if doctor.blocking(results) else 0
        if args.cmd == "run":
            seq = load_sequence(args.name, args.set)
            params = variants.resolve_params(seq, args.param)
            claude = claude_for(seq)
            if not args.skip_checks and seq.get("needs"):
                results = doctor.run_needs(seq, params, Path(args.target).expanduser().resolve())
                if doctor.blocking(results):
                    print(doctor.render(seq["name"], resources.merged(settings.get("resources"), seq.get("resources")), results)
                          + "Nothing was started. Fix the failing checks, or add --skip-checks to go on anyway.", file=sys.stderr)
                    return 2
            timing = with_defaults(read_timing(args, "scheduled start"), settings)
            run_dir, state = new_run(
                seq, args.brief, Path(args.target).expanduser().resolve(), run_budget(args.budget, seq, settings),
                str(sequence_path(args.name).resolve()), params, args.set)
            apply_timing(state, timing)
            state["resources"] = resources.merged(settings.get("resources"), seq.get("resources"))
            save_state(run_dir, state)
            input_fn = tty_input
        else:
            run_dir = Path(args.run_dir).resolve()
            state = json.loads((run_dir / "run.json").read_text())
            sets = state.get("sets") or []
            if not isinstance(sets, list) or any(not isinstance(x, str) for x in sets):
                raise ValueError("run.json has an unreadable `sets` field")
            seq = load_sequence(state.get("source") or state["name"], sets)
            if set(state["steps"]) != {s["id"] for s in seq["steps"]}:
                raise ValueError("run.json steps do not match the sequence file")
            claude = claude_for(seq)
            check_budget(args.budget)
            timing = read_timing(args, "scheduled resume")
            check_timing_state(state)
            specs = variants.param_specs(seq)
            state["params"] = variants.resolve_params(
                seq, [f"{k}={v}" for k, v in (state.get("params") or {}).items() if k in specs], resumed=True)
            if not ({"wait_until", "clear_wait"} & timing.keys()):
                stored_wait(state)
            if args.budget is not None:
                state["budget_usd"] = args.budget
            apply_timing(state, timing)
            state["resources"] = resources.merged(settings.get("resources"), seq.get("resources"))
            prepare_resume(seq, state)
            input_fn = answer_once("y") if args.approve else answer_once("n") if args.reject else tty_input
    except (ValueError, KeyError, TypeError, AttributeError, OSError, yaml.YAMLError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        emit({"event": "started", "run_dir": str(run_dir)})
    show_plan(seq, state, run_dir, args.json, remaining=args.cmd == "resume")
    # A service stopping the runner (SIGTERM) leaves the run resumable, like Ctrl+C.
    signal.signal(signal.SIGTERM, _terminate)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # keep `nohup` working
        signal.signal(signal.SIGHUP, _terminate)
    try:
        status = execute(seq, state, run_dir, claude, input_fn, quiet=args.json)
    except KeyboardInterrupt:
        status = finish(seq, state, run_dir, "interrupted", "stopped by Ctrl+C or a signal")
        print(f"interrupted. Resume: python -m sequence resume {run_dir}", file=sys.stderr)
    try:
        plan.record_run(seq, state, run_dir, kind_of, lambda s: model_name(seq, s, state.get("model_overrides")))
    except (OSError, ValueError):
        pass
    text = write_summary(seq, state, run_dir)
    if args.json:
        emit({"event": "finished", **result_json(state, run_dir)})
    else:
        print(text)
    return EXIT_CODES[status]
