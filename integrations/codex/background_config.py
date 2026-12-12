"""Checked current policy for background work, without durable config-byte pins.

Foreground loaders may acquire a native selection. A background recheck may only
replay its captured proof: it never acquires replacement discovery metadata.
The pure semantic projections live in background_policy.
"""
from pathlib import Path

import background_policy
import capture_source


def current_config(config):
    """Revalidate meaning-bearing configuration without changing the caller.

    Explicit in-process users without a config path already supply checked
    mappings. File-backed recipes run their ordinary complete loader, suppressing
    only recursive background-pin initialization.
    """
    if not isinstance(config, dict):
        raise ValueError("checked_background_config_required")
    if config.get("_config_path") is None:
        return dict(config)
    host = capture_source.source_host(config)
    cwd = config.get("selection_cwd", config.get("project_root"))
    if cwd is None:
        raise ValueError("background_workspace_missing")
    replay = {}
    frozen = config.get("frozen_selection")
    if isinstance(frozen, dict) and frozen.get("schema") == "mneme.native-store-selection.v1":
        from registry_runtime import native_selection_digest
        replay["expected_selection_digest"] = native_selection_digest(config)
    elif config.get("schema") in {"mneme.codex-hooks.config.v13", "mneme.claude-hooks.config.v1"}:
        raise ValueError("background_native_proof_missing")
    if host == "claude_code":
        from claude_config import load_config
        current = load_config(config["_config_path"], cwd=cwd, seed_background=False, **replay)
    else:
        from hooks import _config, HookError
        try:
            current = _config(Path(config["_config_path"]), cwd=cwd,
                              workspace_binding=config.get("workspace_binding"),
                              seed_background=False, allow_native_acquisition=False, **replay)
        except HookError as error:
            raise ValueError("background_configuration_unavailable_or_changed") from error
    # A settings refresh cannot move a worker into another source/state namespace.
    if background_policy.session_identity(current) != background_policy.session_identity(config):
        raise ValueError("background_session_changed")
    return current


def checked_targets(config):
    """Resolve explicit targets through existing checked adapters, never fallback."""
    if "frozen_selection" in config:
        from registry_runtime import selection
        return selection(config)
    from target_policy import (policy_for, workshop_policy, misc_policy,
                               global_preferences_policy)
    scope = config.get("memory_scope", "project")
    explicit = (workshop_policy(config) if scope == "workshop" else
                misc_policy(config) if scope == "misc" else None)
    if scope not in {"project", "workshop", "misc"}:
        raise ValueError("unsupported_background_legacy_scope")
    target, service = policy_for(config["service_config"], config["project_root"], explicit,
                                require_available=False)
    targets = [background_policy.LegacyTarget(target, service)]
    if "global_preferences" in config:
        preference = global_preferences_policy(config)
        target, service = policy_for(preference.service_config, config["project_root"], preference,
                                    require_available=False)
        targets.append(background_policy.LegacyTarget(target, service))
    return targets[0] if len(targets) == 1 else tuple(targets)


def recall_pin(config):
    current = current_config(config)
    return background_policy.fingerprint(background_policy.recall_contract(current, checked_targets(current)))


def capture_pin(config):
    current = current_config(config)
    return background_policy.fingerprint(background_policy.capture_contract(current, checked_targets(current)))
