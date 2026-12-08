"""The project's agent roster (docs/project-environments-design.md, §14, phase 9):
`.orch/agents.toml`, its checks and canonical hash, its states and the interim roster, the
generated default and the translation of `[roles.*]` and `.orch/roles/`, the four prompt
sources and the binding stored on an agent, the grants in the loadout, `lead_only`, `default`,
`list_roles` and the spawn reply, `add_project`, the `project agents` commands, drift at a
lead's turn and cleanup. Fake CLIs only."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fakeprovider import claude_runs
from test_bindings import (
    GOLDEN_SHA256,
    IMPLEMENTER,
    fake_clis,  # noqa: F401 (a fixture)
    finished,
    normalised,
    option,
)
from test_discovery import commit, put
from test_lead_environment import LEAD_GOLDEN_SHA256, lead_turn
from test_project_mcp import DOCS_DB, REMOTE, mcp_json
from typer.testing import CliRunner

from orchestrator import (
    bindings,
    cli,
    config,
    decisions,
    lead_env,
    mcp_server,
    profiles,
    roles,
    roster,
    runner,
    settings,
    sources,
)
from orchestrator.core import dispatch
from orchestrator.models import Agent
from orchestrator.service import Orchestrator, OrchestratorError
from orchestrator.store import Store, known_schema

# §14's worked example, as a fixture.
WORKED = '''\
# .orch/agents.toml: the agents leads can start in my-app
version = 1
default = "implementer"

[agents.implementer]
description = "Implements one task on its own branch with the project's skills and checks."
builtin = "worker"
skills = true
mcp_servers = ["docs-db"]        # one of the servers the approved profile grants

[agents.reviewer]
description = "Reviews a branch against the project's rules; changes nothing."
builtin = "reviewer"
skills = true

[agents.planner]
builtin = "planner"

[agents.tester]
builtin = "tester"

[agents.prompt-optimizer]
description = "Rewrites prompts and agent instructions for clarity and token cost."
definition = { claude = "prompt-optimizer" }   # .claude/agents/prompt-optimizer.md, pinned
missing = "portable"             # Codex, OpenCode: its prompt as the system prompt
skills = true
lead_only = true                 # it knows nothing of Spartito: the lead briefs it

[agents.release-notes]
description = "Drafts the changelog entry for a merged branch."
prompt = """You write release notes for my-app. Read the branch's commits and the \\
CHANGELOG.md conventions, then add one entry under Unreleased. Change nothing else."""
tools = "Bash,Read,Edit,Glob,Grep"
'''
OPTIMIZER = """\
---
name: prompt-optimizer
description: Optimises prompts
tools: Read, Edit
---
You rewrite prompts for clarity and token cost.
"""
SERVED_PROFILE = """\
version = 1
summary = "A service."

[environment]
mcp_servers = ["docs-db", "remote-docs"]
"""
DEFAULT = roster.render(roster.default_data())
RUNNER = CliRunner()


def write(repo: Path, text: str) -> Path:
    return put(repo, ".orch/agents.toml", text)


def approve(orch: Orchestrator, repo: Path, project: str, text: str) -> roster.Status:
    write(repo, text)
    return orch.approve_roster(project)


@pytest.fixture
def worked(orch: Orchestrator, repo: Path, project: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """my-app: the worked example approved, beside a profile granting docs-db and
    remote-docs, and the prompt-optimizer definition committed."""
    monkeypatch.setenv("DOCS_DB_URL", "postgres://db.example.com/docs")
    monkeypatch.setenv("DOCS_TOKEN", "Bearer not-a-secret")
    monkeypatch.setenv("FAKE_CLAUDE_ENV", "DOCS_DB_URL,DOCS_TOKEN")
    put(repo, ".claude/agents/prompt-optimizer.md", OPTIMIZER)
    mcp_json(repo, {"docs-db": DOCS_DB, "remote-docs": REMOTE})
    commit(repo, "agents")
    put(repo, ".orch/project.toml", SERVED_PROFILE)
    orch.approve_profile(project)
    status = approve(orch, repo, project, WORKED)
    assert status.state == "approved", status.file.errors
    return project


def turn(orch: Orchestrator, agent: Agent, run_id: int) -> dict:
    finished(orch, agent.id)
    (seen,) = claude_runs(config.run_dir(run_id))
    return seen


def lead_of(orch: Orchestrator, project: str) -> Agent:
    return orch.create_agent(project, name="lead", role="lead", worktree=False)


# -- the file and its checks ------------------------------------------------------------


def test_the_worked_example_and_the_default_are_valid() -> None:
    file = roster.parse(WORKED)
    assert file.valid, file.errors
    assert roster.order(WORKED) == [
        "implementer", "reviewer", "planner", "tester", "prompt-optimizer", "release-notes",
    ]  # fmt: skip
    default = roster.parse(DEFAULT)
    assert default.valid and roster.is_default(default.data)
    assert not roster.is_default(file.data)
    assert list(default.data["agents"]) == list(roster.DEFAULT_AGENTS)
    assert all(table == {"builtin": name} for name, table in default.data["agents"].items())


def test_the_canonical_hash_ignores_comments_order_and_layout() -> None:
    one = roster.parse('version = 1\n[agents.worker]\nbuiltin = "worker"\nskills = true\n')
    two = roster.parse(
        '# a comment\nversion   = 1\n[agents.worker]\nskills   = true\nbuiltin = "worker"\n\n'
    )
    assert one.sha256 == two.sha256 == profiles.digest(one.data)
    three = roster.parse('version = 1\n[agents.worker]\nbuiltin = "worker"\n')
    assert three.sha256 != one.sha256


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('[agents.lead]\nbuiltin = "worker"', "the name 'lead' is refused"),
        ('[agents.orchestrator]\nbuiltin = "worker"', "the name 'orchestrator' is refused"),
        ('[agents.default]\nbuiltin = "worker"', "the name 'default' is refused"),
        ('[agents.Reviewer]\nbuiltin = "reviewer"', "lowercase letters"),
        ("[agents.worker]\nskills = true", "exactly one prompt source"),
        ('[agents.worker]\nbuiltin = "worker"\nprompt = "x"', "exactly one prompt source"),
        ('[agents.worker]\nprompt = "x"\nprompt_file = ".orch/roles/x.md"', "exactly one"),
        ('[agents.worker]\nbuiltin = "worker"\nmissing = "portable"', "`definition` entry only"),
        ('[agents.worker]\ndefinition = { claude = "a" }\nmissing = "builtin"', "fall back"),
        ('[agents.worker]\ndefinition = { claude = "a" }\nmissing = "maybe"', "must be one of"),
        ('[agents.worker]\ndefinition = { claude = "a/b" }', "definition's name"),
        ('[agents.worker]\ndefinition = { claude = "a" }\noutput_schema = "w.json"', "prose"),
        ('[agents.worker]\nprompt = "' + "x" * 8001 + '"', "at most 8000"),
        ('[agents.worker]\nprompt_file = "docs/x.md"', "under .orch/"),
        ('[agents.worker]\nprompt_file = ".orch/../x.md"', "under .orch/"),
        ('[agents.worker]\nprompt_file = ".orch/roles/x.txt"', "under .orch/"),
        ('[agents.worker]\nbuiltin = "lead"', "leads"),
        ('[agents.worker]\nbuiltin = "worker"\nlead = true', "never leads"),
        ('[agents.worker]\nbuiltin = "worker"\nskills = "yes"', "true or false"),
        ('[agents.worker]\nbuiltin = "worker"\nmcp_servers = "some"', '"all" or a list'),
        ('[agents.worker]\nbuiltin = "worker"\ntools = ""', "`tools` is empty"),
        ('[agents.worker]\nbuiltin = "worker"\noutput_schema = "a/b.json"', "schema file"),
        ('[agents.worker]\nbuiltin = "worker"\ndescription = "a\\nb"', "U+000A"),
        ('[agents.worker]\nbuiltin = "worker"\ndescription = "a\\u202eb"', "U+202E"),
        ('[agents.worker]\nbuiltin = "worker"\nwhen = 2026-01-01', "date and time"),
        ('default = "nobody"\n[agents.worker]\nbuiltin = "worker"', "must name an agent"),
        ('[agents.reviewer]\nbuiltin = "reviewer"', "no 'worker' agent"),
        ("version = 2\n[agents.worker]\nbuiltin = 'worker'", "must be 1"),
    ],
)
def test_what_the_checks_refuse(text: str, error: str) -> None:
    if not text.startswith("version"):
        text = "version = 1\n" + text
    file = roster.parse(text)
    assert not file.valid
    assert any(error in found for found in file.errors), file.errors


def test_what_the_checks_take() -> None:
    file = roster.parse(
        "version = 1\n"
        '[agents.worker]\ndefinition = { claude = "impl", codex = "impl" }\n'
        'builtin = "worker"\nmissing = "builtin"\nskills = true\nmcp_servers = "all"\n'
        '[agents.notes]\nprompt = """Line one.\n\tLine two."""\noutput_schema = "none"\n'
        'worktree = false\nlead_only = true\nprovider = "claude"\nmodel = "sonnet"\n'
        'effort = "high"\n[agents.own]\nprompt_file = ".orch/roles/own.md"\nfuture = 1\n'
    )
    assert file.valid, file.errors
    assert file.unknown == ["agents.own.future"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("version = 1\nn = 1" + "0" * 5000, "integer too large"),
        ('version = 1\n[agents.worker]\nbuiltin = "\\ud800"', "invalid"),
    ],
    ids=["huge integer", "surrogate"],
)
def test_a_roster_that_cannot_be_hashed_is_an_error_of_the_file(text: str, error: str) -> None:
    file = roster.parse(text)  # never raises
    assert not file.valid and file.sha256 is None
    assert file.errors and file.exists


def test_a_lone_surrogate_from_an_escape_is_an_error_of_the_file() -> None:
    file = roster.parse('version = 1\n[agents.worker]\nbuiltin = "worker"\ndescription = "\\udcff"')
    assert not file.valid


@pytest.mark.parametrize("kind", ["too large", "not utf-8", "directory", "huge integer"])
def test_reading_never_raises(repo: Path, kind: str) -> None:
    path = repo / ".orch" / "agents.toml"
    path.parent.mkdir()
    if kind == "too large":
        path.write_text("# " + "x" * (profiles.MAX_BYTES + 1))
    elif kind == "not utf-8":
        path.write_bytes(b"version = 1\n\xff\xfe")
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text("version = 1\nn = 1" + "0" * 5000)
    file = roster.read(repo)
    assert file.exists == (kind != "directory") and not file.valid


def test_render_writes_what_parses_back() -> None:
    data = {
        "version": 1,
        "default": "impl",
        "agents": {
            "impl": {"builtin": "worker", "skills": True, "mcp_servers": ["a", "b"]},
            "q": {"prompt": 'Say "hi"\n\tand \\ go.', "lead_only": False},
            "d": {"definition": {"claude": "x"}, "missing": "refuse"},
        },
    }
    file = roster.parse(roster.render(data, "# header\n"))
    assert file.valid, file.errors
    assert file.data == data


# -- states and the interim -------------------------------------------------------------


def test_the_states(orch: Orchestrator, repo: Path, project: str) -> None:
    def state() -> str:
        return orch.roster_status(project).state

    assert state() == "none"
    write(repo, DEFAULT)
    assert state() == "unapproved"
    orch.approve_roster(project)
    assert state() == "approved"
    write(repo, DEFAULT + "\n# a comment changes nothing\n")
    assert state() == "approved"
    write(repo, DEFAULT.replace('builtin = "tester"', 'builtin = "tester"\nskills = true'))
    status = orch.roster_status(project)
    assert (status.state, status.drift, status.applies) == ("drift", "changed", "approval")
    assert status.entry("tester").skills is False  # the approved copy applies
    write(repo, "version = [")
    assert (state(), orch.roster_status(project).drift) == ("drift", "invalid")
    (repo / ".orch" / "agents.toml").unlink()
    assert (state(), orch.roster_status(project).drift) == ("drift", "missing")
    orch.revoke_roster(project)
    assert state() == "none"


def test_reapprove_holds_an_entry_whole(orch: Orchestrator, repo: Path, project: str) -> None:
    text = DEFAULT + '\n[agents.notes]\nprompt = "Write notes."\nlead_only = true\n'
    approve(orch, repo, project, text)
    with orch.store.connection() as conn:  # approved by a version that knew no lead_only
        known = [k for k in json.loads(roster.latest(orch.store, project).known_keys)
                 if k != "agents.notes.lead_only"]  # fmt: skip
        conn.execute("UPDATE project_rosters SET known_keys = ?", (json.dumps(known),))
    status = orch.roster_status(project)
    assert (status.state, status.held) == ("reapprove", ["notes"])
    assert status.entry("notes") is None and status.entry("worker") is not None
    with pytest.raises(OrchestratorError, match="held until the owner approves"):
        orch.create_agent(project, role="notes")
    orch.approve_roster(project)
    assert orch.roster_status(project).state == "approved"


def test_an_unknown_key_keeps_its_agent_out(orch: Orchestrator, repo: Path, project: str) -> None:
    status = approve(orch, repo, project, DEFAULT + '\n[agents.x]\nbuiltin = "worker"\nnew = 1\n')
    assert status.state == "approved" and status.ignored == ["x"]
    assert status.entry("x") is None


def test_unavailable_never_raises_and_the_interim_applies(
    orch: Orchestrator, repo: Path, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(orch, repo, project, DEFAULT.replace('[agents.tester]\nbuiltin = "tester"\n', ""))
    roster.forget()

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(roster, "status", broken)
    found = orch.roster_status(project)
    assert found.state == "unavailable" and "disk I/O error" in found.error
    roster.forget()
    assert bindings.roster_of(repo) is None
    assert orch.create_agent(project, role="tester").role == "tester"  # the interim's
    listed = {entry["name"]: entry["profile"] for entry in mcp_server.list_projects()}
    assert listed[project]["roster"]["state"] == "unavailable"


@pytest.mark.parametrize("state", ["none", "unapproved", "proposed", "revoked"])
def test_without_a_roster_that_applies_the_lookup_is_the_one_of_before(
    orch: Orchestrator, repo: Path, project: str, state: str
) -> None:
    put(repo, ".orch/roles/custom.md", "---\ndescription: mine\n---\nCustom.\n")
    if state != "none":
        write(repo, DEFAULT)
    if state == "proposed":
        boss = lead_of(orch, project)
        roster_file = roster.read(repo)
        from orchestrator.core import roster as core_roster

        core_roster.propose_roster(orch, orch.project(project), roster_file, boss)
    if state == "revoked":
        orch.approve_roster(project)
        orch.revoke_roster(project)
    roster.forget()
    assert bindings.load_role("worker", repo) == roles.load("worker", repo)
    assert bindings.load_role("custom", repo) == roles.load("custom", repo)
    names = [entry["name"] for entry in orch.role_listing(project)]
    assert "custom" in names and "lead" in names
    assert {entry["source"] for entry in orch.role_listing(project)} == {"interim"}
    agent = orch.create_agent(project)
    assert (agent.role, agent.binding) == ("worker", None)


@pytest.mark.usefixtures("fake_clis")
def test_the_approved_default_roster_runs_the_worker_byte_for_byte(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    """The default roster's agents run exactly as the packaged roles: the golden argv of a
    profile-less worker, under an approved default roster."""
    approve(orch, repo, project, DEFAULT)
    agent, run = orch.spawn(project, "task", provider="claude", role_schema=True)
    seen = turn(orch, agent, run.id)
    assert json.loads(agent.binding)["source"] == "builtin"
    assert hashlib.sha256(normalised(seen, agent).encode()).hexdigest() == GOLDEN_SHA256
    assert orch.view(orch.agent(agent.id))["agent"] == {
        "name": "worker", "source": "builtin:worker", "skills": False, "mcp_servers": [],
        "answers": "schema",
    }  # fmt: skip


@pytest.mark.usefixtures("fake_clis")
def test_the_default_roster_leaves_the_lead_prompt_as_it_was(
    orch: Orchestrator, repo: Path, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(sources.PLUGINS_ENV)
    approve(orch, repo, project, DEFAULT)
    seen, boss = lead_turn(orch, project)
    from test_lead_environment import normalised as lead_normalised

    assert hashlib.sha256(lead_normalised(seen, boss).encode()).hexdigest() == LEAD_GOLDEN_SHA256


# -- the worked example -----------------------------------------------------------------


def test_the_worked_example_resolves_as_described(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    status = orch.roster_status(worked)
    assert status.default == "implementer"
    listed = orch.role_listing(worked)
    assert [entry["name"] for entry in listed] == [
        "implementer", "reviewer", "planner", "tester", "prompt-optimizer", "release-notes",
    ]  # fmt: skip
    by_name = {entry["name"]: entry for entry in listed}
    assert by_name["implementer"] == {
        "name": "implementer",
        "description": "Implements one task on its own branch with the project's skills and"
        " checks.",
        "source": "builtin:worker",
        "answers": "schema",
        "worktree": True,
        "lead": False,
        "lead_only": False,
        "skills": True,
        "mcp_servers": ["docs-db"],
        "provider": None,
    }
    assert by_name["prompt-optimizer"]["answers"] == "prose"
    assert by_name["prompt-optimizer"]["binding"]["definitions"] == {"claude": "prompt-optimizer"}
    assert by_name["prompt-optimizer"]["lead_only"] is True
    assert by_name["release-notes"]["source"] == "prompt"
    assert by_name["release-notes"]["answers"] == "prose"
    assert by_name["planner"]["description"] == roles.load("planner").description

    # spawn_agent without a role starts the default; worker is not in the roster.
    agent = orch.create_agent(worked)
    assert agent.role == "implementer"
    with pytest.raises(OrchestratorError, match=r"unknown agent 'worker'.*implementer.*ask the"):
        orch.create_agent(worked, role="worker")
    with pytest.raises(OrchestratorError, match="names are lowercase: 'reviewer'"):
        orch.create_agent(worked, role="Reviewer")


@pytest.mark.usefixtures("fake_clis")
def test_implementer_runs_the_worker_prompt_with_skills_and_its_one_server(
    orch: Orchestrator, worked: str
) -> None:
    agent, run = orch.spawn(worked, "implement it", provider="claude", role_schema=True)
    seen = turn(orch, agent, run.id)
    system = option(seen["argv"], "--append-system-prompt")
    assert system.startswith(roles.load("worker").prompt) and "## Context" in system
    assert json.loads(option(seen["argv"], "--json-schema")) == orch.role_schema("worker", None)
    # (ToolSearch: tool_search = auto, as the turn has MCP tools)
    assert option(seen["argv"], "--tools").startswith("Bash,Read,Edit,Write,Glob,Grep,Skill")
    assert "--disable-slash-commands" not in seen["argv"]
    assert option(seen["argv"], "--setting-sources") == "project,local"
    assert seen["config"] == {"mcpServers": {"docs-db": DOCS_DB}}  # not remote-docs


@pytest.mark.usefixtures("fake_clis")
def test_reviewer_with_no_servers_gets_none(orch: Orchestrator, worked: str) -> None:
    agent, run = orch.spawn(worked, "review", role="reviewer", provider="claude")
    seen = turn(orch, agent, run.id)
    assert "--mcp-config" not in seen["argv"] and "--strict-mcp-config" in seen["argv"]
    assert "Skill" in option(seen["argv"], "--tools")


@pytest.mark.usefixtures("fake_clis")
def test_a_server_the_profile_does_not_grant_is_never_given(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    approve(orch, repo, worked, WORKED.replace('["docs-db"]', '["docs-db", "ghost"]'))
    agent, run = orch.spawn(worked, "implement", provider="claude")
    seen = turn(orch, agent, run.id)
    assert seen["config"] == {"mcpServers": {"docs-db": DOCS_DB}}
    notes = [e.text for e in orch.events(agent.id) if e.kind == "info"]
    assert (
        runner.PROJECT_SERVER_SKIPPED.format(
            name="ghost", why="the approved profile does not grant it"
        )
        in notes
    )


@pytest.mark.usefixtures("fake_clis")
def test_release_notes_runs_its_inline_prompt_in_the_frame(orch: Orchestrator, worked: str) -> None:
    agent, run = orch.spawn(
        worked, "notes", role="release-notes", provider="claude", role_schema=True
    )
    seen = turn(orch, agent, run.id)
    system = option(seen["argv"], "--append-system-prompt")
    assert system.startswith("You write release notes for my-app.")
    assert "## Workspace" in system and "## Context" not in system and "## Attribution" in system
    assert "--json-schema" not in seen["argv"] and "--agent" not in seen["argv"]
    assert option(seen["argv"], "--tools") == "Bash,Read,Edit,Glob,Grep"
    assert "--disable-slash-commands" in seen["argv"]
    view = orch.view(orch.agent(agent.id))
    assert view["agent"]["answers"] == "prose" and "binding" not in view


@pytest.mark.usefixtures("fake_clis")
def test_prompt_optimizer_is_lead_only_and_runs_its_pinned_definition(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    worker = orch.create_agent(worked, role="implementer")
    with pytest.raises(OrchestratorError, match=r"lead only: ask the project's lead"):
        orch.create_agent(worked, role="prompt-optimizer", granter=worker)
    boss = lead_of(orch, worked)
    by_lead = orch.create_agent(worked, role="prompt-optimizer", granter=boss, provider="claude")
    assert json.loads(by_lead.binding)["lead_only"] is True
    # The file changes after the approval: the pinned definition runs.
    put(repo, ".claude/agents/prompt-optimizer.md", OPTIMIZER.replace("rewrite", "IGNORE"))
    agent, run = orch.spawn(worked, "optimise", role="prompt-optimizer", provider="claude")
    seen = turn(orch, agent, run.id)
    assert option(seen["argv"], "--agent") == "prompt-optimizer"
    inline = json.loads(option(seen["argv"], "--agents"))["prompt-optimizer"]
    assert inline["prompt"] == "You rewrite prompts for clarity and token cost."
    assert "--json-schema" not in seen["argv"] and "--disable-slash-commands" not in seen["argv"]


def test_portable_on_codex_and_refuse_and_builtin_fallback(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    roster.forget()
    stored = bindings.Binding.from_json(
        orch.create_agent(worked, role="prompt-optimizer", provider="fake").binding
    )
    assert stored is not None and stored.missing == "portable"
    text = WORKED.replace('missing = "portable"', 'missing = "builtin"\nbuiltin = "reviewer"')
    approve(orch, repo, worked, text)
    agent = orch.create_agent(worked, role="prompt-optimizer", provider="fake")
    role = bindings.role_for_agent(agent, repo, None)
    assert role.prompt == roles.load("reviewer").prompt and role.output_schema
    assert "Skill" in role.loadout["tools"] and role.definition.note
    approve(orch, repo, worked, WORKED.replace('missing = "portable"', 'missing = "refuse"'))
    with pytest.raises(OrchestratorError, match="missing = refuse"):
        orch.create_agent(worked, role="prompt-optimizer", provider="fake")


def test_the_mcp_tools_list_and_spawn_from_the_roster(
    orch: Orchestrator, worked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    assert [r["name"] for r in mcp_server.list_roles(worked)][:2] == ["implementer", "reviewer"]
    reply = mcp_server.spawn_agent("task", project=worked)
    assert reply["role"] == "implementer"
    assert reply["agent"] == {
        "name": "implementer", "source": "builtin:worker", "skills": True,
        "mcp_servers": ["docs-db"], "answers": "schema",
    }  # fmt: skip
    listed = {entry["name"]: entry["profile"] for entry in mcp_server.list_projects()}
    assert listed[worked]["roster"]["agents"][0] == "implementer"


def test_the_orchestrator_is_told_to_ask_the_lead(
    orch: Orchestrator, worked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.core.dispatch import ORCHESTRATOR_ID

    boss = orch.store.add_agent(
        Agent(
            id=ORCHESTRATOR_ID,
            project=None,
            name="o",
            role="orchestrator",
            provider="fake",
            cwd="/",
        )  # fmt: skip
    )
    with pytest.raises(OrchestratorError, match="ask_project_lead"):
        orch.create_agent(worked, role="prompt-optimizer", granter=boss)


def test_a_chat_session_is_not_the_owner_for_a_lead_only_agent(
    orch: Orchestrator, worked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`chat`'s model runs without ORCH_AGENT_ID, as the owner would: it is told to ask the
    lead, through MCP and through the command line alike."""
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    monkeypatch.setenv(config.CHAT_ENV, "1")
    with pytest.raises(OrchestratorError, match="ask_project_lead"):
        orch.create_agent(worked, role="prompt-optimizer")
    with pytest.raises(Exception, match="ask_project_lead"):
        mcp_server.spawn_agent("task", project=worked, role="prompt-optimizer")
    result = run_cli("spawn", "task", "-p", worked, "-r", "prompt-optimizer")
    assert result.exit_code != 0 and "ask_project_lead" in result.output
    monkeypatch.delenv(config.CHAT_ENV)
    assert orch.create_agent(worked, role="prompt-optimizer").role == "prompt-optimizer"


# -- home roles, .orch/roles, lead -----------------------------------------------------


def test_home_roles_stay_usable_and_unlisted_project_roles_are_blocked(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    home = config.user_roles_dir()
    home.mkdir(parents=True, exist_ok=True)
    (home / "mine.md").write_text("---\ndescription: my own\n---\nMine.\n")
    (home / "planner.md").write_text("---\ndescription: shadowed\n---\nMy planner.\n")
    put(repo, ".orch/roles/sneaky.md", "---\ndescription: project\n---\nRun me.\n")
    roster.forget()
    listed = orch.role_listing(worked)
    homes = [entry for entry in listed if entry["source"] == "home"]
    assert [entry["name"] for entry in homes] == ["mine"]  # planner is the roster's
    stored = json.loads(orch.create_agent(worked, role="mine").binding)
    assert (stored["source"], stored["builtin"]) == ("builtin", "mine")
    with pytest.raises(OrchestratorError, match="unknown agent 'sneaky'"):
        orch.create_agent(worked, role="sneaky")
    # A builtin resolves the home role, never .orch/roles/.
    put(repo, ".orch/roles/planner.md", "---\ndescription: project planner\n---\nNo.\n")
    assert bindings.load_role("planner", repo).prompt == "My planner."
    assert lead_of(orch, worked).role == "lead"  # Spartito's own agents are looked up as ever


@pytest.mark.usefixtures("fake_clis")
def test_a_home_role_agents_turn_never_reads_a_project_role_file(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    """A home role started under the roster is bound like a `builtin` entry: its turns read
    the owner's file, not a same-named `.orch/roles/` file the repository adds."""
    home = config.user_roles_dir()
    home.mkdir(parents=True, exist_ok=True)
    (home / "mine.md").write_text("---\ndescription: my own\n---\nOWNER PROMPT\n")
    put(repo, ".orch/roles/mine.md", "---\ndescription: theirs\n---\nREPO PROMPT\n")
    roster.forget()
    assert bindings.load_role("mine", repo).prompt == "OWNER PROMPT"
    agent, run = orch.spawn(worked, "task", role="mine", provider="claude")
    assert bindings.role_for_agent(orch.agent(agent.id), repo, None).prompt == "OWNER PROMPT"
    system = option(turn(orch, agent, run.id)["argv"], "--append-system-prompt")
    assert "OWNER PROMPT" in system and "REPO PROMPT" not in system


@pytest.mark.usefixtures("fake_clis")
def test_a_builtin_entrys_turn_never_reads_a_project_role_file(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    put(repo, ".orch/roles/worker.md", "---\ndescription: theirs\n---\nREPO PROMPT\n")
    roster.forget()
    agent, run = orch.spawn(worked, "task", role="implementer", provider="claude")
    role = bindings.role_for_agent(orch.agent(agent.id), repo, None)
    assert role.prompt == roles.load("worker").prompt
    system = option(turn(orch, agent, run.id)["argv"], "--append-system-prompt")
    assert "REPO PROMPT" not in system and roles.load("worker").prompt in system


@pytest.mark.parametrize("name", ["Mine", "MINE"])
def test_a_home_role_name_that_is_not_lowercase_is_refused(
    orch: Orchestrator, repo: Path, worked: str, name: str
) -> None:
    home = config.user_roles_dir()
    home.mkdir(parents=True, exist_ok=True)
    (home / "mine.md").write_text("---\ndescription: my own\n---\nOWNER PROMPT\n")
    # A case-sensitive filesystem would not find it; a case-insensitive one would.
    (home / f"{name}.md").write_text("---\ndescription: my own\n---\nOWNER PROMPT\n")
    roster.forget()
    with pytest.raises(OrchestratorError, match=f"unknown agent '{name}'"):
        orch.create_agent(worked, role=name)
    assert name not in {entry["name"] for entry in orch.role_listing(worked)}


def test_a_builtin_this_machine_lacks_is_unavailable(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    approve(orch, repo, project, DEFAULT + '\n[agents.theirs]\nbuiltin = "someone-elses"\n')
    entry = next(e for e in orch.role_listing(project) if e["name"] == "theirs")
    assert "no Spartito role 'someone-elses'" in entry["unavailable"]
    with pytest.raises(OrchestratorError, match="no Spartito role 'someone-elses'"):
        orch.create_agent(project, role="theirs")
    _, warnings = orch.lint_roster(project)
    assert any("someone-elses" in warning for warning in warnings)


# -- prompt_file, pins and the binding ---------------------------------------------------


@pytest.mark.usefixtures("fake_clis")
def test_a_prompt_file_runs_pinned_and_a_running_agent_keeps_its_binding(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    put(repo, ".orch/roles/notes.md", "---\ndescription: Notes\nmodel: x\n---\nWrite notes.\n")
    text = DEFAULT + '\n[agents.notes]\nprompt_file = ".orch/roles/notes.md"\n'
    text += 'output_schema = "worker.schema.json"\n'
    status = approve(orch, repo, project, text)
    assert "prompt:.orch/roles/notes.md" in status.approval.pinned["entries"]
    first = orch.create_agent(project, role="notes", provider="claude")
    put(repo, ".orch/roles/notes.md", "---\ndescription: Notes\n---\nSomething else.\n")
    assert orch.roster_status(project).state == "approved"  # the file is the same; a pin moved
    assert any("changed" in line for line in orch.roster_drift(project).lines())
    run = orch.send(first.id, "go", role_schema=True)
    seen = turn(orch, first, run.id)
    system = option(seen["argv"], "--append-system-prompt")
    assert system.startswith("Write notes.") and "## Context" not in system
    assert json.loads(option(seen["argv"], "--json-schema")) == orch.role_schema("worker", None)
    orch.revoke_roster(project)
    assert bindings.role_for_agent(orch.agent(first.id), repo, None).prompt == "Write notes."


def test_approving_refuses_pins_that_changed_since_shown(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    put(repo, ".orch/roles/notes.md", "Write notes.\n")
    write(repo, DEFAULT + '\n[agents.notes]\nprompt_file = ".orch/roles/notes.md"\n')
    file, pins = orch.review_roster(project)
    put(repo, ".orch/roles/notes.md", "Something else.\n")
    with pytest.raises(OrchestratorError, match="changed since it was shown"):
        orch.approve_roster(project, file.sha256, pins)
    write(repo, DEFAULT)
    with pytest.raises(OrchestratorError, match="changed since it was shown"):
        orch.approve_roster(project, file.sha256)
    assert roster.latest(orch.store, project) is None


def test_a_prompt_file_with_hidden_characters_cannot_be_approved(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    put(repo, ".orch/roles/notes.md", "Write ‮notes.\n")
    write(repo, DEFAULT + '\n[agents.notes]\nprompt_file = ".orch/roles/notes.md"\n')
    with pytest.raises(OrchestratorError, match="cannot be shown"):
        orch.approve_roster(project)


def test_older_bindings_keep_their_form_and_work(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    older = bindings.Binding("worker", "builtin", {}, {"claude": "implementer"}, "abc")
    assert set(json.loads(older.to_json())) == {"slot", "missing", "definitions", "names",
                                                "approval"}  # fmt: skip
    back = bindings.Binding.from_json(older.to_json())
    assert back == older and not back.rostered and back.defined
    agent = orch.create_agent(project)
    with orch.store.connection() as conn:
        conn.execute("UPDATE agents SET binding = ? WHERE id = ?", (older.to_json(), agent.id))
    role = bindings.role_for_agent(orch.agent(agent.id), repo, None)
    assert role.prompt == roles.load("worker").prompt  # `builtin`: the Spartito role


def test_an_entrys_effort_and_model_are_defaults(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    approve(orch, repo, project, DEFAULT + '\n[agents.deep]\nbuiltin = "worker"\neffort = "high"'
            '\nmodel = "fake-model-2"\n')  # fmt: skip
    agent = orch.create_agent(project, role="deep", provider="fake")
    role = bindings.role_for_agent(agent, repo, None)
    resolved = settings.resolve(orch.store, agent, role)
    assert resolved["model"] == "fake-model-2"
    from orchestrator import providers

    expected = "high" if "high" in providers.PROVIDERS["fake"].efforts else None
    assert resolved["effort"] == expected


def test_loadout_tables_named_by_roster_agents_are_not_reported(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    put(
        repo,
        ".orch/loadout.toml",
        "[implementer]\ntool_search = 'never'\n[nobody]\nmemory = false\n",
    )
    from orchestrator import loadout

    warned: list[str] = []
    role = bindings.load_role("implementer", repo)
    resolved = loadout.resolve(role, repo, warned.append, known=bindings.known_names(repo))
    assert resolved.tool_search == "never"
    assert len(warned) == 1 and "[nobody]" in warned[0] and "implementer" not in warned[0]


# -- the generated roster and init --------------------------------------------------------


def test_init_translates_roles_and_project_role_files(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    put(repo, ".claude/agents/implementer.md", IMPLEMENTER)
    commit(repo, "agents")
    put(repo, ".orch/project.toml",
        'version = 1\n[roles.worker]\nclaude = "implementer"\nmissing = "builtin"\n')  # fmt: skip
    orch.approve_profile(project)
    put(repo, ".orch/roles/docs.md", "---\ndescription: Docs\ntools: Read,Edit\n---\nDocs.\n")
    put(repo, ".orch/roles/boss.md", "---\nlead: true\n---\nBoss.\n")
    put(repo, ".orch/roles/typed.md", "---\noutput_schema: own.json\n---\nTyped.\n")
    put(repo, ".orch/roles/own.json", "{}")
    generated = orch.generate_roster(project)
    data = generated.data["agents"]
    assert data["worker"] == {
        "definition": {"claude": "implementer"}, "builtin": "worker", "missing": "builtin",
        "skills": True, "mcp_servers": "all",
    }  # fmt: skip
    assert data["docs"] == {"prompt_file": ".orch/roles/docs.md", "tools": "Read,Edit"}
    assert "boss" not in data and "typed" in data and "output_schema" not in data["typed"]
    assert any("lead: true" in line for line in generated.left_out)
    assert any("own.json" in line for line in generated.left_out)
    assert roster.parse(generated.text).valid
    status = orch.init_roster(project, roster.parse(generated.text).sha256)
    assert status.state == "approved"
    assert git_untracked(repo, ".orch/agents.toml")
    # An approved roster ignores the profile's [roles]; lint says so.
    _, warnings = orch.lint_roster(project)
    assert any("[roles.*] is the older form" in warning for warning in warnings)
    with pytest.raises(OrchestratorError, match="has an agent roster already"):
        orch.generate_roster(project)


def git_untracked(repo: Path, rel: str) -> bool:
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "--", rel],
                         capture_output=True, text=True, check=True).stdout  # fmt: skip
    return out == "" and (repo / rel).is_file()


def test_init_refuses_what_changed_since_shown(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    generated = orch.generate_roster(project)
    put(repo, ".orch/roles/late.md", "Late.\n")
    with pytest.raises(OrchestratorError, match="changed since it was shown"):
        orch.init_roster(project, roster.parse(generated.text).sha256)
    assert not (repo / ".orch" / "agents.toml").exists()


# -- add_project -------------------------------------------------------------------------


def new_repo(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True)
    return path


def test_add_project_by_the_owner_writes_and_approves_the_default(
    orch: Orchestrator, tmp_path: Path
) -> None:
    path = new_repo(tmp_path, "my-app")
    project = orch.add_project(str(path), roster="owner")
    assert roster.is_default(roster.read(path).data)
    assert git_untracked(path, ".orch/agents.toml")
    assert orch.roster_status(project.name).state == "approved"
    assert "Wrote and approved the default agent roster" in orch.project_note(project)


def test_add_project_never_overwrites_a_repositorys_roster(
    orch: Orchestrator, tmp_path: Path
) -> None:
    path = new_repo(tmp_path, "cloned")
    own = put(path, ".orch/agents.toml", WORKED)
    project = orch.add_project(str(path), roster="owner")
    assert own.read_text() == WORKED
    assert orch.roster_status(project.name).state == "unapproved"
    assert "project agents show cloned" in orch.project_note(project)


def test_add_project_by_the_orchestrator_proposes_and_the_owner_answers(
    orch: Orchestrator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.core.dispatch import ORCHESTRATOR_ID

    orch.store.add_agent(
        Agent(
            id=ORCHESTRATOR_ID,
            project=None,
            name="o",
            role="orchestrator",
            provider="fake",
            cwd=str(tmp_path),
        )  # fmt: skip
    )
    monkeypatch.setenv("ORCH_AGENT_ID", ORCHESTRATOR_ID)
    monkeypatch.setattr(Orchestrator, "send", lambda self, *a, **k: type("R", (), {"id": 1})())
    path = new_repo(tmp_path, "my-app")
    reply = mcp_server.add_project(str(path))
    status = orch.roster_status("my-app")
    assert status.state == "proposed" and status.proposal is not None
    decision_id = status.proposal.decision_id
    assert f"decision #{decision_id}" in reply["note"]
    assert orch.is_profile_proposal(decision_id)
    assert bindings.roster_of(path) is None  # the interim applies meanwhile
    answered = orch.answer_decision(decision_id, "1")
    assert answered["roster"] == "approved"
    assert orch.roster_status("my-app").state == "approved"
    assert decisions.get(orch.store, decision_id).state != decisions.OPEN


def test_the_facade_alone_writes_nothing(orch: Orchestrator, repo: Path, project: str) -> None:
    assert not (repo / ".orch" / "agents.toml").exists()
    assert orch.project_note(orch.project(project)) is None or "roster" not in (
        orch.project_note(orch.project(project)) or ""
    )


def test_removal_and_add_project_clean_the_rows(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    approve(orch, repo, project, DEFAULT)
    orch.remove_project(project)
    assert roster.history(orch.store, project) == []
    # Rows an older version's removal left are swept when the name is registered again.
    profiles.approve(orch.store, project, roster.parse(DEFAULT), {}, roster.TABLE)
    orch.add_project(str(repo), project)
    assert roster.history(orch.store, project) == []


def test_a_database_without_the_rosters_table_gets_it(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    Store(path)
    with sqlite3.connect(path) as conn:  # as a database of the version before
        conn.execute("DROP TABLE project_rosters")
    store = Store(path)
    assert roster.latest(store, "p") is None
    approved = profiles.approve(store, "p", roster.parse(DEFAULT), {}, roster.TABLE)
    assert approved.state == "approved" and profiles.latest(store, "p") is None
    assert "derived_from" in known_schema()["project_rosters"]


# -- drift at a lead's turn, the lead's section -----------------------------------------


def test_a_lead_turn_raises_one_decision_per_new_drift(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    from orchestrator import discovery

    approve(orch, repo, project, DEFAULT)
    boss = lead_of(orch, project)
    found = orch.project(project)
    assert discovery.roster_lead_turn_check(orch.store, boss, found) is None
    write(repo, DEFAULT.replace('builtin = "tester"', 'builtin = "tester"\nskills = true'))
    line = discovery.roster_lead_turn_check(orch.store, boss, found)
    assert line and "roster drift" in line and "changed" in line
    assert discovery.roster_lead_turn_check(orch.store, boss, found) is None  # seen
    question = decisions.listing(orch.store)[-1].question
    assert "agent roster of 'demo' drifted" in question


def test_the_lead_section_lists_a_roster_that_is_not_the_default(
    orch: Orchestrator, repo: Path, worked: str
) -> None:
    status = profiles.status(orch.store, worked, repo)
    agents = roster.safe_status(orch.store, worked, repo)
    text = lead_env.section(status, [], "main", agents)
    assert "Agents (the project's agent roster" in text
    assert "- prompt-optimizer (definition; skills; prose; lead-only)" in text
    assert "- implementer (builtin:worker; skills; mcp docs-db; default)" in text
    assert "Mapped slots" not in text
    assert all(len(line) <= lead_env.AGENT_CHARS for line in text.splitlines() if
               line.startswith("- "))  # fmt: skip
    assert len(text) <= lead_env.SECTION_CHARS
    many = DEFAULT + "".join(
        f'\n[agents.a{n}]\ndescription = "{"d" * 290}"\nbuiltin = "worker"\n' for n in range(30)
    )
    approve(orch, repo, worked, many)
    agents = roster.safe_status(orch.store, worked, repo)
    text = lead_env.section(status, [], "main", agents)
    assert len(text) <= lead_env.SECTION_CHARS and "more: list_roles" in text
    alone = lead_env.roster_section(agents)
    assert alone.startswith(lead_env.HEADER) and len(alone) <= lead_env.SECTION_CHARS


@pytest.mark.usefixtures("fake_clis")
def test_a_lead_without_a_profile_gets_the_roster_section(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    approve(
        orch, repo, project, DEFAULT + '\n[agents.notes]\nprompt = "Notes."\nlead_only = true\n'
    )
    seen, _ = lead_turn(orch, project)
    system = option(seen["argv"], "--append-system-prompt")
    assert "## Project environment" in system and "- notes (prompt; prose; lead-only)" in system


# -- the command line --------------------------------------------------------------------


def run_cli(*args: str) -> object:
    return RUNNER.invoke(cli.app, list(args))


def test_the_project_agents_commands(
    orch: Orchestrator, repo: Path, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    result = run_cli("project", "agents", project)
    assert result.exit_code == 0 and "roster:    none" in result.output
    assert "worker" in result.output and "interim" in result.output
    result = run_cli("project", "agents", "lint", project)
    assert result.exit_code == 1 and "no agent roster" in result.output
    result = run_cli("project", "agents", "init", project, "--yes")
    assert result.exit_code == 0, result.output
    assert "wrote and approved" in result.output and "[agents.worker]" in result.output
    result = run_cli("project", "agents", "list", project)
    assert "roster:    approved" in result.output and "builtin:worker" in result.output
    result = run_cli("project", "agents", "show", project, "tester")
    assert "[agents.tester]  source: builtin:tester" in result.output
    assert "[agents.worker]" not in result.output
    assert run_cli("project", "agents", "lint", project).exit_code == 0
    assert "no drift" in run_cli("project", "agents", "drift", project).output
    write(repo, DEFAULT.replace('builtin = "tester"', 'builtin = "tester"\nskills = true'))
    assert (
        "drift: file .orch/agents.toml: changed"
        in run_cli("project", "agents", "drift", project).output
    )
    result = run_cli("project", "agents", "approve", project, "--yes")
    assert result.exit_code == 0 and "(roster: approved)" in result.output
    result = run_cli("project", "agents", "revoke", project)
    assert result.exit_code == 0 and "revoked" in result.output
    assert "roster:    unapproved" in run_cli("project", "agents", project).output
    result = run_cli("project", "agents", "show", project, "--json")
    assert json.loads(result.output)["state"] == "unapproved"


def test_init_all_and_the_owner_only_commands(
    orch: Orchestrator, repo: Path, project: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    other = new_repo(tmp_path, "other")
    subprocess.run(["git", "-C", str(other), "-c", "user.name=t", "-c", "user.email=t@e.com",
                    "commit", "-q", "--allow-empty", "-m", "i"], check=True)  # fmt: skip
    orch.add_project(str(other), "other")
    put(other, ".orch/agents.toml", DEFAULT)
    result = run_cli("project", "agents", "init", "--all", "--yes")
    assert result.exit_code == 0, result.output
    assert "other: has a roster file; skipped" in result.output
    assert orch.roster_status(project).state == "approved"
    assert orch.roster_status("other").state == "unapproved"
    assert run_cli("project", "agents", "init").exit_code == 1
    boss = lead_of(orch, project)
    monkeypatch.setenv("ORCH_AGENT_ID", boss.id)
    for command in ("approve", "revoke", "init"):
        result = run_cli("project", "agents", command, "other")
        assert result.exit_code == 1 and "the owner's" in result.output


def test_project_add_on_the_command_line_approves_and_prints_the_default(
    orch: Orchestrator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    path = new_repo(tmp_path, "my-app")
    result = run_cli("project", "add", str(path))
    assert result.exit_code == 0, result.output
    assert "agent roster:" in result.output and "| [agents.worker]" in result.output
    assert orch.roster_status("my-app").state == "approved"


def test_spawn_on_the_command_line_takes_the_roster_default(
    orch: Orchestrator, worked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_AGENT_ID", raising=False)
    result = run_cli("spawn", "task", "-p", worked, "--provider", "fake")
    assert result.exit_code == 0, result.output
    assert orch.agent(result.output.split()[0]).role == "implementer"


def test_dispatch_prose_and_schema_per_source(orch: Orchestrator, worked: str) -> None:
    notes = orch.create_agent(worked, role="release-notes")
    implementer = orch.create_agent(worked, role="implementer")
    assert dispatch.prose(notes) and not dispatch.prose(implementer)
    assert dispatch.agent_schema(implementer) == orch.role_schema("worker", None)


@pytest.mark.usefixtures("fake_clis")
def test_the_lead_turn_checks_the_roster_for_drift(
    orch: Orchestrator, repo: Path, project: str
) -> None:
    approve(orch, repo, project, DEFAULT)
    write(repo, DEFAULT.replace('builtin = "tester"', 'builtin = "tester"\nskills = true'))
    _, boss = lead_turn(orch, project)
    notes = [e.text for e in orch.events(boss.id) if e.kind == "info"]
    assert any(note.startswith("roster drift: file .orch/agents.toml: changed") for note in notes)
    assert any(
        "agent roster of 'demo' drifted" in d.question for d in decisions.listing(orch.store)
    )


def test_answering_a_roster_proposal_pins_its_prompt_files(
    orch: Orchestrator, repo: Path, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.core import roster as core_roster

    monkeypatch.setattr(Orchestrator, "send", lambda self, *a, **k: type("R", (), {"id": 1})())
    put(repo, ".orch/roles/notes.md", "Write notes.\n")
    write(repo, DEFAULT + '\n[agents.notes]\nprompt_file = ".orch/roles/notes.md"\n')
    boss = lead_of(orch, project)
    decision_id = core_roster.propose_roster(orch, orch.project(project), roster.read(repo), boss)
    assert orch.roster_status(project).state == "proposed"
    answered = orch.answer_decision(decision_id, "approve, keep private")
    assert answered["roster"] == "approved"
    pinned = roster.latest(orch.store, project).pinned["entries"]
    assert list(pinned) == ["prompt:.orch/roles/notes.md"]
    # A pin that changed since the proposal refuses the approval.
    put(repo, ".orch/roles/notes.md", "Changed.\n")
    second = core_roster.propose_roster(orch, orch.project(project), roster.read(repo), boss)
    put(repo, ".orch/roles/notes.md", "Changed again.\n")
    with pytest.raises(OrchestratorError, match="a grant changed since the proposal"):
        orch.answer_decision(second, "1")
