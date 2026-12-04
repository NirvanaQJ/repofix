from pathlib import Path
import ast, hashlib, os, subprocess, uuid
from codecs import getincrementaldecoder
from selectors import DefaultSelector, EVENT_READ
from stat import S_ISREG
from tempfile import TemporaryDirectory
from time import monotonic

from repofix.budget import remaining_timeout
from repofix.cancellation import cancellation_window


MAX_READ_LINES = 100
MAX_READ_SCAN_BYTES = 1024 * 1024
MAX_EDIT_SOURCE_BYTES = 256 * 1024
TEST_OUTPUT_BYTES = 64 * 1024
TEST_OUTPUT_TRUNCATED = b"\n[RepoFix output truncated]\n"


class ReadFileError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _resolve_workspace_path(workspace: Path, relative_path: str) -> Path:
    path = Path(relative_path)
    if path.is_absolute():
        raise ValueError("不要使用绝对路径")

    workspace_real = workspace.resolve()
    target = (workspace_real / path).resolve()
    if not target.is_relative_to(workspace_real):
        raise ValueError("路径超出工作区")
    return target

def read_file(
    workspace: Path,
    relative_path: str,
    max_bytes: int = 65536,
) -> str:
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须大于 0")
    target = _resolve_workspace_path(workspace, relative_path)
    with target.open("rb") as f:
        content = f.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ReadFileError("file_too_large", "文件过大，请用 start_line 和 end_line 分段读取")

    return content.decode("utf-8")


def read_file_lines(
    workspace: Path, relative_path: str, max_bytes: int, *, start_line: int, end_line: int, deadline=None,
) -> str:
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须大于 0")
    if (type(start_line) is not int or type(end_line) is not int
            or not 1 <= start_line <= end_line < start_line + MAX_READ_LINES):
        raise ReadFileError("invalid_line_range", f"start_line 和 end_line 必须是正整数，区间最多 {MAX_READ_LINES} 行")

    target = _resolve_workspace_path(workspace, relative_path)
    if not S_ISREG(target.stat().st_mode):
        raise OSError("按行读取需要普通文件")
    data = bytearray()
    scanned = 0
    with target.open("rb") as source:
        for line_number in range(1, end_line + 1):
            remaining_timeout(deadline)
            if line_number < start_line:
                remaining = MAX_READ_SCAN_BYTES - scanned
                line = source.readline(remaining + 1)
                if len(line) > remaining:
                    raise ReadFileError("scan_limit", "起始行之前的文件内容超过扫描上限，请使用更早的行号")
                scanned += len(line)
            else:
                remaining = max_bytes - len(data)
                line = source.readline(remaining + 1)
                if len(line) > remaining:
                    raise ReadFileError("range_too_large", "行区间超过读取字节上限，请缩小行区间")
                data.extend(line)
            if not line:
                break
    if not data:
        raise ReadFileError("line_out_of_range", "start_line 已超过文件末尾")
    return data.decode("utf-8")

def run_read_file(
    workspace: Path,
    relative_path: str,
    max_bytes: int = 65536,
) -> dict[str, str | None]:
    try:
        text = read_file(workspace, relative_path, max_bytes)
        
    except FileNotFoundError:
        return {"status": "error", "content": None, "error_code": "file_not_found"}
    except UnicodeDecodeError:
        return {"status": "error", "content": None, "error_code": "invalid_encoding"}
    except ValueError:
        return {"status": "error", "content": None, "error_code": "invalid_request"}
    except OSError:
        return {"status": "error", "content": None, "error_code": "io_error"} 
    else:  
        return {"status": "ok", "content": text, "error_code": None}


def list_symbols(
    workspace: Path,
    relative_path: str,
    max_bytes: int = 65536,
) -> list[dict]:
    text = read_file(workspace, relative_path, max_bytes)
    tree = ast.parse(text)
    symbols = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef)):
            symbols.append({"name": node.name, "kind": "function", "line": node.lineno})
        elif isinstance(node, (ast.ClassDef)):
            symbols.append({"name": node.name, "kind": "class", "line": node.lineno})
        elif isinstance(node, (ast.AsyncFunctionDef)):
            symbols.append({"name": node.name, "kind": "async_function", "line": node.lineno})
    return symbols

def search_code(
    workspace: Path,
    relative_path: str,
    query: str,
    max_bytes: int = 65536,
) -> list[dict]:
    if type(query) is not str:
        raise ValueError
    if not query:
        raise ValueError
    text = read_file(workspace, relative_path, max_bytes)
    matches = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if query in line:
           matches.append({"line": line_no, "text": line})
    return matches

def read_file_at_version(
    workspace: Path,
    relative_path: str,
    expected_sha256: str,
    max_bytes: int = 65536,
) -> str:
    text = read_file(workspace, relative_path, max_bytes)
    data = text.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("文件版本不匹配")
    return text

def validate_patch_targets(
    target_paths: list[str],
    allowed_paths: list[str],
) -> None:
    for tmp in target_paths:
        if tmp not in allowed_paths:
            raise ValueError(f"补丁修改了未授权路径：{tmp}")

    return    


def parse_patch_numstat(output: bytes) -> list[str]:
    output=output.split(b"\x00")
    result=[]
    for tmp in output:
        if not tmp:
            continue
        _, _, path_bytes = tmp.split(b"\t", 2)
        data=path_bytes.decode("utf-8")
        result.append(data)
    return result
def unquote_git_path(path: bytes) -> bytes:
    if not path.startswith(b'"'):
        return path
    if len(path) < 2 or not path.endswith(b'"'):
        raise ValueError("Git 路径缺少结束引号")

    escapes = {
        b"a": b"\a",
        b"b": b"\b",
        b"t": b"\t",
        b"n": b"\n",
        b"v": b"\v",
        b"f": b"\f",
        b"r": b"\r",
        b'"': b'"',
        b"\\": b"\\",
    }
    payload = path[1:-1]
    decoded = bytearray()
    index = 0

    while index < len(payload):
        current = payload[index]
        if current == ord('"'):
            raise ValueError("Git 路径包含未转义的引号")
        if current != ord("\\"):
            decoded.append(current)
            index += 1
            continue

        marker = payload[index + 1:index + 2]
        if marker in escapes:
            decoded.extend(escapes[marker])
            index += 2
            continue

        digits = payload[index + 1:index + 4]
        if (
            len(digits) != 3
            or digits[0] not in b"0123"
            or any(digit not in b"01234567" for digit in digits[1:])
        ):
            raise ValueError("Git 路径包含无效转义")

        decoded.append(int(digits, 8))
        index += 4

    return bytes(decoded)


def extract_rename_paths(lines: list[bytes]) -> list[bytes]:
    prefixes = (b"rename from ", b"rename to ")
    paths = []
    for prefix in prefixes:
        for line in lines:
            if line.startswith(prefix):
                paths.append(unquote_git_path(line[len(prefix):]))
    return paths


def check_patch_scope(
    workspace: Path,
    patch: bytes,
    allowed_paths: list[str],
    *, deadline=None,
) -> list[str]:
    result = subprocess.run(
    ["git", "apply", "--numstat", "-z", "-"],
    cwd=workspace,
    input=patch,
    capture_output=True,
    check=True,
    timeout=remaining_timeout(deadline),
    )
    patch_list=parse_patch_numstat(result.stdout)
    for path_bytes in extract_rename_paths(patch.split(b"\n")):
        path = path_bytes.decode("utf-8")
        if path not in patch_list:
            patch_list.append(path)

    validate_patch_targets(patch_list, allowed_paths)
    return patch_list


def _verify_patch_source_version(workspace: Path, path: str, expected_sha256: str) -> None:
    target = _resolve_workspace_path(workspace, path)
    digest = hashlib.sha256()
    decoder = getincrementaldecoder("utf-8")()
    with target.open("rb") as source:
        for block in iter(lambda: source.read(65536), b""):
            decoder.decode(block)
            digest.update(block)
        decoder.decode(b"", final=True)
    if digest.hexdigest() != expected_sha256:
        raise ValueError("文件版本不匹配")


class EditMatchError(ValueError):
    def __init__(self, message, *, path, index, reason, candidate_lines, start_line=None):
        super().__init__(message)
        self.details = {"path": path, "edit_index": index, "reason": reason, "candidate_lines": candidate_lines}
        if start_line is not None:
            self.details["start_line"] = start_line


def _edit_matches(source, old):
    matches = []
    offset = source.find(old)
    while offset >= 0 and len(matches) < 8:
        matches.append(offset)
        offset = source.find(old, offset + 1)
    return matches


def _edit_offset(source, path, index, old, start_line, *, original):
    if start_line is not None:
        offset = 0
        for _ in range(start_line - 1):
            newline = source.find("\n", offset)
            if newline == -1:
                break
            offset = newline + 1
        else:
            if source.startswith(old, offset):
                return offset

    matches = _edit_matches(source, old)
    if start_line is None and len(matches) == 1:
        return matches[0]

    if start_line is None and matches:
        message = f"old text must match exactly once in {path}; it occurs more than once."
        reason = "ambiguous_old_text"
    elif start_line is None:
        message = f"old text does not match the source in {path}."
        if source is not original:
            message += " Preceding edits in this batch changed the source used for matching."
        reason = "old_text_not_found"
    else:
        message = f"old text does not match from the start of line {start_line} in {path}."
        reason = "line_anchor_mismatch"
    # The model re-reads the worktree after a rejection. Report its line numbers.
    original_matches = matches if original is source else _edit_matches(original, old)
    candidates = list(dict.fromkeys(original.count("\n", 0, offset) + 1 for offset in original_matches))
    if not candidates:
        first_line = old.split("\n", 1)[0].strip()
        if first_line:
            for number, line in enumerate(original.split("\n"), 1):
                if line.strip() == first_line:
                    candidates.append(number)
                    if len(candidates) == 8:
                        break
    if candidates:
        message += f" Re-read candidate lines {', '.join(map(str, candidates))} and copy the exact original text."
    else:
        message += " Re-read the target region and copy its exact original text and indentation."
    if reason == "ambiguous_old_text":
        message += " Include unique surrounding text or set start_line and include the line's indentation."
    raise EditMatchError(message, path=path, index=index, reason=reason,
                         candidate_lines=candidates, start_line=start_line)


def build_edit_patch(workspace, edits, allowed_paths, expected_versions, *, deadline=None) -> bytes:
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a nonempty list")

    originals = {}
    edits_by_path = {}
    for index, edit in enumerate(edits, 1):
        remaining_timeout(deadline)
        if not isinstance(edit, dict) or set(edit) - {"start_line"} != {"path", "old", "new"}:
            raise ValueError("each edit must contain path, old, and new, with optional start_line")
        path, old, new = edit["path"], edit["old"], edit["new"]
        if not all(isinstance(value, str) and "\0" not in value for value in (path, old, new)) or not old:
            raise ValueError("each edit requires strings and nonempty old text")
        start_line = edit.get("start_line")
        if "start_line" in edit and (type(start_line) is not int or start_line < 1):
            raise ValueError("start_line must be a positive integer")
        relative = Path(path)
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise ValueError("edit paths must be relative to the workspace")
        validate_patch_targets([path], allowed_paths)
        if path not in expected_versions:
            raise ValueError("missing trusted source version")
        if path not in originals:
            originals[path] = read_file_at_version(workspace, path, expected_versions[path], max_bytes=MAX_EDIT_SOURCE_BYTES)
        edits_by_path.setdefault(path, []).append((index, old, new, start_line))

    replacements = {}
    for path, original in originals.items():
        pending = edits_by_path[path]
        anchored = any(start_line is not None for _, _, _, start_line in pending)
        updated = original
        spans = []
        for index, old, new, start_line in pending:
            remaining_timeout(deadline)
            start = _edit_offset(original if anchored else updated, path, index, old, start_line, original=original)
            if anchored:
                spans.append((start, start + len(old), new))
            else:
                updated = updated[:start] + new + updated[start + len(old):]
        if anchored:
            spans.sort(key=lambda span: span[0])
            if any(previous[1] > current[0] for previous, current in zip(spans, spans[1:])):
                raise ValueError(f"anchored edits overlap in {path}; submit one replacement for that region")
            for start, end, new in reversed(spans):
                updated = updated[:start] + new + updated[end:]
        replacements[path] = updated

    with TemporaryDirectory(prefix="repofix-edits-", dir="/tmp") as directory:
        root = Path(directory)
        for path, original in originals.items():
            mode = _resolve_workspace_path(workspace, path).stat().st_mode & 0o777
            for side, content in (("a", original), ("b", replacements[path])):
                file = root / side / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(content.encode("utf-8"))
                file.chmod(mode)
        result = subprocess.run(
            ["git", "diff", "--no-index", "--no-prefix", "--no-ext-diff", "--no-textconv",
             "--no-renames", "--binary", "--", "a", "b"],
            cwd=root, capture_output=True, check=False, timeout=remaining_timeout(deadline),
        )
    if result.returncode != 1 or not result.stdout:
        raise ValueError("edits must produce a nonempty Git diff")
    return result.stdout


def apply_patch(
    workspace: Path,
    patch: bytes,
    allowed_paths: list[str],
    expected_versions: dict[str, str],
    *, deadline=None,
) -> list[str]:
    documents = check_patch_scope(workspace, patch, allowed_paths, deadline=deadline)
    for i in documents:
        if i not in expected_versions:
            raise ValueError
        _verify_patch_source_version(workspace, i, expected_versions[i])

    subprocess.run(
    ["git", "apply", "-"],
    cwd=workspace,
    input=patch,
    capture_output=True,
    check=True,
    timeout=remaining_timeout(deadline),
    )
    return documents


def refresh_patch_versions(workspace: Path, paths: list[str], expected_versions: dict[str, str]) -> None:
    for path in paths:
        target = workspace / path
        if target.is_file() and target.resolve() == target:
            with target.open("rb") as source:
                expected_versions[path] = hashlib.file_digest(source, "sha256").hexdigest()
        else:
            expected_versions.pop(path, None)


def inspect_diff(workspace: Path, *, timeout_seconds=None) -> str:
    result = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD", "--"],
        cwd=workspace,
        capture_output=True,
        check=True,
        timeout=timeout_seconds,
        )
    return result.stdout.decode("utf-8")

def build_test_container_argv(
    workspace: Path,
    image: str,
    argv: list[str],
    *,
    container_name: str | None = None,
    create_only: bool = False,
) -> list[str]:
    name_args = ["--name", container_name] if container_name is not None else []
    return [
        "docker", "create" if create_only else "run", *name_args,
        "--network", "none",
        "--user", "65534:65534",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        *([] if create_only else ["--rm"]),
        "--pull", "never",
        "--log-driver", "local",
        "--log-opt", "max-size=1m",
        "--log-opt", "max-file=1",
        "--log-opt", "compress=false",
        "--cpus", "1",
        "--memory", "2g",
        "--memory-swap", "2g",
        "--pids-limit", "64",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
        "--mount", f"type=bind,src={workspace},dst=/workspace,readonly",
        "--workdir", "/workspace",
        image, *argv,
    ]

class TestContainerCleanupError(RuntimeError):
    pass


class TestContainerTimeout(subprocess.TimeoutExpired):
    def __init__(self, original: subprocess.TimeoutExpired, container_name: str, timeout_seconds: float):
        super().__init__(original.cmd, timeout_seconds, output=original.output, stderr=original.stderr)
        self.container_name = container_name


class _TestOutput:
    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.truncated = False

    def append(self, chunk):
        head_space = TEST_OUTPUT_BYTES // 2 - len(self.head)
        self.head.extend(chunk[:head_space])
        self.tail.extend(chunk[head_space:])
        tail_size = TEST_OUTPUT_BYTES - len(self.head)
        if len(self.tail) > tail_size:
            self.truncated = True
            del self.tail[:len(self.tail) - tail_size]

    def bytes(self):
        if not self.truncated:
            return bytes(self.head + self.tail)
        return bytes(self.head + TEST_OUTPUT_TRUNCATED + self.tail[len(TEST_OUTPUT_TRUNCATED):])


def _capture_test_command(argv, *, cwd, timeout):
    deadline = monotonic() + timeout
    stdout, stderr = _TestOutput(), _TestOutput()
    with subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, process_group=0) as process:
        try:
            with DefaultSelector() as streams:
                streams.register(process.stdout, EVENT_READ, stdout)
                streams.register(process.stderr, EVENT_READ, stderr)
                while streams.get_map():
                    remaining = deadline - monotonic()
                    ready = streams.select(remaining) if remaining > 0 else []
                    if not ready:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    for key, _ in ready:
                        chunk = os.read(key.fd, TEST_OUTPUT_BYTES)
                        if chunk:
                            key.data.append(chunk)
                        else:
                            streams.unregister(key.fileobj)
            returncode = process.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            raise subprocess.TimeoutExpired(argv, timeout, output=stdout.bytes(), stderr=stderr.bytes()) from None
        except BaseException:
            process.kill()
            raise
    return subprocess.CompletedProcess(argv, returncode, stdout.bytes().decode("utf-8", errors="replace"),
                                       stderr.bytes().decode("utf-8", errors="replace"))


def _run_container_test(workspace, image, argv, docker_prefix, timeout_seconds):
    name = f"repofix-test-{uuid.uuid4().hex}"
    create = [*docker_prefix, *build_test_container_argv(workspace, image, argv, container_name=name, create_only=True)]
    attach = [*docker_prefix, "docker", "start", "--attach", name]
    remove = [*docker_prefix, "docker", "rm", "--force", "--volumes", name]
    # Keep sudo's controlling terminal for its cached credentials while isolating Docker from Ctrl-C.
    options = {"cwd": workspace, "capture_output": True, "text": True, "process_group": 0}
    deadline = monotonic() + timeout_seconds

    def remove_container():
        try:
            subprocess.run(remove, **options, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            raise TestContainerCleanupError(name) from error

    cleaned = False
    with cancellation_window(deferred=True) as state:
        try:
            try:
                result = subprocess.run(create, **options, check=False, timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                # The daemon may have accepted the create before the client timed out.
                remove_container()
                cleaned = True
                raise
            if result.returncode != 0:
                return result
            try:
                with cancellation_window(deferred=False):
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(attach, timeout_seconds)
                    result = _capture_test_command(attach, cwd=workspace, timeout=remaining)
            finally:
                remove_container()
                cleaned = True
        except subprocess.TimeoutExpired as error:
            raise TestContainerTimeout(error, name, timeout_seconds) from error
        except TestContainerCleanupError as error:
            if state is not None and state.request is not None:
                state.request.container_name, state.request.cleanup_confirmed = name, False
                raise state.request from error
            raise
        finally:
            if cleaned and state is not None and state.request is not None:
                state.request.container_name, state.request.cleanup_confirmed = name, True
    return result


def run_test_profile(
    workspace: Path,
    profile_id: str,
    profiles: dict[str, list[str]],
    timeout_seconds: float = 30,
    *, container_image: str | None = None, docker_prefix: tuple[str, ...] = ()
) -> dict[str, int | str]:
    if profile_id not in profiles:
        raise ValueError(f"未知测试配置：{profile_id}")

    argv = profiles[profile_id]
    if container_image is not None:
        result = _run_container_test(workspace, container_image, argv, docker_prefix, timeout_seconds)
    else:
        result = subprocess.run(argv, cwd=workspace, capture_output=True, text=True, check=False, timeout=timeout_seconds)
    return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}

