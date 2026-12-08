"""Where the `claude` binary is. Standard library only, so the setup wizard can use it
before the runner's dependencies are installed."""

import os
import re
import shutil
from pathlib import Path


def find_claude() -> str:
    explicit = os.environ.get("SEQUENCE_CLAUDE_BIN")
    if explicit:
        return explicit
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    found = list(Path.home().glob(".vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude"))
    if not found:
        raise ValueError("claude binary not found: put it on PATH or set SEQUENCE_CLAUDE_BIN")
    version = lambda p: [int(x) for x in re.search(r"code-(\d+(?:\.\d+)*)", str(p)).group(1).split(".")]
    return str(max(found, key=version))
