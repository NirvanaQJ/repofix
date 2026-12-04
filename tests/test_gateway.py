import hashlib
import subprocess
import sys
from collections import UserDict

import pytest
from repofix.gateway import validate_tool_arguments, dispatch_tool,run_tool, validate_search_arguments


def test_validate_default_arguments():
    arguments = {"relative_path": "sample.py"}

    result = validate_tool_arguments(arguments)

    assert result == {
        "relative_path": "sample.py",
        "max_bytes": 65536,
    }
    assert arguments == {"relative_path": "sample.py"}
    assert result is not arguments
    arguments = {"relative_path": "sample.py", "max_bytes": 1}
    assert validate_tool_arguments(arguments) == arguments
    arguments = {"relative_path": "sample.py", "max_bytes": 65536}
    assert validate_tool_arguments(arguments) == arguments
    with pytest.raises(ValueError):validate_tool_arguments({})
    with pytest.raises(ValueError):validate_tool_arguments({"relative_path": ""})
    with pytest.raises(ValueError):validate_tool_arguments({"relative_path": 1})
    with pytest.raises(ValueError):validate_tool_arguments({"relative_path": "sample.py", "workspace": "/tmp"})
    invalid_limits = [0, -1, 65537, True, False, "3", 3.0, None]
    for limit in invalid_limits:
        with pytest.raises(ValueError):validate_tool_arguments({
            "relative_path": "sample.py",
            "max_bytes": limit,
        })
    with pytest.raises(ValueError):validate_tool_arguments(None)
    with pytest.raises(ValueError):validate_tool_arguments([])      

def test_dispatch_tool(tmp_path):
    source = "def greet():\n    return 1\n"
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")

    assert dispatch_tool(
        tmp_path, "read_file", {"relative_path": "sample.py"}
    ) == source
    assert dispatch_tool(tmp_path, "list_symbols", {"relative_path": "sample.py"}) == [{"name": "greet", "kind": "function", "line": 1}] 
    with pytest.raises(ValueError, match="文件过大"):dispatch_tool(tmp_path, "read_file",{"relative_path": "sample.py", "max_bytes": 2},) 


def test_dispatch_tool_boundaries(tmp_path):
    with pytest.raises(ValueError, match="未知工具"):
        dispatch_tool(tmp_path, "shell", {})
    with pytest.raises(ValueError):
        dispatch_tool(tmp_path, [],{"relative_path": "sample.py"})
    with pytest.raises(ValueError, match="未知参数"):
        dispatch_tool(tmp_path, "read_file",{"relative_path": "sample.py", "workspace": "/tmp"})  
    with pytest.raises(FileNotFoundError):
        dispatch_tool(tmp_path, "read_file", {"relative_path": "missing.txt"})

def test_run_tool(tmp_path):
    source = "def greet():\n    return 1\n"
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")

    assert run_tool(
        tmp_path, "read_file", {"relative_path": "sample.py"}
    ) == {
        "status": "ok",
        "content": source,
        "error_code": None,
    }

    assert run_tool(
        tmp_path, "list_symbols", {"relative_path": "sample.py"}
    ) == {
    "status": "ok",
    "content": [{"name": "greet", "kind": "function", "line": 1}],
    "error_code": None,
    }   

    assert run_tool(
            tmp_path, "read_file", {"relative_path": "missing.txt"}
        ) == {
    "status": "error",
    "content": None,
    "error_code": "file_not_found",
    }            

def test_run_tool_errors(tmp_path):
    (tmp_path / "bad.bin").write_bytes(b"\xff")
    (tmp_path / "broken.py").write_text(
        "def broken(:\n", encoding="utf-8"
    )

    assert run_tool(
        tmp_path, "read_file", {"relative_path": "bad.bin"}
    ) == {
        "status": "error",
        "content": None,
        "error_code": "invalid_encoding",
    }
    assert run_tool(
            tmp_path, "list_symbols", {"relative_path": "broken.py"}
        ) == {
            "status": "error",
            "content": None,
            "error_code": "invalid_syntax",
        }
    assert run_tool(
                tmp_path, "shell", {}
            ) == {
                "status": "error",
                "content": None,
                "error_code": "invalid_request",
            }
    assert run_tool(
                tmp_path, "read_file", {"relative_path": "."}
            ) == {
                "status": "error",
                "content": None,
                "error_code": "io_error",
            }

def test_read_file_can_recover_from_a_large_file_with_a_line_range(tmp_path):
    source = tmp_path / "source.py"
    source.write_bytes(b"#" * 65536 + b"\n" + "甲\r\n乙".encode())
    arguments = {"relative_path": source.name}

    whole = run_tool(tmp_path, "read_file", arguments)
    assert whole["error_code"] == "file_too_large"
    assert "start_line" in whole["content"] and "end_line" in whole["content"]
    ranged = {**arguments, "start_line": 2, "end_line": 4}
    assert run_tool(tmp_path, "read_file", ranged) == {
        "status": "ok", "content": "甲\r\n乙", "error_code": None,
    }
    assert ranged == {"relative_path": source.name, "start_line": 2, "end_line": 4}
    assert run_tool(tmp_path, "read_file", {**ranged, "max_bytes": 3})["error_code"] == "range_too_large"
    assert run_tool(tmp_path, "read_file", {**ranged, "start_line": 4})["error_code"] == "line_out_of_range"


@pytest.mark.parametrize("bounds", [
    {"start_line": 1}, {"end_line": 1}, {"start_line": None, "end_line": None},
    {"start_line": True, "end_line": 2}, {"start_line": 0, "end_line": 2},
    {"start_line": 2, "end_line": 1}, {"start_line": 1, "end_line": 101},
])
def test_read_file_rejects_invalid_line_ranges(tmp_path, bounds):
    result = run_tool(tmp_path, "read_file", {"relative_path": "source.py", **bounds})
    assert result["error_code"] == "invalid_line_range"


def test_read_file_preserves_workspace_and_scan_bounds(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("private\n")
    (workspace / "link.py").symlink_to(outside)
    arguments = {"relative_path": "link.py", "start_line": 1, "end_line": 1}
    assert run_tool(workspace, "read_file", arguments) == {
        "status": "error", "content": None, "error_code": "invalid_request",
    }
    assert run_tool(workspace, "read_file", {**arguments, "max_bytes": 0})["error_code"] == "invalid_read_arguments"
    (workspace / "large.py").write_bytes(b"x" * (1024 * 1024 + 1) + b"\nvalue\n")
    result = run_tool(workspace, "read_file", {"relative_path": "large.py", "start_line": 2, "end_line": 2})
    assert result["error_code"] == "scan_limit"


def test_validate_search_arguments():
       arguments = {"relative_path": "sample.py", "query": "alpha"}
       result = validate_search_arguments(arguments)

       assert result == {
        "relative_path": "sample.py",
        "max_bytes": 65536,
        "query": "alpha",
        }
       assert arguments=={"relative_path": "sample.py", "query": "alpha"}
       assert result is not arguments
       assert validate_search_arguments({
        "relative_path": "sample.py",
        "query": "alpha",
        "max_bytes": 7,
           })=={
        "relative_path": "sample.py",
        "max_bytes": 7,
        "query": "alpha",
        }
       with pytest.raises(ValueError):validate_search_arguments(None)
       with pytest.raises(ValueError):validate_search_arguments([])
       with pytest.raises(ValueError):validate_search_arguments({"relative_path": "sample.py"})
       
       for invalid_query in ["", None, 1, []]:
          with pytest.raises(ValueError):validate_search_arguments({"relative_path": "sample.py","query": invalid_query,
        })
       with pytest.raises(ValueError):validate_search_arguments({"relative_path": "sample.py","query": "alpha","workspace": "/tmp"})
        
def test_run_search_code(tmp_path):
    (tmp_path / "sample.py").write_text(
        "alpha\nbeta alpha\n", encoding="utf-8"
    )
    name = "".join(["search", "_code"])

    assert run_tool(
        tmp_path, name,
        {"relative_path": "sample.py", "query": "alpha"},
    ) == {
        "status": "ok",
        "content": [
            {"line": 1, "text": "alpha"},
            {"line": 2, "text": "beta alpha"},
        ],
        "error_code": None,
    }

    assert run_tool(
            tmp_path, name,
            {"relative_path": "sample.py", "query": "missing"},
        ) == {
            "status": "ok",
            "content": [
            
            ],
            "error_code": None,
        }


    assert run_tool(
        tmp_path, name,
        {"relative_path": "sample.py"},
    ) == {
        "status": "error",
        "content":None,
        "error_code": "invalid_request",
    }

    assert run_tool(
            tmp_path, name,
            {"relative_path": "sample.py", "query": "missing","workspace": "/tmp"},
        ) == {
            "status": "error",
            "content":None,
            "error_code": "invalid_request",
        }    

    assert run_tool(
                tmp_path, name,
                {"relative_path": "sample.py", "query": "missing","max_bytes":2},
            ) == {
                "status": "error",
                "content":None,
                "error_code": "invalid_request",
            }                                   

    assert run_tool(
                tmp_path, "read_file",
                {"relative_path": "sample.py", "query": "alpha"},
            )["error_code"] == "invalid_read_arguments"


def test_dispatch_apply_patch_requires_trusted_context(tmp_path):
    sample = tmp_path / "sample.py"
    original = b"value = 1\n"
    sample.write_bytes(original)
    arguments = {
        "patch": (
            "--- a/sample.py\n"
            "+++ b/sample.py\n"
            "@@ -1 +1 @@\n"
            "-value = 1\n"
            "+value = 2\n"
        ),
    }
    allowed_paths = ["sample.py"]
    expected_versions = {"sample.py": hashlib.sha256(original).hexdigest()}

    with pytest.raises(ValueError, match="缺少补丁执行所需的参数"):
        dispatch_tool(tmp_path, "apply_patch", arguments, allowed_paths=allowed_paths)
    with pytest.raises(ValueError, match="缺少补丁执行所需的参数"):
        dispatch_tool(tmp_path, "apply_patch", arguments, expected_versions=expected_versions)

    for field, value in (
        ("allowed_paths", allowed_paths),
        ("expected_versions", expected_versions),
    ):
        with pytest.raises(ValueError, match="只能包含 patch"):
            dispatch_tool(
                tmp_path, "apply_patch", {**arguments, field: value},
                allowed_paths=allowed_paths, expected_versions=expected_versions,
            )
    assert sample.read_bytes() == original

    assert dispatch_tool(
        tmp_path, "apply_patch", arguments,
        allowed_paths=allowed_paths, expected_versions=expected_versions,
    ) == ["sample.py"]
    assert sample.read_bytes() == b"value = 2\n"


@pytest.mark.parametrize(
    ("patch_text", "stage", "stderr_fragment"),
    [
        ("not a patch\n", "parse", "No valid patches"),
        (
            "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 99\n+value = 2\n",
            "apply",
            "patch does not apply",
        ),
    ],
    ids=["invalid_format", "old_line_does_not_match"],
)
@pytest.mark.parametrize("final_newline", [True, False])
def test_run_apply_patch_reports_git_failure(tmp_path, patch_text, stage, stderr_fragment, final_newline):
    sample = tmp_path / "sample.py"
    original = b"value = 1\n"
    sample.write_bytes(original)
    expected_versions = {"sample.py": hashlib.sha256(original).hexdigest()}

    if not final_newline:
        patch_text = patch_text.removesuffix("\n")
    result = run_tool(
        tmp_path, "apply_patch", {"patch": patch_text},
        allowed_paths=["sample.py"], expected_versions=expected_versions,
    )

    assert result["status"] == "error"
    assert result["error_code"] == "patch_failed"
    assert result["content"]["stage"] == stage
    assert stderr_fragment in result["content"]["stderr"]
    assert ("@@" if stage == "parse" else "Re-read the current source") in result["content"]["hint"]
    assert sample.read_bytes() == original


@pytest.mark.parametrize("final_newline", [True, False])
def test_run_apply_patch_returns_structured_result(tmp_path, final_newline):
    sample = tmp_path / "sample.py"
    original = b"value = 1\n"
    sample.write_bytes(original)
    arguments = {
        "patch": (
            "--- a/sample.py\n"
            "+++ b/sample.py\n"
            "@@ -1 +1 @@\n"
            "-value = 1\n"
            "+value = 2\n"
        ),
    }
    if not final_newline:
        arguments["patch"] = arguments["patch"].removesuffix("\n")
    allowed_paths = ["sample.py"]
    expected_versions = {"sample.py": hashlib.sha256(original).hexdigest()}
    rejected = {"status": "error", "content": None, "error_code": "invalid_request"}

    assert run_tool(tmp_path, "apply_patch", arguments) == rejected
    assert run_tool(
        tmp_path, "apply_patch", {**arguments, "allowed_paths": allowed_paths},
        allowed_paths=allowed_paths, expected_versions=expected_versions,
    ) == rejected
    assert sample.read_bytes() == original

    assert run_tool(
        tmp_path, "apply_patch", arguments,
        allowed_paths=allowed_paths, expected_versions=expected_versions,
    ) == {"status": "ok", "content": ["sample.py"], "error_code": None}
    assert sample.read_bytes() == b"value = 2\n"


@pytest.mark.parametrize(("paths", "stale"), [([], False), (["sample.py"], True)])
def test_unterminated_patch_still_checks_allowed_paths_and_versions(tmp_path, paths, stale):
    source = tmp_path / "sample.py"
    original = b"value = 1\n"
    source.write_bytes(original)
    versions = {"sample.py": hashlib.sha256(b"value = 9\n" if stale else original).hexdigest()}
    patch = "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 1\n+value = 2"
    result = run_tool(tmp_path, "apply_patch", {"patch": patch}, allowed_paths=paths, expected_versions=versions)

    assert result["error_code"] == "invalid_request"
    assert source.read_bytes() == original


def test_unterminated_diff_preserves_source_no_newline_marker(tmp_path):
    source = tmp_path / "sample.py"
    original = b"value = 1\n"
    source.write_bytes(original)
    versions = {"sample.py": hashlib.sha256(original).hexdigest()}
    patch = "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n\\ No newline at end of file"

    result = run_tool(tmp_path, "apply_patch", {"patch": patch}, allowed_paths=["sample.py"], expected_versions=versions)

    assert result["status"] == "ok"
    assert source.read_bytes() == b"value = 2"


def test_source_edits_generate_a_multi_file_patch_only_after_all_text_matches(tmp_path):
    paths = ["first.py", "second.py"]
    for path in paths:
        (tmp_path / path).write_bytes(b"value = 1\n")
    versions = {path: hashlib.sha256((tmp_path / path).read_bytes()).hexdigest() for path in paths}
    edits = [
        {"path": "first.py", "old": "value = 1", "new": "value = 2"},
        {"path": "second.py", "old": "value = 9", "new": "value = 3"},
    ]
    context = {"allowed_paths": paths, "expected_versions": versions}
    rejected = run_tool(tmp_path, "apply_patch", {"edits": edits}, **context)
    assert rejected["error_code"] == "edit_rejected"
    assert rejected["details"] == {
        "path": "second.py", "edit_index": 2, "reason": "old_text_not_found", "candidate_lines": [],
    }
    assert all((tmp_path / path).read_bytes() == b"value = 1\n" for path in paths)

    edits[1]["old"] = "value = 1"
    accepted = run_tool(tmp_path, "apply_patch", {"edits": edits}, **context)
    assert accepted == {"status": "ok", "content": paths, "error_code": None}
    assert (tmp_path / "first.py").read_bytes() == b"value = 2\n"
    assert (tmp_path / "second.py").read_bytes() == b"value = 3\n"


def test_edit_retry_uses_original_lines_after_an_earlier_insertion(tmp_path):
    path = "sample.py"
    source = tmp_path / path
    original = b"# header\nvalue = 1\n\nvalue = 1\n"
    source.write_bytes(original)
    context = {"allowed_paths": [path], "expected_versions": {path: hashlib.sha256(original).hexdigest()}}
    edits = [
        {"path": path, "old": "# header", "new": "# header\n# inserted"},
        {"path": path, "old": "value = 1", "new": "value = 2"},
    ]

    rejected = run_tool(tmp_path, "apply_patch", {"edits": edits}, **context)
    assert rejected["details"] == {
        "path": path, "edit_index": 2, "reason": "ambiguous_old_text", "candidate_lines": [2, 4],
    }
    assert source.read_bytes() == original

    edits[1]["start_line"] = 4
    accepted = run_tool(tmp_path, "apply_patch", {"edits": edits}, **context)
    assert accepted == {"status": "ok", "content": [path], "error_code": None}
    assert source.read_bytes() == b"# header\n# inserted\nvalue = 1\n\nvalue = 2\n"


@pytest.mark.parametrize(("line", "stale", "earlier", "failure"), [
    (1, False, False, "line_anchor_mismatch"),
    (101, False, False, "line_anchor_mismatch"),
    (2, True, False, "文件版本不匹配"),
    (2, False, True, "overlap"),
    (True, False, False, "positive integer"),
])
def test_rejected_anchored_edit_keeps_worktree_unchanged(tmp_path, line, stale, earlier, failure):
    path = "sample.py"
    source = tmp_path / path
    original = b"def example():\n    value = 1\n    return value\n"
    source.write_bytes(original)
    expected = b"older source\n" if stale else original
    edits = [{"path": path, "old": "    value = 1", "new": "    value = 2", "start_line": line}]
    if earlier:
        edits.insert(0, {"path": path, "old": "value = 1\n    return value", "new": "return 0"})
    result = run_tool(tmp_path, "apply_patch", {"edits": edits},
                      allowed_paths=[path], expected_versions={path: hashlib.sha256(expected).hexdigest()})

    assert result["error_code"] == "edit_rejected"
    if failure == "line_anchor_mismatch":
        assert result["details"] == {
            "path": path, "edit_index": 1, "reason": failure, "candidate_lines": [2], "start_line": line,
        }
    else:
        assert failure in result["content"]
    assert source.read_bytes() == original


def test_unanchored_edits_still_match_sequentially(tmp_path):
    path = "sample.py"
    source = tmp_path / path
    original = b"value = 1\n"
    source.write_bytes(original)
    edits = [
        {"path": path, "old": "value = 1", "new": "value = 2"},
        {"path": path, "old": "value = 2", "new": "value = 3"},
    ]
    result = run_tool(tmp_path, "apply_patch", {"edits": edits},
                      allowed_paths=[path], expected_versions={path: hashlib.sha256(original).hexdigest()})

    assert result["status"] == "ok"
    assert source.read_bytes() == b"value = 3\n"


@pytest.mark.parametrize("prefix_size,accepted", [(70000, True), (256 * 1024, False)])
def test_source_edits_bound_large_local_source_reads(tmp_path, prefix_size, accepted):
    path = "large.py"
    prefix = b"#" * prefix_size + b"\n"
    original = prefix + b"value = 1\n"
    (tmp_path / path).write_bytes(original)
    versions = {path: hashlib.sha256(original).hexdigest()}
    assert run_tool(tmp_path, "read_file", {"relative_path": path})["error_code"] == "file_too_large"

    result = run_tool(tmp_path, "apply_patch", {"edits": [{"path": path, "old": "value = 1", "new": "value = 2"}]},
                      allowed_paths=[path], expected_versions=versions)

    assert (result["status"] == "ok") == accepted
    if accepted:
        assert (tmp_path / path).read_bytes() == prefix + b"value = 2\n"
    else:
        assert result["error_code"] == "edit_rejected"
        assert (tmp_path / path).read_bytes() == original


def test_run_inspect_diff_returns_structured_result(tmp_path):
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "--quiet"], check=True)

    for arguments in (None, {"relative_path": "sample.py"}, UserDict()):
        assert run_tool(tmp_path, "inspect_diff", arguments) == {
            "status": "error", "content": None, "error_code": "invalid_request",
        }
    assert run_tool(tmp_path, "inspect_diff", {}) == {
        "status": "error", "content": None, "error_code": "diff_failed",
    }

    sample = tmp_path / "sample.py"
    original = b"value = 1\n"
    sample.write_bytes(original)
    subprocess.run([*git, "add", "sample.py"], check=True)
    subprocess.run([
        *git, "-c", "user.name=RepoFix Test", "-c", "user.email=repofix@example.invalid",
        "-c", "commit.gpgSign=false", "commit", "--quiet", "-m", "baseline",
    ], check=True)
    assert run_tool(tmp_path, "inspect_diff", {}) == {
        "status": "ok", "content": "", "error_code": None,
    }

    patch = (
        "--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n"
        "-value = 1\n+value = 2\n"
    )
    assert run_tool(
        tmp_path, "apply_patch", {"patch": patch},
        allowed_paths=["sample.py"],
        expected_versions={"sample.py": hashlib.sha256(original).hexdigest()},
    )["status"] == "ok"
    result = run_tool(tmp_path, "inspect_diff", {})
    assert result["status"] == "ok"
    assert result["error_code"] is None
    assert "-value = 1\n+value = 2\n" in result["content"]
    assert sample.read_bytes() == b"value = 2\n"


def test_run_test_profile_preserves_exit_codes_and_rejects_invalid_requests(tmp_path):
    profiles = {
        "smoke": [sys.executable, "-c", "print('ready')"],
        "failure": [
            sys.executable, "-c",
            "import sys; print('failed', file=sys.stderr); sys.exit(1)",
        ],
    }
    name = "run_test_profile"
    smoke = {"profile_id": "smoke"}
    rejected = {"status": "error", "content": None, "error_code": "invalid_request"}

    assert run_tool(tmp_path, name, smoke, test_profiles=profiles) == {
        "status": "ok",
        "content": {"exit_code": 0, "stdout": "ready\n", "stderr": ""},
        "error_code": None,
    }
    assert run_tool(tmp_path, name, {"profile_id": "failure"}, test_profiles=profiles) == {
        "status": "ok",
        "content": {"exit_code": 1, "stdout": "", "stderr": "failed\n"},
        "error_code": None,
    }

    assert run_tool(tmp_path, name, smoke) == rejected
    for arguments in ({}, {"profile_id": ""}, {"profile_id": 1},
                      {"profile_id": "unknown"}, {**smoke, "argv": []}):
        assert run_tool(tmp_path, name, arguments, test_profiles=profiles) == rejected


def test_run_test_profile_reports_timeout(tmp_path):
    profiles = {"slow": [sys.executable, "-c", "import time; time.sleep(2)"]}
    name = "run_test_profile"
    arguments = {"profile_id": "slow"}

    assert run_tool(
        tmp_path, name, arguments, test_profiles=profiles, test_timeout_seconds=0.2,
    ) == {"status": "error", "content": None, "error_code": "timeout"}
    assert run_tool(
        tmp_path, name, {**arguments, "test_timeout_seconds": 300},
        test_profiles=profiles, test_timeout_seconds=0.2,
    ) == {"status": "error", "content": None, "error_code": "invalid_request"}


def test_container_test_profile_forwards_trusted_image_and_preserves_failure(tmp_path, monkeypatch):
    commands = []

    def run_docker(argv, **kwargs):
        commands.append(argv)
        if argv[1] == "start":
            return subprocess.CompletedProcess(argv, 1, "", "failed\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("repofix.tools.subprocess.run", run_docker)
    monkeypatch.setattr("repofix.tools._capture_test_command", run_docker)
    profiles = {"smoke": ["python", "-V"]}
    image = "python:3.14"
    arguments = {"profile_id": "smoke"}

    result = run_tool(
        tmp_path, "run_test_profile", arguments, test_profiles=profiles, test_container_image=image,
    )
    assert result == {
        "status": "ok",
        "content": {"exit_code": 1, "stdout": "", "stderr": "failed\n"},
        "error_code": None,
    }
    rejected = run_tool(
        tmp_path, "run_test_profile", {**arguments, "test_container_image": "other"},
        test_profiles=profiles, test_container_image=image,
    )
    assert rejected == {"status": "error", "content": None, "error_code": "invalid_request"}
    create, start, cleanup = commands
    assert create[:3] == ["docker", "create", "--name"]
    assert create[-3:] == [image, "python", "-V"]
    assert "--rm" not in create
    assert start == ["docker", "start", "--attach", create[3]]
    assert cleanup == ["docker", "rm", "--force", "--volumes", create[3]]


@pytest.mark.parametrize("cleanup_error", [None, "exit", "timeout"])
def test_container_test_profile_cleans_up_the_named_container(tmp_path, monkeypatch, cleanup_error):
    calls = []

    def run_docker(argv, *, timeout, check, **kwargs):
        calls.append((argv, timeout, check))
        if argv[1] == "start" or (argv[1] == "rm" and cleanup_error == "timeout"):
            raise subprocess.TimeoutExpired(argv, timeout)
        if argv[1] == "rm" and cleanup_error == "exit":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("repofix.tools.subprocess.run", run_docker)
    monkeypatch.setattr("repofix.tools._capture_test_command",
                        lambda argv, **options: run_docker(argv, check=False, **options))
    result = run_tool(
        tmp_path, "run_test_profile", {"profile_id": "slow"},
        test_profiles={"slow": ["python", "-V"]}, test_container_image="python:3.14",
        test_timeout_seconds=0.2,
    )

    expected_code = "timeout" if cleanup_error is None else "test_cleanup_failed"
    assert result == {"status": "error", "content": None, "error_code": expected_code}
    (create, create_timeout, create_check), (start, start_timeout, start_check), cleanup = calls
    assert create[:3] == ["docker", "create", "--name"]
    assert create[3].startswith("repofix-test-")
    assert (create_timeout, create_check) == (0.2, False)
    assert start == ["docker", "start", "--attach", create[3]]
    assert 0 <= start_timeout <= create_timeout and start_check is False
    assert cleanup == (["docker", "rm", "--force", "--volumes", create[3]], 5, True)
