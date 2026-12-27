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


def test_ci_cd_rollback_deploys_previous_release_and_never_swallows_errors():
    text = WORKFLOW.read_text(encoding="utf-8")

    # Need full history to resolve previous release tags
    deploy_section = text.split("deploy-and-smoke:", 1)[1].split("tag-release:", 1)[0]
    assert "fetch-depth: 0" in deploy_section
    assert "id: prev_release" in deploy_section
    assert "git tag --list 'v*'" in deploy_section
    assert "has_prev=false" in deploy_section
    assert "has_prev=true" in deploy_section

    # Previous release must be deployed before the new images step
    prev_idx = deploy_section.index("Deploy previous released images first")
    new_idx = deploy_section.index("Deploy new images")
    assert prev_idx < new_idx
    assert "if: steps.prev_release.outputs.has_prev == 'true'" in deploy_section

    # Rollback step must handle first run cleanly and never swallow failures with || true
    rollback_section = deploy_section.split("Automatic Rollback on Failure", 1)[1]
    assert "|| true" not in rollback_section
    assert "|| true" not in text
    assert 'if [ "${{ steps.prev_release.outputs.has_prev }}" != "true" ]' in rollback_section
    assert "rollout undo \"deployment/${svc}\"" in rollback_section
    assert "rollout undo statefulset/storage" in rollback_section
    assert "rollout status \"deployment/${svc}\"" in rollback_section
    assert "rollout status statefulset/storage" in rollback_section


def test_ci_cd_configures_ghcr_image_pull_secret():
    text = WORKFLOW.read_text(encoding="utf-8")
    deploy_section = text.split("deploy-and-smoke:", 1)[1].split("tag-release:", 1)[0]
    assert "create secret docker-registry ghcr-pull-secret" in deploy_section
    assert "--docker-server=ghcr.io" in deploy_section
    assert "GHCR_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in deploy_section
    assert "patch serviceaccount default" in deploy_section
    assert "imagePullSecrets" in deploy_section
    assert "deploy.cse474.io/revision" in deploy_section
    assert "rollout history" in deploy_section
    assert "Image tags BEFORE rollout undo" in deploy_section
    assert "Image tags AFTER rollout undo" in deploy_section
