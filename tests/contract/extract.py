from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion, Version

from .facts import ContractFact


ENV_RE = re.compile(r"\bTRAIGENT_[A-Z0-9_]+\b")
FENCE_RE = re.compile(r"^```(?P<info>[A-Za-z0-9_.+# -]*)\s*$")
IMPORT_LINE_RE = re.compile(r"^\s*(from|import)\s+traigent[\w.]*")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
# An inline code span that looks like a runnable CLI invocation: `traigent <subcommand> ...`.
# Requires whitespace after `traigent` (so skill names like `traigent-dataset-curate` and
# module paths like `traigent.generation` never match) and a lowercase-hyphen subcommand
# token (so capitalized prose like `` `traigent SDK` `` and version strings like
# `` `traigent 0.0.1 does not provide ...` `` never match either).
INLINE_CLI_RE = re.compile(r"^traigent\s+[a-z][a-z0-9-]*(?:\s+\S.*)?$")
# A greppable prose-claim stamp: `<!-- contract: <kind> <target> in <module> [@ SDK <ver>] -->`.
# Lets a path / literal-string / raises claim made in plain prose (never a fenced code
# block) be decay-checked against the installed SDK's module source the same way an
# import or kwarg fact already is. See tests/README.md "Doc-claim stamps".
# Match openings independently so a missing terminator cannot consume a later HTML
# comment or a later valid stamp. `_extract_docstamp_facts` requires the closing `-->`
# on the same physical line and emits a malformed fact otherwise.
CONTRACT_OPEN_RE = re.compile(r"<!--\s*contract:")
STAMP_VERSION_RE = re.compile(r"\s+@\s+SDK\s+(?P<version>\S+)\s*$")
STAMP_PATH_RE = re.compile(r"^path\s+(?P<target>.+?)\s+in\s+(?P<module>traigent[\w.]*)$")
STAMP_LITERAL_RE = re.compile(
    r'^literal\s+(?P<quoted>"(?:\\.|[^"\\])*")\s+in\s+(?P<module>traigent[\w.]*)$'
)
STAMP_RAISES_RE = re.compile(
    r"^raises\s+(?P<target>[A-Za-z_][A-Za-z0-9_]*)\s+in\s+(?P<module>traigent[\w.]*)$"
)
# Same-paragraph signal that an inline `traigent <subcommand>` span is a MENTION of the
# command's absence/status, not an assertion that it is runnable today — e.g. "Do not reach for
# `traigent next-steps`: it was retired ..." or "Planned: a `traigent ci` command group will
# package these checks". Scoped to the enclosing paragraph (see _paragraph_text_by_line), not
# the whole file: a retirement note anywhere else in the document must not silently swallow an
# unrelated, still-real command mentioned elsewhere.
CLI_ABSENCE_RE = re.compile(
    r"\b(retired|removed|deprecated|planned|absent from|no longer|not yet"
    r"|does not exist|doesn't exist|not a (?:real|valid) command)\b",
    re.IGNORECASE,
)
URL_RE = re.compile(
    r"(?:(?P<method>GET|POST|PUT|PATCH|DELETE)\s+)?"
    r"(?P<url>"
    r"/api/v1beta/[^\s`\"\)]+"  # any v1beta route (explicit prefix required)
    r"|/api/v1/projects/[^\s`\"\)]+"  # any project-addressed v1 route (explicit prefix required)
    r"|/(?:api/v1/)?"
    r"(?:datasets|analytics|experiment-runs|experiment-groups|optimization-comparisons"
    r"|optimization/plan|sessions|hybrid|keys|best-configs|auth|guidance)"
    r"(?![\w-])"  # family must end here (no /authoring, /keyset, ...)
    r"[^\s`\"\)]*"
    r")"
)
# Named imports from the JS SDK: `import { a, b as c } from '@traigent/sdk[/sub]'`.
JS_IMPORT_RE = re.compile(
    r"import\s+(?:type\s+)?\{(?P<names>[^}]*)\}\s*from\s*"
    r"['\"](?P<module>@traigent/sdk(?:/[\w-]+)?)['\"]",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class CodeBlock:
    language: str
    attrs: frozenset[str]
    start_line: int
    lines: tuple[str, ...]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True, slots=True)
class RunnableSnippet:
    skill: str
    path: Path
    language: str
    start_line: int
    lines: tuple[str, ...]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def rel_path(self, repo_root: Path | None = None) -> str:
        if repo_root is not None:
            try:
                return self.path.resolve().relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                pass
        return self.path.as_posix()

    def identifier(self, repo_root: Path | None = None) -> str:
        return f"{self.rel_path(repo_root)}:{self.start_line}::runnable {self.language}"


def collect_from_repo(repo_root: Path) -> list[ContractFact]:
    facts: list[ContractFact] = []
    skills_root = repo_root / "skills"
    for skill_dir in sorted(path for path in skills_root.iterdir() if path.is_dir()):
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.is_file():
            continue
        files = [skill_file]
        references = skill_dir / "references"
        if references.is_dir():
            files.extend(sorted(references.glob("*.md")))
        for path in files:
            facts.extend(collect_file(skill_dir.name, path))
    return _dedupe(facts)


def collect_runnable_snippets(repo_root: Path) -> list[RunnableSnippet]:
    snippets: list[RunnableSnippet] = []
    skills_root = repo_root / "skills"
    for skill_dir in sorted(path for path in skills_root.iterdir() if path.is_dir()):
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.is_file():
            continue
        files = [skill_file]
        references = skill_dir / "references"
        if references.is_dir():
            files.extend(sorted(references.glob("*.md")))
        for path in files:
            snippets.extend(collect_runnable_file(skill_dir.name, path))
    return snippets


def collect_file(skill: str, path: Path) -> list[ContractFact]:
    return collect_markdown(skill, path, path.read_text(encoding="utf-8"))


def collect_runnable_file(skill: str, path: Path) -> list[RunnableSnippet]:
    return collect_runnable_markdown(skill, path, path.read_text(encoding="utf-8"))


def collect_runnable_markdown(
    skill: str, path: Path, text: str
) -> list[RunnableSnippet]:
    snippets: list[RunnableSnippet] = []
    for block in _iter_fenced_blocks(text.splitlines()):
        language = block.language.lower()
        if "runnable" not in block.attrs or language not in {"python", "py"}:
            continue
        if block.lines and block.lines[0].strip() == "# contract: skip":
            continue
        snippets.append(
            RunnableSnippet(
                skill=skill,
                path=path,
                language=language,
                start_line=block.start_line,
                lines=block.lines,
            )
        )
    return snippets


def collect_markdown(skill: str, path: Path, text: str) -> list[ContractFact]:
    facts: list[ContractFact] = []
    # Whole-document pass, not per-line: a stamp comment's `-->` can land on a later
    # line than its `<!-- contract:`, and that split must be diagnosed (malformed),
    # never silently produce zero facts.
    facts.extend(_extract_docstamp_facts(skill, path, text))
    lines = text.splitlines()
    paragraph_by_line = _paragraph_text_by_line(lines)
    for line_number, line in enumerate(lines, start=1):
        for match in ENV_RE.finditer(line):
            facts.append(
                ContractFact(
                    kind="env",
                    skill=skill,
                    path=path,
                    line=line_number,
                    name=match.group(0),
                )
            )
        for inline_match in INLINE_CODE_RE.finditer(line):
            span_text = inline_match.group(1)
            facts.extend(_extract_url_facts(skill, path, line_number, span_text))
            paragraph_text = paragraph_by_line.get(line_number - 1, line)
            if _looks_like_cli_invocation(
                span_text
            ) and not CLI_ABSENCE_RE.search(paragraph_text):
                facts.append(
                    ContractFact(
                        kind="cli",
                        skill=skill,
                        path=path,
                        line=line_number,
                        command=span_text.strip(),
                    )
                )

    for block in _iter_fenced_blocks(lines):
        for offset, line in enumerate(block.lines):
            facts.extend(
                _extract_url_facts(skill, path, block.start_line + offset, line)
            )
        language = block.language.lower()
        if language in {"python", "py"}:
            facts.extend(_extract_python_block(skill, path, block))
        elif language in {"bash", "sh", "shell"}:
            facts.extend(_extract_cli_block(skill, path, block))
        elif language in {"js", "jsx", "javascript", "ts", "tsx", "typescript"}:
            facts.extend(_extract_js_block(skill, path, block))
    return _dedupe(facts)


def _extract_docstamp_facts(skill: str, path: Path, text: str) -> list[ContractFact]:
    """Find every ``<!-- contract: ... -->`` stamp in the whole document.

    A stamp that does not match the grammar produces a ``docstamp`` fact of
    ``name="malformed"`` rather than being silently dropped: an author who
    mistypes a stamp gets a loud, greppable failure (protocol A4-style), not a
    check that quietly never ran. See tests/README.md "Doc-claim stamps".
    """
    facts: list[ContractFact] = []
    for opening in CONTRACT_OPEN_RE.finditer(text):
        line_number = text.count("\n", 0, opening.start()) + 1
        line_end = text.find("\n", opening.end())
        if line_end == -1:
            line_end = len(text)
        closing = text.find("-->", opening.end(), line_end)
        nested_opening = text.find("<!--", opening.end(), line_end)
        if closing == -1 or (nested_opening != -1 and nested_opening < closing):
            body_end = nested_opening if nested_opening != -1 else line_end
            raw_body = text[opening.end() : body_end]
            facts.append(
                _malformed_docstamp_fact(
                    skill,
                    path,
                    line_number,
                    raw_body,
                    problem="missing closing `-->` before end of line",
                )
            )
            continue

        raw_body = text[opening.end() : closing]
        body = raw_body.strip()
        version = None
        version_match = STAMP_VERSION_RE.search(body)
        if version_match:
            version = version_match.group("version")
            body = body[: version_match.start()].rstrip()
            if not _is_valid_sdk_version(version):
                facts.append(
                    _malformed_docstamp_fact(
                        skill,
                        path,
                        line_number,
                        raw_body,
                        problem=f"`@ SDK {version}` is not a parseable version",
                    )
                )
                continue

        parsed = _parse_docstamp_body(body)
        if parsed is None:
            facts.append(
                _malformed_docstamp_fact(
                    skill,
                    path,
                    line_number,
                    raw_body,
                    problem=(
                        "does not match `path <target> in <module>`, "
                        '`literal "<text>" in <module>`, or '
                        "`raises <ExceptionName> in <module>` "
                        "(module must start with `traigent`; optional trailing "
                        "`@ SDK <version>`)"
                    ),
                )
            )
            continue
        name, target, module = parsed
        facts.append(
            ContractFact(
                kind="docstamp",
                skill=skill,
                path=path,
                line=line_number,
                module=module,
                target=target,
                name=name,
                stamped_sdk_version=version,
            )
        )
    return facts


def _malformed_docstamp_fact(
    skill: str, path: Path, line_number: int, raw_body: str, *, problem: str
) -> ContractFact:
    collapsed = " ".join(raw_body.split())
    return ContractFact(
        kind="docstamp",
        skill=skill,
        path=path,
        line=line_number,
        name="malformed",
        target=f"<!-- contract:{collapsed} --> ({problem})",
    )


def _is_valid_sdk_version(version: str) -> bool:
    try:
        Version(version)
        return True
    except InvalidVersion:
        return False


def _parse_docstamp_body(body: str) -> tuple[str, str, str] | None:
    if match := STAMP_PATH_RE.match(body):
        return "path", match.group("target"), match.group("module")
    if match := STAMP_RAISES_RE.match(body):
        return "raises", match.group("target"), match.group("module")
    if match := STAMP_LITERAL_RE.match(body):
        try:
            literal = ast.literal_eval(match.group("quoted"))
        except (SyntaxError, ValueError):
            return None
        if not isinstance(literal, str):
            return None
        return "literal", literal, match.group("module")
    return None


def _extract_url_facts(
    skill: str, path: Path, line_number: int, text: str
) -> list[ContractFact]:
    facts: list[ContractFact] = []
    for match in URL_RE.finditer(text):
        method = match.group("method")
        facts.append(
            ContractFact(
                kind="url",
                skill=skill,
                path=path,
                line=line_number,
                url=match.group("url"),
                method=method.upper() if method else None,
            )
        )
    return facts


def _iter_fenced_blocks(lines: list[str]) -> list[CodeBlock]:
    blocks: list[CodeBlock] = []
    in_block = False
    language = ""
    attrs: frozenset[str] = frozenset()
    start_line = 0
    collected: list[str] = []

    for idx, line in enumerate(lines, start=1):
        match = FENCE_RE.match(line)
        if match and not in_block:
            in_block = True
            info = (match.group("info") or "").strip()
            tokens = info.split()
            language = tokens[0] if tokens else ""
            attrs = frozenset(tokens[1:])
            start_line = idx + 1
            collected = []
            continue
        if match and in_block:
            blocks.append(
                CodeBlock(
                    language=language,
                    attrs=attrs,
                    start_line=start_line,
                    lines=tuple(collected),
                )
            )
            in_block = False
            language = ""
            attrs = frozenset()
            start_line = 0
            collected = []
            continue
        if in_block:
            collected.append(line)

    return blocks


def _extract_python_block(
    skill: str, path: Path, block: CodeBlock
) -> list[ContractFact]:
    if block.lines and block.lines[0].strip() == "# contract: skip":
        return []
    try:
        tree = ast.parse(block.text)
    except SyntaxError:
        return _regex_import_fallback(skill, path, block)

    facts: list[ContractFact] = []
    imported_roots: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _rooted_at_traigent(alias.name):
                    continue
                line = block.start_line + node.lineno - 1
                facts.append(
                    ContractFact(
                        kind="import",
                        skill=skill,
                        path=path,
                        line=line,
                        module=alias.name,
                    )
                )
                binding = alias.asname or alias.name.split(".", 1)[0]
                imported_roots[binding] = (
                    alias.name if alias.asname else alias.name.split(".", 1)[0]
                )
        elif isinstance(node, ast.ImportFrom):
            module = _import_from_module(node)
            if not _rooted_at_traigent(module):
                continue
            line = block.start_line + node.lineno - 1
            facts.append(
                ContractFact(
                    kind="import", skill=skill, path=path, line=line, module=module
                )
            )
            for alias in node.names:
                if alias.name == "*":
                    continue
                facts.append(
                    ContractFact(
                        kind="symbol",
                        skill=skill,
                        path=path,
                        line=line,
                        module=module,
                        symbol=alias.name,
                    )
                )
                imported_roots[alias.asname or alias.name] = f"{module}.{alias.name}"

    bindings = _block_bindings(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _call_target(node.func, imported_roots)
        # `@traigent.optimize(temperature=Range(0.0, 1.0))` declares a tuned
        # variable, not an option: its name is free-form, so it is not a fact.
        # Only a keyword whose value is provably NOT a tuned variable becomes
        # one; an undecidable value (an unbound name, an unknown call) is left
        # out rather than reported as a misspelled option.
        kwargs = tuple(
            keyword.arg
            for keyword in node.keywords
            if keyword.arg
            and (
                target not in _OPTIMIZE_TARGETS
                or _inline_param_kind(keyword.value, imported_roots, bindings)
                is False
            )
        )
        if not kwargs:
            continue
        if target and _rooted_at_traigent(target):
            facts.append(
                ContractFact(
                    kind="call_kwargs",
                    skill=skill,
                    path=path,
                    line=block.start_line + node.lineno - 1,
                    target=target,
                    kwargs=kwargs,
                )
            )

    return facts


def _regex_import_fallback(
    skill: str, path: Path, block: CodeBlock
) -> list[ContractFact]:
    facts: list[ContractFact] = []
    for offset, line in enumerate(block.lines):
        if not IMPORT_LINE_RE.match(line):
            continue
        line_number = block.start_line + offset
        stripped = line.split("#", 1)[0].strip()
        if stripped.startswith("import "):
            imported = stripped.removeprefix("import ")
            for item in imported.split(","):
                module = item.strip().split(" as ", 1)[0].strip()
                if _rooted_at_traigent(module):
                    facts.append(
                        ContractFact(
                            kind="import",
                            skill=skill,
                            path=path,
                            line=line_number,
                            module=module,
                        )
                    )
        elif stripped.startswith("from "):
            rest = stripped.removeprefix("from ")
            if " import " not in rest:
                continue
            module, symbols = rest.split(" import ", 1)
            module = module.strip()
            if not _rooted_at_traigent(module):
                continue
            facts.append(
                ContractFact(
                    kind="import",
                    skill=skill,
                    path=path,
                    line=line_number,
                    module=module,
                )
            )
            symbols = symbols.strip().removeprefix("(").removesuffix(")")
            for item in symbols.split(","):
                symbol = item.strip().split(" as ", 1)[0].strip()
                if symbol and symbol != "*":
                    facts.append(
                        ContractFact(
                            kind="symbol",
                            skill=skill,
                            path=path,
                            line=line_number,
                            module=module,
                            symbol=symbol,
                        )
                    )
    return facts


def _paragraph_text_by_line(lines: list[str]) -> dict[int, str]:
    """Map each 0-indexed line to the text of its enclosing paragraph.

    A "paragraph" here is just a maximal run of consecutive non-blank lines --
    good enough to let a retirement/absence note that wraps across two or three
    physical lines (as prose naturally does) still be recognized as covering an
    inline code span on any of those lines, without letting the signal leak
    across an unrelated paragraph elsewhere in the same file.
    """
    result: dict[int, str] = {}
    start: int | None = None
    for index, line in enumerate(lines):
        # A bare blockquote marker (`>` with nothing else) is markdown's paragraph
        # break WITHIN a blockquote -- every other line in a multi-paragraph `> `
        # block is otherwise non-blank, which would merge the whole blockquote into
        # one giant paragraph and let a retirement note anywhere in it suppress an
        # unrelated, still-real command mentioned earlier in the same blockquote.
        stripped = line.strip()
        if stripped and stripped != ">":
            if start is None:
                start = index
        elif start is not None:
            block = "\n".join(lines[start:index])
            for i in range(start, index):
                result[i] = block
            start = None
    if start is not None:
        block = "\n".join(lines[start:])
        for i in range(start, len(lines)):
            result[i] = block
    return result


def _looks_like_cli_invocation(text: str) -> bool:
    """True when an inline code span (prose, not a fenced block) is genuinely a command.

    Deliberately narrow: this feeds a test that shells out to the real `traigent`
    CLI, so a false positive here is a spurious test failure, not just noise. Reject
    anything containing "(" or ")" -- a strong signal of Python call syntax (e.g.
    `` `traigent optimize()` `` refers to the decorated function's method, not the
    CLI subcommand of the same name) rather than a shell invocation.
    """
    stripped = text.strip()
    if "(" in stripped or ")" in stripped:
        return False
    return bool(INLINE_CLI_RE.match(stripped))


def _extract_cli_block(skill: str, path: Path, block: CodeBlock) -> list[ContractFact]:
    facts: list[ContractFact] = []
    for offset, raw_line in enumerate(block.lines):
        stripped = raw_line.strip()
        if stripped.startswith("$ "):
            stripped = stripped[2:].strip()
        if stripped.startswith("traigent "):
            command = stripped.split("#", 1)[0].strip()
            facts.append(
                ContractFact(
                    kind="cli",
                    skill=skill,
                    path=path,
                    line=block.start_line + offset,
                    command=command,
                )
            )
        elif stripped.startswith("python -m traigent."):
            command = stripped.split("#", 1)[0].strip()
            facts.append(
                ContractFact(
                    kind="cli",
                    skill=skill,
                    path=path,
                    line=block.start_line + offset,
                    command=command,
                )
            )
    return facts


def _extract_js_block(skill: str, path: Path, block: CodeBlock) -> list[ContractFact]:
    facts: list[ContractFact] = []
    text = block.text
    for match in JS_IMPORT_RE.finditer(text):
        module = match.group("module")
        line = block.start_line + text[: match.start()].count("\n")
        for raw in match.group("names").split(","):
            name = raw.strip()
            if " as " in name:
                name = name.split(" as ", 1)[
                    0
                ].strip()  # validate the imported (real) name
            name = name.removeprefix("type ").strip()
            if name and name != "*":
                facts.append(
                    ContractFact(
                        kind="js_import",
                        skill=skill,
                        path=path,
                        line=line,
                        module=module,
                        symbol=name,
                    )
                )
    return facts


def _import_from_module(node: ast.ImportFrom) -> str:
    module = node.module or ""
    if node.level:
        return "." * node.level + module
    return module


def _rooted_at_traigent(value: str | None) -> bool:
    return bool(value == "traigent" or (value and value.startswith("traigent.")))


_OPTIMIZE_TARGETS = frozenset({"traigent.optimize", "traigent.api.decorators.optimize"})
_INLINE_PARAM_CLASSES = frozenset(
    {"Range", "IntRange", "LogRange", "Choices", "TextDocument"}
)


# A name bound to something that is certainly not a tuned variable.
_NOT_INLINE = ast.Constant(value=None)
# A name whose bound value the block does not show (import, loop target, ...).
_UNKNOWN = ast.Constant(value=Ellipsis)
_NOT_INLINE_LITERALS = (
    ast.Constant,
    ast.List,
    ast.Dict,
    ast.Set,
    ast.JoinedStr,
    ast.Lambda,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
)
_MAX_BINDING_DEPTH = 8
_NOT_INLINE_BUILTINS = frozenset(
    {"dict", "list", "set", "str", "int", "float", "bool", "tuple", "sorted", "len"}
)


def _block_bindings(tree: ast.AST) -> dict[str, list[ast.expr]]:
    """Every value a name is bound to anywhere in the block."""
    bindings: dict[str, list[ast.expr]] = {}

    def bind(target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Name):
            bindings.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            same_shape = isinstance(value, (ast.Tuple, ast.List)) and len(
                value.elts
            ) == len(target.elts)
            for index, element in enumerate(target.elts):
                if isinstance(element, ast.Starred):
                    element = element.value
                bind(element, value.elts[index] if same_shape else _UNKNOWN)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            bind(node.target, node.value)
        elif isinstance(node, (ast.AugAssign, ast.For, ast.AsyncFor)):
            bind(node.target, _UNKNOWN)
        elif isinstance(node, ast.NamedExpr):
            bind(node.target, node.value)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings.setdefault(node.name, []).append(_NOT_INLINE)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".", 1)[0]
                bindings.setdefault(name, []).append(_UNKNOWN)
    return bindings


def _inline_param_kind(
    value: ast.expr,
    imported_roots: dict[str, str],
    bindings: dict[str, list[ast.expr]],
    depth: int = 0,
) -> bool | None:
    """Mirror the SDK's ``is_inline_param_definition`` on source: True for a
    ParameterRange (``Choices([...])``, ``C([...])`` after ``import Choices as
    C``, ``Range.temperature()``) or a two-number tuple, including through a
    name bound in the same block; False when the value is certainly not one;
    None when the block cannot tell. A list is NOT one: the SDK rejects
    ``x=[1, 2]`` as an unknown keyword so a typo like ``objectivs=[...]``
    cannot pass as a knob."""
    if depth > _MAX_BINDING_DEPTH or value is _UNKNOWN:
        return None
    if value is _NOT_INLINE or isinstance(value, _NOT_INLINE_LITERALS):
        return False
    if isinstance(value, ast.Name):
        bound = bindings.get(value.id)
        if not bound:
            return None
        kinds = {
            _inline_param_kind(item, imported_roots, bindings, depth + 1)
            for item in bound
        }
        return kinds.pop() if len(kinds) == 1 else None
    if isinstance(value, ast.Tuple):
        if len(value.elts) != 2:
            return False
        kinds = {
            _number_kind(element, bindings, depth) for element in value.elts
        }
        if kinds == {True}:
            return True
        return False if False in kinds else None
    if isinstance(value, ast.Call):
        return _is_param_range_call(value.func, imported_roots)
    return None


def _is_param_range_call(func: ast.expr, imported_roots: dict[str, str]) -> bool | None:
    names: list[str] = []
    current: ast.AST = func
    while isinstance(current, ast.Attribute):
        names.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        names.append(current.id)
    resolved = _call_target(func, imported_roots)
    if resolved:
        names.extend(resolved.split("."))
    if any(name in _INLINE_PARAM_CLASSES for name in names):
        return True
    if resolved and _rooted_at_traigent(resolved) and resolved.rsplit(".", 1)[-1][:1].isupper():
        # Another traigent class, e.g. EvaluationOptions(...): not a range.
        return False
    if isinstance(func, ast.Name) and func.id in _NOT_INLINE_BUILTINS:
        return False
    # A traigent factory function or an unknown helper might return a range.
    return None


def _number_kind(
    node: ast.expr, bindings: dict[str, list[ast.expr]], depth: int
) -> bool | None:
    if depth > _MAX_BINDING_DEPTH or node is _UNKNOWN:
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(
            node.value, bool
        )
    if isinstance(node, ast.Name):
        bound = bindings.get(node.id)
        if not bound:
            return None
        kinds = {_number_kind(item, bindings, depth + 1) for item in bound}
        return kinds.pop() if len(kinds) == 1 else None
    return None


def _call_target(func: ast.AST, imported_roots: dict[str, str]) -> str | None:
    parts: list[str] = []
    current = func
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    root = imported_roots.get(current.id)
    if not root:
        return None
    return ".".join([root, *reversed(parts)])


def _dedupe(facts: list[ContractFact]) -> list[ContractFact]:
    seen: set[object] = set()
    deduped: list[ContractFact] = []
    for fact in facts:
        key: object
        if fact.kind == "env":
            # Per-skill, not global: each skill's floor/env_version_floors must
            # see its own facts (a global dedupe hid a 0.13-only var taught by a
            # 0.12-floor skill behind another skill's gated fact).
            key = (fact.kind, fact.skill, fact.name)
        elif fact.kind == "cli":
            key = (fact.kind, fact.skill, fact.command)
        else:
            key = fact
        if key in seen:
            continue
        seen.add(key)
        deduped.append(fact)
    return deduped
