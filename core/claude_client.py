"""Claude helper for `models.writer_provider: anthropic` (or `claude`).

Since 2026-12-15 this runs on the Claude SUBSCRIPTION through core.claude_code, never on
the paid Anthropic API key: Claude first, then on a confirmed usage limit the reviewed
private backup (Grok, then Codex). The model is still read from config.yaml
(models.writer, else models.writer_anthropic), so the writer keeps the same model.
"""
from __future__ import annotations

from .config import CONFIG


def write(prompt: str, system: str = "") -> str:
    """Generate text with Claude. Returns the message text."""
    from core import claude_code
    model = CONFIG.models.get("writer") or CONFIG.models.get("writer_anthropic")
    full = (system + "\n\n" + prompt).strip() if system else prompt
    return claude_code.run(full, web=False, model=model).strip()
