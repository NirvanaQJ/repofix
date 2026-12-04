"""Independently score the public example against its fixed upstream snapshot."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from repofix.__main__ import docker_command_prefix
from repofix.baseline import TEST_WRAPPER, decode_test_process, run_baseline
from repofix.task import load_task, prepare_workspace
from repofix.tools import TestContainerCleanupError, TestContainerTimeout, apply_patch, run_test_profile


TASK = Path(__file__).with_name("task.json")
REFERENCE_COMMIT = "fbd55137fe47b44f55190c3714c75f1b21bf834d"
TARGET = """\
from more_itertools import chunked_even

for size in (0, -17):
    source = iter('abcd')
    try:
        result = list(chunked_even(source, size))
    except ValueError:
        assert size < 0, 'zero must yield no chunks'
    else:
        assert size == 0 and result == [], 'negative sizes must raise ValueError'
    assert next(source) == 'a' and list(source) == ['b', 'c', 'd']
"""
REGRESSION = """\
import unittest
from tests.test_more import ChunkedEvenTests

suite = unittest.defaultTestLoader.loadTestsFromTestCase(ChunkedEvenTests)
assert suite.countTestCases() == 8, 'expected eight fixed-base regression cases'
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not result.wasSuccessful())
"""


def verify(repo, patch_path, docker_prefix):
    task = load_task(TASK)
    patch = patch_path.read_bytes() if patch_path else subprocess.check_output([
        "git", "-C", str(repo), "diff", "--no-ext-diff", "--no-textconv", task.base_commit,
        REFERENCE_COMMIT, "--", *task.allowed_paths,
    ])
    if not patch:
        raise ValueError("The patch is empty")

    profiles = {name: ["python", "-B", "-c", TEST_WRAPPER, "python", "-B", "-c", body]
                for name, body in (("target", TARGET), ("regression", REGRESSION))}

    def test(workspace, name):
        return decode_test_process(run_test_profile(workspace, name, profiles, container_image=task.image,
                                                    docker_prefix=docker_prefix,
                                                    timeout_seconds=task.test_profile.timeout_seconds))

    with prepare_workspace(repo, task) as baseline, prepare_workspace(repo, task) as candidate:
        baseline_status, _ = run_baseline(baseline, task, docker_prefix=docker_prefix)
        expected_versions = {path: hashlib.sha256((candidate / path).read_bytes()).hexdigest()
                             for path in task.allowed_paths}
        changed = apply_patch(candidate, patch, task.allowed_paths, expected_versions)
        before = {name: test(baseline, name)["test_exit_code"] for name in profiles}
        after = {name: test(candidate, name)["test_exit_code"] for name in profiles}
        visible_after, _ = run_baseline(candidate, task, docker_prefix=docker_prefix)
    resolved = (baseline_status == "baseline_reproduced" and visible_after == "unexpected_pass"
                and before == {"target": 1, "regression": 0} and after == {"target": 0, "regression": 0}
                and sorted(changed) == sorted(task.allowed_paths))
    return {"task_id": task.task_id, "base_commit": task.base_commit, "snapshot": task.repo_snapshot_hash,
            "image": task.image, "patch_sha256": hashlib.sha256(patch).hexdigest(), "changed_paths": changed,
            "baseline": baseline_status, "visible_passed": visible_after == "unexpected_pass",
            "before": before, "after": after, "resolved": resolved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("upstream/more-itertools"))
    parser.add_argument("--patch", type=Path, help="Score this patch instead of the public upstream reference.")
    parser.add_argument("--sudo", action="store_true")
    args = parser.parse_args()
    try:
        verdict = verify(args.repo, args.patch, docker_command_prefix(args.sudo))
    except (OSError, ValueError, subprocess.SubprocessError, TestContainerCleanupError, TestContainerTimeout) as error:
        parser.exit(2, f"Public example verification failed: {error}\n")
    print(json.dumps(verdict, indent=2))
    return 0 if verdict["resolved"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
