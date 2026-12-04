import argparse
import json
import subprocess
import sys
from functools import partial
from pathlib import Path
from signal import Signals
from tempfile import mkdtemp

from repofix.baseline import run_baseline
from repofix.budget import BudgetStop, ComparisonBudget, DEFAULT_RUN_SECONDS, DEFAULT_TOTAL_TOKENS, MODEL_REQUEST_SECONDS
from repofix.cancellation import RunCancelled, cancellation_signals
from repofix.comparison import COMPARISON_VARIANTS, TEST_MODES
from repofix.intake import admit_task, prepare_task
from repofix.qwen import create_qwen_client
from repofix.repair import MAX_OUTPUT_TOKENS, run_repair
from repofix.task import load_task, prepare_workspace
from repofix.tools import TestContainerCleanupError, TestContainerTimeout


def docker_command_prefix(use_sudo, *, noninteractive=False):
    if use_sudo:
        subprocess.run(["sudo", *(["-n"] if noninteractive else []), "-v"], stdout=sys.stderr, check=True)
        return ("sudo", "-n")
    return ()


def _command_docker_prefix(args):
    return docker_command_prefix(args.sudo or args.sudo_non_interactive, noninteractive=args.sudo_non_interactive)


def timeout_details(error):
    details = {"seconds": error.timeout}
    for field, output in (("partial_stdout", error.stdout), ("partial_stderr", error.stderr)):
        value = (output or b"")[-4096:]
        details[field] = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    if isinstance(error, TestContainerTimeout):
        details.update(container_name=error.container_name, cleanup_confirmed=True)
    return details


def cancelled_exit(report):
    return 128 + Signals[report["cancellation"]["signal"]]


def baseline_command(args):
    report = {}
    try:
        task = load_task(args.task)
        report.update(
            task_id=task.task_id, base_commit=task.base_commit, image=task.image,
            repo_snapshot_hash=task.repo_snapshot_hash, test_profile=task.test_profile.id,
        )
        with prepare_workspace(args.repo, task) as workspace:
            status, process = run_baseline(workspace, task, docker_prefix=_command_docker_prefix(args))
            report.update(status=status, process=process)
    except RunCancelled as error:
        report.update(error.report())
    except subprocess.TimeoutExpired as error:
        report.update(status="timeout", timeout=timeout_details(error))
    except TestContainerCleanupError:
        report.update(status="container_cleanup_failed")
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        report.update(status="setup_error", error=str(error))

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["status"] == "cancelled":
        return cancelled_exit(report)
    return {
        "baseline_reproduced": 0, "unexpected_pass": 1, "unexpected_failure": 1, "timeout": 124,
    }.get(report["status"], 2)


def prepare_task_command(args):
    try:
        report = prepare_task(args.draft, args.repo, args.output_dir)
    except (OSError, SyntaxError, ValueError, subprocess.CalledProcessError) as error:
        report = {"status": "setup_error", "stage": "prepare_task", "error": str(error)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "prepared" else 2


def admit_command(args):
    stage = "task_card"
    try:
        task = load_task(args.task)
        stage = "docker_access"
        prefix = _command_docker_prefix(args)
        report = admit_task(args.repo, task, args.reference, args.target, args.regression,
                            target_failure=args.target_failure, docker_prefix=prefix)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        report = {"status": "setup_error", "stage": stage, "error": str(error)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return {"admitted": 0, "rejected": 1, "timeout": 124}.get(report["status"], 2)


def repair_command(args):
    report = {}
    diff = ""
    budget = None
    try:
        task = load_task(args.task)
        report.update(task_id=task.task_id, base_commit=task.base_commit, repo_snapshot_hash=task.repo_snapshot_hash,
                      image=task.image, test_profile=task.test_profile.id)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        output = Path(mkdtemp(prefix="repair-", dir=args.output_dir)).resolve()
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "setup_error", "error": str(error)}, ensure_ascii=False))
        return 2

    try:
        if args.strategy is not None:
            report.update(strategy=args.strategy, patch_format=args.patch_format, test_mode=args.test_mode)
            if args.thinking_budget is not None:
                report["thinking_budget"] = args.thinking_budget
            if args.source_index:
                report["source_index"] = True
            if args.use_context_hints:
                report["use_context_hints"] = True
            if args.dependency_context:
                report["dependency_context"] = True
            if args.reserve_patch_turn:
                report["reserve_patch_turn"] = True
            if args.early_patch_turn:
                report["early_patch_turn"] = True
            if args.reserve_revision_turn:
                report["reserve_revision_turn"] = True
            budget = ComparisonBudget(
                timeout_seconds=DEFAULT_RUN_SECONDS if args.run_timeout_seconds is None else args.run_timeout_seconds,
                total_tokens=DEFAULT_TOTAL_TOKENS if args.total_tokens is None else args.total_tokens,
                model_request_timeout_seconds=args.model_request_timeout_seconds,
            )
            with budget.operator_setup():
                docker_prefix = _command_docker_prefix(args)
        with prepare_workspace(args.repo, task, deadline=budget.deadline if budget is not None else None) as workspace:
            result, diff = run_repair(
                workspace, task, partial(create_qwen_client, direct=args.direct),
                docker_prefix=docker_prefix if budget is not None else _command_docker_prefix(args),
                strategy=args.strategy, budget=budget, max_output_tokens=args.max_output_tokens or MAX_OUTPUT_TOKENS,
                patch_format=args.patch_format, test_mode=args.test_mode, thinking_budget=args.thinking_budget,
                source_index=args.source_index, use_context_hints=args.use_context_hints,
                dependency_context=args.dependency_context,
                reserve_patch_turn=args.reserve_patch_turn,
                early_patch_turn=args.early_patch_turn,
                reserve_revision_turn=args.reserve_revision_turn,
            )
            report.update(result)
    except RunCancelled as error:
        report.update(error.report())
    except BudgetStop as error:
        report.update(status=error.status, stop_reason=error.reason, agent_completed=False)
    except subprocess.TimeoutExpired as error:
        report.update(status="timeout", agent_completed=False, timeout=timeout_details(error))
        if budget is not None:
            report["stop_reason"] = "time_budget" if budget.report()["duration_seconds"] >= budget.timeout_seconds else "operation_timeout"
    except TestContainerCleanupError:
        report.update(status="container_cleanup_failed", agent_completed=False)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        report.update(status="setup_error", error=str(error), agent_completed=False)
    if budget is not None and "budget" not in report:
        report.update(budget.report())

    (output / "patch.diff").write_text(diff, encoding="utf-8")
    (output / "run.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        **{field: report[field] for field in (
            "status", "baseline_reproduced", "stop_reason", "visible_passed", "agent_completed",
            "error", "error_type", "http_status", "strategy", "model_requests", "usage_uncertain", "cancellation",
        ) if field in report},
        "evidence": str(output),
    }, ensure_ascii=False, indent=2))
    if report["status"] == "cancelled":
        return cancelled_exit(report)
    return {"completed": 0, "incomplete": 1, "timeout": 124}.get(report["status"], 2)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="repofix")
    commands = parser.add_subparsers(required=True)
    baseline = commands.add_parser(
        "baseline", help="Run the visible baseline from a verified snapshot",
        epilog="Exit 0: baseline reproduced. Exit 1: unexpected test result. Exit 2: execution failure. "
               "Exit 124: timeout. Exit 130/143: cancelled.",
    )
    baseline.set_defaults(run=baseline_command)
    prepare = commands.add_parser("prepare-task", help="Pin a task draft to a local Git snapshot")
    prepare.add_argument("draft", type=Path, help="Task JSON draft with a standalone public Python reproducer")
    prepare.add_argument("--repo", type=Path, required=True, help="Local Git repository containing the base commit")
    prepare.add_argument("--output-dir", type=Path, required=True, help="New directory for task.json and repro.py")
    prepare.set_defaults(run=prepare_task_command)
    admit = commands.add_parser("admit", help="Verify a task against its base and an independent reference fix")
    admit.add_argument("--reference", required=True, help="Full reference commit ID")
    admit.add_argument("--target", type=Path, required=True, help="Trusted independent Python target script")
    admit.add_argument("--regression", type=Path, required=True, help="Trusted Python regression script")
    admit.add_argument("--target-failure", default="AssertionError:", help="Expected stderr marker for the baseline target")
    admit.set_defaults(run=admit_command)
    repair = commands.add_parser("repair", help="Attempt a model repair and save the patch and trace")
    repair.add_argument("--strategy", choices=COMPARISON_VARIANTS,
                        help="Select b0, b1, b2 or a B2 validation ablation")
    repair.add_argument("--run-timeout-seconds", type=float, help="Active comparison deadline in seconds (default 480)")
    repair.add_argument("--total-tokens", type=int, help="Total prompt and completion token budget (default 64000)")
    repair.add_argument("--max-output-tokens", type=int, help="Per-request output limit (default 1800)")
    repair.add_argument("--thinking-budget", type=int, help="Qwen thinking-token ceiling for comparison runs")
    context = repair.add_mutually_exclusive_group()
    context.add_argument("--source-index", action="store_true", help="Include definition line ranges in B2 context")
    context.add_argument("--use-context-hints", action="store_true", help="Use task-card symbol excerpts as B2 context")
    context.add_argument("--dependency-context", action="store_true",
                         help="Follow visible calls and local source references in B2 context")
    repair.add_argument("--reserve-patch-turn", action="store_true", help="Offer only patch submission on the final B2 request if no patch has applied")
    repair.add_argument("--early-patch-turn", action="store_true",
                        help="Offer an early patch-only B2 request after reading source, with time for feedback")
    repair.add_argument("--reserve-revision-turn", action="store_true",
                        help="Attach public failure source excerpts and reserve the final B2 request for revision")
    repair.add_argument("--patch-format", choices=("diff", "edits"), default="diff",
                        help="Model patch format, defaults to diff. Edits require b2.")
    repair.add_argument("--test-mode", choices=TEST_MODES, default="auto-and-manual",
                        help="Control visible testing in B2. Auto-only hides manual tests from the model.")
    repair.add_argument("--model-request-timeout-seconds", type=float, help="Model SDK timeout in seconds (default 20)")
    repair.add_argument("--direct", action="store_true", help="Use a direct connection to the model provider")
    repair.add_argument("--output-dir", type=Path, default=Path("workspaces"), help="Parent directory for run artifacts")
    repair.set_defaults(run=repair_command)
    for command in (baseline, admit, repair):
        command.add_argument("task", type=Path, help="Path to the trusted task JSON")
        command.add_argument("--repo", type=Path, required=True, help="Local Git repository containing the base commit")
        sudo = command.add_mutually_exclusive_group()
        sudo.add_argument("--sudo", action="store_true", help="Use sudo for Docker commands")
        sudo.add_argument("--sudo-non-interactive", action="store_true",
                          help="Require existing sudo authorization before using Docker")
    args = parser.parse_args(argv)
    if args.run is repair_command:
        if args.patch_format == "edits" and args.strategy != "b2":
            repair.error("--patch-format edits requires --strategy b2")
        if args.test_mode == "auto-only" and args.strategy != "b2":
            repair.error("--test-mode auto-only requires --strategy b2")
        if args.source_index and args.strategy != "b2":
            repair.error("--source-index requires --strategy b2")
        if args.use_context_hints and args.strategy != "b2":
            repair.error("--use-context-hints requires --strategy b2")
        if args.dependency_context and args.strategy != "b2":
            repair.error("--dependency-context requires --strategy b2")
        if args.reserve_patch_turn and args.strategy != "b2":
            repair.error("--reserve-patch-turn requires --strategy b2")
        if args.early_patch_turn and args.strategy != "b2":
            repair.error("--early-patch-turn requires --strategy b2")
        if args.reserve_revision_turn and args.strategy != "b2":
            repair.error("--reserve-revision-turn requires --strategy b2")
        if args.max_output_tokens is not None and args.max_output_tokens <= 0:
            repair.error("--max-output-tokens must be positive")
        if args.thinking_budget is not None and args.thinking_budget <= 0:
            repair.error("--thinking-budget must be positive")
        if (args.model_request_timeout_seconds is not None
                and not 0 < args.model_request_timeout_seconds < float("inf")):
            repair.error("--model-request-timeout-seconds must be finite and positive")
        if args.strategy is None and any(value is not None for value in (
            args.run_timeout_seconds, args.total_tokens, args.max_output_tokens, args.model_request_timeout_seconds,
            args.thinking_budget,
        )):
            repair.error("Comparison budget options require --strategy")
        if args.model_request_timeout_seconds is None:
            args.model_request_timeout_seconds = MODEL_REQUEST_SECONDS
    with cancellation_signals():
        try:
            return args.run(args)
        except RunCancelled as error:
            report = error.report()
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return cancelled_exit(report)


if __name__ == "__main__":
    raise SystemExit(main())
