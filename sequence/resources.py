"""Limits that keep the machine alive while steps run, alone or in parallel.

Settings (all optional) go under `resources:` in a sequence file or in config.json. The sequence
file wins over config.json.

    resources:
      min_free_gb: 6          a step starts only while this much memory is free (it waits otherwise)
      max_load: 0.75          ... and the load average per CPU core is at or under this
      step_memory_gb: 8       hard cap on the memory of one step and everything it starts (0 = none)
      step_cpu_percent: 400   hard cap on its CPU, 100 = one core (0 = none)
      step_tasks: 4000        hard cap on its processes and threads (0 = none)
      launch_gap_s: 3         seconds between two parallel steps starting, so memory use shows before the next check
      wait_min: 30            minutes to wait for room before the run stops as blocked
      worktrees: true         parallel steps work in their own git worktree

The hard caps use `systemd-run --user --scope` (Linux with systemd). Where that is missing the caps are
skipped and only the start-time checks apply. A step that goes over its memory cap is killed alone and
retried, the machine is not affected. Set the environment variable SEQUENCE_RESOURCES=off to switch all of
this off (the test suite does)."""

import math
import os
import shutil
import subprocess
from functools import lru_cache

DEFAULTS = {"min_free_gb": 6.0, "max_load": 0.75, "step_memory_gb": 8.0, "step_cpu_percent": 400, "step_tasks": 4000,
            "launch_gap_s": 3.0, "wait_min": 30.0, "worktrees": True}
RANGES = {"min_free_gb": (0, 1024), "max_load": (0.05, 64), "step_memory_gb": (0, 1024), "step_cpu_percent": (0, 100000),
          "step_tasks": (0, 1_000_000), "launch_gap_s": (0, 600), "wait_min": (0, 1440)}


def off() -> bool:
    return os.environ.get("SEQUENCE_RESOURCES") == "off"


def check(raw, where: str = "resources") -> dict:
    """The settings in `raw` with a clear error for a bad key or value."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"`{where}` must be a mapping")
    for key, value in raw.items():
        if key == "worktrees":
            if not isinstance(value, bool):
                raise ValueError(f"`{where}.worktrees` must be true or false")
            continue
        if key not in RANGES:
            raise ValueError(f"`{where}` has an unknown key {key}; use one of {', '.join([*RANGES, 'worktrees'])}")
        low, high = RANGES[key]
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and low <= value <= high
        if key == "step_tasks" and ok and value != int(value):
            ok = False
        if not ok:
            raise ValueError(f"`{where}.{key}` must be {'a whole number' if key == 'step_tasks' else 'a number'} from {low:g} to {high:g}")
    return dict(raw)


def merged(config_part, sequence_part) -> dict:
    """Built-in defaults, then config.json, then the sequence file."""
    return {**DEFAULTS, **check(config_part, "resources in config.json"), **check(sequence_part)}


def free_gb() -> float | None:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def load_per_core() -> float | None:
    try:
        return os.getloadavg()[0] / (os.cpu_count() or 1)
    except (OSError, AttributeError):
        return None


def room(limits: dict | None) -> str:
    """Why a new step must wait now, or an empty string when there is room."""
    if off() or not limits:
        return ""
    free, load = free_gb(), load_per_core()
    if free is not None and free < limits["min_free_gb"]:
        return f"only {free:.1f} GB of memory is free, the limit is {limits['min_free_gb']:g} GB"
    if load is not None and load > limits["max_load"]:
        return f"the load is {load:.2f} per core, the limit is {limits['max_load']:g}"
    return ""


@lru_cache(maxsize=1)
def scope_works() -> bool:
    if off() or os.environ.get("SEQUENCE_SCOPE") == "off" or not shutil.which("systemd-run"):
        return False
    try:
        probe = ["systemd-run", "--user", "--scope", "--quiet"]
        for prop in ("MemoryMax=64M", "MemorySwapMax=0", "CPUQuota=100%", "TasksMax=100"):
            probe += ["-p", prop]
        return subprocess.run([*probe, "--", "nice", "-n", "5", "true"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def wrap(argv: list[str], limits: dict | None) -> list[str]:
    """`argv` run inside a systemd scope with the hard caps, or unchanged when that is not possible."""
    if not limits or not scope_works():
        return argv
    props = ["MemorySwapMax=0"]
    if limits["step_memory_gb"]:
        props.append(f"MemoryMax={limits['step_memory_gb']:g}G")
    if limits["step_cpu_percent"]:
        props.append(f"CPUQuota={limits['step_cpu_percent']:g}%")
    if limits["step_tasks"]:
        props.append(f"TasksMax={int(limits['step_tasks'])}")
    cmd = ["systemd-run", "--user", "--scope", "--quiet"]
    for prop in props:
        cmd += ["-p", prop]
    return [*cmd, "--", "nice", "-n", "5", *argv]


def describe(limits: dict) -> list[str]:
    """Plain lines for `doctor` and the run header."""
    free, load = free_gb(), load_per_core()
    lines = [f"memory free now: {free:.1f} GB (a step starts at {limits['min_free_gb']:g} GB or more)" if free is not None
             else "memory: cannot be read on this system, the start check is skipped",
             f"load per core now: {load:.2f} (a step starts at {limits['max_load']:g} or less)" if load is not None
             else "load: cannot be read on this system, the start check is skipped"]
    if scope_works():
        caps = [f"{limits['step_memory_gb']:g} GB memory" if limits["step_memory_gb"] else "",
                f"{limits['step_cpu_percent']:g}% CPU" if limits["step_cpu_percent"] else "",
                f"{int(limits['step_tasks'])} tasks" if limits["step_tasks"] else ""]
        lines.append("hard caps per step (systemd scope): " + ", ".join(c for c in caps if c))
    else:
        lines.append("hard caps per step: not available here (needs systemd-run --user), only the start checks apply")
    return lines
