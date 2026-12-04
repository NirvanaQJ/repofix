from repofix.budget import remaining_timeout
from repofix.tools import run_test_profile


EXIT_MARKER = "\n__repofix_test_exit__="
TEST_WRAPPER = f"""\
import subprocess
import sys

exit_code = subprocess.run(sys.argv[1:]).returncode
print({EXIT_MARKER!r} + str(exit_code), flush=True)
raise SystemExit(exit_code if exit_code >= 0 else 128 - exit_code)
"""


def registered_test(profile):
    return {profile.id: ["python", "-B", "-c", TEST_WRAPPER, *profile.argv]}


def decode_test_process(process):
    stdout, marker, exit_text = process["stdout"].rpartition(EXIT_MARKER)
    if marker:
        try:
            test_exit = int(exit_text)
        except ValueError:
            pass
        else:
            expected_process_exit = test_exit if test_exit >= 0 else 128 - test_exit
            if process["exit_code"] == expected_process_exit:
                return {**process, "stdout": stdout, "test_exit_code": test_exit}
    return {**process, "test_exit_code": None}


def run_baseline(workspace, task, *, docker_prefix=(), deadline=None):
    profile = task.test_profile
    process = decode_test_process(run_test_profile(
        workspace, profile.id, registered_test(profile), timeout_seconds=remaining_timeout(deadline, profile.timeout_seconds),
        container_image=task.image, docker_prefix=docker_prefix,
    ))
    test_exit = process["test_exit_code"]
    if test_exit is None:
        return "environment_error", process
    if test_exit == 0:
        return "unexpected_pass", process
    if test_exit == profile.expected_exit_code and (
        profile.expected_stderr is None or profile.expected_stderr in process["stderr"]
    ):
        return "baseline_reproduced", process
    return "unexpected_failure", process
