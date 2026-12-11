"""Agent-first headless CLI for MaaPetit (JSON in, JSON out)."""
from __future__ import annotations

CLI_NAME = "maapetit-cli"
CLI_VERSION = "0.1.0"

from maapetit.cli.main import main, run_cli

__all__ = ["CLI_NAME", "CLI_VERSION", "main", "run_cli"]
