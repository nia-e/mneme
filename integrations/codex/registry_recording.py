"""Selected-owner recording mechanics, sharing one source-turn resource envelope.

This is the registry adapter, not another recorder or inference loop. The durable
source admission, reservation, uncertain-intent handling and write lifecycle stay
in recording_jobs. Discovery never creates an owner or substitutes a destination.
"""
from dataclasses import dataclass, replace
from pathlib import Path
import time

from rollout_primitives import digest, encoded, read_regular
from store_registry import Selection, revalidate


class ReadBudgetRefused(ValueError):
    """A pre-SAVE read allowance refusal, never an ambiguous native mutation."""


def selection(config):
    from registry_runtime import selection as current_selection
    return current_selection(config)


def config_digest(config):
    """Capture meaning, not a release, transport locator or config edition."""
    from background_config import capture_pin
    return capture_pin(config)


def legacy_config_digest(config):
    """Exact compatibility check for jobs which predate semantic contracts."""
    selected = selection(config)
    hook_sha = None
    if config.get("_config_path") is not None:
        raw = read_regular(Path(config["_config_path"]), 64 * 1024)
        if len(raw) > 64 * 1024:
            raise ValueError("hook_config_cap")
        hook_sha = digest(raw)
    return digest(encoded({"selection": selected.to_dict(), "hook_sha256": hook_sha,
                           "recording_mode": config.get("recording_mode"),
                           "project_root": str(config["project_root"])}))


@dataclass
class Acquisition:
    selection: Selection
    stores: tuple
    cards: list
    decoded_bytes: int
    native_seconds_left: float
    diagnostic: dict
    guidance_snapshots: dict | None = None
    project_focus_witnesses: dict | None = None
    config: dict | None = None
    input_stores: tuple = ()
    guidance_stores: tuple = ()

    @property
    def scope_options(self):
        offered = []
        for store in self.stores:
            if store.native_binding is None:
                offered.append(store)
                continue
            snapshot = (self.guidance_snapshots or {}).get(store.name, {})
            role = snapshot.get("roles", {}).get("tag_guide", {})
            guide = role.get("witness", {}).get("text") if role.get("outcome") == "ok" else None
            offered.append({**store.to_dict(), "project_focus": ((self.project_focus_witnesses or {}).get(store.name) or {}).get("text"),
                            "tag_guide": guide,
                            "tagging_enabled": not store.guidance.get("tag_guide") or guide is not None})
        return {"selected_stores": tuple(offered)}

    def named(self, name):
        for store in self.stores:
            if store.name == name:
                return store
        raise ValueError("destination_not_offered")


def _charged(result, previous):
    work = result.get("native_work") if isinstance(result, dict) else None
    current = work.get("decoded_bytes") if isinstance(work, dict) else None
    if type(current) is not int or current < previous:
        raise ValueError("native_accounting_unknown")
    return current


def collect(config, observation, *, budget, seconds):
    """Identity-first acquisition; each owner consumes the same finite allowance.

    Verify every reachable recording destination before optional overlap work, so
    the first owner's hint pool cannot consume all opportunity to choose another
    destination. A missing owner is an omission, never another empty store.
    """
    from hook_recall import collect_overlap, resolve_project_identity
    from recording_contract import overlap_plan
    from target_policy import TargetPolicy

    selected = selection(config)
    deadline = time.monotonic() + min(budget.native_seconds, seconds)
    diagnostic = {"selected": len(selected.recordable), "offered": 0,
                  "identity_unavailable": 0, "budget_omitted": 0,
                  "overlap_omitted": 0, "project_focus_unavailable": 0, "native_accounting": "measured",
                  "routing": "not_enabled", "concerns": "not_enabled"}
    charged = 0
    available, cards = [], []
    guidance_snapshots = {}
    project_focus_witnesses = {}
    input_names = set()
    guidance_names = set()
    exhausted = False
    for store in selected.recordable:
        remaining = deadline - time.monotonic()
        if exhausted or remaining <= 0 or charged >= budget.native_read_bytes:
            diagnostic["budget_omitted"] += 1
            continue
        policy = TargetPolicy.from_selected(store, selected)
        result = resolve_project_identity(Path(store.service_config), Path(config["project_root"]),
                    timeout=min(2, remaining), store_target=policy, budget=budget,
                    spent_native_bytes=charged)
        try:
            charged = _charged(result, charged)
        except ValueError:
            # A failed read with unknown cost cannot receive a new allowance.
            charged = budget.native_read_bytes
            exhausted = True
            diagnostic["native_accounting"] = "unknown"
        identifier = result.get("db_id")
        from store_registry import ULID
        if (exhausted or charged > budget.native_read_bytes or result.get("outcome") != "ok"
                or not isinstance(identifier, str) or not ULID.fullmatch(identifier)
                or store.db_id is not None and identifier != store.db_id):
            diagnostic["identity_unavailable"] += 1
            continue
        # Injected project adapters can be unpinned until their first live read.
        # Only this assessment uses the resolved ID; the original snapshot still
        # fences config/service admission and the job pins this native identity.
        if store.native_binding is not None:
            from guidance import GuidanceOwner, collect_guidance
            owner = GuidanceOwner(policy, store.service(), identifier, deadline,
                                  max(0, budget.native_read_bytes - charged), operation="record")
            before = owner.remaining_bytes
            try:
                with owner:
                    from background_policy import owner_contract
                    witness = collect_guidance(owner, store.guidance, owner_binding=owner_contract(store), roles=("tag_guide",))
                frozen_guidance = witness.to_dict()
                # A failed optional tag guide was not consulted. It disables
                # dependent topic proposals, not an otherwise valid SAVE.
                if frozen_guidance["roles"].get("tag_guide", {}).get("outcome") != "ok":
                    frozen_guidance["roles"].pop("tag_guide", None)
                else:
                    guidance_names.add(store.name)
                guidance_snapshots[store.name] = frozen_guidance
                charged += before - owner.remaining_bytes
            except (ValueError, OSError, TimeoutError, TypeError, KeyError):
                charged += before - owner.remaining_bytes
                if owner.remaining_bytes <= 0:
                    exhausted = True
                diagnostic["identity_unavailable"] += 1
                continue
        if store.native_binding is not None and store.workspace_root is not None:
            # Keep the existing project instruction file as background context;
            # neither native IDs nor display names invent a project file role.
            from recording_jobs import project_focus_witness
            try:
                focus, witness = project_focus_witness(store.workspace_root)
            except (OSError, ValueError, TypeError):
                diagnostic["project_focus_unavailable"] += 1
                continue
            project_focus_witnesses[store.name] = {"text": focus, **witness}
        recording = store.record
        if not store.read.enabled:
            recording = replace(recording, allow_associations=False)
        available.append(replace(store, db_id=identifier, record=recording))

    diagnostic["offered"] = len(available)
    offered = Acquisition(selected, tuple(available), [], charged, max(0, deadline - time.monotonic()), diagnostic, guidance_snapshots, project_focus_witnesses)
    plan, reason = overlap_plan(observation, budget=budget, **offered.scope_options)
    if plan is None:
        raise ValueError("assessment_input_refused")
    cue = observation["evidence"][0]["content"][0]["text"]
    for store in available:
        if not store.read.enabled or not store.record.allow_associations:
            continue
        remaining = deadline - time.monotonic()
        if exhausted or remaining <= 0 or charged >= budget.native_read_bytes:
            diagnostic["overlap_omitted"] += 1
            continue
        policy = TargetPolicy.from_selected(selected.named(store.name), selected)
        result = collect_overlap(Path(store.service_config), store.read.cue or cue, Path(config["project_root"]),
                    expected_db_id=store.db_id, timeout=remaining, budget=budget,
                    read_plan=plan, spent_native_bytes=charged, store_target=policy)
        try:
            charged = _charged(result, charged)
        except ValueError:
            charged = budget.native_read_bytes
            exhausted = True
            diagnostic["native_accounting"] = "unknown"
        if (exhausted or charged > budget.native_read_bytes
                or result.get("outcome") not in ("ok", "empty") or result.get("db_id") != store.db_id):
            diagnostic["overlap_omitted"] += 1
            continue
        # Native IDs are unique only within an owner. The contract produces its
        # opaque IDs from these owner-qualified cards, never ID-only deduping.
        cards.extend({**card, "db_id": store.db_id} for card in result["cards"])
        if result["cards"]:
            input_names.add(store.name)
    revalidate(selected)
    return Acquisition(selected, tuple(available), cards, charged,
                       max(0, deadline - time.monotonic()), diagnostic, guidance_snapshots, project_focus_witnesses,
                       dict(config), tuple(store for store in available if store.name in input_names),
                       tuple(store for store in available if store.name in guidance_names))


def freeze_destination(acquisition, destination, *, seconds, config=None):
    from target_policy import TargetPolicy
    store = acquisition.named(destination)
    revalidate(acquisition.selection, operation="record", store_name=destination)
    policy = TargetPolicy.from_selected(acquisition.selection.named(destination), acquisition.selection)
    tagging = next((item.get("tagging_enabled", True) for item in acquisition.scope_options["selected_stores"]
                    if isinstance(item, dict) and item.get("name") == destination), True)
    focus = (acquisition.project_focus_witnesses or {}).get(destination)
    semantic = {}
    config = acquisition.config if config is None else config
    if config is not None:
        from background_policy import InputGrant, ObservedOwner, freeze_job_contract
        observed = tuple(ObservedOwner(acquisition.selection.named(item.name), item.db_id)
                         for item in acquisition.stores)
        by_name = {item.original.name: item for item in observed}
        inputs = [by_name[item.name] for item in acquisition.input_stores]
        for item in acquisition.guidance_stores:
            roles = (acquisition.guidance_snapshots or {})[item.name]["roles"]
            consulted = {role: row["selector"] for role, row in roles.items() if row["outcome"] == "ok"}
            inputs.append(InputGrant(by_name[item.name], operation="record", guidance=consulted))
        semantic["job_contract"] = freeze_job_contract(config, acquisition.selection,
            input_stores=tuple(inputs), destination=by_name[store.name], observed_owners=observed)
    return store, policy, {**semantic, **({"project_focus_witness": {"root": focus["root"], "sha256": focus["sha256"]}}
                              if focus is not None else {}), "tagging_enabled": tagging, **({"guidance_snapshot": acquisition.guidance_snapshots[destination]}
                             if acquisition.guidance_snapshots is not None and destination in acquisition.guidance_snapshots else {}),
                          "destination": destination, "db_id": store.db_id,
                          "db_alias": store.db_alias, "store_target": policy.canonical(),
                          "registry_native_bytes": acquisition.decoded_bytes,
                          "native_deadline_monotonic": time.monotonic() + min(
                              acquisition.native_seconds_left, max(0, seconds))}


def _observed_owners(selected, contract):
    """Carry historical observations, not current live identity authority.

    An unpinned legacy adapter still needs catalog_identity(expected=db_id)
    before SAVE. Never mutate its exact selection to manufacture that proof.
    """
    from background_policy import ObservedOwner, owner_contract
    owners = [row["owner"] for row in contract["inputs"]]
    if contract["destination"] is not None:
        owners.append(contract["destination"]["owner"])
    result = {}
    for owner in owners:
        for original in selected.stores:
            if original.db_id is not None:
                continue
            observed = ObservedOwner(original, owner.get("observed_db_id", owner["db_id"]))
            if owner_contract(observed) == owner:
                previous = result.get(original.name)
                if previous is not None and previous.db_id != observed.db_id:
                    raise ValueError("background_owner_changed")
                result[original.name] = observed
    return tuple(result.values())


def current_target(config, job, operation="record"):
    """Recheck a known-unsent intent against current checked policy.

    Historical selection, request and owner evidence remain untouched. Semantic
    equality permits rebuilding only the *current* exact adapter proof; it is
    never permission to refresh or replay an uncertain external write.
    """
    from background_config import current_config
    from background_policy import ObservedOwner, check_job_contract, matching_owner
    from target_policy import TargetPolicy
    if (operation not in {"record", "maintenance"}
            or job.get("phase") not in {"frozen", "nomination_frozen"}
            or operation == "record" and "save_outcome" in job):
        raise ValueError("background_effect_not_known_unsent")
    current = current_config(config)
    selected = selection(current)
    contract = job.get("job_contract")
    if "job_contract" in job:
        if not isinstance(contract, dict) or contract.get("operation") != operation or contract.get("destination") is None:
            raise ValueError("background_effect_contract_missing")
        observed = _observed_owners(selected, contract)
        check_job_contract(contract, current, selected, observed_owners=observed)
        matched = matching_owner(selected, contract["destination"]["owner"], observed_owners=observed)
        store = replace(matched.original, db_id=matched.db_id) if isinstance(matched, ObservedOwner) else matched
        # Projection overlays do not replace the original native/service proof.
        original = selected.named(store.name)
        if job.get("db_id") != store.db_id or job.get("db_alias") != store.db_alias:
            raise ValueError("background_effect_owner_changed")
    else:
        if encoded(job.get("frozen_selection")) != encoded(current["frozen_selection"]):
            raise ValueError("registry_recording_policy_changed")
        original = store = selected.named(job["destination"])
    revalidate(selected, operation=operation, store_name=original.name)
    policy = TargetPolicy.from_selected(original, selected)
    if "job_contract" not in job and job.get("store_target") != policy.canonical():
        raise ValueError("frozen_store_target_changed")
    return current, store, policy


def guidance_binding(store, job, *, policy=None):
    """New witnesses bind owner meaning; old witnesses retain exact binding."""
    from background_policy import owner_contract
    if "job_contract" in job:
        owner = owner_contract(store)
        if owner != job["job_contract"]["destination"]["owner"]:
            raise ValueError("background_effect_owner_changed")
        return owner
    if policy is None:
        raise ValueError("legacy_guidance_requires_exact_policy")
    return policy.canonical()


def check_proposal(proposal, context):
    """Check even a runtime adapter's typed result against this exact prompt."""
    from recording_contract import Proposal, validate_answer
    if not isinstance(proposal, Proposal) or context.selected_stores is None:
        raise ValueError("registry_proposal_required")
    offered = next((store for store in context.selected_stores if store.name == proposal.destination), None)
    if offered is None:
        raise ValueError("destination_not_offered")
    value = {"kind": proposal.kind, "summary": proposal.summary, "body": proposal.body,
             "destination": proposal.destination, "evidence_ids": [item.evidence_id for item in proposal.evidence],
             "tags": [tag for tag in proposal.tags if tag not in offered.required_tags]}
    if proposal.kind == "lesson":
        value["associate_with"] = proposal.associate_with.opaque_id if proposal.associate_with else None
    checked = validate_answer({"proposal": value}, context)["proposal"]
    if checked != proposal:
        raise ValueError("registry_proposal_binding_changed")
    return checked


def validate_payload(config, job):
    """Recheck the stored intent before native SAVE, not just model JSON shape."""
    _current, store, _policy = current_target(config, job)
    rule = store.record
    from store_registry import validate_capture_intent
    validate_capture_intent(rule)
    payload = job["payload"]
    if (store.db_id is not None and job["db_id"] != store.db_id
            or job.get("proposal_kind") not in rule.kinds
            or job.get("maintenance") or job.get("routing")
            or not isinstance(payload.get("summary"), str)
            or not 0 < len(payload["summary"].encode()) <= rule.max_summary_bytes
            or not isinstance(payload.get("body"), str)
            or not 0 < len(payload["body"].encode()) <= rule.max_body_bytes
            or not job.get("citations")
            or any(citation.get("kind") not in rule.evidence_kinds for citation in job["citations"])):
        raise ValueError("registry_recording_policy_changed")
    if set(rule.evidence_kinds) == {"user_statement"} and (
            rule.intent != "ordinary"
            or store.native_binding is not None or "root_user_ref_json" in job):
        root_ref = job.get("root_user_ref_json")
        if not isinstance(root_ref, str):
            raise ValueError("registry_root_user_evidence")
        for citation in job["citations"]:
            if (citation.get("source_ref_json") != root_ref
                    or citation.get("source_field") != "content[0].text"
                    or citation.get("rendering") != "exact_text"):
                raise ValueError("registry_root_user_evidence")
    tags = payload.get("tags", [])
    if (not isinstance(tags, list) or len(tags) > 32 or len(set(tags)) != len(tags)
            or not set(rule.required_tags) <= set(tags)
            or "possibility" in tags and job["proposal_kind"] != "possibility"):
        raise ValueError("registry_recording_tags")
    if store.native_binding is not None:
        guidance = job.get("guidance_snapshot", {}).get("roles", {})
        tagging_enabled = not store.guidance.get("tag_guide") or guidance.get("tag_guide", {}).get("outcome") == "ok"
        if job.get("tagging_enabled") != tagging_enabled or not tagging_enabled and set(tags) - set(rule.required_tags) - {"possibility"}:
            raise ValueError("registry_tagging_guidance_changed")
    from tag_context import ordinary_tags
    ordinary_tags([tag for tag in tags if tag not in rule.required_tags and tag != "possibility"], max_count=32)
    links = payload.get("links", [])
    if links:
        association = job.get("association", {})
        if (not rule.allow_associations or not store.read.enabled or job["proposal_kind"] != "lesson"
                or association.get("db_id") != job["db_id"]
                or association.get("outcome") != "requested"
                or links != [{"to": association.get("target"), "kind": "associative", "weight": 0.5}]):
            raise ValueError("registry_association_policy")
    return store


def receipt_target(job):
    """Retain historical owner evidence without reconstructing current config."""
    return {"scope": "configured", "name": job["destination"], "db_alias": job["db_alias"],
            "db_id": job["db_id"], "selection_digest": job["frozen_selection"]["digest"]}
