import ast
import hashlib
import json
import signal
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from repofix.__main__ import main
from repofix.comparison import comparison_messages, revision_source_frames, run_comparison
from repofix.context import build_context, linked_excerpts, visible_call_names
from repofix.qwen import ModelTurnInterrupted, QwenConfigurationError
from repofix.repair import source_context
from repofix.task import load_task


@pytest.fixture
def stub_docker_profile(monkeypatch):
    real_run = subprocess.run
    containers = {}

    def install(run_test):
        def run(argv, **options):
            if argv[:2] == ["docker", "create"]:
                name = argv[argv.index("--name") + 1]
                containers[name] = argv
                return subprocess.CompletedProcess(argv, 0, name + "\n", "")
            if argv[:2] == ["docker", "start"]:
                return run_test(containers[argv[-1]], **options)
            if argv[:2] == ["docker", "rm"]:
                containers.pop(argv[-1])
                return subprocess.CompletedProcess(argv, 0, "", "")
            return real_run(argv, **options)

        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr("repofix.tools._capture_test_command",
                            lambda argv, **options: run(argv, capture_output=True, text=True, check=False, **options))

    yield install
    assert not containers


@pytest.fixture
def baseline_task(tmp_path):
    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null"]
    repo.mkdir()
    source = repo / "sample.py"
    source.write_text("value = 1\n")
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run([*git, "add", "sample.py"], check=True)
    subprocess.run([
        *git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "--no-gpg-sign", "-m", "fixed base",
    ], check=True)
    commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    archive = subprocess.check_output([*git, "archive", "--format=tar", commit])
    source.write_text("value = 99\n")

    path = tmp_path / "task.json"
    data = {
        "schema_version": 1,
        "task_id": "fixture",
        "issue": "value must be 2",
        "base_commit": commit,
        "repo_snapshot_hash": f"sha256:{hashlib.sha256(archive).hexdigest()}",
        "allowed_paths": ["sample.py"],
        "image_digest": f"sha256:{'1' * 64}",
        "test_profile": {"id": "visible", "python_script": "visible.py", "expected_stderr": "target failure"},
    }
    path.write_text(json.dumps(data))
    return repo, path, data


@pytest.mark.parametrize("command", ["baseline", "prepare-task"])
def test_snapshot_archive_error_is_reported_without_starting_docker(baseline_task, capsys, monkeypatch, command):
    repo, task, _ = baseline_task
    (task.parent / "visible.py").write_text("raise AssertionError('target failure')\n")
    output = task.parent / "prepared"

    def invalid_archive(**_options):
        raise tarfile.ReadError("invalid archive")

    monkeypatch.setattr(tarfile, "open", invalid_archive)
    args = [command, str(task), "--repo", str(repo)]
    if command == "prepare-task":
        args.extend(["--output-dir", str(output)])

    assert main(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "setup_error"
    assert "Invalid Git snapshot archive" in report["error"]
    assert not output.exists()


def test_prepare_task_pins_the_commit_and_exports_only_public_inputs(baseline_task, capsys):
    repo, draft, card = baseline_task
    digest = card.pop("repo_snapshot_hash")
    (draft.parent / "visible.py").write_text("from sample import value\nassert value == 2\n")
    card["reference_commit"] = "trusted-only"
    card["test_profile"]["hidden_case"] = "trusted-only"
    draft.write_text(json.dumps(card))
    output = draft.parent / "prepared"
    args = ["prepare-task", str(draft), "--repo", str(repo), "--output-dir", str(output)]

    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["repo_snapshot_hash"] == digest
    assert {item.name for item in output.iterdir()} == {"task.json", "repro.py"}
    prepared = (output / "task.json").read_text()
    assert "trusted-only" not in prepared
    assert load_task(output / "task.json").test_profile.argv[-1] == (draft.parent / "visible.py").read_text()
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["stage"] == "prepare_task"
    assert (output / "task.json").read_text() == prepared
    assert (repo / "sample.py").read_text() == "value = 99\n"


@pytest.mark.parametrize(("failure", "stage", "exit_code", "container_count"), [
    (None, "complete", 0, 6),
    ("snapshot", "snapshot", 2, 0),
    ("empty_scope", "source_paths", 2, 0),
    ("visible", "baseline_visible", 1, 1),
    ("target", "baseline_target", 1, 2),
    ("regression", "reference_regression", 1, 6),
])
def test_admit_task_checks_fixed_base_and_independent_reference(
    baseline_task, capsys, stub_docker_profile, failure, stage, exit_code, container_count,
):
    repo, task, card = baseline_task
    args = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid"]
    (repo / "sample.py").write_text("value = 2\n")
    subprocess.run([*args, "add", "sample.py"], check=True)
    subprocess.run([*args, "commit", "--quiet", "--no-gpg-sign", "-m", "reference fix"], check=True)
    reference = subprocess.check_output([*args, "rev-parse", "HEAD"], text=True).strip()
    (repo / "sample.py").write_text("value = 99\n")

    visible = "assert value == 1" if failure == "visible" else "assert value == 2, 'target failure'"
    if failure == "snapshot":
        card["repo_snapshot_hash"] = "sha256:" + "0" * 64
        task.write_text(json.dumps(card))
    if failure == "empty_scope":
        card["allowed_paths"] = []
        task.write_text(json.dumps(card))
    (task.parent / "visible.py").write_text(f"from sample import value\n{visible}\n")
    target = task.parent / "target.py"
    target.write_text("from sample import value\n" + ("raise TypeError('unrelated')\n" if failure == "target"
                                                   else "assert value * 2 == 4, 'independent failure'\n"))
    regression = task.parent / "regression.py"
    regression.write_text("from sample import value\n" + ("assert value == 1\n" if failure == "regression"
                                                       else "assert isinstance(value, int)\n"))
    executed = []
    real_run = subprocess.run

    def execute(argv, **options):
        executed.append(options["cwd"])
        image_index = argv.index(f"python@{card['image_digest']}")
        _, flag, option, wrapper, _, *arguments = argv[image_index + 1:]
        return real_run([sys.executable, flag, option, wrapper, sys.executable, *arguments], **options)

    stub_docker_profile(execute)
    assert main(["admit", str(task), "--repo", str(repo), "--reference", reference, "--target", str(target),
                 "--regression", str(regression)]) == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["stage"] == stage and len(executed) == container_count
    assert (repo / "sample.py").read_text() == "value = 99\n"
    if failure is None:
        assert report["status"] == "admitted" and report["changed_paths"] == ["sample.py"]
        assert len(set(executed)) == 2 and len(report["checks"]) == 6
        assert all(item["passed"] for item in report["checks"].values())
    elif failure == "snapshot":
        assert "snapshot digest mismatch" in report["error"]
    elif failure == "empty_scope":
        assert "one allowed source path" in report["error"]
    elif failure == "target":
        assert "stderr marker was absent" in report["error"]


@pytest.mark.parametrize(("test_body", "exit_code", "status", "test_exit"), [
    ("raise AssertionError('target failure')", 0, "baseline_reproduced", 1),
    ("pass", 1, "unexpected_pass", 0),
    ("raise ValueError('different failure')", 1, "unexpected_failure", 1),
    (None, 2, "environment_error", None),
])
def test_cli_baseline_replays_fixed_snapshot(baseline_task, capsys, stub_docker_profile, test_body, exit_code, status, test_exit):
    repo, path, task = baseline_task
    script = "from sample import value\nassert value == 1\nprint('old source')\n" + (test_body or "pass") + "\n"
    if status == "unexpected_pass":
        task["test_profile"].pop("python_script")
        task["test_profile"]["argv"] = ["python", "-B", "-c", script]
        path.write_text(json.dumps(task))
    else:
        (path.parent / "visible.py").write_text(script)
    real_run = subprocess.run
    workspaces = []

    def run(argv, **options):
        workspace = options["cwd"]
        workspaces.append(workspace)
        assert (workspace / "sample.py").read_text() == "value = 1\n"
        assert not (workspace / ".git").exists()
        assert argv[argv.index("--workdir") + 1] == "/workspace"
        assert "--read-only" in argv
        if test_body is None:
            return subprocess.CompletedProcess(argv, 1, "", "permission denied")
        image_index = argv.index(f"python@{task['image_digest']}")
        python, flag, code_option, wrapper, executable, *arguments = argv[image_index + 1:]
        assert python == executable == "python"
        return real_run([sys.executable, flag, code_option, wrapper, sys.executable, *arguments], **options)

    stub_docker_profile(run)
    assert main(["baseline", str(path), "--repo", str(repo)]) == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == status
    assert report["process"]["test_exit_code"] == test_exit
    assert report["process"]["stdout"] == ("old source\n" if test_body is not None else "")
    assert report["base_commit"] == task["base_commit"]
    assert (repo / "sample.py").read_text() == "value = 99\n"
    assert workspaces and not workspaces[0].exists()


def test_cli_rejects_wrong_snapshot_before_docker(baseline_task, capsys, monkeypatch):
    repo, path, task = baseline_task
    (path.parent / "visible.py").write_text("raise AssertionError()\n")
    task["repo_snapshot_hash"] = f"sha256:{'0' * 64}"
    path.write_text(json.dumps(task))
    real_run = subprocess.run

    def run(argv, **options):
        assert argv[0] == "git"
        return real_run(argv, **options)

    monkeypatch.setattr(subprocess, "run", run)
    assert main(["baseline", str(path), "--repo", str(repo), "--sudo"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "setup_error"
    assert "snapshot digest mismatch" in report["error"]


def test_task_context_hints_include_exact_source_across_files(baseline_task):
    repo, task_path, task = baseline_task
    (task_path.parent / "visible.py").write_text("pass\n")
    (repo / "sample.py").write_text("value = 1\n\ndef first():\n    return value\n")
    (repo / "other.py").write_text("class Box:\n    def read(self):\n        return 2\n")
    task["allowed_paths"].append("other.py")
    task["context_hints"] = [
        {"path": "sample.py", "symbol": "first"},
        {"path": "other.py", "symbol": "Box.read"},
    ]
    task_path.write_text(json.dumps(task))
    excerpt = source_context(repo, load_task(task_path))
    assert "Exact source for first in sample.py starting at line 3:\ndef first():\n    return value\n" in excerpt
    assert "Exact source for Box.read in other.py starting at line 2:\n    def read(self):\n        return 2\n" in excerpt
    assert "class Box:" not in excerpt

    task["context_hints"].append({"path": "tests/hidden.py", "symbol": "private"})
    task_path.write_text(json.dumps(task))
    with pytest.raises(ValueError, match="context_hints require an allowed path"):
        load_task(task_path)


@pytest.mark.parametrize(("command", "sudo_flag", "authorization"), [
    ("baseline", "--sudo", ["sudo", "-v"]),
    ("repair", "--sudo", ["sudo", "-v"]),
    ("repair", "--sudo-non-interactive", ["sudo", "-n", "-v"]),
])
def test_cli_timeout_cleans_up_same_container_with_sudo(baseline_task, capsys, monkeypatch,
                                                       command, sudo_flag, authorization):
    repo, path, _ = baseline_task
    (path.parent / "visible.py").write_text("pass\n")
    real_run = subprocess.run
    docker_calls = []

    def run(argv, **options):
        if argv == authorization:
            return subprocess.CompletedProcess(argv, 0)
        if argv[:3] == ["sudo", "-n", "docker"]:
            docker_calls.append(argv)
            if argv[3] == "start":
                raise subprocess.TimeoutExpired(argv, options["timeout"], output=b"test started\n")
            return subprocess.CompletedProcess(argv, 0)
        return real_run(argv, **options)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("repofix.tools._capture_test_command", run)

    def unexpected_client(**_kwargs):
        raise AssertionError("Baseline timeout must not start the model")

    monkeypatch.setattr("repofix.__main__.create_qwen_client", unexpected_client)
    args = [command, str(path), "--repo", str(repo), sudo_flag]
    if command == "repair":
        args.extend(["--output-dir", str(path.parent / "runs")])
    assert main(args) == 124
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "timeout"
    if command == "repair":
        output = Path(report["evidence"])
        report = json.loads((output / "run.json").read_text())
        assert report["agent_completed"] is False
        assert (output / "patch.diff").stat().st_size == 0
    create, attach, cleanup = docker_calls
    name = create[create.index("--name") + 1]
    assert attach == ["sudo", "-n", "docker", "start", "--attach", name]
    assert cleanup == ["sudo", "-n", "docker", "rm", "--force", "--volumes", name]
    assert report["timeout"]["seconds"] == pytest.approx(30, abs=0.1)
    assert report["timeout"]["partial_stdout"] == "test started\n"
    assert report["timeout"]["partial_stderr"] == ""
    assert report["timeout"]["cleanup_confirmed"] is True
    assert report["timeout"]["container_name"] == name


@pytest.mark.parametrize(("phase", "signum", "remove_fails"), [
    ("create", signal.SIGINT, False),
    ("start", signal.SIGTERM, False),
    ("rm", signal.SIGTERM, False),
    ("start", signal.SIGINT, True),
])
def test_repair_cancel_reports_cleanup_and_never_calls_model(baseline_task, capsys, monkeypatch,
                                                              phase, signum, remove_fails):
    repo, path, _ = baseline_task
    (path.parent / "visible.py").write_text("pass\n")
    real_run = subprocess.run
    docker_calls = []
    workspaces = []
    default_handler = signal.getsignal(signum)

    def run(argv, **options):
        if argv[0] != "docker":
            return real_run(argv, **options)
        docker_calls.append(argv)
        workspaces.append(options["cwd"])
        if argv[1] == phase:
            signal.raise_signal(signum)
        if argv[1] == "rm" and remove_fails:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def unexpected_client(**_kwargs):
        pytest.fail("Cancellation during the baseline must not start the model")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("repofix.tools._capture_test_command", run)
    monkeypatch.setattr("repofix.__main__.create_qwen_client", unexpected_client)
    args = ["repair", str(path), "--repo", str(repo), "--strategy", "b2", "--output-dir", str(path.parent / "runs")]
    assert main(args) == (2 if remove_fails else 128 + signum)
    assert signal.getsignal(signum) == default_handler
    cli = json.loads(capsys.readouterr().out)
    output = Path(cli["evidence"])
    trace = json.loads((output / "run.json").read_text())
    assert trace["status"] == cli["status"] == ("container_cleanup_failed" if remove_fails else "cancelled")
    assert trace["stop_reason"] == "cancelled" and not trace["agent_completed"] and not trace["visible_passed"]
    assert trace["cancellation"] == cli["cancellation"] == {
        "signal": signum.name, "container_name": docker_calls[0][3], "cleanup_confirmed": not remove_fails,
    }
    assert docker_calls[-1] == ["docker", "rm", "--force", "--volumes", docker_calls[0][3]]
    assert [argv[1] for argv in docker_calls] == (["create", "rm"] if phase == "create" else ["create", "start", "rm"])
    assert (output / "patch.diff").read_bytes() == b""
    assert all(not workspace.exists() for workspace in workspaces)


@pytest.mark.parametrize("phase", ["model", "patch_test"])
def test_repair_cancel_preserves_partial_run(baseline_task, capsys, monkeypatch, stub_docker_profile, phase):
    repo, path, _ = baseline_task
    (path.parent / "visible.py").write_text("pass\n")
    requests = []
    tested = []

    def run(argv, **options):
        tested.append((options["cwd"] / "sample.py").read_text())
        if len(tested) > 1:
            assert phase == "patch_test"
            signal.raise_signal(signal.SIGINT)
        return subprocess.CompletedProcess(argv, 1, "\n__repofix_test_exit__=1\n", "target failure")

    def complete(**request):
        requests.append(request)
        if phase == "model":
            signal.raise_signal(signal.SIGINT)
        diff = "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
        call = SimpleNamespace(id="patch", function=SimpleNamespace(name="apply_patch", arguments=json.dumps({"patch": diff})))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))],
                               usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5, total_tokens=25))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    stub_docker_profile(run)
    monkeypatch.setattr("repofix.__main__.create_qwen_client", lambda **_: (client, "fixture"))
    args = ["repair", str(path), "--repo", str(repo), "--strategy", "b2", "--output-dir", str(path.parent / "runs")]
    assert main(args) == 130
    summary = json.loads(capsys.readouterr().out)
    output = Path(summary["evidence"])
    report = json.loads((output / "run.json").read_text())
    assert summary["status"] == report["status"] == "cancelled"
    assert report["baseline_reproduced"] and not report["agent_completed"]
    assert len(requests) == report["model_requests"] == 1
    assert (output / "patch.diff").read_bytes() == b""
    if phase == "model":
        assert report["usage_uncertain"] and report["usage"] is None
        assert tested == ["value = 1\n"] and report["patch_attempts"] == []
    else:
        assert tested == ["value = 1\n", "value = 2\n"]
        assert len(report["patch_attempts"]) == len(report["observations"]) == 1
        assert report["cancellation"]["cleanup_confirmed"] is True
        assert report["usage"]["total_tokens"] == 25


@pytest.mark.parametrize(("scenario", "exit_code", "status"), [
    ("repair", 0, "completed"),
    ("repair_retry", 0, "completed"),
    ("no_container", 2, "baseline_failed"),
    ("bad_config", 2, "configuration_error"),
    ("step_limit", 1, "incomplete"),
])
def test_repair_cli_preserves_outcomes(baseline_task, capsys, monkeypatch, stub_docker_profile, scenario, exit_code, status):
    repo, path, task = baseline_task
    (path.parent / "visible.py").write_text("from sample import value\nassert value == 2, 'target failure'\n")
    patch = "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
    intermediate = patch.replace("+value = 2", "+value = 3")
    correction = patch.replace("-value = 1", "-value = 3")
    requests = []
    real_run = subprocess.run

    def run(argv, **options):
        if scenario == "no_container":
            return subprocess.CompletedProcess(argv, 1, "", "permission denied")
        image_index = argv.index(f"python@{task['image_digest']}")
        _, flag, option, wrapper, _, *arguments = argv[image_index + 1:]
        return real_run([sys.executable, flag, option, wrapper, sys.executable, *arguments], **options)

    def create(**request):
        requests.append(list(request["messages"]))
        assert request["max_tokens"] == 1800
        if scenario == "step_limit":
            name, arguments = "read_file", {"relative_path": "sample.py"}
        elif scenario == "repair_retry" and len(requests) in (1, 3, 4):
            proposal = {1: intermediate, 3: intermediate.removesuffix("\n"), 4: correction}
            name, arguments = "apply_patch", {"patch": proposal[len(requests)]}
        elif len(requests) == 1:
            name, arguments = "apply_patch", {"patch": patch}
        elif len(requests) == 2 or (scenario == "repair_retry" and len(requests) == 5):
            name, arguments = "run_test_profile", {"profile_id": "visible"}
        else:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]))])
        call = SimpleNamespace(id=f"call-{len(requests)}", function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments),
        ))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))])

    def client_factory(*, direct):
        assert direct and scenario != "no_container"
        if scenario == "bad_config":
            raise QwenConfigurationError("Invalid Qwen configuration.")
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), "fixture"

    stub_docker_profile(run)
    monkeypatch.setattr("repofix.__main__.create_qwen_client", client_factory)
    assert main(["repair", str(path), "--repo", str(repo), "--direct",
                 "--output-dir", str(path.parent / "runs")]) == exit_code
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == status
    output = Path(summary.pop("evidence"))
    report = json.loads((output / "run.json").read_text())
    assert all(report[field] == value for field, value in summary.items())
    assert "resolved" not in report
    exported = (output / "patch.diff").read_text()
    if scenario in {"repair", "repair_retry"}:
        assert report["agent_completed"] and report["visible_passed"]
        assert report["baseline"]["process"]["test_exit_code"] == 1
        assert "+value = 2" in exported
        assert requests[1][-1]["tool_call_id"] == "call-1"
        assert json.loads(requests[1][-1]["content"])["content"] == ["sample.py"]
        assert requests[2][-1]["tool_call_id"] == "call-2"
        if scenario == "repair_retry":
            first_test, blocked_repeat, followup, second_test = report["observations"][1:]
            assert first_test["result"]["content"]["test_exit_code"] == 1
            assert blocked_repeat["result"]["error_code"] == "duplicate_patch"
            assert followup["result"]["status"] == "ok"
            assert second_test["result"]["content"]["test_exit_code"] == 0
            assert "+value = 3" not in exported
        else:
            assert json.loads(requests[2][-1]["content"])["content"]["test_exit_code"] == 0
    else:
        assert not report["agent_completed"] and not exported
        assert len(requests) == (6 if scenario == "step_limit" else 0)
        if scenario == "bad_config":
            assert report["baseline_reproduced"] and report["error"] == "Invalid Qwen configuration."


@pytest.mark.parametrize(("strategy", "mode", "expected_exit", "reason"), [
    ("b0", "success", 0, "finished"),
    ("b0", "fail", 1, "visible_failed"),
    ("b0", "output_limit", 1, "model_output_limit"),
    ("b1", "success", 0, "finished"),
    ("b2", "correct", 0, "finished"),
    ("b2", "retry_length", 0, "finished"),
    ("b2", "retry_timeout", 0, "finished"),
    ("b2-keywords", "correct", 0, "finished"),
    ("b2-no-feedback", "correct", 0, "finished"),
    ("b2", "duplicate", 1, "duplicate_patch"),
    ("b2", "limit", 1, "repair_limit"),
    ("b2", "repeated_read", 1, "repeated_action"),
    ("b2", "edits_retry", 0, "finished"),
    ("b2", "edits_duplicate", 1, "duplicate_patch"),
    ("b2", "auto_only_reject", 0, "finished"),
    ("b2", "auto_only_retry", 0, "finished"),
])
def test_comparison_strategies_use_the_same_patch_and_test_gateway(
    baseline_task, capsys, monkeypatch, stub_docker_profile, strategy, mode, expected_exit, reason,
):
    repo, path, task = baseline_task
    (path.parent / "visible.py").write_text("from sample import value\nassert value == 2, 'target failure'\n")
    requests = []
    test_sources = []
    structured_edits = mode.startswith("edits_")
    auto_only = mode.startswith("auto_only_")
    real_run = subprocess.run

    def run(argv, **options):
        test_sources.append((options["cwd"] / "sample.py").read_text())
        image_index = argv.index(f"python@{task['image_digest']}")
        _, flag, option, wrapper, _, *arguments = argv[image_index + 1:]
        return real_run([sys.executable, flag, option, wrapper, sys.executable, *arguments], **options)

    def patch(before, after):
        return f"--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = {before}\n+value = {after}\n"

    def create(**request):
        requests.append(list(request["messages"]))
        assert request["max_tokens"] == 1800
        expected_tools = ["apply_patch"] if strategy == "b0" else ["read_file", "apply_patch", "find_symbol", "run_test_profile"]
        if auto_only:
            expected_tools.remove("run_test_profile")
        assert [tool["function"]["name"] for tool in request["tools"]] == expected_tools
        edit_tool = next(tool["function"] for tool in request["tools"] if tool["function"]["name"] == "apply_patch")
        assert edit_tool["parameters"]["required"] == ["edits" if structured_edits else "patch"]
        number = len(requests)
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=30, total_tokens=130)
        if mode in {"output_limit", "retry_length"} and number == 1:
            usage.completion_tokens = request["max_tokens"]
            usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
            usage.completion_tokens_details = SimpleNamespace(reasoning_tokens=usage.completion_tokens)
            choice = SimpleNamespace(message=SimpleNamespace(tool_calls=[]), finish_reason="length")
            return SimpleNamespace(choices=[choice], usage=usage)
        if mode == "retry_timeout" and number == 1:
            raise TimeoutError("fixture provider timed out")
        if mode in {"retry_length", "retry_timeout"}:
            assert "previous request" in request["messages"][-1]["content"]
            assert request["extra_body"]["thinking_budget"] == 768
            name, arguments = "apply_patch", {"patch": patch(1, 2)}
        elif mode == "auto_only_reject":
            if number == 1:
                name, arguments = "run_test_profile", {"profile_id": "visible"}
            else:
                rejection = json.loads(request["messages"][-1]["content"])
                assert rejection["error_code"] == "invalid_tool_arguments"
                name, arguments = "apply_patch", {"patch": patch(1, 2)}
        elif structured_edits:
            name = "apply_patch"
            edit = {"path": "sample.py", "old": "value = 1", "new": "value = 2" if mode == "edits_retry" else "value = 3"}
            if mode == "edits_retry" and number == 1:
                arguments = {"patch": patch(1, 2)}
            else:
                arguments = {"edits": [edit if number == 1 else dict(reversed(list(edit.items())))]}
        elif mode == "repeated_read":
            name, arguments = "read_file", {"relative_path": "sample.py"}
        elif number == 1:
            name, arguments = "apply_patch", {"patch": patch(1, 2 if mode == "success" else 3)}
        elif strategy == "b1" and number == 2:
            name, arguments = "run_test_profile", {"profile_id": "visible"}
        elif strategy == "b1" and number == 3:
            choice = SimpleNamespace(message=SimpleNamespace(tool_calls=[]), finish_reason="stop")
            return SimpleNamespace(choices=[choice], usage=usage)
        else:
            assert strategy.startswith("b2") and number in (2, 3)
            observation = json.loads(request["messages"][-1]["content"])
            if strategy == "b2-no-feedback":
                assert observation == {"status": "ok", "content": ["sample.py"], "error_code": None}
            else:
                feedback = observation["visible_test"]["content"]
                assert feedback["test_exit_code"] == 1
                assert "target failure" in feedback["stderr"]
            next_patch = {"correct": patch(3, 2), "auto_only_retry": patch(3, 2),
                          "duplicate": patch(1, 3).removesuffix("\n"),
                          "limit": patch(number + 1, number + 2)}
            name, arguments = "apply_patch", {"patch": next_patch[mode]}
        call = SimpleNamespace(id=f"call-{number}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
        choice = SimpleNamespace(message=SimpleNamespace(tool_calls=[call]), finish_reason="tool_calls")
        return SimpleNamespace(choices=[choice], usage=usage)

    fixture_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    stub_docker_profile(run)
    model = "qwen4-max" if mode in {"retry_length", "retry_timeout"} else "fixture"
    monkeypatch.setattr("repofix.__main__.create_qwen_client", lambda **_: (fixture_client, model))
    command = ["repair", str(path), "--repo", str(repo), "--strategy", strategy,
               "--output-dir", str(path.parent / "runs")]
    if structured_edits:
        command.extend(["--patch-format", "edits"])
    if auto_only:
        command.extend(["--test-mode", "auto-only"])
    assert main(command) == expected_exit
    summary = json.loads(capsys.readouterr().out)
    report = json.loads((Path(summary["evidence"]) / "run.json").read_text())
    assert report["strategy"] == strategy and report["stop_reason"] == reason
    assert report["patch_format"] == ("edits" if structured_edits else "diff")
    assert report["test_mode"] == ("auto-only" if auto_only else "auto-and-manual")
    assert report["agent_completed"] == (expected_exit == 0)
    expected_requests = 3 if mode == "limit" else {"b0": 1, "b1": 3}.get(strategy, 2)
    assert report["model_requests"] == len(requests) == expected_requests
    expected_tokens = {"output_limit": 1900, "retry_length": 2030, "retry_timeout": 130}
    assert report["known_usage"]["total_tokens"] == expected_tokens.get(mode, 130 * expected_requests)
    assert report["usage_uncertain"] is (mode == "retry_timeout")
    if mode == "retry_timeout":
        assert report["usage"] is None and report["budget"]["unmetered_reserved_tokens"] > 0
    assert test_sources[0] == "value = 1\n"
    assert len(test_sources) == {"correct": 3, "auto_only_retry": 3, "limit": 4,
                                 "output_limit": 1, "repeated_read": 1}.get(mode, 2)
    request_metrics = report["model_usage"]
    assert all(entry["duration_seconds"] >= 0 for entry in request_metrics)
    if mode == "output_limit":
        [entry] = request_metrics
        assert (entry["finish_reason"], entry["tool_call_count"]) == ("length", 0)
        assert entry["usage"]["reasoning_tokens"] == entry["max_output_tokens"] == 1800
    elif mode in {"retry_length", "retry_timeout"}:
        assert request_metrics[1]["retry_after"] == {"retry_length": "model_output_limit",
                                                    "retry_timeout": "model_request_timeout"}[mode]
        assert request_metrics[0]["interruption"] == request_metrics[1]["retry_after"]
        assert request_metrics[1]["tool_call_count"] == 1
    elif strategy == "b1":
        assert [(entry["finish_reason"], entry["tool_call_count"]) for entry in request_metrics] == [
            ("tool_calls", 1), ("tool_calls", 1), ("stop", 0),
        ]
    else:
        assert all((entry["finish_reason"], entry["tool_call_count"]) == ("tool_calls", 1) for entry in request_metrics)
    if mode in {"correct", "auto_only_retry"}:
        assert report["observations"][0]["result"]["visible_test"]["content"]["test_exit_code"] == 1
    if mode == "auto_only_reject":
        assert report["observations"][0]["result"]["error_code"] == "invalid_tool_arguments"
        assert report["observations"][1]["result"]["visible_test"]["content"]["test_exit_code"] == 0
    if mode == "duplicate":
        first, second = (item["arguments"]["patch"] for item in report["patch_attempts"])
        assert first == second + "\n"
    if mode == "edits_retry":
        assert report["observations"][0]["result"]["error_code"] == "invalid_tool_arguments"
        assert report["observations"][1]["result"]["visible_test"]["content"]["test_exit_code"] == 0
    if mode == "edits_duplicate":
        assert report["observations"][1]["result"]["error_code"] == "duplicate_patch"
    exported = (Path(summary["evidence"]) / "patch.diff").read_text()
    if mode in {"output_limit", "repeated_read"}:
        assert not exported
    else:
        assert f"+value = {5 if mode == 'limit' else 2 if expected_exit == 0 else 3}" in exported
    assert "resolved" not in report


@pytest.mark.parametrize(("source", "excerpt", "last_line", "partial"), [
    ("a\n" * 150, "a\n" * 100, 102, False),
    (("a" * 70 + "\n") * 100, ("a" * 70 + "\n") * 56, 58, False),
    ("a" * 4100 + "\n", "a" * 4000, 3, True),
    ("a\r\nb", "a\r\nb", 4, False),
])
def test_b2_reports_the_exact_returned_range_and_deduplicates_clamped_reads(tmp_path, source, excerpt, last_line, partial):
    (tmp_path / "sample.py").write_bytes(("# first\n# second\n" + source).encode())
    requested = {"relative_path": "sample.py", "start_line": 3, "end_line": 201}
    effective = {**requested, "end_line": 102}
    proposals = iter(({"name": "read_file", "arguments": requested}, {"name": "read_file", "arguments": effective}))
    report = {"observations": [], "patch_attempts": []}

    outcome = run_comparison(tmp_path, None, lambda _: next(proposals), "b2", max_steps=2,
                             tool_options={"expected_versions": {}}, report=report)

    first, repeated = report["observations"]
    assert first["arguments"] == requested and first["effective_arguments"] == effective
    assert first["result"] == {"status": "ok", "content": excerpt, "error_code": None,
                               "line_range": {"start_line": 3, "end_line": last_line,
                                              "requested_end_line": 201, "partial_last_line": partial}}
    assert repeated["result"]["error_code"] == outcome["stop_reason"] == "repeated_action"


@pytest.mark.parametrize(("patch", "expected_code"), [
    ({"relative_path": "../outside.py"}, "invalid_request"),
    ({"max_bytes": 1}, "range_too_large"),
    ({"start_line": True}, "invalid_line_range"),
])
def test_b2_clamped_read_preserves_validation(tmp_path, patch, expected_code):
    (tmp_path / "sample.py").write_text("value = 1\n")
    arguments = {"relative_path": "sample.py", "start_line": 1, "end_line": 201, **patch}
    report = {"observations": [], "patch_attempts": []}

    run_comparison(tmp_path, None, lambda _: {"name": "read_file", "arguments": arguments}, "b2", max_steps=1,
                   tool_options={"expected_versions": {}}, report=report)

    [observation] = report["observations"]
    assert observation["result"]["error_code"] == expected_code
    assert "line_range" not in observation["result"]


@pytest.mark.parametrize("earlier_patch", [False, True])
def test_b2_reserves_the_final_request_until_a_patch_has_applied(tmp_path, monkeypatch, earlier_patch):
    task = SimpleNamespace(test_profile=SimpleNamespace(id="visible"))
    report = {"observations": [], "patch_attempts": []}
    requested_modes = []
    read = {"name": "read_file", "arguments": {"relative_path": "sample.py"}}

    def decide(history, *, patch_only=False):
        requested_modes.append(patch_only)
        if not history and earlier_patch:
            return {"name": "apply_patch", "arguments": {"patch": "example"}}
        return read

    executed = []

    def run_tool(_workspace, name, _args, **_options):
        executed.append(name)
        content = {"exit_code": 1, "stdout": "\n__repofix_test_exit__=1", "stderr": ""} if name == "run_test_profile" else ""
        return {"status": "ok", "content": content, "error_code": None}

    monkeypatch.setattr("repofix.comparison.run_tool", run_tool)
    monkeypatch.setattr("repofix.comparison.refresh_patch_versions", lambda *_: None)
    run_comparison(tmp_path, task, decide, "b2", max_steps=2, tool_options={"expected_versions": {}},
                   report=report, reserve_patch_turn=True)

    assert requested_modes == [False, not earlier_patch]
    if earlier_patch:
        assert executed == ["apply_patch", "run_test_profile", "read_file"]
    else:
        assert executed == ["read_file"]
        assert report["observations"][-1]["result"]["error_code"] == "invalid_tool_arguments"


@pytest.mark.parametrize("initial_response", ("tool_calls", "length", "truncated_edits", "stop", "no_source"))
def test_b2_early_patch_turn_leaves_room_for_visible_feedback(
    baseline_task, capsys, monkeypatch, stub_docker_profile, initial_response,
):
    repo, path, task = baseline_task
    (path.parent / "visible.py").write_text("from sample import value\nassert value == 2, 'target failure'\n")
    requests = []
    real_run = subprocess.run

    def execute(argv, **options):
        image_index = argv.index(f"python@{task['image_digest']}")
        _, flag, option, wrapper, _, *arguments = argv[image_index + 1:]
        return real_run([sys.executable, flag, option, wrapper, sys.executable, *arguments], **options)

    def respond(**request):
        requests.append(request["tools"])
        step = len(requests)
        tools = [item["function"]["name"] for item in request["tools"]]
        finish_reason, calls = "tool_calls", []
        source_was_read = initial_response != "no_source"
        first_patch = 4 if initial_response == "tool_calls" else 5
        early = source_was_read and (step == 4 or (step == 5 and initial_response in {"length", "truncated_edits"}))
        assert (tools == ["apply_patch"]) is early
        if early:
            assert "controller will run the visible test" in request["messages"][-1]["content"]
        if step == 1 and source_was_read:
            name, arguments = "read_file", {"relative_path": "sample.py"}
        elif not source_was_read or step < 4:
            name, arguments = "find_symbol", {"symbol": f"symbol_{step}"}
        elif step == 4 and initial_response == "truncated_edits":
            name, arguments, finish_reason = "apply_patch", {"edits": '[{"path": "sample.py", "old": "value'}, "length"
        elif step == 4 and initial_response != "tool_calls":
            name, finish_reason = None, initial_response
        else:
            name = "apply_patch"
            old, new = (1, 3) if step == first_patch else (3, 2)
            if step > first_patch:
                feedback = json.loads(request["messages"][-1]["content"])
                assert feedback["visible_test"]["content"]["test_exit_code"] == 1
            arguments = {"patch": f"--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = {old}\n+value = {new}\n"}
        if name is not None:
            calls.append(SimpleNamespace(id=f"early-{step}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments))))
        output_tokens = 1800 if finish_reason == "length" else 50
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls), finish_reason=finish_reason)],
                               usage=SimpleNamespace(prompt_tokens=500, completion_tokens=output_tokens, total_tokens=500+output_tokens))

    stub_docker_profile(execute)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=respond)))
    monkeypatch.setattr("repofix.__main__.create_qwen_client", lambda **_: (client, "qwen4-max"))
    expected_exit = 1 if initial_response == "no_source" else 0
    assert main(["repair", str(path), "--repo", str(repo), "--strategy", "b2", "--early-patch-turn",
                 "--output-dir", str(path.parent / "runs")]) == expected_exit
    result = json.loads(capsys.readouterr().out)
    report = json.loads((Path(result["evidence"]) / "run.json").read_text())
    assert report["agent_completed"] is (expected_exit == 0)
    assert report["early_patch_turn"] and report["model_requests"] == len(requests) <= 6
    restricted_requests = [step for step, req in enumerate(report["model_usage"], 1) if req.get("early_patch_turn")]
    assert restricted_requests == {"length": [4, 5], "truncated_edits": [4, 5], "no_source": []}.get(initial_response, [4])
    if initial_response == "truncated_edits":
        assert [attempt["step"] for attempt in report["patch_attempts"]] == [5, 6]
        assert report["model_usage"][3]["interruption"] == "model_output_limit"
        assert report["model_usage"][4]["retry_after"] == "model_output_limit"


def test_revision_frames_skip_out_of_scope_and_overlapping_traceback_locations():
    stderr = (
        '  File "/workspace/allowed.py", line 2\n'
        '  File "/workspace/second.py", line 20\n'
        '  File "/workspace/allowed.py", line 21\n'
        '  File "/workspace/allowed.py", line 24\n'
        '  File "/workspace/unscoped.py", line 8\n'
    )
    reads = []

    def read(path, start, end):
        reads.append((path, start, end))
        return {"status": "ok", "content": "source", "line_range": {"start_line": start, "end_line": end}}

    frames = revision_source_frames(stderr, ("allowed.py", "second.py"), read)

    assert reads == [("allowed.py", 18, 30), ("second.py", 14, 26)]
    assert [frame["failure_line"] for frame in frames] == [24, 20]
    assert revision_source_frames("AssertionError: public contract", ("allowed.py",), read) == []


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_b2_retries_after_source_progress_and_stops_on_consecutive_interruptions(tmp_path, monkeypatch, retry_succeeds):
    report = {"observations": [], "patch_attempts": []}
    requests = []

    def decide(_history, *, early_patch=False):
        requests.append(early_patch)
        step = len(requests)
        if step == 1 or (step == 5 and not retry_succeeds):
            raise ModelTurnInterrupted("model_request_timeout")
        if step == 4:
            raise ModelTurnInterrupted("model_output_limit")
        if early_patch:
            return {"name": "apply_patch", "arguments": {"patch": "candidate"}}
        if step == 6:
            return None
        return {"name": "read_file", "arguments": {"relative_path": f"source{step}.py"}}

    def execute(_workspace, name, _arguments, **_options):
        content = {"read_file": "value = 1\n", "apply_patch": ["source2.py"], "run_test_profile": {
            "exit_code": 0, "stdout": "\n__repofix_test_exit__=0", "stderr": "",
        }}[name]
        return {"status": "ok", "content": content, "error_code": None}

    monkeypatch.setattr("repofix.comparison.run_tool", execute)
    monkeypatch.setattr("repofix.comparison.refresh_patch_versions", lambda *_: None)
    task = SimpleNamespace(test_profile=SimpleNamespace(id="visible"))
    result = run_comparison(tmp_path, task, decide, "b2", max_steps=6, tool_options={"expected_versions": {}},
                            report=report, early_patch_turn=True)
    assert requests == [False, False, False, True, True]
    assert result["visible_passed"] is retry_succeeds
    assert result["stop_reason"] == ("finished" if retry_succeeds else "model_request_timeout")


def test_b2_revises_across_files_after_an_assertion_without_source_frames(
    baseline_task, capsys, monkeypatch, stub_docker_profile,
):
    repo, path, task = baseline_task
    (repo / "other.py").write_text("other = 3\n")
    git = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "add", "other.py"], check=True)
    subprocess.run([
        *git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "--no-gpg-sign", "-m", "Add related source",
    ], check=True)
    commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    archive = subprocess.check_output([*git, "archive", "--format=tar", commit])
    task.update(base_commit=commit, repo_snapshot_hash=f"sha256:{hashlib.sha256(archive).hexdigest()}",
                allowed_paths=["sample.py", "other.py"], issue="Fix both value and other")
    path.write_text(json.dumps(task))
    (path.parent / "visible.py").write_text(
        "from sample import value\nfrom other import other\nassert (value, other) == (2, 4), 'target failure'\n"
    )
    real_run = subprocess.run

    def execute(argv, **options):
        image_index = argv.index(f"python@{task['image_digest']}")
        _, flag, option, wrapper, _, *arguments = argv[image_index + 1:]
        return real_run([sys.executable, flag, option, wrapper, sys.executable, *arguments], **options)

    requests = []

    def respond(**request):
        requests.append(request)
        step = len(requests)
        name, arguments = "read_file", {"relative_path": "sample.py"}
        if step in (2, 3, 5):
            name, arguments = "find_symbol", {"symbol": "other" if step == 2 else "value"}
        if step == 4:
            name = "apply_patch"
            arguments = {"edits": [{"path": "sample.py", "old": "value = 1", "new": "value = 2"}]}
        if step == 6:
            assert [tool["function"]["name"] for tool in request["tools"]] == ["apply_patch"]
            tool_results = [json.loads(item["content"]) for item in request["messages"]
                            if isinstance(item, dict) and item["role"] == "tool"]
            [visible] = [result["visible_test"] for result in tool_results if "visible_test" in result]
            assert visible["content"]["test_exit_code"] == 1 and visible["source_frames"] == []
            [source] = visible["related_source"]
            assert source["path"] == "other.py" and source["line_range"]["start_line"] == 1
            name = "apply_patch"
            arguments = {"edits": [{
                "path": source["path"], "old": source["content"].strip(), "new": "other = 4",
            }]}
        call = SimpleNamespace(id=f"revision-{step}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]), finish_reason="tool_calls")],
                               usage=SimpleNamespace(prompt_tokens=500, completion_tokens=50, total_tokens=550))

    stub_docker_profile(execute)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=respond)))
    monkeypatch.setattr("repofix.__main__.create_qwen_client", lambda **_: (client, "qwen4-max"))
    assert main(["repair", str(path), "--repo", str(repo), "--strategy", "b2", "--patch-format", "edits",
                 "--early-patch-turn", "--reserve-revision-turn", "--output-dir", str(path.parent / "runs")]) == 0
    result = json.loads(capsys.readouterr().out)
    report = json.loads((Path(result["evidence"]) / "run.json").read_text())
    assert len(requests) == 6 and report["agent_completed"]
    assert [attempt["step"] for attempt in report["patch_attempts"]] == [4, 6]


@pytest.mark.parametrize("request_timeout", [None, 40])
def test_comparison_deadline_caps_baseline_model_and_visible_test(baseline_task, capsys, monkeypatch, request_timeout):
    repo, path, task = baseline_task
    (path.parent / "visible.py").write_text("from sample import value\nassert value == 2, 'target failure'\n")
    clock = [100.0]
    monkeypatch.setattr("repofix.budget.monotonic", lambda: clock[0])
    monkeypatch.setattr("repofix.qwen.monotonic", lambda: clock[0])
    monkeypatch.setattr("repofix.tools.monotonic", lambda: clock[0])
    real_run = subprocess.run
    tests = []
    cleanup = []

    def run(argv, **options):
        if argv[:2] == ["docker", "rm"]:
            cleanup.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] != ["docker", "start"]:
            return real_run(argv, **options)
        tests.append((argv, options["timeout"]))
        if len(tests) == 1:
            clock[0] += 7
            return subprocess.CompletedProcess(argv, 1, "\n__repofix_test_exit__=1\n", "target failure")
        clock[0] += 2
        raise subprocess.TimeoutExpired(argv, options["timeout"])

    def complete(**request):
        assert request["timeout"] == 3
        clock[0] += 1
        diff = "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
        call = SimpleNamespace(id="patch", function=SimpleNamespace(name="apply_patch", arguments=json.dumps({"patch": diff})))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))],
                               usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5, total_tokens=25))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("repofix.tools._capture_test_command", run)
    monkeypatch.setattr("repofix.__main__.create_qwen_client", lambda **_: (client, "fixture"))
    arguments = ["repair", str(path), "--repo", str(repo), "--strategy", "b2", "--run-timeout-seconds", "10",
                 "--output-dir", str(path.parent / "runs")]
    if request_timeout is not None:
        arguments.extend(["--model-request-timeout-seconds", str(request_timeout)])
    assert main(arguments) == 124
    summary = json.loads(capsys.readouterr().out)
    report = json.loads((Path(summary["evidence"]) / "run.json").read_text())
    assert summary["stop_reason"] == "time_budget" and not summary["agent_completed"]
    assert [timeout for _, timeout in tests] == [10, 2]
    assert cleanup == [["docker", "rm", "--force", "--volumes", argv[-1]] for argv, _ in tests]
    name = tests[1][0][-1]
    [observation] = report["observations"]
    assert observation["result"]["visible_test"]["content"] == {"container_name": name, "cleanup_confirmed": True}
    assert report["usage"]["total_tokens"] == 25
    assert report["model_usage"][0]["duration_seconds"] == 1
    assert report["model_usage"][0]["timeout_seconds"] == 3
    assert report["budget"]["model_request_timeout_seconds"] == (request_timeout or 20)


def test_structured_context_follows_only_one_local_import(tmp_path, baseline_task):
    _, task_path, data = baseline_task
    (task_path.parent / "visible.py").write_text("pass\n")
    data["allowed_paths"] = ["package/main.py"]
    data["issue"] = "Fix normalize_status for queued jobs"
    task_path.write_text(json.dumps(data))
    task = load_task(task_path)
    package = tmp_path / "package"
    package.mkdir()
    (package / "main.py").write_text("from .labels import queued\n\ndef normalize_status():\n    return queued\n")
    (package / "labels.py").write_text("from .nested import token\nqueued = token\n")
    (package / "nested.py").write_text("token = 'omit from the first hop'\n")

    keywords, simple = build_context(tmp_path, task, {"stderr": ""})
    structured, related = build_context(tmp_path, task, {"stderr": ""}, structured=True)
    assert [entry["path"] for entry in simple] == ["package/main.py"]
    assert [entry["path"] for entry in related] == ["package/main.py", "package/labels.py"]
    assert related[0]["reason"] == "symbol normalize_status"
    assert "queued = token" in structured and "queued = token" not in keywords
    assert "omit from the first hop" not in structured
    limited, _ = build_context(tmp_path, task, {"stderr": ""}, structured=True, max_chars=75)
    assert len(limited) <= 75

    baseline = {"stdout": "", "stderr": ""}
    _, full = comparison_messages(tmp_path, task, baseline, "b2")
    _, without_feedback = comparison_messages(tmp_path, task, baseline, "b2-no-feedback")
    _, without_structure = comparison_messages(tmp_path, task, baseline, "b2-keywords")
    assert full["references"] == without_feedback["references"] == related
    assert without_structure["references"] == simple


def test_b2_definition_index_prioritizes_allowed_files_and_keeps_exact_excerpts(tmp_path):
    main = "from related import label\n\ndef echo_error():\n    return label()\n"
    helper = "class StreamHandler:\n    def echo(self):\n        return False\n"
    (tmp_path / "main.py").write_text(main)
    (tmp_path / "helper.py").write_text(helper)
    (tmp_path / "related.py").write_text("def label():\n    return 'error'\n")
    task = SimpleNamespace(allowed_paths=("main.py", "helper.py"), issue="Fix echo error", test_profile=SimpleNamespace(id="visible"))
    baseline = {"stdout": "", "stderr": "StreamHandler error"}
    before, before_meta = comparison_messages(tmp_path, task, baseline, "b2")
    after, after_meta = comparison_messages(tmp_path, task, baseline, "b2", source_index=True)
    raw = after[1]["content"]
    index, _ = raw.split("Definition locations in allowed files (inclusive line ranges):\n")[1].split("\n\n", 1)
    assert "main.py:\n  echo_error 3-4" in index
    assert "helper.py:" in index and "StreamHandler 1-3" in index and "echo 2-3" in index
    assert "related.py" not in index and "Definition locations" not in before[1]["content"]
    assert after_meta["references"] == before_meta["references"]
    truncated, _ = build_context(tmp_path, task, baseline, structured=True, source_index=True, max_chars=95)
    assert len(truncated) <= 95


def test_b2_task_hints_replace_only_the_initial_source_context(tmp_path):
    source = "def decoy():\n    return 'missing stream'\n\ndef output():\n    return 2\n"
    (tmp_path / "main.py").write_text(source)
    task = SimpleNamespace(allowed_paths=("main.py",), issue="missing stream", context_symbol=None,
                           context_hints=(("main.py", "output"),), test_profile=SimpleNamespace(id="visible"))
    baseline = {"stdout": "", "stderr": "missing stream"}
    automatic, _ = comparison_messages(tmp_path, task, baseline, "b2")
    hinted, metadata = comparison_messages(tmp_path, task, baseline, "b2", use_context_hints=True)
    content = hinted[1]["content"]
    assert hinted[0] == automatic[0]
    assert content.split("Retrieved source:")[0] == automatic[1]["content"].split("Retrieved source:")[0]
    assert "def decoy():" in automatic[1]["content"] and "def decoy():" not in content
    excerpt = "def output():\n    return 2\n"
    assert content.endswith(excerpt)
    assert metadata["references"] == [{
        "path": "main.py", "start_line": 4, "end_line": 5, "reason": "task symbol output",
        "content_sha256": hashlib.sha256(excerpt.encode()).hexdigest(),
    }]


def test_b2_uses_traceback_and_supports_scoped_qualified_symbol_search(tmp_path):
    code = "class Base:\n    def render(self):\n        return 1\n\nclass Child:\n    def render(self):\n        return 2\n"
    (tmp_path / "main.py").write_text(code)
    (tmp_path / "outside.py").write_text(code)
    task = SimpleNamespace(allowed_paths=("main.py",), issue="修复渲染故障")
    _, refs = build_context(tmp_path, task, {"stderr": 'File "/workspace/main.py", line 7, in render'}, structured=True)
    assert refs[0]["start_line"] == 6 and refs[0]["end_line"] == 7

    report = {"observations": [], "patch_attempts": []}
    run_comparison(tmp_path, task, lambda _: {"name": "find_symbol", "arguments": {"symbol": "Child.render"}},
                   "b2", max_steps=1, tool_options={"expected_versions": {}, "allowed_paths": task.allowed_paths}, report=report)
    [observation] = report["observations"]
    assert observation["result"]["content"] == {"matches": [
        {"path": "main.py", "symbol": "Child.render", "start_line": 6, "end_line": 7},
    ], "truncated": False}


def test_b2_resolves_inherited_methods_without_unrelated_name_matches(tmp_path):
    (tmp_path / "allowed.py").write_text(
        "class Base:\n    def render(self):\n        return 1\n"
        "class Intermediate(Base):\n    pass\n"
        "class Child(Intermediate):\n    pass\n"
        "class Shadowed(Base):\n    render = None\n"
        "class Unrelated:\n    def render(self):\n        return 3\n"
    )
    (tmp_path / "outside.py").write_text("class Child:\n    def render(self):\n        return 2\n")
    for symbol, expected in (("Child.render", [{"path": "allowed.py", "symbol": "Base.render", "start_line": 2,
                                                "end_line": 3, "kind": "inherited_method"}]),
                             ("Shadowed.render", []), ("Missing.render", [])):
        report = {"observations": [], "patch_attempts": []}
        action = {"name": "find_symbol", "arguments": {"symbol": symbol}}
        run_comparison(tmp_path, None, lambda _: action, "b2", max_steps=1,
                       tool_options={"expected_versions": {}, "allowed_paths": ("allowed.py",)}, report=report)
        [observation] = report["observations"]
        assert observation["result"]["content"] == {"matches": expected, "truncated": False}


def test_b2_finds_module_assignments_within_the_allowed_source_scope(tmp_path):
    source = (
        "def make_stream():\n"
        "    target = 'function local'\n"
        "    return target\n\n"
        "class Stream:\n"
        "    target = 'class member'\n\n"
        "if True:\n"
        "    target: object = make_stream()\n"
        "else:\n"
        "    target, unused = (None, None)\n"
    )
    (tmp_path / "allowed.py").write_text(source)
    (tmp_path / "outside.py").write_text("target = 'outside the allowed paths'\n")
    report = {"observations": [], "patch_attempts": []}
    run_comparison(tmp_path, None, lambda _: {"name": "find_symbol", "arguments": {"symbol": "target"}},
                   "b2", max_steps=1, tool_options={"expected_versions": {}, "allowed_paths": ("allowed.py",)},
                   report=report)
    [observation] = report["observations"]
    assert observation["result"]["content"] == {"matches": [
        {"path": "allowed.py", "symbol": "target", "start_line": 9, "end_line": 9, "kind": "module_assignment"},
        {"path": "allowed.py", "symbol": "target", "start_line": 11, "end_line": 11, "kind": "module_assignment"},
    ], "truncated": False}


def test_visible_repro_ignores_unrelated_test_driver_methods():
    code = "import click\nfrom click.testing import CliRunner\nCliRunner().invoke(cli)\nclick.prompt('Label')\n"
    task = SimpleNamespace(test_profile=SimpleNamespace(argv=("python", "-B", "-c", code)))
    assert visible_call_names(task) == {"prompt", "clirunner"}


def test_dependency_context_follows_a_public_export_and_module_assignment(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    (package / "__init__.py").write_text("from .api import render as render\n")
    (package / "api.py").write_text("def render():\n    from .worker import read\n    return read()\n")
    (package / "worker.py").write_text("from .factory import make as build\n"
                                       "reader = build()\n\ndef read():\n    return reader()\n")
    (package / "factory.py").write_text("def make():\n    return lambda: 'actual value'\n")
    task = SimpleNamespace(issue="read fails", allowed_paths=("package/worker.py", "package/factory.py"),
                           test_profile=SimpleNamespace(id="visible", argv=("python", "-B", "-c", "import package\npackage.render()")))
    messages, result = comparison_messages(tmp_path, task, {"stdout": "", "stderr": ""}, "b2", dependency_context=True)
    refs = {ref["reason"] for ref in result["references"]}
    assert "symbol render; visible call" in refs
    assert "symbol reader; called by read at package/worker.py:5" in refs
    assert "def make():" in messages[1]["content"]
    assert "return lambda: 'actual value'" in messages[1]["content"]
    assert all(ref["path"] != "package/__init__.py" for ref in result["references"])


def test_dependency_context_keeps_executable_lines_after_a_long_public_docstring():
    source = 'def render(value):\n    """Public entry point.\n' + '    Long documentation.\n' * 36
    source += '    """\n    return value.strip()\n'
    excerpts = linked_excerpts(
        [("sample.py", source, ast.parse(source), "")], [("sample.py", "keyword")], {"render"}, set(),
    )
    assert ["".join(lines[start:end]) for _, start, end, _, lines in excerpts] == [
        "def render(value):\n", "    return value.strip()\n",
    ]


def test_dependency_context_follows_unassigned_annotated_receivers_across_allowed_files():
    caller = (
        "from .worker import Worker as Service\n"
        "from .outside import Outside\n"
        'def public(worker: "Service", external: Outside):\n'
        "    external.run()\n"
        "    return worker.run()\n"
        "def rebound(worker: Service):\n"
        "    worker = object()\n"
        "    return worker.run()\n"
    )
    files = {
        "pkg/caller.py": caller,
        "pkg/worker.py": "class Worker:\n    def run(self):\n        return 1\n",
        "pkg/outside.py": "class Outside:\n    def run(self):\n        return 2\n",
    }
    sources = [(path, text, ast.parse(text), "") for path, text in files.items()]
    anchors = [("pkg/caller.py", "keyword"), ("pkg/worker.py", "keyword")]

    excerpts = linked_excerpts(sources, anchors, {"public"}, set())
    [target] = [(path, start, end, reason) for path, start, end, reason, _ in excerpts
                if "annotated receiver" in reason]
    assert target == ("pkg/worker.py", 1, 3, "symbol Worker.run; via annotated receiver worker: Worker in pkg/caller.py:5")
    rebound = linked_excerpts(sources, anchors, {"rebound"}, set())
    assert all(path == "pkg/caller.py" for path, *_ in rebound)


def test_dependency_context_resolves_methods_using_their_owning_class(tmp_path):
    src = tmp_path / "package"
    src.mkdir()
    (src / "worker.py").write_text("class Competing:\n    def calculate(self):\n        return 'different'\n\n"
                                   "class Actual:\n    def read(self):\n        return self.calculate()\n\n"
                                   "    def calculate(self):\n        return 'requested'\n")
    visible = "from package.worker import Actual\nworker = Actual()\nworker.read()\n"
    task = SimpleNamespace(issue="read failed", allowed_paths=("package/worker.py",),
                           test_profile=SimpleNamespace(argv=("python", "-B", "-c", visible)))
    _, refs = build_context(tmp_path, task, {"stderr": ""}, structured=True, dependency_context=True)
    reasons = {ref["reason"] for ref in refs}
    assert "symbol Actual.calculate; called by Actual.read at package/worker.py:7" in reasons
    assert all("Competing.calculate" not in reason for reason in reasons)


def test_b2_whole_file_read_reports_a_contiguous_prefix(tmp_path):
    (tmp_path / "sample.py").write_text(("first window " * 15 + "\n") * 30 + "last window\n")
    report = {"observations": [], "patch_attempts": []}
    run_comparison(tmp_path, None, lambda _: {"name": "read_file", "arguments": {"relative_path": "sample.py"}},
                   "b2", max_steps=1, tool_options={"expected_versions": {}}, report=report)
    [observation] = report["observations"]
    result = observation["result"]
    assert "last window" not in result["content"]
    assert result["line_range"] == {"start_line": 1, "end_line": 20, "requested_end_line": None,
                                    "partial_last_line": False, "truncated": True}
