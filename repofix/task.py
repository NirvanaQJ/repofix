import hashlib
import json
import re
import subprocess
import tarfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile

from repofix.budget import remaining_timeout


SHA256 = r"sha256:[0-9a-f]{64}"
COMMIT = r"[0-9a-f]{40}|[0-9a-f]{64}"


@dataclass(frozen=True)
class TestProfile:
    id: str
    argv: tuple[str, ...]
    timeout_seconds: float
    expected_exit_code: int
    expected_stderr: str | None


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    base_commit: str
    repo_snapshot_hash: str
    issue: str
    allowed_paths: tuple[str, ...]
    image: str
    test_profile: TestProfile
    context_symbol: str | None
    context_hints: tuple[tuple[str, str], ...] = ()


def require_text(data: dict, field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be a nonempty string")
    return value


def is_relative_path(value: object) -> bool:
    if not isinstance(value, str) or "\0" in value or "\\" in value:
        return False
    return not PurePosixPath(value).is_absolute() and all(
        part not in ("", ".", "..") for part in value.split("/")
    )


def load_test_profile(data: dict, root: Path) -> TestProfile:
    if data.get("cwd", "/workspace") != "/workspace" or data.get("env", {}) != {}:
        raise ValueError("test_profile uses /workspace and accepts no process environment overrides")

    if "python_script" in data:
        if "argv" in data or not is_relative_path(data["python_script"]):
            raise ValueError("test_profile.python_script must be relative and replace argv")
        script = (root / data["python_script"]).resolve()
        if not script.is_relative_to(root):
            raise ValueError("test_profile.python_script escapes the task directory")
        argv = ["python", "-B", "-c", script.read_text(encoding="utf-8")]
    else:
        argv = data.get("argv")
        if (not isinstance(argv, list) or not argv or not argv[0]
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)):
            raise ValueError("test_profile.argv must be an argument list with an executable")

    timeout = data.get("timeout_seconds", 30)
    if type(timeout) not in (int, float) or not 0 < timeout < float("inf"):
        raise ValueError("test_profile.timeout_seconds must be a finite positive number")
    expected_exit = data.get("expected_exit_code", 1)
    if type(expected_exit) is not int or not 1 <= expected_exit <= 255:
        raise ValueError("test_profile.expected_exit_code must be a nonzero process exit code")
    stderr = require_text(data, "expected_stderr") if "expected_stderr" in data else None
    return TestProfile(require_text(data, "id"), tuple(argv), timeout, expected_exit, stderr)


def load_context_hints(data: dict, allowed_paths: list[str]) -> tuple[tuple[str, str], ...]:
    hints = data.get("context_hints", [])
    if not isinstance(hints, list) or (hints and "context_symbol" in data):
        raise ValueError("context_hints must be a list and replace context_symbol")

    result = []
    for hint in hints:
        if not isinstance(hint, dict):
            raise ValueError("context_hints entries must be objects")
        path = require_text(hint, "path")
        symbol = require_text(hint, "symbol")
        if path not in allowed_paths or not all(part.isidentifier() for part in symbol.split(".")):
            raise ValueError("context_hints require an allowed path and a Python symbol")
        result.append((path, symbol))
    return tuple(dict.fromkeys(result))


def load_task(path: Path) -> TaskSpec:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("expected a task object with schema_version 1")
    base_commit = require_text(data, "base_commit")
    if not re.fullmatch(COMMIT, base_commit):
        raise ValueError("base_commit must be a full Git object ID")
    snapshot_hash = require_text(data, "repo_snapshot_hash")
    image_digest = require_text(data, "image_digest")
    if not re.fullmatch(SHA256, snapshot_hash) or not re.fullmatch(SHA256, image_digest):
        raise ValueError("repo_snapshot_hash and image_digest must be SHA-256 digests")
    image_repository = data.get("image_repository", "python")
    if not isinstance(image_repository, str) or not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*", image_repository):
        raise ValueError("image_repository must be a Docker repository name")

    allowed_paths = data.get("allowed_paths")
    if (not isinstance(allowed_paths, list) or not all(map(is_relative_path, allowed_paths))
            or len(set(allowed_paths)) != len(allowed_paths)):
        raise ValueError("allowed_paths must contain unique, relative source paths")
    profile = data.get("test_profile")
    if not isinstance(profile, dict):
        raise ValueError("test_profile must be an object")
    context_symbol = require_text(data, "context_symbol") if "context_symbol" in data else None
    if context_symbol is not None and (len(allowed_paths) != 1 or not context_symbol.isidentifier()):
        raise ValueError("context_symbol requires one allowed file and a Python identifier")
    return TaskSpec(
        require_text(data, "task_id"), base_commit, snapshot_hash, require_text(data, "issue"),
        tuple(allowed_paths), f"{image_repository}@{image_digest}",
        load_test_profile(profile, path.resolve().parent), context_symbol, load_context_hints(data, allowed_paths),
    )


@contextmanager
def archived_snapshot(repo: Path, base_commit: str, *, deadline=None):
    if not re.fullmatch(COMMIT, base_commit):
        raise ValueError("base_commit must be a full Git object ID")
    git = ["git", "-C", str(repo.resolve())]
    object_type = subprocess.check_output([*git, "cat-file", "-t", base_commit], stderr=subprocess.PIPE,
                                          timeout=remaining_timeout(deadline))
    if object_type.strip() != b"commit":
        raise ValueError("base_commit does not identify a commit")

    with TemporaryFile() as archive:
        subprocess.run(
            [*git, "archive", "--format=tar", base_commit], stdout=archive,
            stderr=subprocess.PIPE, check=True, timeout=remaining_timeout(deadline),
        )
        archive.seek(0)
        actual_hash = f"sha256:{hashlib.file_digest(archive, 'sha256').hexdigest()}"
        archive.seek(0)
        yield archive, actual_hash


@contextmanager
def extract_snapshot(archive, *, deadline=None):
    with TemporaryDirectory(prefix="repofix-baseline-", dir="/tmp") as directory:
        workspace = Path(directory)
        workspace.chmod(0o755)
        try:
            with tarfile.open(fileobj=archive) as tar:
                tar.extractall(workspace, filter="data")
        except tarfile.TarError as error:
            raise ValueError(f"Invalid Git snapshot archive: {error}") from error
        remaining_timeout(deadline)
        yield workspace


@contextmanager
def prepare_workspace(repo: Path, task: TaskSpec, *, deadline=None):
    with archived_snapshot(repo, task.base_commit, deadline=deadline) as (archive, actual_hash):
        if actual_hash != task.repo_snapshot_hash:
            raise ValueError(f"snapshot digest mismatch: got {actual_hash}")
        with extract_snapshot(archive, deadline=deadline) as workspace:
            yield workspace


def source_versions(workspace, allowed_paths):
    versions = {}
    for path in allowed_paths:
        source = workspace / path
        if source.resolve() != source or not source.is_file():
            raise ValueError(f"Expected a regular source file in the snapshot: {path}")
        with source.open("rb") as file:
            versions[path] = hashlib.file_digest(file, "sha256").hexdigest()
    return versions
