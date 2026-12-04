import hashlib
import json
import subprocess
from pathlib import Path
from repofix.budget import remaining_timeout
from repofix.context import find_definitions
from repofix.tools import (
    EditMatchError,
    ReadFileError,
    TestContainerCleanupError,
    TestContainerTimeout,
    apply_patch,
    build_edit_patch,
    inspect_diff,
    list_symbols,
    read_file,
    read_file_lines,
    run_test_profile,
    search_code,
)


def validate_tool_arguments(
    arguments: object,
) -> dict[str, str | int]:
    if not isinstance(arguments,dict):
        raise ValueError("arguments 必须是字典")
    for key in arguments:
       if key not in ("relative_path", "max_bytes"):
         raise ValueError(f"未知参数：{key}")
    if "relative_path" not in arguments:
        raise ValueError("缺少参数 \"relative_path\"")
    if not type(arguments["relative_path"]) is str:
        raise ValueError("\"relative_path\"必须为str类型")
    if "relative_path" in arguments and not arguments["relative_path"]:
        raise ValueError("参数 \"relative_path\" 不能为空")
    max_bytes = arguments.get("max_bytes", 65536)
    if type(max_bytes) is not int or not 1 <= max_bytes <= 65536:
       raise ValueError("max_bytes 必须是 1 到 65536 的整数")
    return {"relative_path": arguments["relative_path"],"max_bytes": max_bytes,}


TOOL_REGISTRY = {
    "read_file": read_file,
    "list_symbols": list_symbols,
    "search_code": search_code,
    "apply_patch": apply_patch,
    "inspect_diff": inspect_diff,
    "run_test_profile":run_test_profile
}


def unified_diff_bytes(patch_text: str) -> bytes:
    if patch_text and not patch_text.endswith("\n"):
        patch_text += "\n"
    return patch_text.encode("utf-8")


def patch_fingerprint(arguments: object) -> str | None:
    if not isinstance(arguments, dict):
        return None
    try:
        if set(arguments) == {"patch"} and isinstance(arguments["patch"], str):
            proposal = unified_diff_bytes(arguments["patch"])
        elif set(arguments) == {"edits"}:
            proposal = json.dumps(arguments["edits"], sort_keys=True).encode()
        else:
            return None
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(proposal).hexdigest()


def dispatch_tool(
        workspace: Path,
        name: str,
        arguments: object,
        *,
        allowed_paths: list[str] | None = None,
        expected_versions: dict[str, str] | None = None,
        test_profiles: dict[str, list[str]] | None = None,
        test_timeout_seconds: float = 30,
        test_container_image: str | None = None,
        docker_prefix: tuple[str, ...] = (),
        deadline: float | None = None,
) -> str | list[dict] | list[str]:
    
    if type(name) is not str:
        raise ValueError
    if name == "find_symbol":
        symbol = arguments.get("symbol") if isinstance(arguments, dict) and set(arguments) == {"symbol"} else None
        if not isinstance(symbol, str) or len(symbol) > 200 or not all(part.isidentifier() for part in symbol.split(".")):
            raise ValueError("find_symbol requires a Python name or qualified name")
        return find_definitions(workspace, allowed_paths or (), symbol, deadline=deadline)
    if name not in TOOL_REGISTRY:
       raise ValueError("未知工具")
    if name == "apply_patch":
        if allowed_paths is None or expected_versions is None:
            raise ValueError("缺少补丁执行所需的参数")
        if not isinstance(arguments, dict):
            raise ValueError("arguments 必须是字典")
        if set(arguments) == {"edits"}:
            patch = build_edit_patch(workspace, arguments["edits"], allowed_paths, expected_versions, deadline=deadline)
        else:
            if set(arguments) != {"patch"}:
                raise ValueError("arguments 必须且只能包含 patch 或 edits")
            patch_text = arguments["patch"]
            if not isinstance(patch_text, str) or not patch_text:
                raise ValueError("patch 必须是非空字符串")
            patch = unified_diff_bytes(patch_text)
        return apply_patch(workspace, patch, allowed_paths=allowed_paths, expected_versions=expected_versions, deadline=deadline)

    if name == "inspect_diff":
        if not isinstance(arguments, dict) or arguments:
            raise ValueError("inspect_diff 只接受空字典")
        return inspect_diff(workspace, timeout_seconds=remaining_timeout(deadline))

    if name == "run_test_profile":
        if not isinstance(arguments, dict) or set(arguments) != {"profile_id"}:
            raise ValueError("arguments 必须且只能包含 profile_id")

        profile_id = arguments["profile_id"]
        if not isinstance(profile_id, str) or not profile_id:
            raise ValueError("profile_id 必须是非空字符串")
        if test_profiles is None:
            raise ValueError("缺少测试配置表")

        return run_test_profile(
            workspace, profile_id, test_profiles, timeout_seconds=remaining_timeout(deadline, test_timeout_seconds),
            container_image=test_container_image, docker_prefix=docker_prefix,
        )

    if name == "read_file":
        bounds = {}
        if isinstance(arguments, dict):
            arguments = arguments.copy()
            bounds = {key: arguments.pop(key) for key in ("start_line", "end_line") if key in arguments}
        try:
            validated = validate_tool_arguments(arguments)
        except ValueError as error:
            raise ReadFileError("invalid_read_arguments", str(error)) from error
        if bounds:
            return read_file_lines(workspace, **validated, start_line=bounds.get("start_line"),
                                   end_line=bounds.get("end_line"), deadline=deadline)
        return TOOL_REGISTRY[name](workspace, **validated)

    if name == "search_code":
        validated = validate_search_arguments(arguments)
    else:
        validated = validate_tool_arguments(arguments)
    tool = TOOL_REGISTRY[name]
    return tool(workspace, **validated)

def run_tool(
    workspace: Path,
    name: str,
    arguments: object,
    *,
    allowed_paths: list[str] | None = None,
    expected_versions: dict[str, str] | None = None,
    test_profiles: dict[str, list[str]] | None = None,
    test_timeout_seconds: float = 30,
    test_container_image: str | None = None,
    docker_prefix: tuple[str, ...] = (),
    deadline: float | None = None,
) -> dict[str, object]:
    try:
        result = dispatch_tool(
           workspace,
           name,
           arguments,
           allowed_paths=allowed_paths,
           expected_versions=expected_versions,
           test_profiles=test_profiles,
           test_timeout_seconds=test_timeout_seconds,
           test_container_image=test_container_image,
           docker_prefix=docker_prefix,
           deadline=deadline,
         )
    except FileNotFoundError:
        return {"status": "error", "content": None, "error_code": "file_not_found"}
    except UnicodeDecodeError:
        return {"status": "error", "content": None, "error_code": "invalid_encoding"}
    except SyntaxError:
        return {"status": "error", "content": None, "error_code": "invalid_syntax"}
    except ValueError as error:
        if name == "read_file" and isinstance(error, ReadFileError):
            content = str(error)
            if error.code == "invalid_read_arguments":
                content = "请提供 relative_path，可附带 1 到 65536 的 max_bytes，以及 start_line 和 end_line"
            return {"status": "error", "content": content, "error_code": error.code}
        if name == "apply_patch" and isinstance(arguments, dict) and set(arguments) == {"edits"}:
            result = {"status": "error", "content": str(error), "error_code": "edit_rejected"}
            if isinstance(error, EditMatchError):
                result["details"] = error.details
            return result
        return {"status": "error", "content": None, "error_code": "invalid_request"}
    except OSError:
        return {"status": "error", "content": None, "error_code": "io_error"}
    except TestContainerCleanupError:
        return {
            "status": "error",
            "content": None,
            "error_code": "test_cleanup_failed",
        }
    except subprocess.TimeoutExpired as error:
        details = None
        if deadline is not None and isinstance(error, TestContainerTimeout):
            details = {"container_name": error.container_name, "cleanup_confirmed": True}
        return {"status": "error", "content": details, "error_code": "timeout"}
    except subprocess.CalledProcessError as error:
        if name == "inspect_diff":
            return {"status": "error", "content": None, "error_code": "diff_failed"}
        stage = "parse" if "--numstat" in error.cmd else "apply"
        stderr = (error.stderr or b"")[:2048].decode("utf-8", errors="replace").strip()
        hint = (
            "Check the file headers, line prefixes, and old/new line counts in each @@ hunk header."
            if stage == "parse" else
            "Re-read the current source near the Git error. Copy the exact context and removed lines, including indentation."
        )
        return {
            "status": "error",
            "content": {"stage": stage, "stderr": stderr, "hint": hint},
            "error_code": "patch_failed",
        }
    else:
        return {"status": "ok", "content": result, "error_code": None}

def validate_search_arguments(
    arguments: object,
) -> dict[str, str | int]:
    if not isinstance(arguments, dict):
        raise ValueError
    
    if "query" not in arguments:
    
        raise ValueError
    if type(arguments["query"]) is not str:
        raise ValueError
    if not arguments["query"]:
        raise ValueError

    base_arguments = arguments.copy()
    base_arguments.pop("query")

    validated = validate_tool_arguments(base_arguments)
    validated["query"] = arguments["query"]

    return validated
