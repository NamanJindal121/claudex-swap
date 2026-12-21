"""Multi-account switcher for Claude Code and Codex."""

from importlib.metadata import version

DISTRIBUTION = "claudex-swap"
__version__ = version(DISTRIBUTION)

from claude_swap.switcher import ClaudeAccountSwitcher

__all__ = ["ClaudeAccountSwitcher", "__version__"]
