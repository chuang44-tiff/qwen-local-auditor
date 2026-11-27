"""The build-team package: the plan file a team is cut from, and its rules.

Nothing here runs anything: plan.py reads and validates the plan text, and the
swarm side decides what to do with it.
"""
from __future__ import annotations

RUN_KIND = "team"
