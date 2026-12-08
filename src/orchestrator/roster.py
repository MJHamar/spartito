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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import __version__, config, loadout, profiles, providers, roles, settings
from .profiles import Approval, Check, File, Key
from .providers import scan
from .store import Store, now
from .textfmt import escaped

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
    known_providers = definition_providers()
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
                    check.error(
                        where, "is not a provider Spartito knows (claude, codex, opencode, …)"
                    )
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
                    "derived_from": approval.derived_from,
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


def derive(
    store: Store,
    project: str,
    file: File,
    pins: dict[str, Any],
    derived_from: int,
    during: Callable[[], None] | None = None,
) -> tuple[Approval, list[int]]:
    """A **derived approval**: a roster that only narrows the approval `derived_from`
    (`diff(...).narrowing`) made the approval that counts at once, with `pins` taken from
    that approval (derived_pins), superseding the waiting proposals, in one transaction.
    `during`: called inside it once the rows are written (writing the file); what it raises
    rolls it back. The new approval and the decisions of the superseded proposals (to
    withdraw). Raises ValueError when `derived_from` no longer counts or the file has
    errors."""
    if not file.valid or file.data is None or file.sha256 is None:
        raise ValueError("the agent roster has errors: " + "; ".join(file.errors))
    stamp = now()
    with store.transaction() as conn:
        current = conn.execute(
            f"SELECT id FROM {TABLE} WHERE project = ? AND state = ? ORDER BY id DESC LIMIT 1",
            (project, profiles.ROW_APPROVED),
        ).fetchone()
        if current is None or current["id"] != derived_from:
            raise ValueError("the agent roster's approval changed meanwhile: try again")
        older = conn.execute(
            f"SELECT decision_id FROM {TABLE} WHERE project = ? AND state = ?",
            (project, profiles.ROW_PROPOSED),
        ).fetchall()
        conn.execute(
            f"UPDATE {TABLE} SET state = ? WHERE project = ? AND state = ?",
            (profiles.ROW_SUPERSEDED, project, profiles.ROW_PROPOSED),
        )
        conn.execute(
            f"UPDATE {TABLE} SET state = ?, revoked_at = ? WHERE project = ? AND state = ?",
            (profiles.ROW_REVOKED, stamp, project, profiles.ROW_APPROVED),
        )
        cursor = conn.execute(
            f"INSERT INTO {TABLE} (project, state, content, sha256, text, pins, known_keys,"
            " version, created_at, approved_at, derived_from)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project,
                profiles.ROW_APPROVED,
                profiles.canonical(file.data).decode("utf-8"),
                file.sha256,
                file.text,
                json.dumps(pins, sort_keys=True, ensure_ascii=False),
                json.dumps(file.known),
                __version__,
                stamp,
                stamp,
                derived_from,
            ),
        )
        approved = profiles._row(conn, cursor.lastrowid, TABLE)
        if during is not None:
            during()
    forget()
    return approved, [r["decision_id"] for r in older if r["decision_id"] is not None]


def root_of(store: Store, approval: Approval) -> Approval:
    """The approval the owner said yes to that a chain of derived approvals narrows."""
    seen = {approval.id}
    while approval.derived_from is not None:
        with store.connection() as conn:
            row = conn.execute(
                f"SELECT * FROM {TABLE} WHERE id = ?", (approval.derived_from,)
            ).fetchone()
        if row is None or row["id"] in seen:
            break
        approval = Approval.from_row(row)
        seen.add(approval.id)
    return approval


# -- a lead's changes: the new roster, its diff, narrowing ----------------------------


def changed(base: dict[str, Any], changes: Any) -> dict[str, Any]:
    """`base` with a lead's `changes` (propose_project_profile's `agents`): `{name: entry}`
    replaces the whole entry (no deep merge) or adds it at the end, `{name: None}` removes
    it, `"default"` sets the default agent (None drops it). Raises ValueError for changes
    that are not of that form."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError(
            'agents must be {name: entry, or null to remove}, with "default": an agent\'s name'
        )
    data = json.loads(json.dumps(base))
    agents = data.get("agents")
    if not isinstance(agents, dict):
        agents = data["agents"] = {}
    for name, entry in changes.items():
        if not isinstance(name, str):
            raise ValueError("an agent's name must be a string")
        if name == "default":
            if entry is None:
                data.pop("default", None)
            elif isinstance(entry, str):
                data["default"] = entry
            else:
                raise ValueError('"default" must name an agent of the roster')
        elif entry is None:
            if name not in agents:
                raise ValueError(f"there is no agent {name!r} in the roster to remove")
            del agents[name]
        elif isinstance(entry, dict):
            agents[name] = entry
        else:
            raise ValueError(f"the entry of {name!r} must be a table (an object), or null")
    data.setdefault("version", SCHEMA_VERSION)
    return data


# A decision's diff shows each item at most ITEM_CHARS long, a project's value at most
# QUOTED_CHARS, and the agents that gain MCP servers in at most SERVERS_CHARS.
ITEM_CHARS, QUOTED_CHARS, SERVERS_CHARS = 160, 80, 200


def _quoted(value: Any) -> str:
    """A value the project wrote, as data: on one line, its control and invisible
    characters written out (⟨U+XXXX⟩), cut, in quotes."""
    text = escaped(" ".join(str(value).split())).replace('"', "'")
    if len(text) > QUOTED_CHARS:
        text = text[: QUOTED_CHARS - 1] + "…"
    return f'"{text}"'


def _word(value: Any) -> str:
    """A name (an agent's, a server's, a role's): as it is when it is a plain word, else
    quoted."""
    text = str(value)
    return text if profiles.NAME_RE.match(text) else _quoted(text)


def _words(values: Any) -> str:
    if values == ALL:
        return ALL
    if isinstance(values, list):
        return ", ".join(_word(value) for value in values)
    return _quoted(values)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _grants(grants: list[tuple[str, str | list[str]]], limit: int) -> str:
    """The agents that gain MCP servers in about `limit` characters: every agent with its
    count of new servers ("a (20)", "b (all)"), then as many of the servers' names as fit
    ("a (20: one, two, …)"). Too many agents to name: their count and the servers' first."""
    if not grants:
        return ""
    agents = [_clip(agent, QUOTED_CHARS) for agent, _ in grants]
    counts = [ALL if servers == ALL else str(len(servers)) for _, servers in grants]
    bases = [f"{agent} ({count})" for agent, count in zip(agents, counts, strict=True)]
    if len("; ".join(bases)) > limit:
        total = sum(len(servers) for _, servers in grants if servers != ALL)
        alls = sum(1 for _, servers in grants if servers == ALL)
        head = f"{len(grants)} agents, {total} servers" + (f", {alls} with all" if alls else "")
        shown: list[str] = []
        for n, base in enumerate(bases):
            more = f"; and {len(bases) - n} more"
            if len(f"{head}: {'; '.join([*shown, base])}{more}") > limit and shown:
                return f"{head}: {'; '.join(shown)}{more}"
            shown.append(base)
        return f"{head}: {'; '.join(shown)}"
    parts = list(bases)
    for n, (_, servers) in enumerate(grants):
        if servers == ALL:
            continue
        named: list[str] = []
        for server in servers:
            words = [*named, _clip(server, QUOTED_CHARS)]
            tail = ", …" if len(words) < len(servers) else ""
            trial = f"{agents[n]} ({counts[n]}: {', '.join(words)}{tail})"
            if len("; ".join([*parts[:n], trial, *parts[n + 1 :]])) > limit:
                break
            named, parts[n] = words, trial
    return "; ".join(parts)


@dataclass
class Diff:
    """How a roster differs from another: what widens (an added agent, a new prompt
    source, a new grant), what narrows (`narrowing`, the derived approval's kinds) and
    what else changed. `servers`: an entry gains an MCP server (SERVER_RISK);
    `server_grants`: which, as (agent, its new servers or "all"). Every item is built from known keys,
    agent and server names, and the project's values quoted (_quoted)."""

    widens: list[str] = field(default_factory=list)
    narrows: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)
    servers: bool = False
    server_grants: list[tuple[str, str | list[str]]] = field(default_factory=list)

    @property
    def narrowing(self) -> bool:
        """Whether it only narrows: nothing widens and nothing else changes."""
        return not self.widens and not self.other

    @property
    def empty(self) -> bool:
        return not (self.widens or self.narrows or self.other)

    def _sections(self) -> list[tuple[str, list[str]]]:
        found = (("Widens", self.widens), ("Narrows", self.narrows), ("Other", self.other))
        return [(label, items) for label, items in found if items]

    def text(self) -> str:
        """The whole diff."""
        parts = [f"{label}: {'; '.join(items)}." for label, items in self._sections()]
        return " ".join(parts) or "No change."

    def summary(self, limit: int) -> str:
        """The diff in at most `limit` characters, for a decision's question: Widens first,
        then Narrows, then Other, each with its count and cut on its own ("and N more");
        the agents that gain MCP servers are always named, in a part of their own ahead of
        every section."""
        sections = [(label, [_clip(i, ITEM_CHARS) for i in items]) for label, items in
                    self._sections()]  # fmt: skip
        if not sections:
            return "No change."
        servers = _grants(self.server_grants, SERVERS_CHARS)
        servers = f"MCP servers for {servers}. " if servers else ""

        def render(shown: list[int]) -> str:
            parts = []
            for (label, items), k in zip(sections, shown, strict=True):
                head = f"{label} ({len(items)}): "
                rest = len(items) - k
                listed = "; ".join(items[:k])
                if rest:
                    listed += f"; and {rest} more" if k else f"{rest} not listed here"
                parts.append(f"{head}{listed}.")
            return servers + " ".join(parts)

        shown = [0] * len(sections)
        for n, (_, items) in enumerate(sections):
            while shown[n] < len(items):
                shown[n] += 1
                if len(render(shown)) > limit:
                    shown[n] -= 1
                    break
        return _clip(render(shown), limit)

    def to_dict(self) -> dict[str, Any]:
        return {"widens": self.widens, "narrows": self.narrows, "other": self.other}


def _servers(value: Any) -> str | list[str]:
    if value == ALL:
        return ALL
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _tools(value: Any) -> list[str] | None:
    """A listed `tools` as its names; None for none given or a special value."""
    try:
        names = loadout._items(value, "tools") if value is not None else None
    except loadout.LoadoutError:
        return None
    if names is None or any(name.lower() in ("default", "none") for name in names):
        return None
    return names


def definition_providers() -> set[str]:
    """The providers a `definition` may name: the supported ones and the plugins'."""
    return {"claude", "codex", "opencode", *providers.PROVIDERS}


def describe(table: dict[str, Any]) -> str:
    """An entry's source and grants in a few words (a decision's diff): known keys and
    providers only, the project's values quoted."""
    if DEFINITION in table and isinstance(table[DEFINITION], dict):
        known = definition_providers()
        named = [f"{p} {_word(v)}" for p, v in table[DEFINITION].items() if p in known]
        parts = [f"definition {', '.join(named) or 'of no known provider'}, pinned"]
    elif BUILTIN in table:
        parts = [f"builtin {_word(table[BUILTIN])}"]
    elif PROMPT in table:
        parts = ["inline prompt"]
    elif PROMPT_FILE in table:
        parts = [f"prompt file {_quoted(table[PROMPT_FILE])}, pinned"]
    else:
        parts = ["no prompt source"]
    if table.get("skills") is True:
        parts.append("skills")
    if servers := _servers(table.get("mcp_servers", [])):
        parts.append(f"MCP {_words(servers)}")
    if table.get("tools") is not None:
        parts.append(f"tools {_tools_shown(table['tools'])}")
    if table.get("lead_only") is True:
        parts.append("lead-only")
    return "; ".join(parts)


def _tools_shown(value: Any) -> str:
    names = _tools(value)
    return ", ".join(_word(n) for n in names) if names is not None else _quoted(_flat(value))


def _flat(value: Any) -> str:
    return ",".join(str(v) for v in value) if isinstance(value, list) else str(value)


# Keys whose change is a new prompt source: it widens.
SOURCE_KEYS = (BUILTIN, DEFINITION, "missing", PROMPT, PROMPT_FILE)
_GRANT_KEYS = (*SOURCE_KEYS, "skills", "mcp_servers", "tools", "lead_only")
# The other keys of an entry, shown with their value; an unknown key is only counted.
_VALUE_KEYS = ("provider", "model", "effort", "output_schema", "worktree")


def _entry_diff(
    name: str, old: dict[str, Any], new: dict[str, Any], granted: set[str] | None, found: Diff
) -> None:
    name = _word(name)
    if any(old.get(key) != new.get(key) for key in SOURCE_KEYS):
        found.widens.append(f"{name} gets a new prompt source ({describe(new)})")
    if (old.get("skills") is True) != (new.get("skills") is True):
        if new.get("skills") is True:
            found.widens.append(f"{name} gets skills")
        else:
            found.narrows.append(f"{name} loses skills")
    was, now_ = _servers(old.get("mcp_servers", [])), _servers(new.get("mcp_servers", []))
    if was != now_:
        if now_ == ALL:
            found.widens.append(f"{name} gets MCP all")
            found.servers = True
            found.server_grants.append((name, ALL))
        elif was == ALL:
            if granted is not None and set(now_) <= granted:
                found.narrows.append(f"{name} MCP all -> {_words(now_) or 'none'}")
            else:  # servers the profile may not grant: a widening
                found.widens.append(f"{name} MCP all -> {_words(now_)}")
                found.servers = True
                found.server_grants.append((name, [_word(s) for s in now_]))
        else:
            if added := [s for s in now_ if s not in was]:
                found.widens.append(f"{name} gets MCP {_words(added)}")
                found.servers = True
                found.server_grants.append((name, [_word(s) for s in added]))
            if removed := [s for s in was if s not in now_]:
                found.narrows.append(f"{name} loses MCP {_words(removed)}")
    if old.get("tools") != new.get("tools"):
        before, after = _tools(old.get("tools")), _tools(new.get("tools"))
        if before is None or after is None:
            shown = _tools_shown(new["tools"]) if "tools" in new else "its default"
            found.other.append(f"{name} tools = {shown}")
        else:
            if added := [t for t in after if t not in before]:
                found.widens.append(f"{name} gets tools {', '.join(map(_word, added))}")
            if removed := [t for t in before if t not in after]:
                found.narrows.append(f"{name} loses tools {', '.join(map(_word, removed))}")
    if (old.get("lead_only") is True) != (new.get("lead_only") is True):
        if new.get("lead_only") is True:
            found.narrows.append(f"{name} lead-only")
        else:
            found.widens.append(f"{name} no longer lead-only")
    if old.get("description") != new.get("description"):
        found.other.append(f"{name} description changed")
    for key in _VALUE_KEYS:
        if old.get(key) != new.get(key):
            if key in new:
                found.other.append(f"{name} {key} = {_quoted(new[key])}")
            else:
                found.other.append(f"{name} drops {key}")
    known = {*_GRANT_KEYS, *_VALUE_KEYS, "description"}
    unknown = sum(1 for key in {*old, *new} - known if old.get(key) != new.get(key))
    if unknown:
        found.other.append(f"{name}: {unknown} unknown key(s) changed")


def diff(old: dict[str, Any], new: dict[str, Any], granted: set[str] | None = None) -> Diff:
    """How roster `new` differs from `old` (both checked). `granted`: the MCP servers the
    approved profile grants, for "all" to a list (a narrowing only when the list is a subset
    of them); None: not known, so such a change is not a narrowing."""
    found = Diff()
    before = old.get("agents") if isinstance(old.get("agents"), dict) else {}
    after = new.get("agents") if isinstance(new.get("agents"), dict) else {}
    for name, table in after.items():
        if name not in before:
            table = table if isinstance(table, dict) else {}
            found.widens.append(f"adds {_word(name)} ({describe(table)})")
            if servers := _servers(table.get("mcp_servers", [])):
                found.servers = True
                grant = ALL if servers == ALL else [_word(s) for s in servers]
                found.server_grants.append((_word(name), grant))
        else:
            _entry_diff(name, before[name], table, granted, found)
    found.narrows += [f"removes {_word(name)}" for name in before if name not in after]
    if old.get("default", DEFAULT_AGENT) != new.get("default", DEFAULT_AGENT):
        found.other.append(f"default = {_word(new.get('default', DEFAULT_AGENT))}")
    if old.get("version") != new.get("version"):
        found.other.append(f"version = {_quoted(new.get('version', '-'))}")
    unknown = {*old, *new} - {"agents", "default", "version"}
    if changed_ := sum(1 for key in unknown if old.get(key) != new.get(key)):
        found.other.append(f"{changed_} unknown top-level key(s) changed")
    return found


def derived_pins(approved: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any] | None:
    """The pins of a derived approval: the approved pins of each definition and prompt file
    the narrowed roster still names (`fresh`: its pins taken now, for which keys it names),
    never the content found now, which the owner did not approve; None when it names one
    the approval does not pin or list as not found (then it is no narrowing)."""
    entries = approved.get("entries") or {}
    missing = set(approved.get("missing") or [])
    kept: dict[str, Any] = {}
    still_missing = []
    for key, pin in (fresh.get("entries") or {}).items():
        if key in entries:
            kept[key] = {**entries[key], "agents": pin.get("agents", [])}
        elif key in missing:
            still_missing.append(key)
        else:
            return None
    for key in fresh.get("missing") or []:
        if key in entries:  # pinned by the approval, not found now: the approved pin stays
            kept[key] = entries[key]
            continue
        if key not in missing:
            return None
        still_missing.append(key)
    pins = {key: value for key, value in approved.items() if key not in ("entries", "missing")}
    return {**pins, "entries": kept, "missing": sorted(still_missing)}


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
