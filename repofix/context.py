import ast
import hashlib
import re
from collections import deque
from pathlib import PurePosixPath

from repofix.budget import remaining_timeout
from repofix.tools import read_file


MAX_CONTEXT_CHARS = 12000
MAX_SOURCE_BYTES = 256 * 1024
MAX_EXCERPT_LINES = 32
MAX_INDEX_CHARS = 2000
MAX_INDEX_DEFINITIONS = 12
MAX_LINKED_EXCERPTS = 16
MAX_REFERENCE_DEPTH = 2
MIN_LONG_DOCSTRING_LINES = 17
MAX_PUBLIC_BODY_LINES = 24
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]+")
TRACEBACK_FRAME = re.compile(r'File "/workspace/([^"\n]+)", line (\d+)')
STOP_WORDS = {"and", "false", "for", "from", "none", "should", "that", "the", "this", "true", "with"}
DEFINITIONS = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def build_hinted_context(workspace, task):
    hints = task.context_hints
    if task.context_symbol:
        hints = ((task.allowed_paths[0], task.context_symbol),)

    excerpts, references = [], []
    remaining = MAX_CONTEXT_CHARS
    parsed = {}
    for path, symbol in hints:
        if path not in parsed:
            text = (workspace / path).read_text(encoding="utf-8")
            parsed[path] = text.splitlines(keepends=True), ast.parse(text).body
        lines, body = parsed[path]
        for part in symbol.split("."):
            node = next((item for item in body if isinstance(item, DEFINITIONS) and item.name == part), None)
            if node is None:
                raise ValueError(f"Missing context symbol {symbol!r} in {path}")
            body = node.body
        header = f"\nExact source for {symbol} in {path} starting at line {node.lineno}:\n"
        selected = "".join(lines[node.lineno - 1:node.end_lineno])[:max(0, remaining - len(header))]
        excerpts.append(header[:remaining] + selected)
        if selected:
            references.append({
                "path": path, "start_line": node.lineno, "end_line": node.lineno + len(selected.splitlines()) - 1,
                "reason": f"task symbol {symbol}", "content_sha256": hashlib.sha256(selected.encode("utf-8")).hexdigest(),
            })
        remaining -= len(excerpts[-1])
        if not remaining:
            break
    return "".join(excerpts), references


def keywords(text):
    tokens = {token.lower() for token in IDENTIFIER.findall(text)}
    tokens.update(part for token in tuple(tokens) for part in token.split("_") if len(part) >= 3)
    return tokens - STOP_WORDS


def read_source(workspace, path):
    try:
        return read_file(workspace, path, max_bytes=MAX_SOURCE_BYTES)
    except (OSError, ValueError):
        return ""


def parse_source(text):
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def visible_call_names(task, *, instance_methods=False):
    profile = getattr(task, "test_profile", None)
    argv = getattr(profile, "argv", ())
    if len(argv) != 4 or argv[:3] != ("python", "-B", "-c"):
        return set()
    tree = parse_source(argv[3])
    if tree is None:
        return set()
    roots = set()
    if instance_methods:
        for allowed in task.allowed_paths:
            parts = PurePosixPath(allowed).parts
            component = parts[1] if len(parts) > 1 and parts[0] == "src" else parts[0]
            roots.add(PurePosixPath(component).stem)
    modules = {alias.asname or alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
               for alias in node.names if not roots or alias.name.split(".")[0] in roots}
    imports = {alias.asname or alias.name: alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
               and (not roots or (node.module or "").split(".")[0] in roots) for alias in node.names}
    instances = {}
    if instance_methods:
        for statement in tree.body:
            if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                    and isinstance(statement.targets[0], ast.Name)):
                target, value = statement.targets[0].id, statement.value
                instances.pop(target, None)
                if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                    constructor = imports.get(value.func.id, "")
                    if constructor[:1].isupper():
                        instances[target] = constructor
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if isinstance(callee, ast.Name) and callee.id in imports:
            names.add(imports[callee.id].lower())
        elif isinstance(callee, ast.Attribute):
            root = callee.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in modules:
                names.add(callee.attr.lower())
            elif isinstance(callee.value, ast.Name) and callee.value.id in instances:
                names.add(f"{instances[callee.value.id]}.{callee.attr}".lower())
    return names


def qualified_definitions(tree, owner=""):
    for node in ast.iter_child_nodes(tree):
        qualified = owner
        if isinstance(node, DEFINITIONS):
            qualified = f"{owner}.{node.name}" if owner else node.name
            yield qualified, node
        yield from qualified_definitions(node, qualified)


def target_binds_name(target, symbol):
    if isinstance(target, ast.Name):
        return target.id == symbol
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(target_binds_name(item, symbol) for item in target.elts)
    if isinstance(target, ast.Starred):
        return target_binds_name(target.value, symbol)
    return False


def module_assignments(tree, symbol):
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, DEFINITIONS):
            continue
        if isinstance(node, ast.Assign):
            if any(target_binds_name(target, symbol) for target in node.targets):
                yield node
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and target_binds_name(node.target, symbol):
                yield node
        elif isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from module_assignments(node, symbol)


def matching_symbols(tree, symbol):
    for name, node in qualified_definitions(tree):
        if name == symbol or name.endswith(f".{symbol}"):
            yield name, node, None
    if "." not in symbol:
        for node in module_assignments(tree, symbol):
            yield symbol, node, "module_assignment"


def inherited_method(tree, symbol):
    owner, _, method = symbol.rpartition(".")
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    current = classes.get(owner)
    while current is not None:
        if any(module_assignments(current, method)):
            return None
        for node in current.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method:
                return (f"{current.name}.{method}", node, "inherited_method") if current.name != owner else None
        if len(current.bases) != 1 or not isinstance(current.bases[0], ast.Name):
            return None
        parent = classes.get(current.bases[0].id)
        if parent is None or parent.lineno >= current.lineno:
            return None
        current = parent
    return None


def symbol_location(path, name, node, kind):
    location = {"path": path, "symbol": name, "start_line": node.lineno, "end_line": node.end_lineno}
    if kind is not None:
        location["kind"] = kind
    return location


def find_definitions(workspace, paths, symbol, *, deadline=None):
    matches = []
    inherited = []
    for path in paths:
        remaining_timeout(deadline)
        tree = parse_source(read_source(workspace, path))
        if tree is None:
            continue
        for name, node, kind in matching_symbols(tree, symbol):
            if len(matches) == MAX_INDEX_DEFINITIONS:
                return {"matches": matches, "truncated": True}
            matches.append(symbol_location(path, name, node, kind))
        if not matches and "." in symbol and len(inherited) <= MAX_INDEX_DEFINITIONS:
            parent = inherited_method(tree, symbol)
            if parent is not None:
                inherited.append(symbol_location(path, *parent))
    if matches:
        return {"matches": matches, "truncated": False}
    return {"matches": inherited[:MAX_INDEX_DEFINITIONS], "truncated": len(inherited) > MAX_INDEX_DEFINITIONS}


def related_module_paths(tree, path):
    parent = PurePosixPath(path).parent
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = (alias.name for alias in node.names)
            roots = (PurePosixPath(), PurePosixPath("src"))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = parent
                for _ in range(node.level - 1):
                    base = base.parent
                roots = (base,)
            else:
                roots = (PurePosixPath(), PurePosixPath("src"))
            module = node.module or ""
            modules = [".".join(filter(None, (module, alias.name))) for alias in node.names]
            if module:
                modules.insert(0, module)
        else:
            continue
        for module in modules:
            if not module or module.endswith("*"):
                continue
            for root in roots:
                location = root.joinpath(*module.split("."))
                yield location.with_suffix(".py").as_posix()
                yield (location / "__init__.py").as_posix()


def visible_export_paths(workspace, paths, calls):
    initializers = set()
    for path in paths:
        parts = PurePosixPath(path).parts
        package_depth = 2 if parts[0] == "src" else 1
        if len(parts) > package_depth:
            initializers.add(PurePosixPath(*parts[:package_depth], "__init__.py").as_posix())
    for path in sorted(initializers):
        tree = parse_source(read_source(workspace, path))
        for node in tree.body if tree is not None else ():
            if isinstance(node, ast.ImportFrom) and any((alias.asname or alias.name).lower() in calls for alias in node.names):
                target = next((candidate for candidate in related_module_paths(node, path)
                               if (workspace / candidate).is_file()), None)
                if target:
                    yield target


def source_imports(nodes, path, files):
    names = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            target = next((candidate for candidate in related_module_paths(node, path) if candidate in files), None)
            if target:
                names.update({alias.asname or alias.name: (target, alias.name) for alias in node.names})
    return names


def annotated_receivers(node, path, bindings, definitions):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return {}
    parameters = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    assigned = {item.id for item in ast.walk(node)
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}
    receivers = {}
    for parameter in parameters:
        annotation = parameter.annotation
        if parameter.arg in assigned:
            continue
        if isinstance(annotation, ast.Name):
            name = annotation.id
        elif isinstance(annotation, ast.Constant) and isinstance(annotation.value, str) and annotation.value.isidentifier():
            name = annotation.value
        else:
            continue
        target_path, class_name = bindings.get(name, (path, name))
        if isinstance(definitions[target_path].get(class_name), ast.ClassDef):
            receivers[parameter.arg] = (target_path, class_name)
    return receivers


def local_calls(node):
    scope = list(reversed(node.body))
    while scope:
        current = scope.pop()
        if isinstance(current, ast.Call):
            yield current
        if not isinstance(current, (*DEFINITIONS, ast.Lambda)):
            scope.extend(reversed(list(ast.iter_child_nodes(current))))


def linked_source_windows(node, origin):
    start = node.lineno - 1
    if (origin == "visible call" or origin.startswith("via annotated receiver ")) and isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef)
    ) and len(node.body) > 1:
        doc = node.body[0]
        if ast.get_docstring(node, clean=False) is not None and doc.end_lineno - doc.lineno + 1 >= MIN_LONG_DOCSTRING_LINES:
            if start < doc.lineno - 1:
                yield start, doc.lineno - 1, ""
            body = min(doc.end_lineno, node.body[1].lineno - 1)
            yield body, min(node.end_lineno, body + MAX_PUBLIC_BODY_LINES), ", executable body"
            return
    yield start, min(node.end_lineno, start + MAX_EXCERPT_LINES), ""


def linked_excerpts(sources, anchors, calls, exports):
    files = {path: (text.splitlines(keepends=True), tree) for path, text, tree, _ in sources if tree is not None}
    definitions = {path: dict(qualified_definitions(tree)) for path, (_, tree) in files.items()}
    allowed = {path for path, _ in anchors}
    imports = {path: source_imports(tree.body, path, files) for path, (_, tree) in files.items()}

    def lookup(path, name):
        node = definitions[path].get(name)
        if node is None and "." not in name:
            node = next(module_assignments(files[path][1], name), None)
        return node

    public = [(path, name) for path, items in definitions.items() if path in allowed or path in exports
              for name, node in items.items()
              if not isinstance(node, ast.ClassDef) and name.lower() in calls]
    queue = deque((path, name, 0, "visible call") for path, name in public)
    queue.extend((path, reason.removeprefix("symbol "), 0, "initial definition") for path, reason in anchors
                 if path in files and reason.startswith("symbol "))
    visited = set()
    excerpts = []
    included_definitions = 0
    while queue and included_definitions < MAX_LINKED_EXCERPTS:
        path, name, depth, origin = queue.popleft()
        if (path, name) in visited:
            continue
        visited.add((path, name))
        node = lookup(path, name)
        if node is None:
            continue
        if origin != "initial definition":
            included_definitions += 1
            for start, end, detail in linked_source_windows(node, origin):
                excerpts.append((path, start, end, f"symbol {name}; {origin}{detail}", files[path][0]))
        if depth == MAX_REFERENCE_DEPTH or isinstance(node, ast.ClassDef):
            continue
        owner, _, _ = name.rpartition(".")
        body = list(ast.walk(node))
        bindings = {**imports[path], **source_imports(body, path, files)}
        receivers = annotated_receivers(node, path, imports[path], definitions)
        typed_edges = []
        for call in local_calls(node) if receivers else ():
            callee = call.func
            if not isinstance(callee, ast.Attribute) or not isinstance(callee.value, ast.Name):
                continue
            if callee.value.id not in receivers:
                continue
            target_path, class_name = receivers[callee.value.id]
            target_name = f"{class_name}.{callee.attr}"
            if target_path in allowed and target_path != path and target_name in definitions[target_path]:
                origin_text = f"via annotated receiver {callee.value.id}: {class_name} in {path}:{call.lineno}"
                typed_edges.append((target_path, target_name, depth + 1, origin_text))
        queue.extendleft(reversed(typed_edges))
        for call in body:
            if not isinstance(call, ast.Call):
                continue
            callee = call.func
            if isinstance(callee, ast.Name):
                keys = bindings.get(callee.id, (path, callee.id))
            elif (owner and isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
                  and callee.value.id in {"self", "cls"}):
                keys = (path, f"{owner}.{callee.attr}")
            else:
                continue
            if keys[0] in allowed:
                constructor = keys[1] + ".__init__"
                if isinstance(definitions[keys[0]].get(keys[1]), ast.ClassDef) and constructor in definitions[keys[0]]:
                    keys = (keys[0], constructor)
                dependency = (*keys, depth + 1, f"called by {name} at {path}:{call.lineno}")
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    queue.appendleft(dependency)
                else:
                    queue.append(dependency)
        if owner:
            for candidate, caller in definitions[path].items():
                if candidate.rpartition(".")[0] != owner or candidate == name:
                    continue
                for call in ast.walk(caller):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and isinstance(call.func.value, ast.Name) and call.func.value.id in {"self", "cls"}
                            and call.func.attr == node.name):
                        queue.append((path, candidate, depth + 1, f"calls {name} at {path}:{call.lineno}"))
                        break
    return excerpts


def excerpt_bounds(lines, issue_terms, diagnostic_terms, tree, *, frame_line=None, call_names=()):
    def score(words):
        return 8 * len(words & issue_terms) + min(len(words & diagnostic_terms), 3)

    matches = [score(keywords(line)) for line in lines]
    if frame_line is not None and 1 <= frame_line <= len(lines):
        best_line = frame_line - 1
    else:
        frame_line = None
        best_line = max(range(len(lines)), key=matches.__getitem__)
    start, end = max(best_line - 6, 0), min(best_line + 25, len(lines))
    line_score = matches[best_line]
    if tree is None:
        return start, end, line_score, "keyword"

    qualified = {node: name for name, node in qualified_definitions(tree)}
    definitions = list(qualified)
    named = [node for node in definitions if keywords(node.name) & issue_terms]
    public_calls = [node for node in definitions
                    if not isinstance(node, ast.ClassDef) and node.name.lower() in call_names]
    enclosing = [node for node in definitions if node.lineno <= best_line + 1 <= node.end_lineno]
    options = (enclosing if frame_line else ()) or named or public_calls or enclosing
    if not options:
        return start, end, line_score, "keyword"
    if frame_line and enclosing:
        node = min(enclosing, key=lambda item: item.end_lineno - item.lineno)
    else:
        def rank(item):
            owner_terms = set(qualified[item].lower().split(".")[:-1])
            local_score = (0 if isinstance(item, ast.ClassDef)
                           else max(matches[item.lineno - 1:item.end_lineno], default=0))
            return (item.name.lower() in call_names, bool(owner_terms & call_names), score(keywords(item.name)) + local_score,
                    item.lineno <= best_line + 1 <= item.end_lineno, item.lineno - item.end_lineno, -item.lineno)

        node = max(options, key=rank)
    low, high = node.lineno - 1, node.end_lineno
    if not low <= best_line < high:
        best_line = max(range(low, high), key=matches.__getitem__)
    start = low if high - low <= MAX_EXCERPT_LINES else max(low, min(best_line - 8, high - MAX_EXCERPT_LINES))
    return start, min(start + MAX_EXCERPT_LINES, high), line_score + bool(named), f"symbol {qualified[node]}"


def definition_index(sources, issue_terms, diagnostic_terms, max_chars):
    files = [(path, tree) for path, _, tree, importer in sources if tree is not None and not importer]
    heading = "\nDefinition locations in allowed files (inclusive line ranges):\n"
    if not files or max_chars <= len(heading):
        return ""
    file_budget = (max_chars - len(heading)) // len(files)

    def rank(node):
        terms = keywords(node.name)
        return -len(terms & issue_terms), -len(terms & diagnostic_terms), node.lineno

    sections = []
    for path, tree in files:
        header = f"{path}:\n"
        if len(header) >= file_budget:
            continue
        entries = sorted((node for node in ast.walk(tree) if isinstance(node, DEFINITIONS)), key=rank)
        fragments = [header]
        remaining = file_budget - len(header)
        for node in entries[:MAX_INDEX_DEFINITIONS]:
            line = f"  {node.name} {node.lineno}-{node.end_lineno}\n"
            if len(line) <= remaining:
                fragments.append(line)
                remaining -= len(line)
        if len(fragments) > 1:
            sections.append("".join(fragments))
    return heading + "".join(sections) if sections else ""


def build_context(workspace, task, baseline, *, structured=False, max_chars=MAX_CONTEXT_CHARS,
                  source_index=False, dependency_context=False):
    issue_terms = keywords(task.issue)
    diagnostic_terms = keywords(baseline.get("stderr", "")[-2000:]) - issue_terms
    traceback_lines = {path: int(line) for path, line in TRACEBACK_FRAME.findall(baseline.get("stderr", ""))}
    call_names = visible_call_names(task) if structured else set()
    public_calls = visible_call_names(task, instance_methods=True) if dependency_context else set()
    exports = set(visible_export_paths(workspace, task.allowed_paths, public_calls)) if dependency_context else set()
    sources = []
    seen = set(task.allowed_paths)
    related = {path: "public API export" for path in sorted(exports - seen)}
    for path in task.allowed_paths:
        text = read_source(workspace, path)
        if not text:
            continue
        tree = parse_source(text) if structured else None
        sources.append((path, text, tree, ""))
        if tree is not None:
            for candidate in related_module_paths(tree, path):
                if candidate not in seen and (workspace / candidate).is_file():
                    related.setdefault(candidate, path)

    for path, importer in list(related.items())[:8]:
        text = read_source(workspace, path)
        if text:
            sources.append((path, text, parse_source(text), importer))

    ranked = []
    for path, text, tree, importer in sources:
        lines = text.splitlines(keepends=True)
        start, end, score, reason = excerpt_bounds(lines, issue_terms, diagnostic_terms, tree,
                                                   frame_line=traceback_lines.get(path) if structured else None,
                                                   call_names=call_names)
        reason = f"import from {importer}; {reason}" if importer else reason
        ranked.append((bool(importer), -score, path, start, end, reason, lines))

    index = definition_index(sources, issue_terms, diagnostic_terms, min(MAX_INDEX_CHARS, max_chars // 5)) \
        if source_index else ""
    parts, references = [index] if index else [], []
    remaining = max_chars - len(index)
    ordered = sorted(ranked)
    excerpts = [(path, start, end, reason, lines) for _, _, path, start, end, reason, lines in ordered]
    if dependency_context:
        primary = [(path, start, end, reason, lines) for imported, _, path, start, end, reason, lines in ordered
                   if not imported]
        linked = linked_excerpts(sources, [(path, reason) for path, _, _, reason, _ in primary], public_calls, exports)
        excerpts = [*primary, *linked]
    for path, start, end, reason, lines in excerpts:
        if dependency_context and any(ref["path"] == path and ref["start_line"] <= start + 1 and end <= ref["end_line"]
                                      for ref in references):
            continue
        header = f"\n{path}, starting at line {start + 1} ({reason}):\n"
        allowance = min(remaining - len(header), 1800)
        if allowance <= 0:
            continue
        selected = "".join(lines[start:end])
        if len(selected) > allowance:
            prefix = selected[:allowance]
            newline = prefix.rfind("\n")
            selected = prefix[:newline + 1] if newline >= 0 else prefix
        remaining -= len(header) + len(selected)
        references.append({
            "path": path, "start_line": start + 1, "end_line": start + len(selected.splitlines()),
            "reason": reason, "content_sha256": hashlib.sha256(selected.encode("utf-8")).hexdigest(),
        })
        parts.append(header + selected)
    return "".join(parts), references
