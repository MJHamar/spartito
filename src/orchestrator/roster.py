"""The project's agent roster: `.orch/agents.toml` in a project's main checkout, its checks,
its canonical hash, the owner's approval of it (table `project_rosters`), the generated
default, the translation of a profile's `[roles.*]` and of `.orch/roles/` files, and the
roster that applies (docs/project-environments-design.md, §14).

The roster is the list of the agents a project's leads can start: one `[agents.<name>]`
table per agent, each with one prompt source (`builtin`, a Spartito role; `definition`, the
project's agent definitions; `prompt`, inline text; `prompt_file`, a Markdown file under
`.orch/`) and the project environment it gets (`skills`, `mcp_servers`, `tools`). What an
entry resolves into for a new agent is bindings.py's.

It is read and approved as the profile is (profiles.py: the same parser limits, the same
canonical form and hash, the same approval rows in a table of their own, latest-only). Its
**states** (`status`) are the profile's, and so are their meanings: `approved`, `drift`
(the approved copy applies), `reapprove` (an entry with a key that was unknown when it was
approved is held whole), `unapproved`, `proposed`, `none` and `unavailable` (the roster or
its approval could not be read: never raised). Only in `approved`, `drift` and `reapprove`
does the roster apply (`applies`); otherwise the **interim roster** applies, which is the
lookup of before: `.orch/roles/` > `~/.orchestrator/roles/` > packaged, plus the
profile's `[roles.*]` mapping (bindings.py).
"""

from __future__ import annotations

import json
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import config, loadout, profiles, providers, roles, settings
from .profiles import Approval, Check, File, Key
from .providers import scan
from .store import Store

FILENAME = "agents.toml"
TABLE = "project_rosters"
SCHEMA_VERSION = 1
PROMPT_CHARS = 8000
DESCRIPTION_CHARS = 300
DEFAULT_AGENT = "worker"
# The generated roster: the packaged roles that are not leads, each `builtin = "<itself>"`.
DEFAULT_AGENTS = ("worker", "planner", "reviewer", "tester")
# Names no entry may have: Spartito's own agents, and the roster's own key.
REFUSED = ("lead", "orchestrator", "default")
BUILTIN, DEFINITION, PROMPT, PROMPT_FILE = "builtin", "definition", "prompt", "prompt_file"
SOURCES = (BUILTIN, DEFINITION, PROMPT, PROMPT_FILE)
ENTRY_KEYS = (
    "description",
    BUILTIN,
    DEFINITION,
    "missing",
    PROMPT,
    PROMPT_FILE,
    "skills",
    "mcp_servers",
    "tools",
    "provider",
    "model",
    "effort",
    "output_schema",
    "worktree",
    "lead_only",
)
ALL = "all"
NONE_SCHEMA = "none"
# A roster's states: the profile's (profiles.py), with the same meanings.
NONE, UNAPPROVED, PROPOSED = profiles.NONE, profiles.UNAPPROVED, profiles.PROPOSED
APPROVED, DRIFT, REAPPROVE = profiles.APPROVED, profiles.DRIFT, profiles.REAPPROVE
UNAVAILABLE = profiles.UNAVAILABLE
# The states in which the roster applies; in the others the interim roster does.
APPLIES = (APPROVED, DRIFT, REAPPROVE)
HEADER = (
    "# The agents leads can start in this project (Spartito's agent roster).\n"
    "# Approve a change with `{cli} project agents approve {project}`.\n"
)


def path_of(project_path: str | Path) -> Path:
    return Path(project_path) / ".orch" / FILENAME


# -- the checks -------------------------------------------------------------


def _multiline(key: Key) -> bool:
    """Only an inline prompt may hold tabs and line breaks."""
    return len(key) == 3 and key[0] == "agents" and key[2] == PROMPT


def _is_bool(check: Check, key: Key, value: Any) -> None:
    if not isinstance(value, bool):
        check.error(key, "must be true or false")


def _is_text(check: Check, key: Key, value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        check.error(key, "must be a non-empty string")
        return False
    return True


def _prompt_file(check: Check, key: Key, value: Any) -> None:
    if not _is_text(check, key, value):
        return
    path = PurePosixPath(value)
    if (
        "\\" in value
        or path.is_absolute()
        or ".." in path.parts
        or path.parts[:1] != (".orch",)
        or len(path.parts) < 2
        or not value.endswith(".md")
    ):
        check.error(
            key, f"{value!r} must be a Markdown file under .orch/ (such as .orch/roles/x.md)"
        )


def _entry(check: Check, name: str, table: Any) -> None:
    key: Key = ("agents", name)
    if name in REFUSED:
        why = "the roster's own key" if name == "default" else "Spartito's own agent"
        check.error(key, f"the name {name!r} is refused: it is {why}")
        return
    if not profiles.SLOT_RE.match(name):
        check.error(
            key,
            "an agent's name is lowercase letters, digits, - and _, starting with a letter"
            " (at most 64 characters)",
        )
        return
    check.take(key)
    if not isinstance(table, dict):
        check.error(key, "must be a table")
        return
    given = [source for source in SOURCES if source in table]
    if not (len(given) == 1 or set(given) == {DEFINITION, BUILTIN}):
        check.error(
            key,
            "needs exactly one prompt source: builtin, definition, prompt or prompt_file"
            " (a definition may add builtin as its fallback)",
        )
    known_providers = {"claude", "codex", "opencode", *providers.PROVIDERS}
    for name_, value in table.items():
        inner = (*key, name_)
        if name_ == "lead":
            check.error(inner, "an agent of the roster never leads (no `lead` key)")
            continue
        if name_ not in ENTRY_KEYS:
            check.foreign(inner)
            continue
        check.take(inner)
        if name_ == "description":
            if isinstance(value, str) and len(value) > DESCRIPTION_CHARS:
                check.error(inner, f"is too long ({len(value)} chars; at most {DESCRIPTION_CHARS})")
            elif not isinstance(value, str):
                check.error(inner, "must be a string")
        elif name_ == BUILTIN:
            if not isinstance(value, str) or not profiles.SLOT_RE.match(value):
                check.error(inner, "must name a Spartito role (lowercase letters, digits, - and _)")
            elif value in profiles.UNMAPPABLE:
                check.error(inner, f"the {value} role leads: an agent of the roster never does")
        elif name_ == DEFINITION:
            if not isinstance(value, dict) or not value:
                check.error(inner, "must be a table of agent definitions per provider")
                continue
            for provider, definition in value.items():
                where = (*inner, provider)
                if provider not in known_providers:
                    check.foreign(where)
                    continue
                check.take(where)
                if not isinstance(definition, str) or not profiles.NAME_RE.match(definition):
                    check.error(where, "must be an agent definition's name (no path)")
        elif name_ == "missing":
            if value not in profiles.MISSING:
                check.error(inner, f"must be one of: {', '.join(profiles.MISSING)}")
            elif DEFINITION not in table:
                check.error(inner, "belongs to a `definition` entry only")
            elif value == BUILTIN and BUILTIN not in table:
                check.error(inner, "`builtin` needs the entry's `builtin` role to fall back to")
        elif name_ == PROMPT:
            if _is_text(check, inner, value) and len(value) > PROMPT_CHARS:
                check.error(inner, f"is too long ({len(value)} chars; at most {PROMPT_CHARS})")
        elif name_ == PROMPT_FILE:
            _prompt_file(check, inner, value)
        elif name_ in ("skills", "worktree", "lead_only"):
            _is_bool(check, inner, value)
        elif name_ == "mcp_servers":
            if value == ALL:
                continue
            if not isinstance(value, list) or not all(
                isinstance(item, str) and profiles.NAME_RE.match(item) for item in value
            ):
                check.error(inner, 'must be "all" or a list of MCP server names')
        elif name_ == "tools":
            try:
                loadout._value("tools", value)
            except loadout.LoadoutError as exc:
                check.error(inner, str(exc))
        elif name_ == "model":
            if _is_text(check, inner, value):
                try:
                    settings.check_model(value)
                except ValueError as exc:
                    check.error(inner, str(exc))
        elif name_ in ("provider", "effort"):
            if _is_text(check, inner, value) and not profiles.NAME_RE.match(value):
                check.error(inner, "must be one word")
        elif name_ == "output_schema":
            if DEFINITION in table:
                check.error(inner, "a definition answers in prose: it takes no output_schema")
            elif not isinstance(value, str) or not value or Path(value).name != value:
                check.error(inner, f'must be a schema file\'s name, or "{NONE_SCHEMA}"')


def check(data: dict[str, Any]) -> Check:
    """Check a parsed roster against the schema (version 1)."""
    found = Check()
    profiles._characters(found, data, _multiline)
    stamps: list[Key] = []
    profiles._datetimes(data, (), stamps)
    for key in stamps:
        found.error(key, "TOML date and time values are not allowed in a roster")
    if "version" not in data:
        found.error((), "`version` is missing (version = 1)")
    agents = data.get("agents")
    for name, value in data.items():
        key = (name,)
        if name == "version":
            found.take(key)
            if type(value) is not int or value != SCHEMA_VERSION:
                found.error(key, f"must be {SCHEMA_VERSION}")
        elif name == "default":
            found.take(key)
            if not isinstance(value, str) or not isinstance(agents, dict) or value not in agents:
                found.error(key, "must name an agent of the roster")
        elif name == "agents":
            found.take(key)
            if not isinstance(value, dict):
                found.error(key, "must be a table of agents ([agents.<name>])")
                continue
            for agent, table in value.items():
                _entry(found, agent, table)
        else:
            found.foreign(key)
    if "default" not in data and isinstance(agents, dict) and DEFAULT_AGENT not in agents:
        found.error(
            (), f"names no `default`, and has no {DEFAULT_AGENT!r} agent to start by default"
        )
    return found


# -- the file ---------------------------------------------------------------


def parse(text: str, path: Path | None = None) -> File:
    """Parse and check a roster's text; never raises (profiles.parse)."""
    return profiles.parse(text, path or Path(".orch", FILENAME), check)


def read(project_path: str | Path) -> File:
    """The roster file of a main checkout (`<path>/.orch/agents.toml`), checked; never
    raises."""
    return profiles.read_file(path_of(project_path), check)


def order(text: str | None) -> list[str]:
    """The agents' names in the order a roster's text lists them ([] when it cannot be
    read): the canonical form sorts them, the listing keeps the file's order."""
    try:
        agents = tomllib.loads(text or "").get("agents")
    except Exception:
        return []
    return list(agents) if isinstance(agents, dict) else []


# -- writing a roster -------------------------------------------------------------


def _key(name: str) -> str:
    return name if profiles.PLAIN_KEY.match(name) else _string(name)


def _string(value: str) -> str:
    # JSON's escapes are TOML's (\\", \\\\, \\n, \\t, \\uXXXX); the checks refuse lone
    # surrogates, the one JSON escape TOML lacks.
    return json.dumps(value, ensure_ascii=False)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"a roster holds no {type(value).__name__}")


def render(data: dict[str, Any], header: str = "") -> str:
    """A roster's text from its data: the narrow types a roster has (strings, booleans,
    string lists, one inline table of strings), no TOML dependency."""
    lines = [header.rstrip("\n")] if header else []
    for name in ("version", "default"):
        if name in data:
            lines.append(f"{name} = {_value(data[name])}")
    for name, entry in (data.get("agents") or {}).items():
        lines += ["", f"[agents.{_key(name)}]"]
        lines += [f"{_key(key)} = {_value(value)}" for key, value in entry.items()]
    return "\n".join(lines) + "\n"


def default_data() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "agents": {name: {BUILTIN: name} for name in DEFAULT_AGENTS},
    }


def is_default(data: dict[str, Any] | None) -> bool:
    """Whether a roster is the generated default: the four agents, each a bare
    `builtin = "<itself>"`, starting `worker` by default."""
    if not isinstance(data, dict):
        return False
    agents = data.get("agents")
    return (
        isinstance(agents, dict)
        and data.get("default", DEFAULT_AGENT) == DEFAULT_AGENT
        and set(agents) == set(DEFAULT_AGENTS)
        and all(agents[name] == {BUILTIN: name} for name in DEFAULT_AGENTS)
        and set(data) <= {"version", "default", "agents"}
    )


def spartito_role(name: str) -> roles.Role | None:
    """The Spartito role a `builtin` names: `~/.orchestrator/roles/<name>.md`, else the
    packaged role; never `.orch/roles/` (project-authored: it runs only pinned)."""
    try:
        return roles.load(name, None)
    except KeyError, OSError, UnicodeDecodeError, ValueError:
        return None


@dataclass
class Generated:
    """A generated roster: its text, and what was translated or left out."""

    text: str
    data: dict[str, Any]
    translated: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)


def generate(
    project: str, project_path: str | Path, profile: dict[str, Any] | None = None
) -> Generated:
    """The roster `init` writes: the default, with the profile's `[roles.<slot>]` mapping
    (`profile`: the profile that applies, None for none) and the project's `.orch/roles/`
    files translated into entries."""
    data = default_data()
    agents: dict[str, dict[str, Any]] = data["agents"]
    translated, left_out = [], []
    for slot, table in ((profile or {}).get("roles") or {}).items():
        if not isinstance(table, dict) or not profiles.SLOT_RE.match(slot) or slot in REFUSED:
            continue
        names = {k: v for k, v in table.items() if k != "missing" and isinstance(v, str)}
        if not names:
            continue
        entry: dict[str, Any] = {DEFINITION: names}
        missing = table.get("missing") if table.get("missing") in profiles.MISSING else BUILTIN
        if missing == BUILTIN and spartito_role(slot) is None:
            left_out.append(
                f"[roles.{slot}] missing = builtin: there is no Spartito role {slot!r};"
                " translated with missing = refuse"
            )
            missing = "refuse"
        if missing == BUILTIN:
            entry[BUILTIN] = slot
        entry["missing"] = missing
        entry["skills"] = True
        entry["mcp_servers"] = ALL
        agents[slot] = entry
        translated.append(f"[roles.{slot}] of the profile -> [agents.{slot}] (definition)")
    folder = Path(project_path) / ".orch" / "roles"
    try:
        files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    except OSError:
        files = []
    for path in files:
        name, rel = path.stem, f".orch/roles/{path.name}"
        if not profiles.SLOT_RE.match(name) or name in REFUSED:
            left_out.append(f"{rel}: {name!r} cannot name an agent of the roster")
            continue
        if name in agents and DEFINITION in agents[name]:
            left_out.append(f"{rel}: the profile maps [roles.{name}], which wins")
            continue
        try:
            text = scan.read_text(Path(project_path), rel)
        except Exception:
            text = None
        if text is None:
            left_out.append(f"{rel}: cannot be read")
            continue
        meta, _, _ = scan.frontmatter(text)
        meta = meta if isinstance(meta, dict) else {}
        if str(meta.get("lead", "")).lower() == "true":
            left_out.append(f"{rel}: a lead role (lead: true), which the roster cannot hold")
            continue
        entry = {PROMPT_FILE: rel}
        schema = meta.get("output_schema")
        if isinstance(schema, str) and schema.strip().lower() not in ("", NONE_SCHEMA):
            if (folder / schema).is_file():
                left_out.append(
                    f"{rel}: its output_schema {schema!r} is in .orch/roles/, which a roster"
                    " cannot name; it answers in prose"
                )
            elif "/" not in schema:
                entry["output_schema"] = schema
        tools = meta.get("tools")
        if isinstance(tools, str) and tools.strip():
            try:
                loadout._value("tools", tools)
                entry["tools"] = tools.strip()
            except loadout.LoadoutError:
                pass
        if str(meta.get("worktree", "")).lower() == "false":
            entry["worktree"] = False
        agents[name] = entry
        translated.append(f"{rel} -> [agents.{name}] (prompt_file)")
    header = HEADER.format(cli=config.CLI_NAME, project=project)
    return Generated(render(data, header), data, translated, left_out)


# -- the entries --------------------------------------------------------------


@dataclass
class Entry:
    """One agent of a roster, as written (checked), with the defaults filled in."""

    name: str
    source: str
    description: str = ""
    builtin: str | None = None
    definition: dict[str, str] = field(default_factory=dict)
    missing: str = "refuse"
    prompt: str | None = None
    prompt_file: str | None = None
    skills: bool = False
    mcp_servers: str | list[str] = field(default_factory=list)
    tools: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    output_schema: str | None = None  # as written; None: not given
    worktree: bool | None = None
    lead_only: bool = False

    @classmethod
    def of(cls, name: str, table: dict[str, Any]) -> Entry:
        source = next((s for s in (DEFINITION, BUILTIN, PROMPT, PROMPT_FILE) if s in table), "")
        tools = table.get("tools")
        if isinstance(tools, list):
            tools = ",".join(tools)
        servers = table.get("mcp_servers", [])
        return cls(
            name=name,
            source=source,
            description=table.get("description") or "",
            builtin=table.get(BUILTIN),
            definition=dict(table.get(DEFINITION) or {}),
            missing=table.get("missing") or (BUILTIN if BUILTIN in table else "refuse"),
            prompt=table.get(PROMPT),
            prompt_file=table.get(PROMPT_FILE),
            skills=table.get("skills") is True,
            mcp_servers=servers if servers == ALL else list(servers or []),
            tools=tools,
            provider=table.get("provider"),
            model=table.get("model"),
            effort=table.get("effort"),
            output_schema=table.get("output_schema"),
            worktree=table.get("worktree"),
            lead_only=table.get("lead_only") is True,
        )

    @property
    def shown_source(self) -> str:
        """As list_roles shows it: `builtin:worker`, `definition`, `prompt`, `prompt_file`."""
        return f"{BUILTIN}:{self.builtin}" if self.source == BUILTIN else self.source

    def is_bare(self) -> bool:
        """A default entry: `builtin = "<itself>"` and nothing else."""
        return (
            self.source == BUILTIN
            and self.builtin == self.name
            and self == Entry.of(self.name, {BUILTIN: self.name})
        )


# -- what applies -----------------------------------------------------------


@dataclass
class Status:
    """A project's roster as it stands: its state, the file, the approval that counts, what
    applies (`applies`: "file", "approval" or None) and the roster that does, without the
    held entries. `error`: why it could not be read (state UNAVAILABLE)."""

    project: str
    state: str
    file: File
    approval: Approval | None = None
    applies: str | None = None
    drift: str | None = None  # profiles.CHANGED, MISSING_FILE or INVALID
    held: list[str] = field(default_factory=list)  # agents held for re-approval
    unknown: list[str] = field(default_factory=list)  # keys unknown now, of what applies
    ignored: list[str] = field(default_factory=list)  # agents with such keys: not applied
    roster: dict[str, Any] | None = None
    proposal: Approval | None = None
    error: str | None = None
    names: list[str] = field(default_factory=list)  # the agents in the file's order

    @property
    def counts(self) -> bool:
        """Whether the roster applies (else the interim roster does)."""
        return self.state in APPLIES and self.approval is not None and self.roster is not None

    def entries(self) -> list[Entry]:
        """The agents that apply, in the roster's order."""
        agents = (self.roster or {}).get("agents") or {}
        names = [name for name in self.names if name in agents]
        names += [name for name in agents if name not in names]
        return [Entry.of(name, agents[name]) for name in names if isinstance(agents[name], dict)]

    def entry(self, name: str) -> Entry | None:
        table = ((self.roster or {}).get("agents") or {}).get(name)
        return Entry.of(name, table) if isinstance(table, dict) else None

    @property
    def default(self) -> str:
        value = (self.roster or {}).get("default")
        return value if isinstance(value, str) else DEFAULT_AGENT

    def summary(self) -> dict[str, Any]:
        """The compact form list_projects shows: the state, and the agents that apply."""
        reply: dict[str, Any] = {"state": self.state}
        if self.error:
            reply["error"] = self.error
        if self.counts:
            reply["agents"] = [entry.name for entry in self.entries()]
        if self.held:
            reply["held"] = self.held
        return reply

    def to_dict(self) -> dict[str, Any]:
        approval = self.approval
        return {
            "project": self.project,
            "state": self.state,
            "error": self.error,
            "file": {
                "path": str(self.file.path),
                "exists": self.file.exists,
                "sha256": self.file.sha256,
                "errors": self.file.errors,
                "unknown_keys": self.file.unknown,
            },
            "approval": (
                {
                    "sha256": approval.sha256,
                    "approved_at": approval.approved_at,
                    "version": approval.version,
                    "pins": {
                        key: {"path": pin.get("path"), "sha256": pin.get("sha256")}
                        for key, pin in (approval.pinned.get("entries") or {}).items()
                    },
                    "unpinned": approval.pinned.get("missing") or [],
                }
                if approval
                else None
            ),
            "applies": self.applies,
            "drift": self.drift,
            "held_agents": self.held,
            "unknown_keys": self.unknown,
            "ignored_agents": self.ignored,
            "default": self.default if self.counts else None,
            "roster": self.roster,
            "proposal": (
                {
                    "id": self.proposal.id,
                    "sha256": self.proposal.sha256,
                    "created_at": self.proposal.created_at,
                    "decision_id": self.proposal.decision_id,
                    "text": self.proposal.text,
                    "grants": self.proposal.pinned.get("entries") or {},
                    "unpinned": self.proposal.pinned.get("missing") or [],
                }
                if self.proposal
                else None
            ),
        }


def _held(data: dict[str, Any], keys: dict[str, Key], names: set[str]) -> set[str]:
    """The agents a set of key paths falls in (`agents.<name>.…`)."""
    found = set()
    for key in keys.values():
        if len(key) >= 2 and key[0] == "agents" and isinstance(key[1], str):
            found.add(key[1])
    return found & names


def status(store: Store, project: str, project_path: str | Path) -> Status:
    """The project's roster: the file in its main checkout against its latest approval."""
    file = read(project_path)
    approval = profiles.latest(store, project, TABLE)
    waiting = profiles.proposal(store, project, TABLE)
    if approval is None:
        state = PROPOSED if waiting else UNAPPROVED if file.exists else NONE
        return Status(project, state, file, proposal=waiting, names=order(file.text))
    if file.valid and file.sha256 == approval.sha256 and file.data is not None:
        applies, data, drift, text = "file", file.data, None, file.text
    else:
        applies, data, text = "approval", approval.data, approval.text
        drift = (
            profiles.MISSING_FILE
            if not file.exists
            else profiles.INVALID
            if not file.valid
            else profiles.CHANGED
        )
    now_known = check(data)
    agents = data.get("agents") if isinstance(data.get("agents"), dict) else {}
    names = set(agents)
    newly = {name: key for name, key in now_known.known.items() if name not in approval.known}
    held = _held(data, newly, names)
    ignored = _held(data, now_known.unknown, names) - held
    top = [key for name, key in newly.items() if len(key) == 1] + [
        key for key in now_known.unknown.values() if len(key) == 1
    ]
    roster = profiles._without(data, [("agents", name) for name in held | ignored] + top)
    state = REAPPROVE if held else DRIFT if drift else APPROVED
    return Status(
        project,
        state,
        file,
        approval,
        applies,
        drift,
        sorted(held),
        sorted(now_known.unknown),
        sorted(ignored),
        roster,
        waiting,
        names=order(text),
    )


def safe_status(store: Store, project: str, project_path: str | Path) -> Status:
    """status, never raising: what cannot be read is state UNAVAILABLE with the reason, and
    the interim roster applies."""
    try:
        return status(store, project, project_path)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:200]
        return Status(project, UNAVAILABLE, File(path_of(project_path), False), error=error)


def applies(found: Status | None) -> bool:
    """Whether a roster applies (else the interim roster does)."""
    return found is not None and found.counts


# -- approvals: the profile's machinery, in the table project_rosters --------------------


def latest(store: Store, project: str) -> Approval | None:
    return profiles.latest(store, project, TABLE)


def history(store: Store, project: str) -> list[Approval]:
    return profiles.history(store, project, TABLE)


def approve(store: Store, project: str, file: File, pins: dict[str, Any]) -> Approval:
    approved = profiles.approve(store, project, file, pins, TABLE)
    forget()
    return approved


def revoke(store: Store, project: str) -> Approval | None:
    revoked = profiles.revoke(store, project, TABLE)
    forget()
    return revoked


# -- by a project's path, per process ------------------------------------------------

# As profiles.for_path: kept for CACHE_SECONDS per process, dropped when this process
# approves or revokes.
_cache: dict[tuple[str, str], tuple[float, Status | None]] = {}


def forget() -> None:
    _cache.clear()
    profiles.forget()


def for_path(project_path: str | Path) -> Status | None:
    """The roster status of the project registered at `project_path`, None when no project
    is registered there. Never raises: an error is state UNAVAILABLE."""
    db = config.db_path()
    key = (str(db), str(project_path))
    clock = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and clock - hit[0] < profiles.CACHE_SECONDS:
        return hit[1]
    try:
        store = profiles._stores.get(str(db))
        if store is None:
            store = profiles._stores[str(db)] = Store(db)
        project = next(
            (p for p in store.list_projects() if profiles._same(p.path, project_path)), None
        )
    except Exception as exc:
        found: Status | None = Status(
            "", UNAVAILABLE, File(path_of(project_path), False), error=f"{type(exc).__name__}"
        )
    else:
        found = safe_status(store, project.name, project.path) if project else None
    _cache[key] = (clock, found)
    return found


# -- lint ----------------------------------------------------------------------


def home_roles() -> list[str]:
    """The owner's own roles (`~/.orchestrator/roles/*.md`)."""
    folder = config.user_roles_dir()
    try:
        if not folder.is_dir():
            return []
        found = (path.stem for path in folder.glob("*.md"))
        return sorted(name for name in found if profiles.SLOT_RE.match(name))
    except OSError:
        return []


def warnings(file: File, profile: dict[str, Any] | None = None) -> list[str]:
    """What lint says besides the errors: unknown keys, a `builtin` role this machine lacks
    or that leads, the profile's older `[roles.*]` form."""
    found = [f"unknown key: {key} (the agent is not applied)" for key in file.unknown]
    if file.data is not None:
        for name, table in (file.data.get("agents") or {}).items():
            if not isinstance(table, dict) or not isinstance(table.get(BUILTIN), str):
                continue
            role = spartito_role(table[BUILTIN])
            if role is None:
                found.append(
                    f"agents.{name}: there is no Spartito role {table[BUILTIN]!r} on this"
                    " machine; the agent cannot be started here"
                )
            elif role.lead:
                found.append(f"agents.{name}: the role {table[BUILTIN]!r} leads; refused")
    if profile and profile.get("roles"):
        found.append(
            "the profile's [roles.*] is the older form: an approved roster ignores it; translate"
            f" it with `{config.CLI_NAME} project agents init`"
        )
    return found


def prompt_text(content: str) -> tuple[str, str]:
    """A prompt file's body and the description of its frontmatter (its other keys are
    dropped)."""
    meta, body, _ = scan.frontmatter(content)
    description = (meta or {}).get("description") if isinstance(meta, dict) else None
    return body.strip(), description.strip() if isinstance(description, str) else ""


def dropped_keys(content: str) -> list[str]:
    meta, _, _ = scan.frontmatter(content)
    return sorted(key for key in (meta or {}) if key != "description")
