"""Stable meaning of background work, separate from its current execution proof.

Inputs are already checked configuration/selection/target objects. This module
does not read files, select owners, refresh a native snapshot, or authorize an
effect. The caller still needs the current exact native proof and owner check.
In particular, matching a contract is never permission to replay an uncertain
write. Keep that write's original request and evidence unchanged.

These projections version serialized *meaning*, not a Mneme edition. Transport
locators, config bytes, executables and model settings are deliberately absent.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from store_registry import (
    SelectedStore, Selection, NativeSelection, NAME, ULID,
    database_path_identity, validate_capture_intent,
)
from target_policy import TargetPolicy

SCHEMA = "mneme.background-policy.v1"
OPERATIONS = frozenset({"read", "core", "context", "recall", "record", "maintenance"})
MAX_CONTRACT_BYTES = 256 * 1024
_HOSTS = frozenset({"codex", "claude_code"})


@dataclass(frozen=True)
class LegacyTarget:
    """A checked standalone target paired with its already parsed service.

    The service is needed only until an actual owner ID has been observed: a
    remote path alone cannot distinguish two unpinned servers. Never reopen the
    service file while projecting a contract.
    """
    policy: TargetPolicy
    service: object


@dataclass(frozen=True)
class ObservedOwner:
    """An observed ID paired with the checked owner it was read from.

    This is not a current owner proof. A caller may carry a historical ID while
    checking semantic prerequisites, but must still compare that ID with the
    current catalog before any effect. It never edits a native selection proof
    or imports permissions from the observed object.
    """
    original: object
    db_id: str

    def __post_init__(self):
        if not isinstance(self.original, (SelectedStore, TargetPolicy, LegacyTarget)):
            raise ValueError("checked_background_observation_required")
        owner = owner_contract(self.original)
        if (not isinstance(self.db_id, str) or not ULID.fullmatch(self.db_id)
                or owner["db_id"] is not None and owner["db_id"] != self.db_id):
            raise ValueError("background_observed_owner_changed")


@dataclass(frozen=True)
class InputGrant:
    """The operation under which an assessment actually obtained content.

    Ordinary overlap uses ``read``. Native configured guidance is a narrowly
    selected input of ``record`` even when general read permission is absent.
    This binds selectors only; existing guidance content witnesses remain
    independently required before an effect.
    """
    store: object
    operation: str = "read"
    guidance: dict | None = None


def _target(value):
    if isinstance(value, ObservedOwner):
        value = value.original
    return value.policy if isinstance(value, LegacyTarget) else value


def _text(value, limit=4096, *, empty=False):
    if (not isinstance(value, str) or "\x00" in value or not empty and not value
            or len(value.encode()) > limit):
        raise ValueError("invalid_background_contract_text")
    return value


def _path(value):
    value = _text(str(value) if isinstance(value, Path) else value)
    # Canonicalization is the checked loader's job; resolving here would perform
    # I/O and could turn a later symlink switch into a new identity.
    if not Path(value).is_absolute() or value.startswith("//") or os.path.normpath(value) != value:
        raise ValueError("invalid_background_contract_path")
    return value


def _boolean(value):
    if type(value) is not bool:
        raise ValueError("invalid_background_contract_permission")
    return value


def _strings(values, *, allowed=None):
    if not isinstance(values, (tuple, list)) or len(values) > 64:
        raise ValueError("invalid_background_contract_values")
    values = [_text(value, 256) for value in values]
    if len(values) != len(set(values)) or allowed is not None and not set(values) <= set(allowed):
        raise ValueError("invalid_background_contract_values")
    return sorted(values)


def _encoded(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, RecursionError) as error:
        raise ValueError("invalid_background_contract_encoding") from error
    if len(raw) > MAX_CONTRACT_BYTES:
        raise ValueError("background_contract_byte_limit")
    return raw


def fingerprint(value):
    """Fingerprint a semantic projection, never raw configuration or a proof."""
    return hashlib.sha256(_encoded(value)).hexdigest()


def _contract(kind, **fields):
    value = {"schema": SCHEMA, "kind": kind, **fields}
    _encoded(value)
    return value


def _selection(value):
    if not isinstance(value, (Selection, NativeSelection)):
        raise ValueError("checked_background_selection_required")
    return value


def _targets(value):
    if isinstance(value, (Selection, NativeSelection)):
        if isinstance(value, Selection) and value.mode not in {"async", "read", "reminder", "off"}:
            raise ValueError("unsupported_background_selection_mode")
        values = tuple(value.stores)
    elif isinstance(value, (TargetPolicy, LegacyTarget)):
        values = (value,)
    elif isinstance(value, tuple) and all(isinstance(item, (TargetPolicy, LegacyTarget)) for item in value):
        values = value
    else:
        raise ValueError("checked_background_targets_required")
    if len(values) > 64:
        raise ValueError("background_contract_owner_limit")
    owners = [fingerprint(owner_contract(item)) for item in values]
    if len(owners) != len(set(owners)):
        raise ValueError("duplicate_background_contract_owner")
    return values


def session_identity(config, source_host=None, *, selection=None):
    """Source and state namespace, not the selected store set or adapter path.

    A state-directory relocation is explicit. For native selections use the
    already checked canonical workspace, rather than re-resolving a locator.
    """
    if not isinstance(config, dict):
        raise ValueError("checked_background_config_required")
    configured_host = config.get("source_host", "codex")
    host = configured_host if source_host is None else source_host
    if host not in _HOSTS or host != configured_host:
        raise ValueError("background_source_host_changed")
    root = _path(config["project_root"])
    if selection is not None:
        selection = _selection(selection)
        if isinstance(selection, NativeSelection):
            if str(config.get("selection_cwd", config["project_root"])) != selection.cwd:
                raise ValueError("background_workspace_changed")
            root = _path(selection.canonical_cwd)
    origin = None
    binding = config.get("workspace_binding")
    if config.get("memory_scope") == "misc" or binding is not None:
        if (not isinstance(binding, dict) or set(binding) != {"workspace_root", "workspace_origin"}
                or _path(binding["workspace_root"]) != root):
            raise ValueError("invalid_background_workspace_binding")
        origin = _path(binding["workspace_origin"])
    return _contract("session", source_host=host, state_root=_path(config["state_dir"]),
                     workspace_root=root, workspace_origin=origin)


def owner_contract(store):
    """Stable owner identity; a logical name and transport URL are only locators.

    Native IDs are still paired with their alias and declared owner-side path.
    A legacy project without a known ID must retain its path/workspace binding.
    """
    if isinstance(store, ObservedOwner):
        original = owner_contract(store.original)
        # A historical observation cannot erase the unresolved endpoint grant.
        # Pinned owners already bind the observed ID, so need no extra edition.
        return ({**original, "observed_db_id": store.db_id}
                if original["db_id"] is None else original)
    service = store.service if isinstance(store, LegacyTarget) else getattr(store, "_service", None)
    store = _target(store)
    if not isinstance(store, (SelectedStore, TargetPolicy)):
        raise ValueError("checked_background_owner_required")
    if isinstance(store, TargetPolicy) and store.scope == "configured":
        raise ValueError("selected_store_required_for_configured_target")
    identifier, alias = store.db_id, store.db_alias
    if identifier is not None and (not isinstance(identifier, str) or not ULID.fullmatch(identifier)):
        raise ValueError("invalid_background_owner_identity")
    if not isinstance(alias, str) or not NAME.fullmatch(alias):
        raise ValueError("invalid_background_owner_alias")
    path = store.database_path
    path = database_path_identity(path) if path else None
    workspace = _path(store.workspace_root) if store.workspace_root is not None else None
    if identifier is None and (path is None or workspace is None):
        raise ValueError("unbound_background_owner")
    unresolved = None
    if identifier is None:
        from service import ConnectConfig, RemoteConfig, ServiceConfig
        if (not isinstance(service, (ConnectConfig, RemoteConfig, ServiceConfig))
                or service.database_name != alias or str(service.database_path) != path):
            raise ValueError("unresolved_background_owner_requires_checked_service")
        unresolved = {"url": _text(service.url, 4096)}
        if isinstance(service, RemoteConfig):
            unresolved["ssh_mcp_port"] = service.ssh_mcp_port
    if isinstance(store, SelectedStore) and store.native_binding is not None:
        row = store.native_binding["entry"]
        owner = row["store"]["owner"]
        if (row["name"] != store.name or row["store"]["id"] != identifier
                or owner["db"] != alias or (owner.get("path") or None) != path):
            raise ValueError("background_native_owner_mismatch")
    return _contract("owner", db_id=identifier, db_alias=alias,
                     database_path=path, workspace_root=workspace,
                     unresolved_service=unresolved)


def _eligible(store, operation):
    store = _target(store)
    if isinstance(store, TargetPolicy):
        # The checked legacy target does not itself grant optional maintenance.
        # Its enclosing config contract supplies the explicit lane switches.
        return (operation in {"read", "context", "recall", "record"}
                or operation == "maintenance" and store.scope != "global_preference")
    if store.native_binding is not None:
        flags = store.native_binding["entry"]["eligible"]
        if set(flags) != {"read", "write", "core", "context", "recall", "record", "maintenance"}:
            raise ValueError("unsupported_background_permissions")
        for flag in flags.values():
            _boolean(flag)
        return flags[operation]
    return {"read": store.read.enabled, "core": store.read.enabled and store.read.core,
            "context": store.read.enabled, "recall": store.read.enabled,
            "record": store.record.enabled, "maintenance": store.maintenance.enabled}[operation]


def _record_policy(store):
    from store_registry import KINDS, EVIDENCE_KINDS
    policy = store.record
    validate_capture_intent(policy)
    summary, body = policy.max_summary_bytes, policy.max_body_bytes
    if type(summary) is not int or not 1 <= summary <= 512 or type(body) is not int or not 1 <= body <= 2048:
        raise ValueError("invalid_background_capture_limits")
    return {"purpose": _text(store.purpose, 2048, empty=True), "intent": policy.intent,
            "kinds": _strings(policy.kinds, allowed=KINDS),
            "evidence_kinds": _strings(policy.evidence_kinds, allowed=EVIDENCE_KINDS),
            "required_tags": _strings(policy.required_tags),
            "allow_associations": _boolean(policy.allow_associations),
            "max_summary_bytes": summary, "max_body_bytes": body}


def destination_contract(store, operation):
    """Project one operation only; unrelated policy must not invalidate it."""
    if operation not in OPERATIONS:
        raise ValueError("unsupported_background_operation")
    owner = owner_contract(store)
    permitted = _boolean(_eligible(store, operation))
    store = _target(store)
    policy = {}
    if isinstance(store, TargetPolicy):
        policy = {"legacy_scope": store.scope}
    elif operation == "recall":
        policy = {"cue": store.read.cue, "purpose": _text(store.purpose, 2048, empty=True),
                  "contradiction_notice": _boolean(store.contradiction_notice)}
        if policy["cue"] is not None:
            _text(policy["cue"], 2048)
    elif operation == "record":
        policy = _record_policy(store)
    elif operation == "maintenance":
        policy = {"tag_guide_id": store.maintenance.tag_guide_id,
                  "core_cleanup": _boolean(store.maintenance.core_cleanup)}
        if policy["tag_guide_id"] is not None and (not isinstance(policy["tag_guide_id"], str)
                or not ULID.fullmatch(policy["tag_guide_id"])):
            raise ValueError("invalid_background_guidance")
    if isinstance(store, SelectedStore) and operation in {"record", "maintenance"}:
        from guidance import selectors
        policy["guidance"] = selectors(store.guidance)
    return _contract("operation", owner=owner, operation=operation,
                     permitted=permitted, policy=policy)


def _ordered(values):
    return sorted(values, key=lambda value: _encoded(value))


def _mode(config, field, allowed, default):
    value = config.get(field, default)
    if value not in allowed:
        raise ValueError("unsupported_background_mode")
    return value


def _legacy_policy(config):
    """Only meaning-bearing knobs from already validated standalone recipes."""
    value = {"memory_scope": config.get("memory_scope", "project"),
             "tag_stewardship": _boolean(config.get("tag_stewardship", False)),
             "tag_guide_id": config.get("tag_guide_id"),
             "core_cleanup": _boolean(config.get("core_cleanup", True))}
    if value["memory_scope"] not in {"project", "workshop", "misc"}:
        raise ValueError("unsupported_background_legacy_scope")
    if value["tag_guide_id"] is not None and (not isinstance(value["tag_guide_id"], str)
            or not ULID.fullmatch(value["tag_guide_id"])):
        raise ValueError("invalid_background_guidance")
    if "_project_focus" in config:
        focus = config["_project_focus"]
        if focus is not None:
            _text(focus, 16 * 1024, empty=True)
        value["project_focus"] = focus
    return value


def recall_contract(config, selection):
    targets = _targets(selection)
    mode = _mode(config, "recall_mode", {"automatic", "reminder", "off"}, "automatic")
    enabled = mode == "automatic" and config.get("source_host", "codex") == "codex"
    if isinstance(selection, Selection):
        # Legacy registry loaders use read mode when recording is off; that
        # does not turn off the independent automatic recall lane.
        enabled = enabled and selection.mode in {"async", "read"}
    operations = [destination_contract(store, "recall") for store in targets]
    return _contract("recall", session=session_identity(config, selection=selection
                     if isinstance(selection, (Selection, NativeSelection)) else None),
                     enabled=enabled, owners=_ordered([row for row in operations if row["permitted"]]) if enabled else [])


def capture_contract(config, selection):
    targets = _targets(selection)
    enabled = _mode(config, "recording_mode", {"automatic", "off"}, "off") == "automatic"
    if isinstance(selection, Selection):
        enabled = enabled and selection.mode == "async"
    offered = [store for store in targets if _eligible(store, "record")]
    values = dict(session=session_identity(config, selection=selection
                  if isinstance(selection, (Selection, NativeSelection)) else None), enabled=enabled,
                  destinations=_ordered([destination_contract(store, "record") for store in offered]) if enabled else [],
                  input_grants=_ordered([destination_contract(store, "read") for store in offered]) if enabled else [])
    if not isinstance(selection, (Selection, NativeSelection)):
        values["legacy_policy"] = _legacy_policy(config)
    return _contract("capture", **values)


def maintenance_contract(config, selection):
    targets = _targets(selection)
    native = isinstance(selection, NativeSelection)
    enabled = _boolean(config.get("_background_maintenance", False) if native
                       else config.get("tag_stewardship", False))
    if isinstance(selection, Selection):
        enabled = selection.mode == "async" and any(store.maintenance.enabled for store in targets)
    owners = [destination_contract(store, "maintenance") for store in targets]
    value = dict(session=session_identity(config, selection=selection
                 if isinstance(selection, (Selection, NativeSelection)) else None),
                 enabled=enabled, owners=_ordered([row for row in owners if row["permitted"]]) if enabled else [])
    if not isinstance(selection, (Selection, NativeSelection)):
        value["legacy_policy"] = _legacy_policy(config)
    return _contract("maintenance", **value)


def _observed_targets(selection, observed_owners):
    targets = list(_targets(selection))
    if not isinstance(observed_owners, (tuple, list)) or len(observed_owners) > 64:
        raise ValueError("background_contract_owner_limit")
    changed = set()
    for observation in observed_owners:
        if not isinstance(observation, ObservedOwner):
            raise ValueError("checked_background_observation_required")
        original = owner_contract(observation.original)
        matches = [index for index, store in enumerate(targets) if owner_contract(store) == original]
        if len(matches) != 1 or matches[0] in changed:
            raise ValueError("background_observed_owner_changed")
        index = matches[0]
        current = targets[index]
        # Preserve both the current policy and its unresolved configured grant.
        # Never turn a historical observation into a configured pinned owner.
        targets[index] = ObservedOwner(current, observation.db_id) if original["db_id"] is None else current
        changed.add(index)
    owners = [fingerprint(owner_contract(store)) for store in targets]
    if len(owners) != len(set(owners)):
        raise ValueError("duplicate_background_contract_owner")
    return targets


def matching_owner(selection, owner, *, observed_owners=()):
    """Find a current checked owner without retargeting an old logical name."""
    matches = [store for store in _observed_targets(selection, observed_owners) if owner_contract(store) == owner]
    if len(matches) != 1:
        raise ValueError("background_owner_changed")
    return matches[0]


def _input_contract(store, operation="read", selected_guidance=None):
    if operation == "read" and selected_guidance is None:
        grant = destination_contract(store, "read")
        if not grant["permitted"]:
            raise ValueError("background_input_not_readable")
        return grant
    current = _target(store)
    if operation != "record" or not isinstance(current, SelectedStore) or current.native_binding is None:
        raise ValueError("unsupported_background_input_operation")
    from guidance import selectors
    requested, available = selectors(selected_guidance), selectors(current.guidance)
    if not requested or any(available.get(role) != selector for role, selector in requested.items()):
        raise ValueError("background_input_guidance_changed")
    if not _eligible(current, "record"):
        raise ValueError("background_input_not_permitted")
    return _contract("input", owner=owner_contract(store), operation="record",
                     permitted=True, policy={"guidance": requested})


def freeze_job_contract(config, selection, *, input_stores=(), destination=None, operation="record",
                        observed_owners=()):
    """Freeze actual assessment inputs and the chosen, still-unstarted effect.

    The caller supplies only owners whose content entered the assessment. Actual
    guidance content/project-focus witnesses retain their own existing checks.
    With no destination, this binds the offered scope before assessment instead.
    """
    _observed_targets(selection, observed_owners)
    if operation not in {"record", "maintenance"}:
        raise ValueError("unsupported_background_job_operation")
    if not isinstance(input_stores, (tuple, list)) or len(input_stores) > 64:
        raise ValueError("background_contract_owner_limit")
    inputs = []
    for item in input_stores:
        store = item.store if isinstance(item, InputGrant) else item
        if owner_contract(store).get("observed_db_id", owner_contract(store)["db_id"]) is None:
            raise ValueError("background_input_owner_not_observed")
        current = matching_owner(selection, owner_contract(store), observed_owners=observed_owners)
        grant = (_input_contract(current, item.operation, item.guidance) if isinstance(item, InputGrant)
                 else _input_contract(current))
        inputs.append(grant)
    if len(inputs) != len({(fingerprint(item["owner"]), item["operation"]) for item in inputs}):
        raise ValueError("duplicate_background_input_owner")
    selected = None
    if destination is not None:
        if owner_contract(destination).get("observed_db_id", owner_contract(destination)["db_id"]) is None:
            raise ValueError("background_destination_owner_not_observed")
        current = matching_owner(selection, owner_contract(destination), observed_owners=observed_owners)
        selected = destination_contract(current, operation)
        if not selected["permitted"]:
            raise ValueError("background_destination_not_permitted")
    capture = (capture_contract(config, selection) if operation == "record"
               else maintenance_contract(config, selection))
    if not capture["enabled"]:
        raise ValueError("background_operation_disabled")
    value = dict(session=capture["session"], operation=operation,
                 inputs=_ordered(inputs), destination=selected,
                 offered=capture if destination is None else None)
    if not isinstance(selection, (Selection, NativeSelection)):
        value["legacy_policy"] = _legacy_policy(config)
    return _contract("job", **value)


def check_job_contract(contract, config, selection, *, observed_owners=()):
    """Compare semantic prerequisites, without refreshing or replaying an effect."""
    if (not isinstance(contract, dict) or contract.get("schema") != SCHEMA
            or contract.get("kind") != "job"):
        raise ValueError("unsupported_background_job_contract")
    _encoded(contract)
    try:
        inputs = []
        for item in contract["inputs"]:
            store = matching_owner(selection, item["owner"], observed_owners=observed_owners)
            inputs.append(InputGrant(store, item["operation"], item["policy"]["guidance"])
                          if item.get("kind") == "input" else store)
        destination = (matching_owner(selection, contract["destination"]["owner"], observed_owners=observed_owners)
                       if contract["destination"] is not None else None)
        current = freeze_job_contract(config, selection, input_stores=inputs,
                                      destination=destination, operation=contract["operation"],
                                      observed_owners=observed_owners)
    except (KeyError, TypeError) as error:
        raise ValueError("invalid_background_job_contract") from error
    if current != contract:
        raise ValueError("background_job_policy_changed")
    return True
