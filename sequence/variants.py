"""Ways to vary a sequence without writing code: parameters and `{{name}}` templates, step
defaults, prompt files, conditions, and overrides given on the command line.

The runner calls `prepare` once when it loads a sequence (overrides, defaults and prompt
files are folded into the steps), so everything after that sees plain steps."""

import copy
import re
from pathlib import Path
from typing import Callable

import yaml

from . import content

BUILTINS = ("brief", "target", "run_dir", "step", "attempt")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
MAX_PROMPT_BYTES = 100_000
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PARAM_KEYS = ("default", "required", "choices", "description")
CLAUDE_DEFAULTS = ("model", "max_turns", "max_budget_usd", "timeout_min", "allowed_tools", "disallowed_tools", "effort", "system")
COMMAND_DEFAULTS = ("timeout_min", "retries", "env")
TOP_SETTABLE = ("budget_usd", "max_retries", "model", "instructions", "max_parallel")
STEP_SETTABLE = (*CLAUDE_DEFAULTS, "prompt", "retries", "env", "optional", "title", "loop", "parallel")
CONDITIONS = ("equals", "not_equals", "in", "not_in")


def text_of(value) -> str:
    return "true" if value is True else "false" if value is False else str(value)


def param_specs(seq: dict) -> dict[str, dict]:
    """The declared parameters as {name: {default, required, choices, description}}. A plain
    value is a default, an empty value is a required parameter. Raises ValueError."""
    raw = seq.get("params")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("`params` must map a parameter name to a default value or a settings mapping")
    out: dict[str, dict] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not NAME.match(name) or name in BUILTINS:
            raise ValueError(f"parameter name {name!r} must use letters, digits and _, not start with a digit, "
                             f"and not be a built-in ({', '.join(BUILTINS)})")
        if value is None:
            spec = {"required": True}
        elif isinstance(value, dict):
            unknown = sorted(set(value) - set(PARAM_KEYS))
            if unknown:
                raise ValueError(f"parameter {name}: unknown key {', '.join(map(str, unknown))}; use {', '.join(PARAM_KEYS)}")
            spec = dict(value)
        elif isinstance(value, (str, int, float, bool)):
            spec = {"default": value}
        else:
            raise ValueError(f"parameter {name}: the default must be a string, number or true/false")
        if "default" in spec and not isinstance(spec["default"], (str, int, float, bool)):
            raise ValueError(f"parameter {name}: the default must be a string, number or true/false")
        choices = spec.get("choices")
        if choices is not None:
            if not isinstance(choices, list) or not choices or any(not isinstance(c, (str, int, float, bool)) for c in choices):
                raise ValueError(f"parameter {name}: `choices` must be a non-empty list of plain values")
            if "default" in spec and text_of(spec["default"]) not in [text_of(c) for c in choices]:
                raise ValueError(f"parameter {name}: the default {spec['default']!r} is not one of its choices")
        if "required" in spec and not isinstance(spec["required"], bool):
            raise ValueError(f"parameter {name}: `required` must be true or false")
        if spec.get("required") is False and "default" not in spec:
            if spec.get("choices"):
                raise ValueError(f"parameter {name}: `required: false` with `choices` needs a `default`")
            spec["default"] = ""
        if any(other.upper() == name.upper() for other in out):
            raise ValueError(f"parameter {name} clashes with another parameter: both become SEQ_PARAM_{name.upper()}")
        out[name] = spec
    return out


def parse_pairs(items, what: str) -> list[tuple[str, str]]:
    out = []
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"{what} {item!r} must look like NAME=VALUE")
        out.append((key.strip(), value))
    return out


def resolve_params(seq: dict, given: list[str] | None, resumed: bool = False) -> dict[str, str]:
    """Final value of every parameter: a `--param NAME=VALUE` wins over the default. Values are
    kept as text. Raises ValueError for an unknown name, a missing required one or a bad choice."""
    specs = param_specs(seq)
    chosen = dict(parse_pairs(given, "--param"))
    for name in chosen:
        if name not in specs:
            known = ", ".join(specs) or "none"
            raise ValueError(f"unknown parameter {name}; this sequence has: {known}")
    out = {}
    for name, spec in specs.items():
        if name in chosen:
            value = chosen[name]
        elif "default" in spec:
            value = text_of(spec["default"])
        elif resumed:
            raise ValueError(f"parameter {name} is required but this run began without it: start a new run with --param {name}=VALUE")
        else:
            raise ValueError(f"parameter {name} is required: add --param {name}=VALUE")
        if spec.get("choices") and value not in [text_of(c) for c in spec["choices"]]:
            raise ValueError(f"parameter {name}: {value!r} is not one of {', '.join(text_of(c) for c in spec['choices'])}")
        out[name] = value
    return out


def check_params_state(params) -> None:
    if not isinstance(params, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in params.items()):
        raise ValueError("params")


def render(text: str, context: dict) -> str:
    """Replaces `{{name}}` with its value. Names are checked when the sequence loads, so an
    unknown one only survives as it was written."""
    return PLACEHOLDER.sub(lambda m: str(context[m[1]]) if m[1] in context else m[0], text)


def templates_in(step: dict, seq: dict) -> list[tuple[str, str]]:
    found = []
    for where, value in (("instructions", seq.get("instructions")), (f"step {step['id']} prompt", step.get("prompt")),
                         (f"step {step['id']} system", step.get("system"))):
        if isinstance(value, str):
            found.append((where, value))
    env = step.get("env")
    if isinstance(env, dict):
        found += [(f"step {step['id']} env {k}", v) for k, v in env.items() if isinstance(v, str)]
    return found


def check_templates(seq: dict, names: set[str]) -> None:
    known = set(BUILTINS) | names
    for step in [{"id": "-"}] + [s for s in seq["steps"] if isinstance(s, dict)]:
        for where, text in templates_in(step, seq):
            for name in PLACEHOLDER.findall(text):
                if name not in known:
                    raise ValueError(f"{where}: {{{{{name}}}}} is not a built-in value or a parameter "
                                     f"(built-ins: {', '.join(BUILTINS)}; parameters: {', '.join(sorted(names)) or 'none'})")


def check_when(cond, names: set[str], step_id: str) -> None:
    """A condition is one mapping, or a list of them that must all hold."""
    if isinstance(cond, list):
        if not cond:
            raise ValueError(f"step {step_id}: `when` list must not be empty")
        for c in cond:
            check_when(c, names, step_id)
        return
    if not isinstance(cond, dict):
        raise ValueError(f"step {step_id}: `when` must be a condition mapping or a list of them")
    if "bash" in cond:
        if set(cond) != {"bash"} or not isinstance(cond["bash"], str) or not cond["bash"].strip():
            raise ValueError(f"step {step_id}: a `when` with `bash` is just `bash: <command>`")
        return
    ops = [k for k in cond if k in CONDITIONS]
    if "param" not in cond or len(ops) != 1 or set(cond) != {"param", *ops}:
        raise ValueError(f"step {step_id}: a `when` is `bash: cmd` or `param: name` with one of {', '.join(CONDITIONS)}")
    if cond["param"] not in names:
        raise ValueError(f"step {step_id}: `when` names an unknown parameter {cond['param']!r}")
    value = cond[ops[0]]
    if ops[0] in ("in", "not_in"):
        if not isinstance(value, list) or not value or any(not isinstance(v, (str, int, float, bool)) for v in value):
            raise ValueError(f"step {step_id}: `when {ops[0]}` needs a non-empty list of plain values")
    elif not isinstance(value, (str, int, float, bool)):
        raise ValueError(f"step {step_id}: `when {ops[0]}` needs a plain value")


def uses_shell(cond) -> bool:
    if isinstance(cond, list):
        return any(uses_shell(c) for c in cond)
    return isinstance(cond, dict) and "bash" in cond


def holds(cond, params: dict, shell: Callable[[str], bool]) -> bool:
    if cond is None:
        return True
    if isinstance(cond, list):
        return all(holds(c, params, shell) for c in cond)
    if "bash" in cond:
        return bool(shell(cond["bash"]))
    value = params.get(cond["param"], "")
    if "equals" in cond:
        return value == text_of(cond["equals"])
    if "not_equals" in cond:
        return value != text_of(cond["not_equals"])
    if "in" in cond:
        return value in [text_of(v) for v in cond["in"]]
    return value not in [text_of(v) for v in cond["not_in"]]


def describe_when(cond) -> str:
    if isinstance(cond, list):
        return " and ".join(describe_when(c) for c in cond)
    if "bash" in cond:
        return f"`{cond['bash'].strip().splitlines()[0][:40]}` succeeds"
    op = next(k for k in CONDITIONS if k in cond)
    shown = ", ".join(text_of(v) for v in cond[op]) if isinstance(cond[op], list) else text_of(cond[op])
    return f"{cond['param']} {op.replace('_', ' ')} {shown}"


def parse_value(raw: str, where: str):
    try:
        value = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise ValueError(f"{where}: cannot read the value {raw!r} ({e})") from None
    if value is None:
        raise ValueError(f"{where}: the value is empty")
    return value


def apply_overrides(seq: dict, sets: list[str] | None) -> dict:
    """`--set KEY=VALUE` changes a top-level key, `--set STEP/KEY=VALUE` a key of one step. The
    value is read as YAML, so `3`, `true` and `[a, b]` keep their type. Only tuning keys can be
    set: what a step runs (skill, run, python) and its gates stay in the file."""
    if not sets:
        return seq
    seq = copy.deepcopy(seq)
    steps = {s["id"]: s for s in seq.get("steps") or [] if isinstance(s, dict) and "id" in s}
    for key, raw in parse_pairs(sets, "--set"):
        value = parse_value(raw, f"--set {key}")
        if "/" in key:
            step_id, _, name = key.partition("/")
            if step_id not in steps:
                raise ValueError(f"--set {key}: no step {step_id}; steps: {', '.join(map(str, steps))}")
            if name not in STEP_SETTABLE:
                raise ValueError(f"--set {key}: a step's `{name}` cannot be set from the command line; use one of {', '.join(STEP_SETTABLE)}")
            steps[step_id][name] = value
        else:
            if key not in TOP_SETTABLE:
                raise ValueError(f"--set {key}: use one of {', '.join(TOP_SETTABLE)}, or STEP/KEY (use --param for parameters)")
            seq[key] = value
    return seq


def apply_defaults(seq: dict) -> None:
    """Folds `defaults:` into the steps that do not set the key themselves."""
    defaults = seq.get("defaults")
    if defaults is None:
        return
    allowed = set(CLAUDE_DEFAULTS) | set(COMMAND_DEFAULTS)
    if not isinstance(defaults, dict) or set(defaults) - allowed:
        extra = sorted(map(str, set(defaults) - allowed)) if isinstance(defaults, dict) else []
        raise ValueError("`defaults` must be a mapping with keys from " + ", ".join(sorted(allowed))
                         + (f" (not {', '.join(extra)})" if extra else ""))
    for step in seq["steps"]:
        if not isinstance(step, dict):
            continue
        applies = COMMAND_DEFAULTS if any(k in step for k in ("run", "python")) else () if "wait" in step else CLAUDE_DEFAULTS
        for key in applies:
            if key in defaults and key not in step:
                step[key] = copy.deepcopy(defaults[key])


def inline_prompt_files(seq: dict, base: Path | None) -> None:
    """Reads each `prompt_file` into the step's `prompt`. Looked up in the content home's
    `prompts/` folder first, then next to the sequence file."""
    for step in seq["steps"]:
        if not isinstance(step, dict) or "prompt_file" not in step:
            continue
        rel = step["prompt_file"]
        if not isinstance(rel, str) or not rel.strip():
            raise ValueError(f"step {step.get('id')}: `prompt_file` must be a file name")
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"step {step['id']}: `prompt_file` must be a relative path without ..")
        if "prompt" in step:
            raise ValueError(f"step {step['id']} has both `prompt` and `prompt_file`; use one")
        found = root = None
        try:
            found = content.find(f"prompts/{rel}")
            root = found.parents[len(path.parts) - 1]
        except FileNotFoundError:
            if base is not None and (base / rel).is_file():
                found, root = base / rel, base
        if found is None:
            raise ValueError(f"step {step['id']}: prompt file {rel} not found in a `prompts/` folder of the content home or the repository"
                             + (f", or next to {base}" if base else ""))
        if not found.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"step {step['id']}: prompt file {rel} is a link that leaves its folder")
        try:
            if found.stat().st_size > MAX_PROMPT_BYTES:
                raise ValueError(f"step {step['id']}: prompt file {rel} is over {MAX_PROMPT_BYTES // 1000} KB")
            text = found.read_text()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f"step {step['id']}: cannot read prompt file {rel} ({e})") from None
        if not text.strip():
            raise ValueError(f"step {step['id']}: prompt file {rel} is empty")
        step["prompt"] = text


def prepare(seq, base: Path | None = None) -> dict:
    """The sequence as the runner executes it: `defaults` and prompt files folded into the
    steps. Returns a copy."""
    if not isinstance(seq, dict) or not isinstance(seq.get("steps"), list):
        return seq
    seq = copy.deepcopy(seq)
    apply_defaults(seq)
    inline_prompt_files(seq, base)
    return seq
