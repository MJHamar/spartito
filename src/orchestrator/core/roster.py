"""The project's agent roster for the interfaces (roster.py has the file, its checks, its
states and the default; bindings.py what an entry resolves into; discovery.py its pins and
drift): its status, lint, review and approval, revocation, drift, `init` and the roster
`add_project` writes.

Approving, revoking and `init` are the owner's alone, as for the profile (core/profiles.py):
the command line, the dashboard or the answer to a proposal's decision. The orchestrator's
`add_project` only proposes: it writes the default roster and opens a decision, whose answer
(core/profiles.answer_proposal) approves or rejects it.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .. import bindings, config, decisions, discovery, git, profiles, providers, roster
from ..errors import OrchestratorError
from ..models import Agent, Project
from ..store import Store
from . import profiles as project_profiles

# How add_project treats the roster: OWNER writes the default when the repository has none
# and approves it; PROPOSE writes it and opens a proposal decision for the proposer; None
# writes nothing (the facade's default: a caller that is neither).
OWNER, PROPOSE = "owner", "propose"


class Facade(Protocol):
    store: Store

    def project(self, name: str) -> Project: ...

    def agent(self, agent_id: str) -> Agent: ...


def roster_status(orch: Facade, project: str) -> roster.Status:
    """The project's agent roster: state, the file, the approval that counts and what
    applies. Never raises for what the roster holds (state `unavailable`)."""
    found = orch.project(project)
    return roster.safe_status(orch.store, found.name, found.path)


def lint_roster(orch: Facade, project: str) -> tuple[profiles.File, list[str]]:
    """The roster file, read from the main checkout and checked, and the warnings: unknown
    keys, a `builtin` role this machine lacks, the profile's older `[roles.*]`."""
    found = orch.project(project)
    file = roster.read(found.path)
    try:
        profile = profiles.status(orch.store, found.name, found.path).profile
    except Exception:
        profile = None
    return file, roster.warnings(file, profile)


def review_roster(orch: Facade, project: str) -> tuple[profiles.File, dict[str, Any] | None]:
    """What an approval shows the owner: the roster file, checked, and the pins of the
    definitions and prompt files it names, taken once; None for a file that cannot be
    approved. Pass both to approve_roster, which approves exactly these or refuses."""
    found = orch.project(project)
    file = roster.read(found.path)
    if not file.valid or file.data is None:
        return file, None
    return file, discovery.roster_pins(file.data, found.path)


def approve_roster(
    orch: Facade, project: str, sha256: str | None = None, pins: dict[str, Any] | None = None
) -> roster.Status:
    """Approve the roster file as it is now, revoking the approval before. `sha256` and
    `pins`: the hash and the pins the owner was shown (review_roster); refused when the file
    no longer has that hash or a pinned definition or prompt file changed since, and the
    shown pins are the ones recorded. Without `pins` they are taken now. An approval of the
    same hash and pins that counts already is kept as it is."""
    found = orch.project(project)
    file = roster.read(found.path)
    if not file.exists:
        raise OrchestratorError(f"project '{found.name}' has no agent roster ({file.path})")
    if not file.valid or file.data is None:
        raise OrchestratorError(
            f"the agent roster of '{found.name}' has errors: {'; '.join(file.errors)}"
        )
    if sha256 is not None and sha256 != file.sha256:
        raise OrchestratorError(
            f"the agent roster of '{found.name}' changed since it was shown"
            f" (sha256 {file.sha256}); check it again"
        )
    fresh = discovery.roster_pins(file.data, found.path)
    if pins is None:
        pins = fresh
    elif (shown := discovery.pin_hashes(pins)) != (now_ := discovery.pin_hashes(fresh)):
        changed = sorted(k for k in {*shown, *now_} if shown.get(k, "-") != now_.get(k, "-"))
        raise OrchestratorError(
            f"a prompt of the agent roster of '{found.name}' changed since it was shown"
            f" ({', '.join(changed)}): show it again"
        )
    if hidden := profiles.hidden_in_grants(pins):
        raise OrchestratorError(
            f"a prompt of the agent roster of '{found.name}' holds characters that cannot be"
            " shown, so it cannot be approved: " + "; ".join(hidden)
        )
    current = roster.latest(orch.store, found.name)
    if (
        current is None
        or current.sha256 != file.sha256
        or current.known != set(file.known)
        or discovery.pin_hashes(current.pinned) != discovery.pin_hashes(pins)
    ):
        roster.approve(orch.store, found.name, file, pins)
        discovery.settle_roster(orch.store, found)
    return roster.safe_status(orch.store, found.name, found.path)


def revoke_roster(orch: Facade, project: str) -> profiles.Approval:
    """Revoke the roster's approval that counts; refused when there is none. The interim
    roster applies again."""
    found = orch.project(project)
    revoked = roster.revoke(orch.store, found.name)
    if revoked is None:
        raise OrchestratorError(f"project '{found.name}' has no approved agent roster")
    return revoked


def roster_drift(orch: Facade, project: str) -> discovery.Drift:
    """How the project differs from its approved roster, fully checked."""
    return discovery.roster_drift(orch.store, orch.project(project))


def roster_history(orch: Facade, project: str) -> list[profiles.Approval]:
    return roster.history(orch.store, orch.project(project).name)


def role_listing(orch: Facade, project: str | None) -> list[dict[str, Any]]:
    """What list_roles shows (bindings.listing): the roster's agents, or the interim's
    roles, of a project; Spartito's roles without one."""
    if project is None:
        return bindings.listing(None)
    found = orch.project(project)
    takes = getattr(providers.PROVIDERS.get(found.default_provider), "project_agents", None)
    return bindings.listing(found.path, takes)


# -- init ----------------------------------------------------------------------------


def generate_roster(orch: Facade, project: str) -> roster.Generated:
    """The roster `init` would write for the project: the default, with the approved
    profile's `[roles.*]` and the `.orch/roles/` files translated. Refused when the project
    has a roster file: the repository's own is never overwritten."""
    found = orch.project(project)
    path = roster.path_of(found.path)
    if path.exists() or path.is_symlink():
        raise OrchestratorError(
            f"project '{found.name}' has an agent roster already ({path}): check it with"
            f" `{config.CLI_NAME} project agents show {found.name}` and approve it with"
            f" `{config.CLI_NAME} project agents approve {found.name}`"
        )
    try:
        status = profiles.status(orch.store, found.name, found.path)
        held = "roles" in status.held
        profile = status.profile if status.approval is not None and not held else None
    except Exception:
        profile = None
    return roster.generate(found.name, found.path, profile)


def write_roster(orch: Facade, project: str, text: str) -> profiles.File:
    """Write a roster's text as the project's `.orch/agents.toml`, untracked, never over an
    existing file (or through a link); the file as written, checked."""
    found = orch.project(project)
    writer = project_profiles.PrivateFile(found, text, roster.FILENAME, create_only=True)
    try:
        try:
            writer.prepare()
            writer.place()
        except OrchestratorError:
            raise
        except OSError as exc:
            raise writer._refuse(f"cannot be written: {exc.strerror or exc}") from None
    finally:
        writer.close()
    roster.forget()
    return roster.read(found.path)


def init_roster(orch: Facade, project: str, sha256: str) -> roster.Status:
    """`init`: write the generated roster the owner was shown (`sha256`: its hash) and
    approve it. Refused when the project has a roster file, or when what would be written
    is no longer what was shown."""
    generated = generate_roster(orch, project)
    shown = roster.parse(generated.text)
    if shown.sha256 != sha256:
        raise OrchestratorError("the generated roster changed since it was shown: run it again")
    written = write_roster(orch, project, generated.text)
    return approve_roster(orch, project, written.sha256)


@dataclass
class Seeded:
    """What add_project did about the roster."""

    state: str
    wrote: bool = False
    decision_id: int | None = None
    notes: list[str] = field(default_factory=list)


def seed_roster(
    orch: Facade, project: Project, mode: str | None, proposer: Agent | None = None
) -> Seeded | None:
    """add_project's roster: the default written as `.orch/agents.toml` when the repository
    has none, untracked. OWNER approves it as well; PROPOSE opens a proposal decision for
    `proposer` (the interim applies meanwhile). A repository's own roster is never
    overwritten: it stays `unapproved`. Never raises: a failure is a note."""
    if mode is None:
        return None
    path = roster.path_of(project.path)
    cli = config.CLI_NAME
    if path.exists() or path.is_symlink():
        state = roster.safe_status(orch.store, project.name, project.path).state
        return Seeded(
            state,
            notes=[
                f"the repository has an agent roster of its own ({state}): check it with"
                f" `{cli} project agents show {project.name}` and approve it with"
                f" `{cli} project agents approve {project.name}`"
            ],
        )
    data = roster.default_data()
    text = roster.render(data, roster.HEADER.format(cli=cli, project=project.name))
    try:
        file = write_roster(orch, project.name, text)
        if mode == OWNER:
            status = approve_roster(orch, project.name, file.sha256)
            return Seeded(status.state, wrote=True)
        seeded = Seeded(roster.UNAPPROVED, wrote=True)
        if proposer is not None and file.valid:
            seeded.decision_id = propose_roster(orch, project, file, proposer)
            seeded.state = roster.PROPOSED
        return seeded
    except Exception as exc:
        state = roster.safe_status(orch.store, project.name, project.path).state
        return Seeded(state, notes=[f"the default agent roster was not set up: {exc}"[:300]])


def propose_roster(orch: Facade, project: Project, file: profiles.File, proposer: Agent) -> int:
    """Store a roster as the project's proposal (superseding the one before) and open its
    decision for the owner, recorded for `proposer`; the decision's number."""
    assert file.data is not None
    pins = discovery.roster_pins(file.data, project.path)
    names = ", ".join(roster.order(file.text)) or "none"
    question = (
        f"Approve the agent roster of '{project.name}' (sha256 {(file.sha256 or '')[:12]})?"
        f" Agents: {names}."
    )
    if roster.is_default(file.data):
        question += " It is the default: Spartito's roles, granting nothing beyond them."
    cli = config.CLI_NAME
    recommendation = (
        f"Read it first: `{cli} project agents show {project.name}`. Commit shares the roster"
        " with everyone who clones the repository; private keeps it in this checkout only."
    )
    return _open_proposal(orch, project, file, pins, proposer, question, recommendation)[0]


def _open_proposal(
    orch: Facade,
    project: Project,
    file: profiles.File,
    pins: dict[str, Any],
    proposer: Agent,
    question: str,
    recommendation: str,
) -> tuple[int, profiles.Approval, list[int]]:
    """Store the proposal, withdraw the decisions of the ones it supersedes and open its
    own; the decision's number, the row and the superseded decisions."""
    row, superseded = profiles.propose(orch.store, project.name, file, pins, roster.TABLE)
    for decision_id in superseded:
        decisions.supersede(orch.store, decision_id, f"superseded by proposal #{row.id}")
    try:
        decision = decisions.record(
            orch.store,
            proposer,
            question[: decisions.QUESTION_CHARS],
            project_profiles.PROPOSAL_OPTIONS,
            recommendation,
        )
    except BaseException:
        profiles.drop_proposal(orch.store, row.id, roster.TABLE)
        raise
    profiles.set_decision(orch.store, row.id, decision.id, roster.TABLE)
    return decision.id, row, superseded


# -- a lead's changes: proposals, and narrowing at once -----------------------------------


def _ordered(row: profiles.Approval) -> dict[str, Any]:
    """A stored roster's data in its text's order (the canonical form sorts the agents)."""
    try:
        data = tomllib.loads(row.text or "")
        if profiles.digest(data) == row.sha256:
            return data
    except Exception:
        pass
    return row.data


def granted_servers(orch: Facade, project: str) -> set[str]:
    """The MCP servers the project's approved profile grants (its pins): what a roster's
    `mcp_servers` selects from."""
    approval = profiles.latest(orch.store, project)
    entries = (approval.pinned.get("entries") or {}) if approval else {}
    return {key.rpartition(":")[2] for key in entries if str(key).startswith("mcp:")}


def proposal_diff(orch: Facade, project: str) -> roster.Diff | None:
    """How the waiting roster proposal differs from the approved roster (from Spartito's
    default without one); None when no proposal waits."""
    found = orch.project(project)
    waiting = profiles.proposal(orch.store, found.name, roster.TABLE)
    if waiting is None:
        return None
    approval = roster.latest(orch.store, found.name)
    old = approval.data if approval else roster.default_data()
    return roster.diff(old, waiting.data, granted_servers(orch, found.name))


def _committed(orch: Facade, project: Project, approval: profiles.Approval) -> bool:
    """Whether the roster follows the commit mode: its file is tracked in git, or the
    approval a derived one narrows was answered "approve and commit". Otherwise it is
    private, and Spartito writes the file. When git cannot tell, committed: nothing is
    written."""
    rel = f".orch/{roster.FILENAME}"
    try:
        if git.git(project.path, "ls-files", "--", rel, timeout=discovery.GIT_SECONDS):
            return True
    except git.GitError, OSError:
        return True
    root = roster.root_of(orch.store, approval)
    decision = decisions.get(orch.store, root.decision_id) if root.decision_id else None
    answer = (decision.answer or "") if decision else ""
    return answer.strip().lower() == project_profiles.COMMIT


def change_roster(
    orch: Facade, project: str, changes: Any, agent_id: str | None = None
) -> dict[str, Any]:
    """A change to the project's agent roster (propose_project_profile's `agents`, or the
    owner's `project agents rm` with `agent_id` None): each `{name: entry}` replaces the
    whole entry, `{name: None}` removes it, `"default"` sets the default agent. The base is
    the waiting proposal, else the approved roster, else the file, else the default (for the
    owner always the approved roster: a derived approval supersedes the proposal). The
    result is rendered, checked like lint and pinned, then:

    - it **only narrows** the approved roster (roster.diff): it applies at once as a derived
      approval, with the approval's own pins, and the file follows the approval's mode
      (private: Spartito writes it; committed: the approved copy applies until a worker
      commits it). The proposer's log gets an info event for the owner.
    - anything else becomes a proposal and its decision for the owner, a diff as its
      question. The owner (`agent_id` None) only narrows: anything else is refused.
    """
    found = orch.project(project)
    proposer = orch.agent(agent_id) if agent_id else None
    if proposer is not None and proposer.project not in (None, found.name):
        raise OrchestratorError(f"you may only act within project '{proposer.project}'")
    waiting = profiles.proposal(orch.store, found.name, roster.TABLE)
    approval = roster.latest(orch.store, found.name)
    if proposer is None:  # the owner: from what they approved, never from a lead's proposal
        if approval is None:
            raise OrchestratorError(
                f"the agent roster of '{found.name}' has no approval: edit"
                f" .orch/{roster.FILENAME} and approve it with"
                f" `{config.CLI_NAME} project agents approve {found.name}`"
            )
        waiting = None
    if waiting is not None or approval is not None:
        base_row = waiting or approval
        assert base_row is not None
        base, base_sha = _ordered(base_row), base_row.sha256
    else:
        current = roster.read(found.path)
        if current.exists and (not current.valid or current.text is None):
            raise OrchestratorError(
                f"the agent roster file of '{found.name}' has errors: "
                + "; ".join(current.errors)
                + "; it must be fixed first"
            )
        if current.exists:
            base, base_sha = tomllib.loads(current.text or ""), current.sha256
        else:
            base, base_sha = roster.default_data(), None
    try:
        data = roster.changed(base, changes)
        text = roster.render(data, roster.HEADER.format(cli=config.CLI_NAME, project=found.name))
    except (ValueError, TypeError) as exc:
        raise OrchestratorError(f"the agents change cannot be applied: {exc}") from None
    if len(text.encode("utf-8", "surrogatepass")) > profiles.MAX_BYTES:
        raise OrchestratorError(f"the roster is too large (at most {profiles.MAX_BYTES} bytes)")
    file = roster.parse(text, roster.path_of(found.path))
    if not file.valid or file.data is None:
        raise OrchestratorError("the agent roster would have errors: " + "; ".join(file.errors))
    if file.sha256 == base_sha:
        raise OrchestratorError("the change leaves the agent roster as it is")
    pins = discovery.roster_pins(file.data, found.path)
    if hidden := profiles.hidden_in_grants(pins):
        raise OrchestratorError(
            "a prompt the roster names holds characters that cannot be shown, so it cannot"
            " be proposed: " + "; ".join(hidden)
        )
    old = approval.data if approval else roster.default_data()
    change = roster.diff(old, file.data, granted_servers(orch, found.name))
    reply: dict[str, Any] = {"diff": change.to_dict(), "unknown_keys": file.unknown}
    derived = (
        roster.derived_pins(approval.pinned, pins)
        if approval is not None and change.narrowing and not file.unknown
        else None
    )
    if approval is not None and derived is not None:
        return {**reply, **_derive(orch, found, file, derived, approval, change, proposer)}
    if proposer is None:
        raise OrchestratorError(
            "this change does not only narrow the approved agent roster"
            + (f" ({change.text()})" if approval else " (it has no approval)")
            + f": edit .orch/{roster.FILENAME} and approve it with"
            f" `{config.CLI_NAME} project agents approve {found.name}`"
        )
    sha = (file.sha256 or "")[:12]
    if approval is not None:
        prefix = f"Change the agent roster of '{found.name}' (sha256 {sha})? "
    else:
        prefix = (
            f"Approve the agent roster proposed for '{found.name}' (sha256 {sha})? Against"
            " Spartito's default roles: "
        )
    question = prefix + change.summary(decisions.QUESTION_CHARS - len(prefix))
    recommendation = _recommendation(found.name, change)
    decision_id, row, superseded = _open_proposal(
        orch,
        found,
        file,
        pins,
        proposer,
        project_profiles._clip(question, decisions.QUESTION_CHARS),
        recommendation,
    )
    return {
        "proposal": row.id,
        "decision_id": decision_id,
        "sha256": row.sha256,
        "narrowing": False,
        **reply,
        "grants": sorted((pins.get("entries") or {}).keys()),
        "not_found": pins.get("missing") or [],
        "superseded_decisions": superseded,
    }


def _is_approved(approval: profiles.Approval) -> Callable[[bytes], bool]:
    """Whether a roster file's content is the approved one (its canonical hash): what the
    private write may replace when it moves the narrowed file into place."""

    def check(raw: bytes) -> bool:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        if len(raw) > profiles.MAX_BYTES:
            return False
        return roster.parse(text).sha256 == approval.sha256

    return check


def _recommendation(project: str, change: roster.Diff) -> str:
    """A roster proposal's recommendation: where its whole diff and entries are shown,
    SERVER_RISK when an agent gains a server, and as much of the whole diff as fits (the
    question shows each part cut, with its count)."""
    cli = config.CLI_NAME
    text = (
        f"The whole diff, each entry's prompt and its pins: `{cli} project agents show"
        f" {project}` (or the lead's Profile tab). Commit shares the roster with everyone who"
        " clones the repository; private keeps it in this checkout only."
    )
    if change.servers:
        text += f" {profiles.SERVER_RISK}"
    room = decisions.RECOMMENDATION_CHARS - len(text) - len(" Diff: ")
    if room > 40:
        text += " Diff: " + project_profiles._clip(change.text(), room)
    return text


def _derive(
    orch: Facade,
    project: Project,
    file: profiles.File,
    pins: dict[str, Any],
    approval: profiles.Approval,
    change: roster.Diff,
    proposer: Agent | None,
) -> dict[str, Any]:
    """Apply a narrowing at once as a derived approval of `approval`, writing the file in
    the private mode (only over the approved file, never over changes of its own)."""
    rel = f".orch/{roster.FILENAME}"
    committed = _committed(orch, project, approval)
    current = roster.read(project.path)
    untouched = not current.exists or (current.valid and current.sha256 == approval.sha256)
    writer = None
    if not committed and untouched:
        writer = project_profiles.PrivateFile(
            project, file.text or "", roster.FILENAME, replaces=_is_approved(approval)
        )
    try:
        if writer is not None:
            try:
                writer.prepare()
            except OSError as exc:
                raise writer._refuse(f"cannot be written: {exc.strerror or exc}") from None
        try:
            row, superseded = roster.derive(
                orch.store,
                project.name,
                file,
                pins,
                approval.id,
                writer.place if writer is not None else None,
            )
        except ValueError as exc:
            if writer is not None:
                writer.undo()
            raise OrchestratorError(str(exc)) from None
        except BaseException:
            if writer is not None:
                writer.undo()
            raise
    finally:
        if writer is not None:
            writer.close()
    for decision_id in superseded:
        decisions.supersede(
            orch.store, decision_id, f"superseded by the derived approval #{row.id}"
        )
    # The file's own drift is expected here (committed: until a worker commits it): it
    # raises no decision. A drift of the pins stays as it was seen.
    drift = discovery.roster_drift(
        orch.store, project, quick=True, budget=discovery.LEAD_CHECK_SECONDS
    )
    seen = approval.seen | {mark for mark in drift.marks if mark.startswith("file:")}
    profiles.set_seen(orch.store, row.id, sorted(seen), roster.TABLE)
    cli = config.CLI_NAME
    narrows = "; ".join(change.narrows) or "no change"
    if proposer is not None:
        run = orch.store.last_run(proposer.id)
        if run is not None:
            orch.store.add_event(
                run.id,
                proposer.id,
                "info",
                f"agent roster of '{project.name}' narrowed at once, without a decision"
                f" (derived approval #{row.id} of #{approval.id}): {narrows}. What was removed"
                f" comes back only through a new approval (`{cli} project agents show"
                f" {project.name}`).",
            )
    if writer is not None:
        note = f"Spartito wrote {rel} into the main checkout, untracked."
    elif committed:
        note = (
            f"Have a worker write {rel} with exactly this text and commit it through the"
            " project's pull request flow; until it reaches the main checkout the approved"
            f" copy applies.\n\n```toml\n{(file.text or '').rstrip()}\n```"
        )
    else:
        note = (
            f"{rel} in the main checkout has changes of its own, so Spartito left it as it"
            " is; the approved copy applies."
        )
    return {
        "applied": row.id,
        "decision_id": None,
        "sha256": row.sha256,
        "narrowing": True,
        "derived_from": approval.id,
        "grants": sorted((pins.get("entries") or {}).keys()),
        "not_found": pins.get("missing") or [],
        "superseded_decisions": superseded,
        "next": f"It narrows only, so it applies at once (no decision). {note}",
    }


def remove_agent(orch: Facade, project: str, agent: str) -> dict[str, Any]:
    """`project agents rm`: remove an agent from the approved roster, a narrowing applied
    at once (the owner's)."""
    return change_roster(orch, project, {agent: None})


# -- the dashboard ---------------------------------------------------------------------


def roster_view(orch: Facade, project: str) -> dict[str, Any]:
    """The Profile tab's Agents block, read only: the roster's status, its drift, the agents
    that can be started (list_roles), and the waiting proposal's diff."""
    change = proposal_diff(orch, project)
    return {
        "status": roster_status(orch, project).to_dict(),
        "drift": roster_drift(orch, project).to_dict(),
        "agents": role_listing(orch, project),
        "diff": change.to_dict() if change is not None else None,
    }


def preview_roster(orch: Facade, project: str) -> dict[str, Any]:
    """What `init` would write and approve (generate_roster), with its hash: shown to the
    owner first, then passed to init_roster."""
    generated = generate_roster(orch, project)
    return {
        "text": generated.text,
        "sha256": roster.parse(generated.text).sha256,
        "translated": generated.translated,
        "left_out": generated.left_out,
    }


def spawn_choices(orch: Facade, project: Project) -> dict[str, Any] | None:
    """The agents the spawn dialog offers in a project whose roster applies: its state, its
    default and each agent's name, description and provider (the roles of before, None,
    under the interim roster). Never raises."""
    try:
        status = roster.safe_status(orch.store, project.name, project.path)
        if not status.counts:
            return None
        return {
            "state": status.state,
            "default": status.default,
            "agents": [
                {"name": e.name, "description": e.description, "provider": e.provider}
                for e in status.entries()
            ],
        }
    except Exception:
        return None
