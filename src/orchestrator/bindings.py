"""Project-bound workers: a role slot that an approved project profile maps to the project's
own agent definitions (docs/project-environments-design.md, §5 and §7).

A profile's `[roles.<slot>]` names a definition per provider. What runs is never the file in
a worktree but the **pinned** content of the approval (discovery.pins), stripped to the
ALLOWED keys (`name`, `description`, `model`, `tools`) and the prompt: hooks, MCP servers,
permission modes and every other key are dropped.

- `mapping(project_path, slot)` reads the approval that counts for the project at that path
  (profiles.for_path, cached per process) and gives the slot's definitions per provider and
  its `missing` rule; None when the slot is not mapped (no profile, none approved, a
  `reapprove` state that holds the roles back).
- At an agent's creation (core/dispatch) the mapping becomes the agent's **binding**, stored
  as JSON in `agents.binding`: the definitions and the rule as they were then. A profile
  changed or revoked afterwards changes nothing for the agent; it applies to new agents.
- Each turn `choose` picks the definition for the agent's provider, as that provider can take
  it (`Provider.project_agents`):

  | value      | how                                                                  |
  |------------|----------------------------------------------------------------------|
  | `inline`   | the definition is given inline and selected (Claude: `--agents` JSON  |
  |            | and `--agent`); live checks 1 and 2 of the design hold               |
  | `prompt`   | the definition's prompt becomes the system prompt (Codex:            |
  |            | `developer_instructions`)                                            |
  | `worktree` | inline would lose to a same-named file: the worktree's file is       |
  |            | selected by name, but only when its canonical hash equals the pin    |
  |            | and its frontmatter has only the allowed keys                        |
  | None       | the provider cannot take one (OpenCode until its live checks pass,   |
  |            | a plugin provider): as if it had no definition                       |

  Without a usable definition the `missing` rule decides: `builtin` (the Spartito role, with
  a note), `portable` (another provider's prompt as the system prompt, its tools not
  translated) or `refuse` (the spawn fails, naming the providers that have one).
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import config, loadout, profiles, providers, roles, roster, settings
from .models import Agent
from .providers import scan
from .roles import Role

ALLOWED = ("name", "description", "model", "tools")
PROVIDER_ORDER = ("claude", "codex", "opencode")
INLINE, PROMPT, WORKTREE, PORTABLE = "inline", "prompt", "worktree", "portable"
BUILTIN, REFUSE = "builtin", "refuse"
INHERIT = "inherit"  # a definition's model meaning the session's own (Claude subagents)


class Refused(Exception):
    """A mapped slot whose `missing` rule is `refuse` and whose provider has no definition."""


@dataclass
class Definition:
    """A pinned agent definition, stripped to the allowed keys and the prompt. `dropped`: the
    keys it had besides (shown, never passed on)."""

    provider: str
    name: str
    prompt: str
    description: str = ""
    model: str | None = None
    tools: list[str] | None = None
    path: str = ""
    sha256: str = ""
    dropped: list[str] = field(default_factory=list)

    def inline(self) -> dict[str, Any]:
        """The definition as Claude's `--agents` takes it: description and prompt, and the
        model and tools when it names them."""
        entry: dict[str, Any] = {"description": self.description or self.name}
        entry["prompt"] = self.prompt
        if self.tools is not None:
            entry["tools"] = self.tools
        if self.model and self.model != INHERIT:
            entry["model"] = self.model  # Claude checks it; `inherit` is its default anyway
        return entry


def _tools(value: Any) -> list[str] | None:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [item.strip() for item in value if item.strip()]
    return None  # another form (OpenCode's map of tools): not translated


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def definition(provider: str, name: str, pin: dict[str, Any]) -> Definition | None:
    """The definition of a pin (discovery.pins: an entry `agent:<provider>:<name>`), None when
    its content cannot be read. A Markdown file: its frontmatter and its body as the prompt;
    a Codex TOML file: `developer_instructions` as the prompt; an entry of a JSON file
    (opencode.json): its `prompt`."""
    content = pin.get("content")
    path = str(pin.get("path") or "")
    meta: dict[str, Any]
    if isinstance(content, dict):  # an entry of a JSON file
        meta, prompt = dict(content), _text(content.get("prompt"))
        meta.pop("prompt", None)
    elif not isinstance(content, str):
        return None
    elif path.endswith(".toml"):
        data = scan.parse_toml(content)
        if data is None:
            return None
        meta, prompt = dict(data), _text(data.get("developer_instructions"))
        meta.pop("developer_instructions", None)
    else:
        front, body, _ = scan.frontmatter(content)
        if front is not None and "$raw" in front:
            return None  # a frontmatter Spartito cannot read: nothing to strip it to
        meta, prompt = dict(front or {}), body.strip()
    description = meta.get("description")
    model = meta.get("model")
    return Definition(
        provider=provider,
        name=name,
        prompt=prompt,
        description=description.strip() if isinstance(description, str) else "",
        model=model.strip() if isinstance(model, str) and model.strip() else None,
        tools=_tools(meta.get("tools")) if "tools" in meta else None,
        path=path,
        sha256=str(pin.get("sha256") or ""),
        dropped=sorted(key for key in meta if key not in ALLOWED),
    )


# -- the mapping of a slot ------------------------------------------------------------


@dataclass
class Binding:
    """What an agent was created with, stored on it (agents.binding) and never read again
    from the profile or the roster.

    - A slot the profile's `[roles.<slot>]` maps (the older form, `source` empty): its
      definitions per provider (pinned) and its `missing` rule.
    - An entry of the project's agent roster (roster.py), `source` one of roster.SOURCES:
      `slot` is the agent's name (agents.role); the definitions and `missing` of a
      `definition` entry, with `builtin` its fallback; the pinned `prompt` text of a
      `prompt` or `prompt_file` entry; the grants (`skills`, `mcp_servers`, `tools`), the
      defaults it gives (`description`, `worktree`, `provider`, `model`, `effort`,
      `output_schema`) and `lead_only`. `approval`: the sha256 of the approval it came from.
    """

    slot: str
    missing: str = BUILTIN
    definitions: dict[str, Definition] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # provider -> name, pinned or not
    approval: str = ""  # the sha256 of the approval it came from
    source: str = ""  # "": a profile's [roles.<slot>]; else roster.SOURCES
    builtin: str | None = None
    prompt: str | None = None
    prompt_path: str | None = None
    skills: bool = False
    mcp_servers: str | list[str] = field(default_factory=list)
    tools: str | None = None
    lead_only: bool = False
    description: str = ""
    worktree: bool | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    output_schema: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        if not self.source:  # the older form, as older code wrote and reads it
            data = {key: data[key] for key in ("slot", "missing", "definitions", "names",
                                                "approval")}  # fmt: skip
        return json.dumps(data, sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str | None) -> Binding | None:
        """The binding stored on an agent; None for NULL (a Spartito role) or unreadable."""
        if not text:
            return None
        try:
            data = json.loads(text)
            definitions = {
                provider: Definition(**entry)
                for provider, entry in (data.get("definitions") or {}).items()
            }
            servers = data.get("mcp_servers") or []
            return cls(
                slot=data["slot"],
                missing=data.get("missing") or BUILTIN,
                definitions=definitions,
                names=dict(data.get("names") or {}),
                approval=data.get("approval") or "",
                source=data.get("source") or "",
                builtin=data.get("builtin"),
                prompt=data.get("prompt"),
                prompt_path=data.get("prompt_path"),
                skills=data.get("skills") is True,
                mcp_servers=servers if servers == roster.ALL else list(servers),
                tools=data.get("tools"),
                lead_only=data.get("lead_only") is True,
                description=data.get("description") or "",
                worktree=data.get("worktree"),
                provider=data.get("provider"),
                model=data.get("model"),
                effort=data.get("effort"),
                output_schema=data.get("output_schema"),
            )
        except ValueError, TypeError, KeyError, AttributeError:
            return None

    @property
    def rostered(self) -> bool:
        """An entry of an agent roster (else a profile's older [roles.<slot>])."""
        return bool(self.source)

    @property
    def defined(self) -> bool:
        """Whether it names project agent definitions (a `definition` entry, or a slot)."""
        return self.source in ("", roster.DEFINITION)

    @property
    def first_description(self) -> str:
        """The first definition's description, in PROVIDER_ORDER."""
        for definition in self._ordered():
            if definition.description:
                return definition.description
        return ""

    def _ordered(self) -> list[Definition]:
        order = {name: n for n, name in enumerate(PROVIDER_ORDER)}
        return [
            self.definitions[name]
            for name in sorted(self.definitions, key=lambda name: (order.get(name, 99), name))
        ]

    def summary(self) -> dict[str, Any]:
        """For replies and listings: the slot, the definition per provider and the rule."""
        return {"slot": self.slot, "definitions": dict(self.names), "missing": self.missing}

    def agent(self, answers: str) -> dict[str, Any]:
        """For the spawn reply: the roster entry the agent was created with."""
        source = (
            f"{roster.BUILTIN}:{self.builtin}" if self.source == roster.BUILTIN else self.source
        )
        return {
            "name": self.slot,
            "source": source,
            "skills": self.skills,
            "mcp_servers": self.mcp_servers,
            "answers": answers,
        }

    @classmethod
    def of_entry(cls, entry: roster.Entry, approval: roster.Approval) -> Binding:
        """An entry of the roster that applies, resolved: the pinned definitions and prompt
        file of its approval (never the files of a checkout)."""
        pins = approval.pinned.get("entries") or {}
        definitions = {}
        for provider, name in entry.definition.items():
            pin = pins.get(f"agent:{provider}:{name}")
            found = definition(provider, name, pin) if isinstance(pin, dict) else None
            if found is not None:
                definitions[provider] = found
        prompt, description = entry.prompt, entry.description
        if entry.source == roster.PROMPT_FILE:
            pin = pins.get(f"prompt:{entry.prompt_file}")
            content = pin.get("content") if isinstance(pin, dict) else None
            if isinstance(content, str):
                prompt, own = roster.prompt_text(content)
                description = description or own
            else:
                prompt = None  # not pinned when approved: it cannot run
        return cls(
            slot=entry.name,
            missing=entry.missing if entry.source == roster.DEFINITION else BUILTIN,
            definitions=definitions,
            names=dict(entry.definition),
            approval=approval.sha256,
            source=entry.source,
            builtin=entry.builtin,
            prompt=prompt,
            prompt_path=entry.prompt_file,
            skills=entry.skills,
            mcp_servers=entry.mcp_servers,
            tools=entry.tools,
            lead_only=entry.lead_only,
            description=description,
            worktree=entry.worktree,
            provider=entry.provider,
            model=entry.model,
            effort=entry.effort,
            output_schema=entry.output_schema,
        )


def mapping(project_path: str | Path | None, slot: str) -> Binding | None:
    """The slot's mapping under the profile that applies to the project at `project_path`;
    None when it maps nothing (or no project is registered there). Never raises: a profile
    that cannot be read maps nothing, and the Spartito role applies."""
    if not project_path or slot in profiles.UNMAPPABLE:
        return None
    try:
        status = profiles.for_path(project_path)
    except Exception:
        return None
    if status is None or status.approval is None or not status.profile:
        return None
    table = (status.profile.get("roles") or {}).get(slot)
    if not isinstance(table, dict):
        return None
    entries = status.approval.pinned.get("entries") or {}
    names = {
        provider: name
        for provider, name in table.items()
        if provider != "missing" and isinstance(name, str)
    }
    if not names:
        return None
    definitions = {}
    for provider, name in names.items():
        pin = entries.get(f"agent:{provider}:{name}")
        found = definition(provider, name, pin) if isinstance(pin, dict) else None
        if found is not None:
            definitions[provider] = found
    missing = table.get("missing") if table.get("missing") in profiles.MISSING else BUILTIN
    return Binding(slot, missing, definitions, names, status.approval.sha256)


def mapped_slots(project_path: str | Path | None) -> list[str]:
    """The slots the profile that applies maps (for the role listings)."""
    if not project_path:
        return []
    try:
        status = profiles.for_path(project_path)
    except Exception:
        return []
    if status is None or status.approval is None or not status.profile:
        return []
    return sorted(
        slot
        for slot, table in (status.profile.get("roles") or {}).items()
        if isinstance(table, dict) and slot not in profiles.UNMAPPABLE
    )


# -- the definition a turn runs with ------------------------------------------------


@dataclass
class Choice:
    """What a bound agent runs with on its provider: `definition` and `via` (INLINE, PROMPT,
    WORKTREE or PORTABLE); None: the Spartito role (`note` says why)."""

    definition: Definition | None
    via: str | None
    note: str | None = None


def worktree_matches(cwd: str | Path, definition: Definition) -> bool:
    """Whether the worktree's own file of a definition may stand in for the inline one (a
    provider whose inline definition loses to a same-named file): its canonical hash equals
    the pin and its frontmatter has only the allowed keys."""
    text = scan.read_text(Path(cwd), definition.path)
    if text is None:
        return False
    if definition.path.endswith(".toml"):
        form = profiles.canonical_toml(text)
        data = scan.parse_toml(text) or {}
        keys = set(data) - {"developer_instructions"}
    else:
        form = profiles.canonical_markdown(text)
        meta, _, _ = scan.frontmatter(text)
        keys = set(meta or {})
    if form is None or profiles.sha(form) != definition.sha256:
        return False
    return keys <= set(ALLOWED)


def choose(
    binding: Binding, provider: str, takes: str | None, cwd: str | Path | None = None
) -> Choice:
    """The definition a bound agent of `provider` runs with. `takes`: the provider's
    `project_agents`. Raises Refused under the `refuse` rule when there is none."""
    own = binding.definitions.get(provider)
    why = None
    if own is not None and takes in (INLINE, PROMPT):
        return Choice(own, takes)
    if own is not None and takes == WORKTREE:
        if cwd is not None and worktree_matches(cwd, own):
            return Choice(own, WORKTREE)
        why = (
            f"the worktree's {own.path} is not the approved definition or has keys besides"
            f" {', '.join(ALLOWED)}"
        )
    elif own is not None:
        why = f"{provider} cannot run a project agent definition yet (not verified)"
    elif provider in binding.names:
        why = f"{provider}'s definition '{binding.names[provider]}' was not found when approved"
    else:
        where = "agent roster" if binding.rostered else "profile"
        why = f"the {where} names no {provider} definition"
    if binding.missing == PORTABLE:
        others = [d for d in binding._ordered() if d.provider != provider or takes is None]
        if others:
            other = others[0]
            return Choice(
                other,
                PORTABLE,
                f"role '{binding.slot}': {why}; the prompt of {other.provider}'s"
                f" '{other.name}' is the system prompt (its tools are not translated)",
            )
    if binding.missing == REFUSE:
        having = ", ".join(sorted(binding.definitions)) or "none"
        where = "the project's agent roster" if binding.rostered else "the project profile"
        raise Refused(
            f"role '{binding.slot}' is mapped by {where}, but {why}"
            f" (missing = refuse); providers with a definition: {having}"
        )
    if binding.rostered:
        fallback = f"the Spartito role '{binding.builtin}' applies"
    else:
        fallback = "the Spartito role applies"
    return Choice(None, None, f"role '{binding.slot}': {why}; {fallback}")


# -- the agent roster (roster.py) ------------------------------------------------------

# Spartito's own agents: never in a roster, looked up as they always were.
OWN_ROLES = profiles.UNMAPPABLE
SCHEMA, PROSE = "schema", "prose"


def roster_of(project_path: str | Path | None) -> roster.Status | None:
    """The roster of the project at `project_path` when one applies (approved, drift,
    reapprove); None when the interim roster applies. Never raises."""
    if not project_path:
        return None
    try:
        found = roster.for_path(project_path)
    except Exception:
        return None
    return found if roster.applies(found) else None


def default_role(project_path: str | Path | None) -> str:
    """The agent spawn_agent starts when it names no role: the roster's `default`, else
    worker."""
    found = roster_of(project_path)
    return found.default if found is not None else roster.DEFAULT_AGENT


def home_role(name: str) -> Role | None:
    """The owner's own role `name` (`~/.orchestrator/roles/<name>.md`), None without one."""
    try:
        if not (config.user_roles_dir() / f"{name}.md").is_file():
            return None
        return roles.load(name, None)
    except KeyError, OSError, UnicodeDecodeError, ValueError:
        return None


def _home_entry(name: str, found: roster.Status) -> Role:
    """The owner's home role `name` under the project's roster, bound like a `builtin`
    entry (stored on the agent), so that its turns resolve it through roster.spartito_role
    (home or packaged), never through `.orch/roles/`. A name that is not lowercase is
    refused before the lookup (a case-insensitive filesystem would match it). Raises
    KeyError."""
    if not profiles.SLOT_RE.match(name) or home_role(name) is None:
        raise _unknown(name, found)
    assert found.approval is not None
    binding = Binding(slot=name, source=roster.BUILTIN, builtin=name,
                      approval=found.approval.sha256)  # fmt: skip
    role = entry_role(binding)
    role.source = f"home role '{name}' (outside the agent roster)"
    return role


def _unknown(name: str, found: roster.Status) -> KeyError:
    names = [entry.name for entry in found.entries()]
    hint = ""
    if name.lower() != name and name.lower() in names:
        hint = f" (names are lowercase: '{name.lower()}')"
    elif name in found.held:
        hint = " (held until the owner approves the roster again)"
    listed = ", ".join(names) or "none"
    return KeyError(
        f"unknown agent '{name}'{hint}: this project's agent roster has {listed};"
        " ask the user to add one"
    )


def layer(binding: Binding, below: dict[str, str]) -> dict[str, str]:
    """A roster entry's loadout layer, in place of the frontmatter's: `below` (a `builtin`
    role's frontmatter, else none: loadout.FALLBACK follows) with the entry's grants. A
    `builtin` entry that grants nothing has exactly its role's frontmatter; the others are
    given no skills and no MCP servers unless the entry grants them."""
    declared = dict(below)
    builtin = binding.source == roster.BUILTIN
    if binding.tools is not None:
        declared["tools"] = binding.tools
    if binding.skills:  # the project's skills and commands, never the user's (as a lead's)
        declared["slash_commands"] = "true"
        declared["setting_sources"] = "project,local"
        tools = declared.get("tools")
        if isinstance(tools, str) and tools.strip().lower() not in ("default", "none"):
            names = loadout._items(tools, "tools")
            if "Skill" not in names:
                declared["tools"] = ",".join([*names, "Skill"])
    elif not builtin:
        declared["slash_commands"] = "false"
    if binding.mcp_servers:
        declared["mcp"] = "project"
    elif not builtin:
        declared["mcp"] = "strict"
    return declared


def server_filter(role: Role) -> list[str] | None:
    """The project MCP servers a roster agent selects (its `mcp_servers` list); None: all of
    the approved profile's (`"all"`, or not a roster agent)."""
    binding = role.binding
    if binding is None or not binding.rostered or binding.mcp_servers == roster.ALL:
        return None
    return list(binding.mcp_servers)


def _builtin(binding: Binding) -> Role:
    name = binding.builtin or ""
    base = roster.spartito_role(name) if name else None
    if base is None:
        raise KeyError(
            f"agent '{binding.slot}': there is no Spartito role '{name}' on this machine"
        )
    if base.lead:
        raise KeyError(f"agent '{binding.slot}': the role '{name}' leads, which a roster agent"
                       " never does")  # fmt: skip
    return base


def _schema(binding: Binding, below: str | None) -> str | None:
    value = binding.output_schema
    if value is None:
        return below
    return None if value.strip().lower() in ("", roster.NONE_SCHEMA) else value


def entry_role(binding: Binding) -> Role:
    """The role of a roster entry's binding: what a new agent of it is created with, and
    (with the definition chosen per turn, role_for_agent) what its turns run. Raises
    KeyError when it cannot run here (a `builtin` role this machine lacks or that leads, a
    prompt file that was not pinned)."""
    common: dict[str, Any] = {
        "name": binding.slot,
        "lead": False,
        "source": f"agent roster [agents.{binding.slot}]",
        "binding": binding,
        "effort": binding.effort,
    }
    if binding.source == roster.BUILTIN:
        base = _builtin(binding)
        return roles.Role(
            prompt=base.prompt,
            description=binding.description or base.description,
            worktree=base.worktree if binding.worktree is None else binding.worktree,
            provider=binding.provider or base.provider,
            model=binding.model or base.model,
            loadout=layer(binding, base.loadout),
            output_schema=_schema(binding, base.output_schema),
            **common,
        )
    if binding.source in (roster.PROMPT, roster.PROMPT_FILE):
        if not binding.prompt:
            raise KeyError(
                f"agent '{binding.slot}': its prompt file {binding.prompt_path} was not pinned"
                " when the roster was approved"
            )
        return roles.Role(
            prompt=binding.prompt,
            description=binding.description,
            worktree=True if binding.worktree is None else binding.worktree,
            provider=binding.provider,
            model=binding.model,
            loadout=layer(binding, {}),
            output_schema=_schema(binding, None),
            **common,
        )
    fallback = None
    if binding.builtin:
        with contextlib.suppress(KeyError):
            fallback = _builtin(binding)
    return roles.Role(
        prompt="",
        description=binding.description
        or binding.first_description
        or (fallback.description if fallback else ""),
        worktree=True if binding.worktree is None else binding.worktree,
        # Chosen as for a mapped slot: never switched by the definition (`missing` decides).
        provider=binding.provider or (fallback.provider if fallback else None),
        model=binding.model,
        loadout=layer(binding, {}),
        output_schema=None,
        **common,
    )


def fallback_role(binding: Binding) -> Role:
    """What a `definition` entry runs without a definition for its provider under
    `missing = builtin`: its `builtin` role, with the entry's grants. Raises KeyError."""
    if not binding.builtin:
        raise KeyError(f"agent '{binding.slot}': no `builtin` role to fall back to")
    role = entry_role(dataclasses.replace(binding, source=roster.BUILTIN))
    role.binding = binding  # the entry's: its definitions stay, for another provider
    return role


def answers(binding: Binding | None, provider: str, takes: str | None) -> str:
    """How an agent created with `binding` answers on `provider`: SCHEMA (its role's schema,
    as a Spartito role) or PROSE (a project agent definition, or a prompt without an
    `output_schema`)."""
    if binding is None or binding.source == roster.BUILTIN:
        return SCHEMA
    if binding.source in (roster.PROMPT, roster.PROMPT_FILE):
        return SCHEMA if _schema(binding, None) else PROSE
    if takes == WORKTREE and provider in binding.definitions:
        return PROSE  # the worktree's own file, checked at each turn
    try:
        return PROSE if choose(binding, provider, takes).definition is not None else SCHEMA
    except Refused:
        return PROSE


# -- roles ------------------------------------------------------------------------------


def load_role(name: str, project_path: str | Path | None = None, *, mapped: bool = True) -> Role:
    """The role `name` for a new agent.

    Under the project's agent roster (approved, drift, reapprove): the roster's entry
    `name`, resolved (entry_role), else the owner's home role of that name; any other name,
    a packaged role the roster omits or an unlisted `.orch/roles/` file included, is
    refused. Spartito's own agents (lead, orchestrator) are looked up as always.

    Under the interim roster: a slot the project's approved profile maps gives a mapped role
    (it wins over `.orch/roles/<name>.md`); else the Spartito role (roles.load).
    `mapped=False`: the Spartito role only. Raises KeyError.

    Here, not in roles.load, because the profile is read through profiles.py, which imports
    the providers, and roles may not (they reach roles through the loadout)."""
    found = roster_of(project_path) if mapped and name not in OWN_ROLES else None
    if found is not None and found.approval is not None:
        entry = found.entry(name)
        if entry is None:
            return _home_entry(name, found)
        return entry_role(Binding.of_entry(entry, found.approval))
    found_slot = mapping(project_path, name) if mapped and project_path else None
    if found_slot is None:
        return roles.load(name, project_path)
    try:
        own = roles.load(name, project_path)
    except KeyError:
        own = None  # a custom slot only the profile defines
    return roles.Role(
        name=name,
        prompt="",
        description=found_slot.first_description or (own.description if own else ""),
        lead=False,
        worktree=True,
        # Chosen as today: never switched by the mapping (`missing` decides).
        provider=own.provider if own else None,
        loadout=dict(loadout.PROJECT_AGENT),
        source=f"project profile [roles.{name}]",
        output_schema=None,
        binding=found_slot,
    )


def _with_effort(role: Role, provider: str) -> Role:
    """An entry's effort only where the agent's provider has it."""
    if role.effort and role.effort not in getattr(providers.PROVIDERS.get(provider), "efforts", ()):
        role.effort = None
    return role


def role_for_agent(agent: Agent, project_path: str | Path | None, takes: str | None) -> Role:
    """The role an existing agent's turn runs with: its stored binding (agents.binding) on
    its provider, as that provider takes a definition (`takes`: its `project_agents`), else
    its Spartito role. A profile or roster changed since the agent was created changes
    neither: a roster entry's prompt source and grants are its binding's. Raises KeyError,
    and Refused for a binding without a definition under `missing = refuse`."""
    stored = Binding.from_json(agent.binding)
    if stored is None:
        return roles.load(agent.role, project_path)
    if stored.rostered and not stored.defined:
        role = entry_role(stored)
        if stored.source != roster.BUILTIN:  # its prompt is the system prompt, in the frame
            prompt = Definition(agent.provider, stored.slot, role.prompt, role.description)
            role.definition = Choice(prompt, PROMPT)
        return _with_effort(role, agent.provider)
    choice = choose(stored, agent.provider, takes, agent.cwd)
    if choice.definition is None:
        role = fallback_role(stored) if stored.rostered else roles.load(agent.role, project_path)
        role.definition = choice  # its note says why
        return _with_effort(role, agent.provider)
    definition = choice.definition
    model, choice = _model(choice)
    if stored.rostered:
        declared = layer(stored, {})
        source = f"agent roster [agents.{stored.slot}]"
    else:
        declared = dict(loadout.PROJECT_AGENT)
        source = f"project profile [roles.{stored.slot}]"
    return _with_effort(
        roles.Role(
            name=agent.role,
            # Selected by name (inline, or the worktree's own file): the prompt is the
            # definition's own. Otherwise it is the system prompt.
            prompt="" if choice.via in (INLINE, WORKTREE) else definition.prompt,
            description=definition.description,
            lead=False,
            worktree=True,
            provider=definition.provider,
            model=model or (stored.model if stored.rostered else None),
            loadout=declared,
            source=source,
            output_schema=None,
            binding=stored,
            definition=choice,
            effort=stored.effort,
        ),
        agent.provider,
    )


def _model(choice: Choice) -> tuple[str | None, Choice]:
    """The model a definition sets for its turns: only one passed as the system prompt of its
    own provider (Codex's `-m`), and only as settings.check_model accepts it; else None, with
    a note when it is ignored. An inline definition carries its model in `--agents`; the
    worktree's own file and a portable prompt never set one."""
    definition = choice.definition
    if definition is None or choice.via != PROMPT or not definition.model:
        return None, choice
    if definition.model == INHERIT:
        return None, choice
    try:
        return settings.check_model(definition.model), choice
    except ValueError as error:
        note = f"{definition.provider}'s '{definition.name}': its model is ignored ({error})"
        joined = "; ".join(filter(None, (choice.note, note)))
        return None, Choice(definition, choice.via, joined)


def available_roles(project_path: str | Path | None = None) -> list[Role]:
    """The roles an agent can be created with in the project under the interim roster: the
    Spartito roles, a slot the profile maps as its mapped role."""
    names = {role.name for role in roles.available(project_path)}
    names.update(mapped_slots(project_path))
    return [load_role(name, project_path) for name in sorted(names)]


def known_names(project_path: str | Path | None) -> set[str] | None:
    """The agent names `loadout.toml` tables may name under the project's roster (its
    agents, the owner's home roles, Spartito's own); None under the interim roster."""
    found = roster_of(project_path)
    if found is None:
        return None
    return {*(entry.name for entry in found.entries()), *roster.home_roles(), *OWN_ROLES}


def listing(project_path: str | Path | None, takes: str | None = None) -> list[dict[str, Any]]:
    """What list_roles shows. Under the project's roster: its agents in its order, each
    {name, description, source, answers, worktree, lead, lead_only, skills, mcp_servers,
    provider} (`binding` for a definition; `unavailable` with the reason for one that cannot
    run here), then the owner's home roles it does not shadow (source `home`). Under the
    interim roster: the roles of before, with source `interim` when a project is given.
    `takes`: how the project's default provider takes a definition (for `answers`)."""
    found = roster_of(project_path)
    if found is None or found.approval is None:
        listed = []
        for r in available_roles(project_path):
            entry: dict[str, Any] = {"name": r.name, "description": r.description, "lead": r.lead}
            entry["worktree"] = r.worktree
            if r.binding is not None:  # mapped by the project's profile: per provider
                entry["binding"] = r.binding.summary()
            if project_path:
                entry["source"] = "interim"
            listed.append(entry)
        return listed
    listed = []
    for item in found.entries():
        binding = Binding.of_entry(item, found.approval)
        entry = {"name": item.name, "description": item.description, "source": item.shown_source}
        try:
            role = entry_role(binding)
        except KeyError as exc:
            role = None
            entry["unavailable"] = str(exc.args[0])
        if item.source == roster.DEFINITION:
            entry["answers"] = PROSE
        elif item.source == roster.BUILTIN:
            entry["answers"] = SCHEMA if role is not None and role.output_schema else PROSE
        else:
            entry["answers"] = SCHEMA if _schema(binding, None) else PROSE
        entry.update(
            description=role.description if role else item.description,
            worktree=role.worktree if role else item.worktree is not False,
            lead=False,
            lead_only=item.lead_only,
            skills=item.skills,
            mcp_servers=item.mcp_servers,
            provider=role.provider if role else item.provider,
        )
        if item.source == roster.DEFINITION:
            entry["binding"] = binding.summary()
        listed.append(entry)
    shadowed = {item.name for item in found.entries()} | set(OWN_ROLES)
    for name in roster.home_roles():
        own = home_role(name) if name not in shadowed else None
        if own is not None:
            listed.append(
                {
                    "name": own.name,
                    "description": own.description,
                    "source": "home",
                    "lead": own.lead,
                    "worktree": own.worktree,
                }
            )
    return listed
