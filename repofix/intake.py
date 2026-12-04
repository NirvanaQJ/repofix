import hashlib
import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from repofix.baseline import decode_test_process, registered_test
from repofix.task import COMMIT, archived_snapshot, extract_snapshot, load_task, load_test_profile, prepare_workspace, source_versions
from repofix.tools import TestContainerCleanupError, apply_patch, run_test_profile


PUBLIC_FIELDS = ("schema_version", "task_id", "split", "base_commit", "issue", "allowed_paths",
                 "image_digest", "image_repository", "context_symbol", "context_hints")
PROFILE_FIELDS = ("id", "expected_exit_code", "expected_stderr", "timeout_seconds")


def prepare_task(draft_path, repo, output):
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    profile = draft.get("test_profile") if isinstance(draft, dict) else None
    if not isinstance(profile, dict) or "python_script" not in profile:
        raise ValueError("The draft requires test_profile.python_script pointing to a standalone public reproducer")
    public = load_test_profile(profile, draft_path.resolve().parent)
    code = public.argv[-1]
    compile(code, profile["python_script"], "exec")
    card = {key: draft[key] for key in PUBLIC_FIELDS if key in draft}
    card["test_profile"] = {key: profile[key] for key in PROFILE_FIELDS if key in profile} | {"python_script": "repro.py"}
    base_commit = card.get("base_commit")
    if not isinstance(base_commit, str):
        raise ValueError("base_commit must be a full Git object ID")
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)

    with archived_snapshot(repo, base_commit) as (archive, digest):
        if "repo_snapshot_hash" in draft and draft["repo_snapshot_hash"] != digest:
            raise ValueError(f"snapshot digest mismatch: got {digest}")
        card["repo_snapshot_hash"] = digest
        with TemporaryDirectory(prefix=".repofix-task-", dir=output.parent) as directory:
            staging = Path(directory)
            (staging / "task.json").write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (staging / "repro.py").write_text(code, encoding="utf-8")
            task = load_task(staging / "task.json")
            if not task.allowed_paths:
                raise ValueError("Task intake requires at least one allowed source path")
            with extract_snapshot(archive) as workspace:
                source_versions(workspace, task.allowed_paths)
            output.mkdir(mode=0o700)
            try:
                staging.rename(output)
            except OSError:
                output.rmdir()
                raise
    return {"status": "prepared", "task": str(output / "task.json"), "task_id": task.task_id,
            "base_commit": task.base_commit, "repo_snapshot_hash": task.repo_snapshot_hash}


def _reference_patch(repo, task, reference):
    if not re.fullmatch(COMMIT, reference):
        raise ValueError("--reference must be a full Git commit ID")
    git = ["git", "-C", str(repo.resolve()), "--literal-pathspecs"]
    parent = subprocess.check_output([*git, "rev-parse", "--verify", f"{reference}^1"], stderr=subprocess.PIPE,
                                     text=True).strip()
    if parent != task.base_commit:
        raise ValueError("The reference's first parent must match the task's fixed base commit")
    diff = subprocess.check_output([*git, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary",
                                    task.base_commit, reference, "--", *task.allowed_paths], stderr=subprocess.PIPE)
    if not diff:
        raise ValueError("The reference has no patch in the allowed paths")
    return diff


def admit_task(repo, task, reference, target, regression, *, target_failure, docker_prefix=()):
    report = {"task_id": task.task_id, "base_commit": task.base_commit, "repo_snapshot_hash": task.repo_snapshot_hash,
              "image": task.image, "reference_commit": reference, "checks": {}}
    public = task.test_profile

    def check(workspace, stage, profile, expected_exit, expected_stderr=None):
        report["stage"] = stage
        process = decode_test_process(run_test_profile(
            workspace, profile.id, registered_test(profile), timeout_seconds=profile.timeout_seconds,
            container_image=task.image, docker_prefix=docker_prefix,
        ))
        actual_exit = process["test_exit_code"]
        passed = actual_exit == expected_exit and (expected_stderr is None or expected_stderr in process["stderr"])
        report["checks"][stage] = {"expected_exit_code": expected_exit, "expected_stderr": expected_stderr,
                                  "passed": passed, "process": process}
        if not passed:
            report["status"] = "execution_error" if actual_exit is None else "rejected"
            report["error"] = (f"{stage}: expected test exit {expected_exit}, got {actual_exit}"
                               if actual_exit != expected_exit else f"{stage}: expected stderr marker was absent")
        return passed

    try:
        report["stage"] = "trusted_inputs"
        target_code = target.read_text(encoding="utf-8")
        regression_code = regression.read_text(encoding="utf-8")
        if not target_code.strip() or not regression_code.strip():
            raise ValueError("Target and regression scripts must not be empty")
        compile(target_code, str(target), "exec")
        compile(regression_code, str(regression), "exec")
        if not target_failure.strip():
            raise ValueError("--target-failure requires a nonempty stderr marker")
        target_profile = replace(public, id="independent-target", argv=("python", "-B", "-c", target_code))
        regression_profile = replace(public, id="trusted-regression", argv=("python", "-B", "-c", regression_code))
        report["trusted_inputs_sha256"] = {"target": hashlib.sha256(target_code.encode()).hexdigest(),
                                            "regression": hashlib.sha256(regression_code.encode()).hexdigest()}
        report["stage"] = "snapshot"
        with prepare_workspace(repo, task) as base:
            report["stage"] = "source_paths"
            if not task.allowed_paths:
                raise ValueError("Task intake requires at least one allowed source path")
            versions = source_versions(base, task.allowed_paths)
            report["stage"] = "reference"
            diff = _reference_patch(repo, task, reference)
            report["patch_sha256"] = hashlib.sha256(diff).hexdigest()
            if not check(base, "baseline_visible", public, public.expected_exit_code, public.expected_stderr):
                return report
            if not check(base, "baseline_target", target_profile, 1, target_failure):
                return report
            if not check(base, "baseline_regression", regression_profile, 0):
                return report
        report["stage"] = "snapshot"
        with prepare_workspace(repo, task) as candidate:
            report["stage"] = "reference_patch"
            report["changed_paths"] = apply_patch(candidate, diff, task.allowed_paths, versions)
            for stage, profile in (("reference_visible", public), ("reference_target", target_profile),
                                   ("reference_regression", regression_profile)):
                if not check(candidate, stage, profile, 0):
                    return report
    except subprocess.TimeoutExpired:
        report.update(status="timeout", error=f"{report['stage']}: operation timed out")
        return report
    except TestContainerCleanupError:
        report.update(status="execution_error", error=f"{report['stage']}: container cleanup failed")
        return report
    except (OSError, SyntaxError, ValueError, subprocess.CalledProcessError) as error:
        report.update(status="setup_error", error=str(error))
        return report
    report.update(status="admitted", stage="complete")
    return report
