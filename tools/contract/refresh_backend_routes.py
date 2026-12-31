#!/usr/bin/env python3
from __future__ import annotations



import argparse
import ast
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_BACKEND_REPO = Path("/home/nimrodbu/Traigent_enterprise/TraigentBackend")
DEFAULT_REF = "origin/develop"
DEFAULT_OUT = Path("tests/data/backend_routes_snapshot.json")
REPO_SLUG = "Traigent/TraigentBackend"
HTTP_SHORTHANDS = {"get", "post", "put", "patch", "delete"}
APP_SOURCE_PATH = 'src/app.py'

ROOT_BLUEPRINT = (APP_SOURCE_PATH, "app")


@dataclass(frozen=True, slots=True)
class BlueprintInfo:
    key: tuple[str, str]
    name: str
    url_prefix: str
    source_file: str


@dataclass(frozen=True, slots=True)
class RouteInfo:
    method: str
    path: str
    blueprint_key: tuple[str, str]
    source_file: str


@dataclass(frozen=True, slots=True)
class Registration:
    parent_key: tuple[str, str]
    child_key: tuple[str, str]
    url_prefix: str | None
    # A prefix template whose "{child_prefix}" placeholder is substituted with the
    # child blueprint's own url_prefix at mount time. Used for helper functions
    # like api_v1beta's _register_project_scoped(), which compute
    # f"/projects/<string:project_id>{blueprint.url_prefix or ''}" dynamically.
    url_prefix_template: str | None = None


@dataclass(slots=True)
class ModuleFacts:
    source_file: str
    imports: dict[str, tuple[str, str]]
    constants: dict[str, tuple[str, ...]]
    blueprints: dict[tuple[str, str], BlueprintInfo]
    routes: list[RouteInfo]
    registrations: list[Registration]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Refresh the vendored TraigentBackend route snapshot from git refs.",
    )
    parser.add_argument("--repo", type=Path, default=DEFAULT_BACKEND_REPO)
    parser.add_argument("--ref", default=DEFAULT_REF)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--operation-table",
        type=Path,
        help="project the committed snapshot (--out) through a backend operation "
        "table (JSON list of op_id/method/path_template) instead of reading "
        "route sources; needs --retire-ops and/or --add-ops",
    )
    parser.add_argument(
        "--operation-table-ref",
        default="",
        help="backend ref the operation table was read from (recorded as-is)",
    )
    parser.add_argument(
        "--retire-ops",
        type=Path,
        help="file of op ids (one per line) whose routes leave the public snapshot",
    )
    parser.add_argument(
        "--add-ops",
        type=Path,
        help="file of op ids (one per line) whose routes join the public snapshot",
    )
    args = parser.parse_args()

    if args.operation_table is not None:
        snapshot = project_snapshot(
            base=json.loads(args.out.read_text(encoding="utf-8")),
            table=json.loads(args.operation_table.read_text(encoding="utf-8")),
            retire=_read_ids(args.retire_ops),
            add=_read_ids(args.add_ops),
            table_ref=args.operation_table_ref,
        )
        args.out.write_text(
            json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"wrote {args.out.as_posix()} with {len(snapshot['routes'])} routes")
        return 0

    snapshot = build_snapshot(repo=args.repo, ref=args.ref)
    out = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"wrote {out.as_posix()} with {len(snapshot['routes'])} routes "
        f"from {snapshot['generated_from']['commit_sha']}",
    )
    return 0


def build_snapshot(*, repo: Path, ref: str) -> dict[str, Any]:
    commit_sha = _git(repo, "rev-parse", ref).strip()
    source_files = [APP_SOURCE_PATH, *_route_files(repo, ref)]
    module_facts = [
        _parse_source(repo=repo, ref=ref, source_file=source_file)
        for source_file in source_files
    ]

    blueprints: dict[tuple[str, str], BlueprintInfo] = {
        ROOT_BLUEPRINT: BlueprintInfo(
            key=ROOT_BLUEPRINT,
            name="app",
            url_prefix="",
            source_file=APP_SOURCE_PATH,
        )
    }
    routes: list[RouteInfo] = []
    registrations: list[Registration] = []
    for facts in module_facts:
        blueprints.update(facts.blueprints)
        routes.extend(facts.routes)
        registrations.extend(facts.registrations)

    mount_prefixes = _mount_prefixes(blueprints, registrations)
    route_records: set[tuple[str, str, str]] = set()
    for route in routes:
        blueprint = blueprints.get(route.blueprint_key)
        if blueprint is None:
            continue
        for mount_prefix in mount_prefixes.get(route.blueprint_key, ()):
            route_records.add(
                (
                    route.method,
                    _join_paths(mount_prefix, route.path),
                    blueprint.name,
                )
            )

    return {
        "generated_from": {
            "repo": REPO_SLUG,
            "ref": ref,
            "commit_sha": commit_sha,
        },
        "routes": [
            {
                "method": method,
                "path_template": path_template,
                "blueprint": blueprint,
            }
            for method, path_template, blueprint in sorted(route_records)
        ],
    }


def _read_ids(path: Path | None) -> list[str]:
    if path is None:
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _shape(path_template: str) -> str:
    """A route path with every parameter collapsed, for matching across styles."""
    return re.sub(r"<[^>]*>|\{[^}]*\}", "{}", path_template)


def _flask_style(path_template: str) -> str:
    return re.sub(r"\{([^}]*)\}", r"<string:\1>", path_template)


def project_snapshot(
    *,
    base: dict[str, Any],
    table: list[dict[str, Any]],
    retire: list[str],
    add: list[str],
    table_ref: str = "",
) -> dict[str, Any]:
    """Project a committed snapshot through an operation table.

    Routes of the ``retire`` ops are dropped; routes of the ``add`` ops that the
    snapshot does not hold yet are added (parameters written ``<string:name>`` like
    the rest of the snapshot). Only method, path and a family label are written:
    no backend source path ever enters the committed file.
    """
    by_id = {op["op_id"]: op for op in table}
    unknown = sorted(op for op in [*retire, *add] if op not in by_id)
    if unknown:
        raise SystemExit(f"op ids not in the operation table: {', '.join(unknown)}")
    gone = {
        (by_id[op]["method"].upper(), _shape(by_id[op]["path_template"]))
        for op in retire
    }
    routes = [
        {k: v for k, v in route.items() if k != "source_file"}
        for route in base.get("routes") or []
        if (route["method"].upper(), _shape(route["path_template"])) not in gone
    ]
    have = {(r["method"].upper(), _shape(r["path_template"])) for r in routes}
    for op_id in add:
        op = by_id[op_id]
        key = (op["method"].upper(), _shape(op["path_template"]))
        if key in have:
            continue
        have.add(key)
        routes.append(
            {
                "blueprint": op["family"],
                "method": op["method"].upper(),
                "path_template": _flask_style(op["path_template"]),
            }
        )
    routes.sort(key=lambda r: (r["method"], r["path_template"], r["blueprint"]))
    out = dict(base)
    out["routes"] = routes
    out["projection"] = {
        "operation_table_ref": table_ref,
        "retired_ops": len(retire),
        "added_ops": len(add),
    }
    return out


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)


def _route_files(repo: Path, ref: str) -> list[str]:
    output = _git(repo, "ls-tree", "--name-only", ref, "src/routes/")
    return sorted(line for line in output.splitlines() if line.endswith(".py"))


def _parse_source(*, repo: Path, ref: str, source_file: str) -> ModuleFacts:
    text = _git(repo, "show", f"{ref}:{source_file}")
    tree = ast.parse(text, filename=source_file)
    imports = _collect_route_imports(tree)
    constants = _collect_constants(tree)

    blueprints: dict[tuple[str, str], BlueprintInfo] = {}
    routes: list[RouteInfo] = []
    registrations: list[Registration] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            blueprint = _blueprint_from_assignment(node, source_file=source_file)
            if blueprint is not None:
                blueprints[blueprint.key] = blueprint

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            routes.extend(
                _routes_from_function(
                    node,
                    source_file=source_file,
                    imports=imports,
                    blueprints=blueprints,
                    constants=constants,
                )
            )
        elif isinstance(node, ast.Call):
            registration = _registration_from_call(
                node,
                source_file=source_file,
                imports=imports,
                blueprints=blueprints,
            )
            if registration is not None:
                registrations.append(registration)

    registrations.extend(
        _registrations_via_local_helpers(
            tree,
            source_file=source_file,
            imports=imports,
            blueprints=blueprints,
        )
    )

    return ModuleFacts(
        source_file=source_file,
        imports=imports,
        constants=constants,
        blueprints=blueprints,
        routes=routes,
        registrations=registrations,
    )


def _collect_route_imports(tree: ast.AST) -> dict[str, tuple[str, str]]:
    imports: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("src.routes."):
            continue
        route_module = node.module.removeprefix("src.routes.")
        if "." in route_module:
            continue
        source_file = f"src/routes/{route_module}.py"
        for alias in node.names:
            if alias.name == "*":
                continue
            imports[alias.asname or alias.name] = (source_file, alias.name)
    return imports


def _collect_constants(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    constants: dict[str, tuple[str, ...]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        values = _string_sequence(node.value, constants)
        if values is None:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                constants[target.id] = values
    return constants


def _blueprint_from_assignment(
    node: ast.Assign, *, source_file: str
) -> BlueprintInfo | None:
    if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
        return None
    call = node.value
    if not isinstance(call, ast.Call):
        return None
    if not _is_blueprint_constructor(call.func):
        return None

    var_name = node.targets[0].id
    blueprint_name = _literal_string(call.args[0]) if call.args else None
    url_prefix = _keyword_string(call, "url_prefix") or ""
    return BlueprintInfo(
        key=(source_file, var_name),
        name=blueprint_name or var_name,
        url_prefix=url_prefix,
        source_file=source_file,
    )


def _is_blueprint_constructor(func: ast.AST) -> bool:
    if isinstance(func, ast.Name):
        return func.id in {"Blueprint", "create_api_blueprint"}
    if isinstance(func, ast.Attribute):
        return func.attr in {"Blueprint", "create_api_blueprint"}
    return False


def _append_decorator_routes(decorator, source_file, imports, blueprints, constants, routes):
    if not isinstance(decorator, ast.Call):
        return
    if not isinstance(decorator.func, ast.Attribute):
        return

    route_attr = decorator.func.attr
    if route_attr != "route" and route_attr not in HTTP_SHORTHANDS:
        return

    owner = _name_from_expr(decorator.func.value)
    if owner is None:
        return
    if owner == "app" and source_file == APP_SOURCE_PATH:
        blueprint_key = ROOT_BLUEPRINT
    else:
        blueprint_key = _resolve_blueprint_name(
            owner, source_file, imports, blueprints
        )
        if blueprint_key is None:
            return

    path = _literal_string(decorator.args[0]) if decorator.args else None
    if path is None:
        return

    methods = (
        (route_attr.upper(),)
        if route_attr in HTTP_SHORTHANDS
        else _route_methods(decorator, constants)
    )
    for method in methods:
        routes.append(
            RouteInfo(
                method=method,
                path=path,
                blueprint_key=blueprint_key,
                source_file=source_file,
            )
        )


def _routes_from_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    source_file: str,
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
    constants: dict[str, tuple[str, ...]],
) -> list[RouteInfo]:
    routes: list[RouteInfo] = []
    for decorator in node.decorator_list:
        _append_decorator_routes(decorator, source_file, imports, blueprints, constants, routes)
    return routes


def _registration_from_call(
    node: ast.Call,
    *,
    source_file: str,
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
) -> Registration | None:
    if (
        not isinstance(node.func, ast.Attribute)
        or node.func.attr != "register_blueprint"
    ):
        return None
    if not node.args:
        return None

    parent_name = _name_from_expr(node.func.value)
    child_name = _name_from_expr(node.args[0])
    if parent_name is None or child_name is None:
        return None

    if parent_name == "app" and source_file == APP_SOURCE_PATH:
        parent_key = ROOT_BLUEPRINT
    else:
        resolved_parent = _resolve_blueprint_name(
            parent_name, source_file, imports, blueprints
        )
        if resolved_parent is None:
            return None
        parent_key = resolved_parent

    child_key = _resolve_blueprint_name(child_name, source_file, imports, blueprints)
    if child_key is None:
        return None

    return Registration(
        parent_key=parent_key,
        child_key=child_key,
        url_prefix=_keyword_string(node, "url_prefix"),
    )


CHILD_PREFIX_PLACEHOLDER = "{child_prefix}"
_MAX_HELPER_DEPTH = 8


def _registrations_via_local_helpers(
    tree: ast.Module,
    *,
    source_file: str,
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
) -> list[Registration]:
    """Follow module-local wrapper functions around register_blueprint.

    The plain registration pass only sees ``X.register_blueprint(Y)`` calls whose
    names resolve directly to blueprints. Modules like src/routes/api_v1beta.py
    instead route registrations through local helper functions
    (``register_v1beta_blueprints(parent)`` -> ``_register_project_scoped(parent,
    bp, name)``) whose parameters hide the real blueprints. This pass inlines
    calls to module-local functions, binding parameters to the blueprints passed
    at each call site, so those registrations (and their dynamically computed
    url prefixes) are captured.
    """
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if not local_funcs:
        return []

    registrations: list[Registration] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        func_def = local_funcs.get(node.func.id)
        if func_def is None:
            continue
        env = _bind_call_env(
            func_def, node, env={}, imports=imports, blueprints=blueprints
        )
        _inline_function_body(
            func_def,
            env=env,
            local_funcs=local_funcs,
            depth=0,
            source_file=source_file,
            imports=imports,
            blueprints=blueprints,
            registrations=registrations,
        )
    return registrations


def _bind_call_env(
    func_def: ast.FunctionDef | ast.AsyncFunctionDef,
    call: ast.Call,
    *,
    env: dict[str, tuple[str, str]],
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
) -> dict[str, tuple[str, str]]:
    """Map the callee's parameter names to blueprint keys resolved at the call site."""
    params = [arg.arg for arg in (*func_def.args.posonlyargs, *func_def.args.args)]
    bound: dict[str, tuple[str, str]] = {}
    for param, arg in zip(params, call.args):
        resolved = _resolve_blueprint_expr(arg, env, imports, blueprints)
        if resolved is not None:
            bound[param] = resolved
    for keyword in call.keywords:
        if keyword.arg is None or keyword.arg not in params:
            continue
        resolved = _resolve_blueprint_expr(keyword.value, env, imports, blueprints)
        if resolved is not None:
            bound[keyword.arg] = resolved
    return bound


def _resolve_blueprint_expr(
    node: ast.AST,
    env: dict[str, tuple[str, str]],
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
) -> tuple[str, str] | None:
    name = _name_from_expr(node)
    if name is None:
        return None
    if name in env:
        return env[name]
    if name in imports:
        return imports[name]
    for key in blueprints:
        if key[1] == name:
            return key
    return None


def _append_inline_registration(node, env, imports, blueprints, assignments, registrations):
    parent_key = _resolve_blueprint_expr(
        node.func.value, env, imports, blueprints
    )
    child_key = _resolve_blueprint_expr(node.args[0], env, imports, blueprints)
    if parent_key is None or child_key is None:
        return
    child_name = _name_from_expr(node.args[0])
    url_prefix: str | None = None
    url_prefix_template: str | None = None
    prefix_expr = _keyword_expr(node, "url_prefix")
    if prefix_expr is not None:
        template = _prefix_template(prefix_expr, child_name, assignments)
        if template is None:
            return  # dynamic prefix we cannot evaluate; skip, don't guess
        if CHILD_PREFIX_PLACEHOLDER in template:
            url_prefix_template = template
        else:
            url_prefix = template
    registrations.append(
        Registration(
            parent_key=parent_key,
            child_key=child_key,
            url_prefix=url_prefix,
            url_prefix_template=url_prefix_template,
        )
    )


def _function_assignments(func_def):
    assignments: dict[str, ast.expr] = {}
    for node in ast.walk(func_def):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                assignments[target.id] = node.value

    return assignments


def _inline_function_body(
    func_def: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    env: dict[str, tuple[str, str]],
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    depth: int,
    source_file: str,
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
    registrations: list[Registration],
) -> None:
    if depth > _MAX_HELPER_DEPTH:
        return
    assignments = _function_assignments(func_def)

    for node in ast.walk(func_def):
        if not isinstance(node, ast.Call):
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "register_blueprint"
            and node.args
        ):
            _append_inline_registration(node, env, imports, blueprints, assignments, registrations)
        elif isinstance(node.func, ast.Name) and node.func.id in local_funcs:
            callee = local_funcs[node.func.id]
            if callee is func_def:
                continue
            child_env = _bind_call_env(
                callee, node, env=env, imports=imports, blueprints=blueprints
            )
            _inline_function_body(
                callee,
                env=child_env,
                local_funcs=local_funcs,
                depth=depth + 1,
                source_file=source_file,
                imports=imports,
                blueprints=blueprints,
                registrations=registrations,
            )


def _joined_prefix_template(
    node: ast.JoinedStr,
    child_name: str | None,
    assignments: dict[str, ast.expr],
    depth: int,
) -> str | None:
    parts: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            parts.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            evaluated = _prefix_template(part.value, child_name, assignments, depth + 1)
            if evaluated is None:
                return None
            parts.append(evaluated)
        else:
            return None
    return "".join(parts)


def _prefix_template(
    node: ast.expr,
    child_name: str | None,
    assignments: dict[str, ast.expr],
    _depth: int = 0,
) -> str | None:
    """Statically evaluate a url_prefix expression to a string template.

    References to the registered child blueprint's own ``.url_prefix`` become the
    CHILD_PREFIX_PLACEHOLDER, substituted per-child at mount time.
    """
    if _depth > _MAX_HELPER_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        value = assignments.get(node.id)
        if value is None:
            return None
        return _prefix_template(value, child_name, assignments, _depth + 1)
    if isinstance(node, ast.JoinedStr):
        return _joined_prefix_template(node, child_name, assignments, _depth)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and node.values:
        # `blueprint.url_prefix or ""` — the placeholder substitution already
        # treats a missing child prefix as "", so the first operand suffices.
        return _prefix_template(node.values[0], child_name, assignments, _depth + 1)
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "url_prefix"
        and _name_from_expr(node.value) == child_name
    ):
        return CHILD_PREFIX_PLACEHOLDER
    return None


def _keyword_expr(call: ast.Call, name: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _resolve_blueprint_name(
    name: str,
    source_file: str,
    imports: dict[str, tuple[str, str]],
    blueprints: dict[tuple[str, str], BlueprintInfo],
) -> tuple[str, str] | None:
    if name in imports:
        return imports[name]
    key = (source_file, name)
    if key in blueprints:
        return key
    return None


def _registration_segment(registration: Registration, child: BlueprintInfo) -> str | None:
    if registration.url_prefix_template is not None:
        return registration.url_prefix_template.replace(
            CHILD_PREFIX_PLACEHOLDER, child.url_prefix or ""
        )
    if registration.url_prefix is not None:
        return registration.url_prefix
    return child.url_prefix


def _mount_prefixes(
    blueprints: dict[tuple[str, str], BlueprintInfo],
    registrations: list[Registration],
) -> dict[tuple[str, str], tuple[str, ...]]:
    children_by_parent: dict[tuple[str, str], list[Registration]] = {}
    for registration in registrations:
        children_by_parent.setdefault(registration.parent_key, []).append(registration)

    discovered: dict[tuple[str, str], set[str]] = {ROOT_BLUEPRINT: {""}}
    queue: list[tuple[str, str]] = [ROOT_BLUEPRINT]
    while queue:
        parent_key = queue.pop(0)
        for registration in sorted(
            children_by_parent.get(parent_key, ()),
            key=lambda item: (item.child_key, item.url_prefix or ""),
        ):
            child = blueprints.get(registration.child_key)
            if child is None:
                continue
            child_segment = _registration_segment(registration, child)
            for parent_prefix in discovered.get(parent_key, ()):
                mount = _join_paths(parent_prefix, child_segment)
                known = discovered.setdefault(registration.child_key, set())
                if mount not in known:
                    known.add(mount)
                    queue.append(registration.child_key)

    return {key: tuple(sorted(values)) for key, values in discovered.items()}


def _route_methods(
    call: ast.Call, constants: dict[str, tuple[str, ...]]
) -> tuple[str, ...]:
    for keyword in call.keywords:
        if keyword.arg != "methods":
            continue
        values = _string_sequence(keyword.value, constants)
        if values:
            return tuple(method.upper() for method in values)
    return ("GET",)


def _string_sequence(
    node: ast.AST, constants: dict[str, tuple[str, ...]]
) -> tuple[str, ...] | None:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values: list[str] = []
        for item in node.elts:
            literal = _literal_string(item)
            if literal is None:
                return None
            values.append(literal)
        return tuple(values)
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    return None


def _keyword_string(call: ast.Call, name: str) -> str | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return _literal_string(keyword.value)
    return None


def _literal_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _name_from_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _join_paths(*parts: str | None) -> str:
    cleaned: list[str] = []
    preserve_trailing = False
    non_empty = [part for part in parts if part is not None and str(part) != ""]
    for index, raw in enumerate(non_empty):
        part = str(raw)
        is_last = index == len(non_empty) - 1
        if part == "/":
            preserve_trailing = is_last
            continue
        if is_last and part.endswith("/"):
            preserve_trailing = True
        stripped = part.strip("/")
        if stripped:
            cleaned.append(stripped)
    joined = "/" + "/".join(cleaned)
    if preserve_trailing and joined != "/":
        return f"{joined}/"
    return joined


if __name__ == "__main__":
    raise SystemExit(main())
