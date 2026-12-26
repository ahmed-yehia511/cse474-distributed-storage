"""Tests verifying the GitHub Actions CI/CD workflow file exists and has required stages."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci-cd.yml"
SERVICES = ("auth", "metadata", "node-registry", "replication", "storage-node")


def test_ci_cd_workflow_exists_and_has_required_stages():
    assert WORKFLOW.is_file(), f"Missing CI/CD workflow: {WORKFLOW}"
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.strip(), "CI/CD workflow file must not be empty"
    assert "\t" not in text, "YAML workflow must not contain tab characters"

    for job_key in (
        "lint:",
        "unit-tests:",
        "integration-tests:",
        "build-and-push:",
        "deploy-and-smoke:",
        "tag-release:",
    ):
        assert job_key in text, f"Missing job '{job_key}' in ci-cd.yml"

    for svc in SERVICES:
        assert svc in text, f"Missing service '{svc}' in ci-cd.yml"

    assert "ghcr.io" in text
    assert "rollout undo" in text
    assert "Smoke Test" in text
