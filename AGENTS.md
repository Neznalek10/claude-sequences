# Agent instructions

To set up sequences for a user, read `docs/setup-interview.md` and follow it. The setup command is `./setup` in this folder. Do not edit other files for the setup, and never pass `--yes` before the user has agreed to the plan.

To work on the code: tests run with `./venv/bin/python -m unittest discover -s tests -p "test_*.py"`. The runner is in `sequence/`, the setup wizard is `sequence/wizard.py`.
