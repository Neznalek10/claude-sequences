"""Your defaults, read from `config.json` in the content home (written by `./setup`, or by hand).

    {
      "pause_at": 80,                      stop before a Claude call when the 5-hour session is this full (percent)
      "limit_buffer_min": 3,               minutes to wait after a usage limit resets
      "budget_cap_usd": 5,                 ceiling for a sequence's own budget (an explicit --budget still wins)
      "model_overrides": {"opus": "sonnet"},  run these models as the model on the right instead
      "resources": {"min_free_gb": 6}      machine limits for steps, see sequence/resources.py
    }

Every key is optional and unknown keys (such as the `profile` note that setup writes) are
ignored. Command line options always win over the file."""

import json
import math

from . import content, resources

FILE = "config.json"


def number(value, name: str, low: float, high: float, low_open: bool = False) -> float:
    try:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        ok = False
    if not ok or (value <= low if low_open else value < low) or value > high:
        bound = f"more than {low:g}" if low_open else f"at least {low:g}"
        raise ValueError(f"`{name}` must be a number, {bound} and at most {high:g}")
    return value


def check(data: dict) -> dict:
    """The usable settings of a parsed config, with a clear error for a bad one."""
    out: dict = {}
    if "pause_at" in data:
        out["pause_at"] = number(data["pause_at"], "pause_at", 0, 100, low_open=True)
    if "limit_buffer_min" in data:
        out["limit_buffer_min"] = number(data["limit_buffer_min"], "limit_buffer_min", 0, 240)
    if "budget_cap_usd" in data:
        out["budget_cap_usd"] = number(data["budget_cap_usd"], "budget_cap_usd", 0, math.inf, low_open=True)
    if "model_overrides" in data:
        models = data["model_overrides"]
        if not isinstance(models, dict) or any(
                not isinstance(k, str) or not k or not isinstance(v, str) or not v for k, v in models.items()):
            raise ValueError("`model_overrides` must map a model name to another model name")
        out["model_overrides"] = models
    if "resources" in data:
        out["resources"] = resources.check(data["resources"], "resources")
    return out


def load() -> dict:
    """The settings in the content home, or {} when there is no home or no file."""
    home = content.home()
    path = home / FILE if home else None
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("must be a JSON object")
        return check(data)
    except (ValueError, RecursionError) as e:
        raise ValueError(f"{path}: {e if isinstance(e, ValueError) else 'nested too deeply'}") from None
