"""Checks before a run: is this machine ready for this sequence. Costs no tokens.

A sequence lists what it needs:

    needs:
      - name: JDK 17
        run: java -version 2>&1 | grep -q 17
        fix: sudo apt install openjdk-17-jdk
      - name: KVM for the emulator
        run: test -w /dev/kvm
        optional: true
        when: {param: emulator, equals: "yes"}

`sequence doctor NAME` prints the machine limits and every check. `run` does the same first and stops when
a required check fails (`--skip-checks` goes on anyway)."""

import os
import signal
import subprocess
import tempfile
from pathlib import Path

from . import resources, variants

TIMEOUT_S = 30


def check_shape(seq: dict, names: set[str]) -> None:
    needs = seq.get("needs")
    if needs is None:
        return
    if not isinstance(needs, list):
        raise ValueError("`needs` must be a list of checks")
    seen = set()
    for i, n in enumerate(needs, 1):
        if not isinstance(n, dict) or not isinstance(n.get("name"), str) or not n["name"].strip() \
                or not isinstance(n.get("run"), str) or not n["run"].strip():
            raise ValueError(f"needs item {i} must be a mapping with a `name` and a `run` command")
        if set(n) - {"name", "run", "fix", "optional", "when"}:
            raise ValueError(f"needs item {n['name']}: use only name, run, fix, optional and when")
        if n["name"] in seen:
            raise ValueError(f"needs: duplicate name {n['name']}")
        seen.add(n["name"])
        if "fix" in n and not isinstance(n["fix"], str):
            raise ValueError(f"needs item {n['name']}: `fix` must be text")
        if "optional" in n and not isinstance(n["optional"], bool):
            raise ValueError(f"needs item {n['name']}: `optional` must be true or false")
        if "when" in n:
            if variants.uses_shell(n["when"]):
                raise ValueError(f"needs item {n['name']}: `when` can test parameters only")
            variants.check_when(n["when"], names, f"needs {n['name']}")


def run_check(command: str, cwd: Path, env: dict) -> tuple[bool, list[str]]:
    """One check. Output goes to a file, so a background process left by the check cannot hold the run up."""
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(["bash", "-c", command], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            return False, [str(e)]
        try:
            code, note = proc.wait(timeout=TIMEOUT_S), ""
        except subprocess.TimeoutExpired:
            code, note = None, f"timed out after {TIMEOUT_S} s"
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        out.seek(0)
        lines = out.read().decode(errors="replace").strip().splitlines()[-3:]
    return code == 0, ([note] if note else lines)


def run_needs(seq: dict, params: dict, target: Path) -> list[dict]:
    """Runs each check that applies. Returns one result per check with ok, optional and the output tail."""
    results = []
    cwd = target if target.is_dir() else Path.cwd()
    for n in seq.get("needs") or []:
        if n.get("when") is not None and not variants.holds(n["when"], params, lambda _c: False):
            continue
        env = {**os.environ, **{f"SEQ_PARAM_{k.upper()}": v for k, v in params.items()}, "SEQ_TARGET": str(target)}
        ok, out = run_check(n["run"], cwd, env)
        results.append({"name": n["name"], "ok": ok, "optional": bool(n.get("optional")), "fix": n.get("fix", ""),
                        "output": " ".join(out)})
    return results


def blocking(results: list[dict]) -> list[dict]:
    return [r for r in results if not r["ok"] and not r["optional"]]


def render(name: str, limits: dict, results: list[dict]) -> str:
    lines = [f"Checks for {name}", "", "Machine limits:"] + [f"  {x}" for x in resources.describe(limits)]
    if results:
        lines += ["", "Needs:"]
    for r in results:
        mark = "ok  " if r["ok"] else "warn" if r["optional"] else "FAIL"
        lines.append(f"  [{mark}] {r['name']}")
        if not r["ok"]:
            if r["output"]:
                lines.append(f"         {r['output'][:200]}")
            if r["fix"]:
                lines.append(f"         fix: {r['fix']}")
    bad = blocking(results)
    wait = resources.room(limits)
    if wait:
        lines.insert(2, f"Right now a step would have to wait: {wait}.")
    lines += ["", f"{len(bad)} required check{'s' if len(bad) != 1 else ''} failing." if bad
              else "Ready to run." + (" The machine is busy at this moment, so the first step may wait." if wait else "")]
    return "\n".join(lines) + "\n"
