"""`./setup`: checks the machine, interviews you (with Claude Code, another AI, or plain
questions in the terminal) and installs what you choose.

Standard library only, because it runs before the runner's dependency (pyyaml) exists.
The interview only collects answers. A fixed plan then turns them into file changes:
it shows every change first, never overwrites a file it did not write, and asks before it
acts."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import venv
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config
from .claude_bin import find_claude

REPO = Path(__file__).resolve().parent.parent
INTERVIEW = REPO / "docs" / "setup-interview.md"
LAUNCHER_SRC = REPO / "entry" / "sequence" / "SKILL.md"
LAUNCHER_PREFIX = "cd ~/Projects/sequences && ./venv/bin/python -m sequence"
MARKER = "installed by sequences setup"
RULE = '- Multi-step jobs that match a saved sequence (for example build-app) go through `/sequence run <name> "<brief>"`, never improvised step by step'
RULE_SEEN = re.compile(r"/sequence run")
PLACEHOLDER = "0" * 12
STAMP = re.compile(rf"{re.escape(MARKER)} ([0-9a-f]{{12}})")
API_PLAN = "api"

# Starting points, not measured plan limits: they only decide the defaults in config.json.
PLANS = {
    "pro": {"label": "Claude Pro", "pause_at": 75, "cap": 3.0, "models": "no-opus"},
    "max5": {"label": "Claude Max 5x", "pause_at": 85, "cap": 6.0, "models": "as-written"},
    "max20": {"label": "Claude Max 20x", "pause_at": 90, "cap": 10.0, "models": "as-written"},
    "team": {"label": "Team or Enterprise seat", "pause_at": 85, "cap": 6.0, "models": "as-written"},
    "api": {"label": "API key, pay as you go (the cap below is real money)", "pause_at": 100, "cap": 6.0, "models": "as-written"},
    "unsure": {"label": "Not sure (careful defaults)", "pause_at": 75, "cap": 3.0, "models": "no-opus"},
}
USAGES = {
    "light": {"label": "now and then, a few runs a week", "cap_x": 0.5, "pause_shift": 0},
    "regular": {"label": "regularly, most days", "cap_x": 1.0, "pause_shift": 0},
    "heavy": {"label": "a lot, including overnight and back to back runs", "cap_x": 1.5, "pause_shift": -5},
}
MODELS = {
    "as-written": {},
    "no-opus": {"opus": "sonnet"},
    "cheap": {"opus": "sonnet", "sonnet": "haiku"},
}
MODEL_LABELS = {
    "as-written": "run each step on the model its sequence names",
    "no-opus": "run opus steps on sonnet (saves usage on smaller plans)",
    "cheap": "opus steps on sonnet and sonnet steps on haiku (cheapest, lower quality)",
}
SCOPES = ("user", "project", "skip")
ANSWER_KEYS = (
    "plan", "usage", "project", "home", "samples", "copy_skills", "launcher", "claude_md", "command",
    "install_deps", "models", "pause_at", "limit_buffer_min", "budget_cap_usd",
)


class SetupError(ValueError):
    pass


def profile(plan: str, usage: str) -> dict:
    p, u = PLANS[plan], USAGES[usage]
    return {
        "pause_at": 100 if plan == API_PLAN else p["pause_at"] + u["pause_shift"],
        "limit_buffer_min": 3,
        "budget_cap_usd": round(p["cap"] * u["cap_x"], 2),
        "model_overrides": dict(MODELS[p["models"]]),
    }


def bundled_sequences() -> list[str]:
    return sorted(p.stem for p in (REPO / "sequences").glob("*.yaml"))


def describe(settings: dict) -> str:
    pause = settings["pause_at"]
    parts = [
        "never pauses early" if pause >= 100 else f"pauses before a Claude call at {pause:g} percent of the 5-hour session",
        f"waits {settings['limit_buffer_min']:g} minutes after a reset",
        f"caps a run at ${settings['budget_cap_usd']:.2f}",
    ]
    models = settings["model_overrides"]
    parts.append(", ".join(f"{k} runs as {v}" for k, v in models.items()) if models else "models as the sequence names them")
    return "; ".join(parts)


def choice(raw, name: str, allowed, default):
    value = default if raw is None else raw
    if not isinstance(value, str) or value not in allowed:
        raise SetupError(f"`{name}` must be one of {', '.join(allowed)} (got {value!r})")
    return value


def flag(raw, name: str, default: bool) -> bool:
    value = default if raw is None else raw
    if not isinstance(value, bool):
        raise SetupError(f"`{name}` must be true or false (got {value!r})")
    return value


def folder(raw, key: str, cwd: Path, must_exist: bool) -> Path:
    if not isinstance(raw, str):
        raise SetupError(f"`{key}` must be a folder path" + (" or empty" if must_exist else " or \"skip\""))
    if "\x00" in raw:
        raise SetupError(f"`{key}` is not a usable path (it contains a null character)")
    try:
        path = cwd / Path(raw).expanduser()
        if must_exist:
            path = path.resolve()
            if not path.is_dir():
                raise SetupError(f"`{key}` is not a folder: {path}" if path.exists() else f"`{key}` folder does not exist: {path}")
    except (RuntimeError, ValueError, OSError) as e:
        if isinstance(e, SetupError):
            raise
        raise SetupError(f"`{key}` is not a usable path ({e})") from None
    return path


def normalize(raw: dict, cwd: Path) -> dict:
    """Checks the answers and fills every gap with a default. Raises SetupError."""
    if not isinstance(raw, dict):
        raise SetupError("answers must be a JSON object")
    unknown = sorted(set(raw) - set(ANSWER_KEYS))
    if unknown:
        raise SetupError(f"unknown answer {', '.join(unknown)}; known: {', '.join(ANSWER_KEYS)}")
    plan = choice(raw.get("plan"), "plan", PLANS, "unsure")
    usage = choice(raw.get("usage"), "usage", USAGES, "regular")

    project = raw.get("project", None if cwd == REPO else str(cwd))
    if project in (None, ""):
        project = None
    else:
        project = folder(project, "project", cwd, must_exist=True)

    home = raw.get("home", str(Path.home() / ".claude" / "sequences"))
    home = None if home in (None, "", "skip") else folder(home, "home", cwd, must_exist=False)

    samples = raw.get("samples", ["build-app"])
    names = bundled_sequences()
    samples = names if samples == "all" else [] if samples in ("none", None) else samples
    if not isinstance(samples, list) or any(s not in names for s in samples):
        raise SetupError(f"`samples` must be \"all\", \"none\" or a list of: {', '.join(names)}")

    launcher = choice(raw.get("launcher"), "launcher", SCOPES, "user")
    claude_md = choice(raw.get("claude_md"), "claude_md", SCOPES, "project" if project else "skip")
    for key, scope in (("launcher", launcher), ("claude_md", claude_md)):
        if scope == "project" and project is None:
            raise SetupError(f"`{key}` is \"project\" but there is no `project` folder")

    models = raw.get("models")
    if models is None:
        overrides = None
    elif isinstance(models, str):
        overrides = dict(MODELS[choice(models, "models", MODELS, None)])
    elif isinstance(models, dict):
        try:
            overrides = config.check({"model_overrides": models})["model_overrides"]
        except ValueError as e:
            raise SetupError(str(e)) from None
    else:
        raise SetupError("`models` must be one of " + ", ".join(MODELS) + " or a mapping of model names")

    settings = profile(plan, usage)
    explicit = {}
    for key in ("pause_at", "limit_buffer_min", "budget_cap_usd"):
        if key in raw:
            try:
                explicit.update(config.check({key: raw[key]}))
            except ValueError as e:
                raise SetupError(str(e)) from None
    settings.update(explicit)
    if overrides is not None:
        settings["model_overrides"] = overrides

    return {
        "plan": plan, "usage": usage, "project": project, "home": home, "samples": samples,
        "copy_skills": flag(raw.get("copy_skills"), "copy_skills", False), "launcher": launcher,
        "claude_md": claude_md, "command": flag(raw.get("command"), "command", True),
        "install_deps": flag(raw.get("install_deps"), "install_deps", True), "settings": settings,
    }


@dataclass
class Step:
    what: str
    path: str
    state: str  # new, update, append, run (will act) or same, differs (left alone)
    do: Callable[[], None] | None = None
    note: str = ""
    stop_on_fail: bool = False


ACTS = {"new", "update", "append", "run"}
WORDS = {
    "new": ("will create", "created"),
    "update": ("will update (an earlier setup wrote it)", "updated"),
    "append": ("will add a line to", "added a line to"),
    "run": ("will run", "ran"),
    "same": ("already there", "already there"),
    "differs": ("left alone (already exists)", "left alone (already exists)"),
}


def stamped(text: str) -> str:
    """Puts a short digest of the file into its marker, so a later run can tell a file
    setup wrote from one a person has edited since."""
    return text.replace(PLACEHOLDER, hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12], 1)


def unedited(current: str) -> bool:
    found = STAMP.search(current)
    return bool(found) and stamped(current[:found.start(1)] + PLACEHOLDER + current[found.end(1):]) == current


def write_text(path: Path, text: str, executable: bool = False, exclusive: bool = False,
               expect: str | None = None) -> Callable[[], None]:
    """`exclusive` refuses to write if the file appeared after the plan was made, and `expect`
    refuses to replace a file that no longer holds the text the plan saw."""
    def do() -> None:
        if expect is not None and path.read_text() != expect:
            raise FileExistsError(f"{path} changed after the plan was made, left as it is")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x" if exclusive else "w") as f:
            f.write(text)
        if executable:
            path.chmod(0o755)
    return do


def file_step(what: str, path: Path, text: str, executable: bool = False, ours: bool = True, note: str = "") -> Step:
    """A file setup wants to hold exactly `text`. An existing file is replaced only when it
    carries setup's stamp and has not been edited since (`ours`); any other existing file is
    left alone. With `ours`, `text` holds the marker with PLACEHOLDER in it."""
    text = stamped(text) if ours else text
    if path.is_symlink() and not path.exists():
        state = "differs"
    elif path.exists():
        try:
            current = path.read_text()
        except (OSError, UnicodeDecodeError):
            current = None
        if current == text and not (executable and not os.access(path, os.X_OK)):
            state = "same"
        elif ours and current is not None and STAMP.search(current) and unedited(current):
            state = "update"
        else:
            state = "differs"
            if ours and current is not None and STAMP.search(current):
                note = "edited since setup wrote it, so it was not changed"
    else:
        state = "new"
    do = write_text(path, text, executable, exclusive=state == "new", expect=current if state == "update" else None) \
        if state in ACTS else None
    return Step(what, str(path), state, do, note)


def dir_step(what: str, path: Path) -> Step:
    if path.is_dir():
        return Step(what, str(path), "same")
    return Step(what, str(path), "new", lambda: path.mkdir(parents=True, exist_ok=True))


def venv_python() -> Path:
    return REPO / "venv" / "bin" / "python"


def has_yaml(python: str | Path) -> bool:
    try:
        return subprocess.run([str(python), "-c", "import yaml"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def install_deps() -> None:
    if not venv_python().exists():
        venv.EnvBuilder(with_pip=True).create(REPO / "venv")
    subprocess.run([str(venv_python()), "-m", "pip", "install", "-q", "-r", str(REPO / "requirements.txt")], check=True)


def runner_python(a: dict) -> str:
    return str(venv_python()) if a["install_deps"] or venv_python().exists() else sys.executable


def runner_prefix(a: dict) -> str:
    env = f"SEQUENCES_HOME={shlex.quote(str(a['home']))} " if custom_home(a) else ""
    return f"cd {shlex.quote(str(REPO))} && {env}{shlex.quote(runner_python(a))} -m sequence"


def custom_home(a: dict) -> bool:
    return a["home"] is not None and a["home"] != Path.home() / ".claude" / "sequences"


def launcher_text(a: dict) -> str:
    template = LAUNCHER_SRC.read_text()
    if LAUNCHER_PREFIX not in template:
        raise SetupError(f"{LAUNCHER_SRC} no longer contains the runner command line setup rewrites")
    _, front, body = template.split("---", 2)
    return f"---{front}---\n<!-- {MARKER} {PLACEHOLDER} -->{body.replace(LAUNCHER_PREFIX, runner_prefix(a))}"


def wrapper_text(a: dict) -> str:
    lines = [
        "#!/usr/bin/env bash",
        f"# {MARKER} {PLACEHOLDER}. Runs the sequence runner from any folder.",
        f"export PYTHONPATH={shlex.quote(str(REPO))}\"${{PYTHONPATH:+:$PYTHONPATH}}\"",
    ]
    if custom_home(a):
        lines.append(f"export SEQUENCES_HOME={shlex.quote(str(a['home']))}")
    lines.append(f"exec {shlex.quote(runner_python(a))} -m sequence \"$@\"")
    return "\n".join(lines) + "\n"


def rule_step(path: Path) -> Step:
    what = "CLAUDE.md rule"
    if not path.exists():
        return Step(what, str(path), "new", write_text(path, RULE + "\n", exclusive=True))
    text = path.read_text()
    if RULE_SEEN.search(text):
        return Step(what, str(path), "same")

    def do() -> None:
        with path.open("a+") as f:
            f.seek(0)
            now = f.read()
            f.write(("" if not now or now.endswith("\n") else "\n") + RULE + "\n")
    return Step(what, str(path), "append", do)


def config_text(a: dict) -> str:
    data = {"written_by": f"{MARKER} {PLACEHOLDER}", "profile": {"plan": a["plan"], "usage": a["usage"]}, **a["settings"]}
    return json.dumps(data, indent=2) + "\n"


def plan_steps(a: dict) -> list[Step]:
    steps: list[Step] = []
    if a["install_deps"]:
        ready = venv_python().exists() and has_yaml(venv_python())
        steps.append(Step("dependencies (venv with pyyaml)", str(REPO / "venv"), "same" if ready else "run",
                          None if ready else install_deps, stop_on_fail=True))
    home = a["home"]
    if home is not None:
        steps += [dir_step("content home", home), dir_step("sequences folder", home / "sequences")]
        if a["samples"]:
            steps.append(dir_step("checklists folder", home / "checklists"))
        for name in a["samples"]:
            src = REPO / "sequences" / f"{name}.yaml"
            steps.append(file_step(f"example sequence {name}", home / "sequences" / src.name, src.read_text(), ours=False))
        if a["samples"]:
            for src in sorted((REPO / "checklists").glob("*.yaml")):
                steps.append(file_step(f"example checklist {src.stem}", home / "checklists" / src.name, src.read_text(), ours=False))
        if a["copy_skills"]:
            blocks = home / "blocks"
            steps.append(Step("step skills (copy of plugin/)", str(blocks), "same" if blocks.exists() else "new",
                              None if blocks.exists() else lambda: shutil.copytree(REPO / "plugin", blocks),
                              "left alone, the folder exists" if blocks.exists() else ""))
        defaults = file_step("your defaults (profile)", home / config.FILE, config_text(a))
        if defaults.state in ACTS:
            defaults.note = describe(a["settings"])
        elif defaults.state == "differs" and not defaults.note:
            defaults.note = "your existing config.json was not written by setup, so it was not changed"
        steps.append(defaults)
    if a["launcher"] != "skip":
        base = a["project"] if a["launcher"] == "project" else Path.home()
        skill = base / ".claude" / "skills" / "sequence"
        if skill.is_symlink() and skill.resolve() == LAUNCHER_SRC.parent:
            steps.append(Step("/sequence launcher", str(skill), "same", note="a link to this repository"))
        else:
            steps.append(file_step("/sequence launcher", skill / "SKILL.md", launcher_text(a)))
    if a["claude_md"] != "skip":
        base = a["project"] if a["claude_md"] == "project" else Path.home() / ".claude"
        steps.append(rule_step(base / "CLAUDE.md"))
    if a["command"]:
        bin_path = local_bin() / "sequence"
        steps.append(file_step("`sequence` command", bin_path, wrapper_text(a), executable=True,
                               note="" if local_bin_on_path() else f"{bin_path.parent} is not on your PATH, add it to use the command"))
    return steps


def show_plan(a: dict, steps: list[Step]) -> None:
    print(f"Profile: {PLANS[a['plan']]['label']}, {a['usage']} use\n  {describe(a['settings'])}\n")
    for s in steps:
        print(f"  {WORDS[s.state][0]:<42} {s.what}: {s.path}")
        if s.note:
            print(f"  {'':<42} {s.note}")


def local_bin() -> Path:
    return Path.home() / ".local" / "bin"


def local_bin_on_path() -> bool:
    return str(local_bin()) in os.environ.get("PATH", "").split(os.pathsep)


def works(steps: list[Step], label: str) -> bool:
    """True when the piece is in place after this run: made now, updated, or already identical."""
    return any(s.what.startswith(label) and s.state in ("new", "update", "same") for s in steps)


def next_steps(a: dict, steps: list[Step]) -> str:
    cmd = "sequence" if works(steps, "`sequence` command") and local_bin_on_path() else runner_prefix(a)
    lines = ["", "Next steps:", f"  {cmd} list"]
    if works(steps, "/sequence launcher"):
        lines.append("  In Claude Code (new session): /sequence list")
    lines += [
        f"  {cmd} run build-app \"Build a todo CLI in Python\" --target ~/Projects/todo",
        "  Tutorial: docs/TUTORIAL.md   Reference: docs/REFERENCE.md",
    ]
    if a["plan"] == API_PLAN:
        lines.append(f"  Your cap of ${a['settings']['budget_cap_usd']:.2f} per run is real money on an API key. Raise it with --budget.")
    else:
        lines.append("  A long run can pause near your usage limit and go on by itself after the reset. "
                     "Keep it alive with tmux or nohup (tutorial, lesson 12).")
    if a["usage"] == "heavy":
        lines.append("  Overnight: add --at 03:00 (or --in 2h) to run, and start it inside tmux.")
    if a["home"] is not None and not a["samples"]:
        lines.append(f"  Put your own sequences in {a['home'] / 'sequences'}.")
    return "\n".join(lines)


def confirm(read: Callable[[str], str], yes: bool) -> bool | None:
    """True to go ahead, False to stop, None when there is nobody to ask."""
    if yes:
        return True
    if not interactive():
        return None
    return ask(read, "\nApply these changes? [y/N] ").strip().lower() in ("y", "yes")


def apply_answers(raw: dict, cwd: Path, read: Callable[[str], str], yes: bool = False, dry_run: bool = False) -> int:
    try:
        a = normalize(raw, cwd)
        steps = plan_steps(a)
    except SetupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as e:
        print(f"error: cannot use a path setup needs: {e}", file=sys.stderr)
        return 2
    if not a["install_deps"] and not has_yaml(runner_python(a)):
        print(f"warning: pyyaml is not installed for {runner_python(a)}, so the runner will not start until it is.", file=sys.stderr)
    print("Setup plan" + (" (dry run, nothing is changed)\n" if dry_run else "\n"))
    show_plan(a, steps)
    todo = [s for s in steps if s.state in ACTS]
    if dry_run:
        return 0
    if not todo:
        print("\nNothing to do: everything is already in place.")
        print(next_steps(a, steps))
        return 0
    go = confirm(read, yes)
    if go is None:
        print("\nNot applied: there is no terminal to ask. Run again with --yes to apply.")
        return 3
    if not go:
        print("\nStopped. Nothing was changed.")
        return 0
    made = failed = untried = 0
    print()
    for i, s in enumerate(todo):
        try:
            s.do()
            made += 1
            print(f"  {WORDS[s.state][1]:<42} {s.what}: {s.path}")
        except Exception as e:  # report each failed step, then go on with the rest
            failed += 1
            print(f"  FAILED {s.what}: {e}", file=sys.stderr)
            if s.stop_on_fail:
                untried = len(todo) - i - 1
                print("  Stopped here: the steps after it need it. Fix the error and run setup again, it is safe to repeat.", file=sys.stderr)
                break
    print(f"\nDone. {made} change(s) made, {len(steps) - len(todo)} left as they were."
          + (f" {failed} FAILED." if failed else "") + (f" {untried} not tried." if untried else ""))
    if failed:
        return 1
    print(next_steps(a, steps))
    return 0


@dataclass
class Check:
    name: str
    status: str  # ok, warn, fail, info
    detail: str
    fix: str = ""


def run_checks() -> list[Check]:
    out: list[Check] = []
    py = ".".join(map(str, sys.version_info[:3]))
    out.append(Check("python", "ok" if sys.version_info >= (3, 10) else "fail", py,
                     "" if sys.version_info >= (3, 10) else "Python 3.10 or newer is needed"))
    unix = sys.platform.startswith(("linux", "darwin"))
    out.append(Check("system", "ok" if unix else "warn", sys.platform,
                     "" if unix else "Gates run in bash. On Windows use WSL."))
    for tool, why in (("bash", "gates run in bash"), ("git", "the target project is a git repo")):
        found = shutil.which(tool)
        out.append(Check(tool, "ok" if found else "fail", found or "not found", "" if found else f"install {tool}: {why}"))
    try:
        claude = find_claude()
        shown = (subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=15).stdout.strip().splitlines() or [""])[0]
        out.append(Check("claude", "ok", f"{claude} {shown}".strip(),
                         "Runs use `claude -p`, so the CLI must be logged in: start `claude` once."))
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        out.append(Check("claude", "fail", str(e), "Install Claude Code: https://code.claude.com"))
    if venv_python().exists() and has_yaml(venv_python()):
        out.append(Check("pyyaml", "ok", f"in {REPO / 'venv'}"))
    elif has_yaml(sys.executable):
        out.append(Check("pyyaml", "ok", "in the system python"))
    else:
        out.append(Check("pyyaml", "warn", "not installed", "./setup creates a venv and installs it"))
    keeper = shutil.which("tmux") or shutil.which("screen")
    out.append(Check("tmux or screen", "ok" if keeper else "info", keeper or "not found",
                     "" if keeper else "Optional: keeps a long run alive after you close the terminal (nohup also works)."))
    on_path = local_bin_on_path()
    out.append(Check("~/.local/bin on PATH", "ok" if on_path else "info", "yes" if on_path else "no",
                     "" if on_path else "Needed only for the `sequence` command."))
    home = Path.home() / ".claude" / "sequences"
    out.append(Check("content home", "ok" if home.is_dir() else "info", str(home) if home.is_dir() else "none yet"))
    launcher = Path.home() / ".claude" / "skills" / "sequence"
    out.append(Check("/sequence launcher", "ok" if launcher.exists() else "info", "installed" if launcher.exists() else "not installed"))
    return out


def show_checks(checks: list[Check]) -> None:
    for c in checks:
        print(f"  {c.status.upper():<5} {c.name}: {c.detail}")
        if c.fix and c.status != "ok":
            print(f"        {c.fix}")


def interview_prompt(checks: list[Check], cwd: Path) -> str:
    facts = {
        "repo": str(REPO), "setup_command": str(REPO / "setup"), "run_from": str(cwd),
        "known_answer_keys": list(ANSWER_KEYS),
        "checks": [c.__dict__ for c in checks],
    }
    return INTERVIEW.read_text() + "\n## Facts about this machine\n\n```json\n" + json.dumps(facts, indent=2) + "\n```\n"


def exec_claude(claude: str, prompt: str) -> int:
    os.chdir(REPO)
    os.execvp(claude, [claude, prompt])
    return 1


def interactive() -> bool:
    return sys.stdin.isatty()


def ask(read: Callable[[str], str], text: str) -> str:
    try:
        return read(text)
    except EOFError:
        raise SetupError("cancelled, nothing was changed") from None


def ask_choice(read, text: str, options: list[tuple[str, str]], default: str, why: str = "") -> str:
    print(f"\n{text}" + (f"\n  ({why})" if why else ""))
    for i, (value, label) in enumerate(options, 1):
        print(f"  {i}. {label}" + ("  [default]" if value == default else ""))
    while True:
        raw = ask(read, "> ").strip().lower()
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        for value, _ in options:
            if raw == value:
                return value
        print(f"  Type a number from 1 to {len(options)}, or press Enter for the default.")


def ask_text(read, text: str, default: str, why: str = "") -> str:
    print(f"\n{text}" + (f"\n  ({why})" if why else ""))
    raw = ask(read, f"> [{default or 'none'}] ").strip()
    return raw or default


def ask_number(read, text: str, default: float, low: float, high: float, low_open: bool = False) -> float:
    while True:
        raw = ask_text(read, text, f"{default:g}")
        try:
            return config.number(float(raw), "value", low, high, low_open)
        except (ValueError, TypeError):
            print(f"  Type a number between {low:g} and {high:g}.")


def yes_no(read, text: str, default: bool, why: str = "") -> bool:
    return ask_choice(read, text, [("yes", "Yes"), ("no", "No")], "yes" if default else "no", why) == "yes"


def interview_terminal(read: Callable[[str], str], cwd: Path) -> dict:
    """The same questions the AI interview asks, one at a time."""
    answers: dict = {}
    answers["plan"] = ask_choice(read, "Which Claude plan do you use?", [(k, v["label"]) for k, v in PLANS.items()],
                                 "unsure", "sets how early a run pauses before your usage runs out, and a cost cap")
    answers["usage"] = ask_choice(read, "How much will you run sequences?", [(k, v["label"]) for k, v in USAGES.items()], "regular")
    default_project = "" if cwd == REPO else str(cwd)
    while True:
        answers["project"] = ask_text(read, "Project folder where you use Claude Code (the launcher and rule can live there)",
                                      default_project, "enter a folder, or leave empty for none")
        try:
            normalize({"project": answers["project"]}, cwd)
            break
        except SetupError as e:
            print(f"  {e}")
    answers["home"] = ask_text(read, "Folder for your own sequences and defaults (type skip for none)",
                               str(Path.home() / ".claude" / "sequences"))
    names = bundled_sequences()
    answers["samples"] = ask_choice(read, "Copy the example sequences into that folder so you can edit them?",
                                    [("all", f"Yes, all ({', '.join(names)})"), ("none", "No, use the bundled ones")], "all")
    has_project = bool(answers["project"])
    answers["launcher"] = ask_choice(
        read, "Install the /sequence command for Claude Code?",
        [("user", "For every project (your user folder)")] + ([("project", "Only for the project folder")] if has_project else [])
        + [("skip", "No")], "user")
    answers["claude_md"] = ask_choice(
        read, "Add the one-line rule 'multi-step jobs go through /sequence' to a CLAUDE.md?",
        ([("project", "The project's CLAUDE.md")] if has_project else [])
        + [("user", "Your global ~/.claude/CLAUDE.md"), ("skip", "No")], "project" if has_project else "skip")
    answers["command"] = yes_no(read, "Install a `sequence` command in ~/.local/bin?", True, "so you can type: sequence list")
    answers["install_deps"] = yes_no(read, "Install the one dependency (pyyaml) into a venv here?", True)
    settings = profile(answers["plan"], answers["usage"])
    print(f"\nFrom your plan and use: {describe(settings)}.")
    if ask_choice(read, "Use these numbers?", [("profile", "Yes"), ("custom", "No, I will set them")], "profile") == "custom":
        answers["pause_at"] = ask_number(read, "Pause at what percent of the 5-hour session? (100 = never)", settings["pause_at"], 0, 100, True)
        answers["limit_buffer_min"] = ask_number(read, "Minutes to wait after a usage limit resets?", settings["limit_buffer_min"], 0, 240)
        answers["budget_cap_usd"] = ask_number(read, "Highest budget per run in dollars?", settings["budget_cap_usd"], 0, 100000, True)
        now = next((k for k, v in MODELS.items() if v == settings["model_overrides"]), "as-written")
        answers["models"] = ask_choice(read, "Which models should steps run on?", [(k, v) for k, v in MODEL_LABELS.items()], now)
    return answers


def load_answers(path: str) -> dict:
    try:
        return json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError, RuntimeError, RecursionError) as e:
        raise SetupError(f"cannot read answers file {path}: {e if not isinstance(e, RecursionError) else 'nested too deeply'}") from None


def menu(read: Callable[[str], str], cwd: Path, have_claude: bool) -> str:
    return ask_choice(
        read, "How do you want to set up sequences?",
        [("claude", "Interview with Claude Code (recommended): it explains sequences, asks about your plan and needs, then sets it up"),
         ("prompt", "Interview with another AI (Cursor, Copilot Chat, Codex, Gemini CLI, ...): you get a prompt to paste"),
         ("terminal", "Answer the questions here in the terminal, no AI"),
         ("quit", "Quit")],
        "claude" if have_claude else "terminal")


def run_interview(kind: str, cwd: Path, read: Callable[[str], str], checks: list[Check],
                  yes: bool = False, dry_run: bool = False) -> int:
    if kind == "claude":
        try:
            claude = find_claude()
        except ValueError as e:
            print(f"error: {e}. Pick another way to set up.", file=sys.stderr)
            return 2
        print("Starting Claude Code. It will interview you. Type /exit when you are done.\n")
        return exec_claude(claude, interview_prompt(checks, cwd))
    if kind == "prompt":
        print(f"""Paste this into your AI tool, with this folder open as the workspace:

  Read {INTERVIEW} and follow it. The setup command is {REPO / 'setup'}.

Or send the full prompt, which also carries the checks of this machine:

  {REPO / 'setup'} --prompt | pbcopy        (macOS; use xclip or wl-copy on Linux)
  {REPO / 'setup'} --prompt > prompt.txt    (then attach or paste the file)

Your AI asks the questions, saves your answers to a file and runs:
  {REPO / 'setup'} --answers <file> --dry-run   (shows the plan)
  {REPO / 'setup'} --answers <file> --yes       (applies it, only after you said yes)
Sequences itself always runs on Claude Code. The other AI only does the interview.""")
        return 0
    answers = interview_terminal(read, cwd)
    print()
    return apply_answers(answers, cwd, read, yes, dry_run)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="setup", description="Check this machine, interview you, and install sequences the way you need it.")
    ap.add_argument("--check", action="store_true", help="check the machine and exit")
    ap.add_argument("--json", action="store_true", help="with --check: print JSON")
    ap.add_argument("--prompt", action="store_true", help="print the interview prompt for any AI tool and exit")
    ap.add_argument("--interview", choices=("claude", "prompt", "terminal"), help="skip the menu")
    ap.add_argument("--answers", metavar="FILE", help="apply answers from a JSON file")
    ap.add_argument("--plan", choices=tuple(PLANS), help="your Claude plan (applies without an interview)")
    ap.add_argument("--usage", choices=tuple(USAGES), help="how much you run sequences")
    ap.add_argument("--project", metavar="DIR", help="project folder for the launcher and CLAUDE.md rule")
    ap.add_argument("--dry-run", action="store_true", help="show the plan and change nothing")
    ap.add_argument("--yes", action="store_true", help="apply without asking (for scripts and AI helpers, after the user agreed)")
    return ap


def main(argv: list[str] | None = None, read: Callable[[str], str] = input, cwd: Path | None = None) -> int:
    args = build_parser().parse_args(argv)
    cwd = (cwd or Path.cwd()).resolve()
    direct = bool(args.answers or args.plan or args.usage or args.project)
    for stream in (sys.stdout, sys.stderr):  # a path that is not valid text must not crash a print
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    if args.interview and direct:
        print("error: --interview cannot be combined with --answers, --plan, --usage or --project", file=sys.stderr)
        return 2
    try:
        if args.prompt or args.check or not direct:
            checks = run_checks()
        if args.prompt:
            print(interview_prompt(checks, cwd), end="")
            return 0
        if args.check:
            if args.json:
                print(json.dumps([c.__dict__ for c in checks], indent=2))
            else:
                show_checks(checks)
            return 1 if any(c.status == "fail" for c in checks) else 0
        if direct:
            raw = load_answers(args.answers) if args.answers else {}
            if not isinstance(raw, dict):
                raise SetupError("answers must be a JSON object")
            for key in ("plan", "usage", "project"):
                if getattr(args, key):
                    raw[key] = getattr(args, key)
            return apply_answers(raw, cwd, read, args.yes, args.dry_run)
        if args.interview:
            return run_interview(args.interview, cwd, read, checks, args.yes, args.dry_run)
        if not interactive():
            print("setup needs a terminal for its menu. Use --check, --prompt, or --answers FILE (see --help).", file=sys.stderr)
            return 2
        print("sequences setup\n\nChecking this machine:")
        show_checks(checks)
        if any(c.status == "fail" for c in checks if c.name != "claude"):
            print("\nFix the FAIL lines first, then run setup again.")
            return 1
        kind = menu(read, cwd, any(c.name == "claude" and c.status == "ok" for c in checks))
        if kind == "quit":
            return 0
        return run_interview(kind, cwd, read, checks, args.yes, args.dry_run)
    except SetupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted. Setup is safe to run again.", file=sys.stderr)
        return 130
