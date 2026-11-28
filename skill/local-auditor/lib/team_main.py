"""The exec shim between qwen-agent.sh --team and lib.team.cli.

The launcher execs THIS file with its whole command line when the first argument is
--team or --team-clean; the command itself lives in lib/team/cli.py, and all this
does is turn its return value into the process exit code.
"""
from __future__ import annotations

import sys

from lib.team import cli

sys.exit(cli.main())
