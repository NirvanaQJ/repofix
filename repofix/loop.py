from repofix.comparison import line_read_excerpt
from repofix.gateway import patch_fingerprint, run_tool
from repofix.qwen import ModelTurnInterrupted
from repofix.tools import refresh_patch_versions

#next_action是本轮模型替身
def run_loop(
    workspace,
    next_action,
    *,
    max_steps,
    allowed_paths,
    expected_versions,
    test_profiles,
    test_container_image=None,
    test_timeout_seconds=30,
    docker_prefix=(),
):
    observations = []
    versions = None if expected_versions is None else dict(expected_versions)
    seen_patches = set()
    retried_interruption = False
    for turn in range(max_steps):
        try:
            next = next_action(observations)
        except ModelTurnInterrupted as error:
            if retried_interruption or turn + 1 == max_steps:
                return {"stop_reason": error.reason, "observations": observations}
            retried_interruption = True
            continue
        if next is None:
            return {"stop_reason": "finished", "observations": observations}
        if "argument_error" in next:
            observations.append({"name": next["name"], "result": {
                "status": "error", "content": next["argument_error"], "error_code": "invalid_tool_arguments",
            }})
            continue
        is_patch = next["name"] == "apply_patch"
        if is_patch:
            fingerprint = patch_fingerprint(next["arguments"])
            if fingerprint in seen_patches:
                observations.append({"name": "apply_patch", "result": {
                    "status": "error", "content": None, "error_code": "duplicate_patch",
                }})
                continue
            if fingerprint is not None:
                seen_patches.add(fingerprint)
        result = run_tool(
            workspace,
            next["name"],
            next["arguments"],
            allowed_paths=allowed_paths,
            expected_versions=versions,
            test_profiles=test_profiles,
            test_container_image=test_container_image,
            test_timeout_seconds=test_timeout_seconds,
            docker_prefix=docker_prefix,
        )
        observation = {"name": next["name"], "result": result}
        if next["name"] == "read_file" and result["status"] == "ok":
            args = next["arguments"]
            observation["arguments"] = args
            result["content"], result["line_range"] = line_read_excerpt(
                result["content"], args.get("start_line", 1), args.get("end_line"),
            )
        observations.append(observation)
        if is_patch and result["status"] == "ok":
            refresh_patch_versions(workspace, result["content"], versions)
    return {"stop_reason": "step_limit", "observations": observations}
