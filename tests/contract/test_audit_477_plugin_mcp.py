"""Every MCP tool a skill names is shipped by the plugin or has a documented fallback.

Traigent/traigent-skills#477. The plugin declared skills only, so the
`analytics_*` tools the analyze skills depend on were absent after install, and a
headless session (no restart possible) could never fetch the decision brief.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "skills"
MCP_JSON = ROOT / ".mcp.json"
GUIDANCE = SKILLS / "traigent-analyze-guidance" / "SKILL.md"
RESULTS = SKILLS / "traigent-analyze-results" / "SKILL.md"

SERVER_NAME = "traigent-analytics"
CONSOLE_SCRIPT = "traigent-analytics-mcp"
TOOL_RE = re.compile(r"\banalytics_(?!client\b)[a-z_]+\b")


def _servers() -> dict:
    assert MCP_JSON.is_file(), "the plugin must ship a root .mcp.json"
    return json.loads(MCP_JSON.read_text(encoding="utf-8"))["mcpServers"]


LAUNCHER = ROOT / "bin" / "traigent-analytics-launcher"


def test_the_plugin_declares_the_analytics_server_the_skills_name() -> None:
    server = _servers()[SERVER_NAME]
    # The server entry points at a reviewable launcher file shipped in the plugin,
    # not an inline `sh -c` program (a shell one-liner in a project MCP config is
    # indistinguishable from the planted-config RCE pattern scanners look for).
    assert server["command"] == "${CLAUDE_PLUGIN_ROOT}/bin/traigent-analytics-launcher"
    assert not server.get("args")
    launch = LAUNCHER.read_text(encoding="utf-8")
    assert CONSOLE_SCRIPT in launch
    # Works before the SDK is installed: an installed console script is used,
    # otherwise the server is fetched with uvx from the mcp extra.
    assert "uvx" in launch and "traigent[mcp" in launch
    assert "exit 127" in launch, "a missing launcher must fail with a message"


def _run_launcher(tmp_path: Path, stubs: tuple[str, ...]):
    import subprocess

    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in stubs:
        stub = bindir / name
        stub.write_text(f'#!/bin/sh\necho "ran:{name}:$*"\n', encoding="utf-8")
        stub.chmod(0o755)
    env = {"PATH": str(bindir)}
    return subprocess.run(
        ["/bin/sh", str(LAUNCHER)], env=env, capture_output=True, text=True, check=False,
        timeout=20,
    )


def test_the_launcher_prefers_the_installed_console_script(tmp_path: Path) -> None:
    out = _run_launcher(tmp_path, ("traigent-analytics-mcp", "uvx"))
    assert out.returncode == 0 and out.stdout.strip() == "ran:traigent-analytics-mcp:"


def test_the_launcher_falls_back_to_uvx_from_the_mcp_extra(tmp_path: Path) -> None:
    out = _run_launcher(tmp_path, ("uvx",))
    assert out.returncode == 0
    assert out.stdout.strip() == "ran:uvx:--from traigent[mcp,analytics]==0.34.2 traigent-analytics-mcp"


def test_the_launcher_fails_with_a_message_when_neither_exists(tmp_path: Path) -> None:
    out = _run_launcher(tmp_path, ())
    assert out.returncode == 127
    assert "install traigent[mcp,analytics] or uv" in out.stderr


def test_the_launcher_is_posix_sh() -> None:
    assert LAUNCHER.read_text(encoding="utf-8").startswith("#!/bin/sh\n")


def test_the_launcher_is_executable_in_git() -> None:
    import subprocess

    out = subprocess.run(
        ["git", "ls-files", "-s", "--", "bin/traigent-analytics-launcher"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    ).stdout
    if not out:  # not a git checkout (sdist/zip): fall back to the filesystem bit
        import os

        assert os.access(LAUNCHER, os.X_OK)
    else:
        assert out.startswith("100755"), out


def test_credentials_are_forwarded_by_reference_never_written_into_the_file() -> None:
    env = _servers()[SERVER_NAME]["env"]
    assert env["TRAIGENT_PLUGIN_API_KEY"] == "${user_config.traigent_api_key}"
    assert env["TRAIGENT_PLUGIN_BACKEND_URL"] == "${user_config.traigent_backend_url}"
    text = MCP_JSON.read_text(encoding="utf-8")
    assert not re.search(r"\$\{(?!user_config\.|CLAUDE_PLUGIN_ROOT\})", text), "no ${ENV} refs"
    assert not re.search(r"\btg_[A-Za-z0-9_-]{8,}", text)
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["userConfig"]["traigent_api_key"]["sensitive"] is True


def _env_printing_launcher(tmp_path: Path, env: dict, path_extra: str = ":/usr/bin:/bin"):
    import subprocess

    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "uvx"
    stub.write_text(
        '#!/bin/sh\necho "KEY=${TRAIGENT_API_KEY-unset}"\n'
        'echo "URL=${TRAIGENT_BACKEND_URL-unset}"\n'
        'echo "PK=${TRAIGENT_PLUGIN_API_KEY-unset}"\n'
        'echo "API_URL=${TRAIGENT_API_URL-unset}"\n'
        'echo "JWT=${TRAIGENT_JWT_TOKEN-unset}"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    full = {"PATH": f"{bindir}{path_extra}", **env}
    return subprocess.run(
        ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in full.items()], "/bin/sh", str(LAUNCHER)],
        capture_output=True, text=True, check=False, timeout=20,
    )


_MATRIX = list(itertools.product(("pk", ""), ("https://pb.example", ""), ("ik", ""), ("https://ib.example", "")))


@pytest.mark.parametrize("pk,pb,ik,ib", _MATRIX)
def test_launcher_pairing_matrix(tmp_path: Path, pk: str, pb: str, ik: str, ib: str) -> None:
    env = {"TRAIGENT_PLUGIN_API_KEY": pk, "TRAIGENT_PLUGIN_BACKEND_URL": pb}
    if ik:
        env["TRAIGENT_API_KEY"] = ik
    if ib:
        env["TRAIGENT_BACKEND_URL"] = ib
    out = _env_printing_launcher(tmp_path, env)
    if pk and not pb:
        assert out.returncode == 1 and out.stdout == ""
        assert "backend URL is empty; set the backend URL there too" in out.stderr
        assert pk not in out.stderr
    elif pk:
        assert out.returncode == 0
        assert f"KEY={pk}\n" in out.stdout and f"URL={pb}\n" in out.stdout
        assert "ib.example" not in out.stdout + out.stderr and "KEY=ik" not in out.stdout
    else:
        # plugin key empty: plugin backend ignored, inherited env untouched
        assert out.returncode == 0
        assert f"KEY={ik or 'unset'}\n" in out.stdout
        assert f"URL={ib or 'unset'}\n" in out.stdout


def test_plugin_pair_unsets_other_backend_selectors(tmp_path: Path) -> None:
    out = _env_printing_launcher(
        tmp_path,
        {
            "TRAIGENT_PLUGIN_API_KEY": "k",
            "TRAIGENT_PLUGIN_BACKEND_URL": "https://pb.example",
            "TRAIGENT_API_URL": "https://other.example",
            "TRAIGENT_JWT_TOKEN": "jwt",
        },
    )
    assert out.returncode == 0
    assert "API_URL=unset" in out.stdout and "JWT=unset" in out.stdout


@pytest.mark.parametrize("backend", ["   ", "pb.example", "ftp://pb.example", "https://", "https:///api", "http:///", "https://?q", "https://#f", "http://:443", "\t"])
def test_plugin_key_with_blank_or_schemeless_backend_is_refused(tmp_path: Path, backend: str) -> None:
    out = _env_printing_launcher(
        tmp_path, {"TRAIGENT_PLUGIN_API_KEY": "k", "TRAIGENT_PLUGIN_BACKEND_URL": backend}
    )
    assert out.returncode == 1 and out.stdout == ""


def test_plugin_values_are_trimmed(tmp_path: Path) -> None:
    out = _env_printing_launcher(
        tmp_path,
        {"TRAIGENT_PLUGIN_API_KEY": " k \n", "TRAIGENT_PLUGIN_BACKEND_URL": " https://pb.example \n"},
    )
    assert "KEY=k\n" in out.stdout and "URL=https://pb.example\n" in out.stdout


def test_interior_whitespace_is_preserved(tmp_path: Path) -> None:
    out = _env_printing_launcher(
        tmp_path,
        {"TRAIGENT_PLUGIN_API_KEY": " a b ", "TRAIGENT_PLUGIN_BACKEND_URL": "https://pb.example/x y"},
    )
    assert "KEY=a b\n" in out.stdout and "URL=https://pb.example/x y\n" in out.stdout


@pytest.mark.parametrize(
    "backend, shown",
    [
        ("https://user:password@pb.example:8443/api/v1?token=x#frag", None),
        ("https://pb.example:8443/path?token=x", "https://pb.example:8443"),
        ("https://u:p/ss@pb.example/", None),
        ("https://u:pw@/x?token=x", None),
    ],
)
def test_launcher_logs_only_scheme_host_port_never_credentials(tmp_path: Path, backend: str, shown) -> None:
    out = _env_printing_launcher(
        tmp_path, {"TRAIGENT_PLUGIN_API_KEY": "k", "TRAIGENT_PLUGIN_BACKEND_URL": backend}
    )
    for secret in ("user", "password", "token", "x#", "frag", "/api", "u:p", "ss@", "pw"):
        assert secret not in out.stderr
    if shown:
        assert f"using backend {shown}\n" in out.stderr
    else:
        assert "URL not shown" in out.stderr


def test_launcher_needs_no_external_tools_on_path(tmp_path: Path) -> None:
    out = _env_printing_launcher(
        tmp_path,
        {"TRAIGENT_PLUGIN_API_KEY": " k ", "TRAIGENT_PLUGIN_BACKEND_URL": " https://pb.example "},
        path_extra="",
    )
    assert out.returncode == 0, out.stderr
    assert "KEY=k\n" in out.stdout and "URL=https://pb.example\n" in out.stdout


def test_no_key_branch_keeps_api_url_and_jwt(tmp_path: Path) -> None:
    out = _env_printing_launcher(
        tmp_path,
        {
            "TRAIGENT_PLUGIN_BACKEND_URL": "https://pb.example",
            "TRAIGENT_API_URL": "https://other.example",
            "TRAIGENT_JWT_TOKEN": "jwt",
        },
    )
    assert "API_URL=https://other.example\n" in out.stdout and "JWT=jwt\n" in out.stdout


def test_launcher_with_nothing_set_leaves_the_environment_alone(tmp_path: Path) -> None:
    out = _env_printing_launcher(tmp_path, {})
    assert out.returncode == 0 and "KEY=unset" in out.stdout and "URL=unset" in out.stdout


def test_backend_url_option_has_a_visible_cloud_default() -> None:
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    opt = manifest["userConfig"]["traigent_backend_url"]
    assert opt["default"] == "https://portal.traigent.ai"
    assert "self-hosted" in opt["title"]


def test_the_uvx_launcher_is_pinned_to_an_exact_version() -> None:
    launch = LAUNCHER.read_text(encoding="utf-8")
    assert re.search(r"traigent\[mcp,analytics\]==\d+\.\d+\.\d+'", launch), "pin uvx with =="
    assert not re.search(r"\btg_[A-Za-z0-9_-]{8,}", MCP_JSON.read_text(encoding="utf-8"))


def test_every_analytics_tool_a_skill_names_is_declared_or_has_a_fallback() -> None:
    named = {
        match
        for path in SKILLS.rglob("*.md")
        for match in TOOL_RE.findall(path.read_text(encoding="utf-8"))
    }
    assert "analytics_get_run_decision_brief" in named
    # The plugin ships the whole server, so every tool it serves is declared.
    assert SERVER_NAME in _servers()
    # The brief is the one tool the post-run decision depends on: it must also
    # have a no-MCP fallback in the skill that requires it.
    guidance = GUIDANCE.read_text(encoding="utf-8")
    assert "/api/v1/analytics/runs/{run_id}/decision-payload" in guidance
    assert "X-API-Key" in guidance and "X-Project-Id" in guidance
    for key in ("run_id", "project_id", "intent"):
        assert f"`{key}`" in guidance.split("No-MCP fallback")[1], key


def test_the_skills_say_the_plugin_loads_the_server() -> None:
    for path in (GUIDANCE, RESULTS):
        text = path.read_text(encoding="utf-8")
        assert "plugin ships" in text and ".mcp.json" in text, path.name
