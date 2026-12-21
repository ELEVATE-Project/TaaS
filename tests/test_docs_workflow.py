"""The documentation workflow: it publishes only from a push to main, and every action it uses is pinned to a commit."""
from __future__ import annotations

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docs.yml"
DEPLOY_CONDITION = "github.event_name == 'push' && github.ref == 'refs/heads/main'"


def deploy_conditions(text: str) -> list[str]:
    """The active `if:` values of the deploy job: a commented-out line does not count."""
    start = re.search(r"^  deploy:\s*$", text, re.MULTILINE)
    assert start, "the workflow has no deploy job"
    after = text[start.end():]
    following_job = re.search(r"^  [\w-]+:\s*$", after, re.MULTILINE)
    job = after[:following_job.start()] if following_job else after
    return [m.group(1).strip() for m in re.finditer(r"^    if:\s*(.+?)\s*$", job, re.MULTILINE)]


def test_the_deploy_job_runs_only_for_a_push_to_main():
    assert deploy_conditions(WORKFLOW.read_text(encoding="utf-8")) == [DEPLOY_CONDITION]


def test_a_commented_out_guard_is_not_taken_for_the_condition():
    text = WORKFLOW.read_text(encoding="utf-8")
    line = f"    if: {DEPLOY_CONDITION}"
    assert line in text
    assert deploy_conditions(text.replace(line, f"    # if: {DEPLOY_CONDITION}")) == []


def test_a_changed_guard_is_not_taken_for_the_condition():
    text = WORKFLOW.read_text(encoding="utf-8")
    changed = text.replace(" && github.ref == 'refs/heads/main'", "")
    assert changed != text
    assert deploy_conditions(changed) != [DEPLOY_CONDITION]


def test_every_action_is_pinned_to_a_full_commit_sha():
    uses = re.findall(r"uses:\s*(\S+)", WORKFLOW.read_text(encoding="utf-8"))
    assert len(uses) >= 4
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", reference), reference
