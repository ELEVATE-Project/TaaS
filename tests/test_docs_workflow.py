"""The documentation workflow: it publishes only from a push to main, and every action it uses is pinned to a commit."""
from __future__ import annotations

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docs.yml"


def test_the_deploy_job_runs_only_for_a_push_to_main():
    text = WORKFLOW.read_text(encoding="utf-8")
    deploy = text[text.index("\n  deploy:"):]
    assert "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in deploy


def test_every_action_is_pinned_to_a_full_commit_sha():
    uses = re.findall(r"uses:\s*(\S+)", WORKFLOW.read_text(encoding="utf-8"))
    assert len(uses) >= 4
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", reference), reference
