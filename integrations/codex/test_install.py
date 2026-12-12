import json
import copy
from pathlib import Path
import tempfile
import unittest
import sys
import subprocess
if sys.version_info < (3, 11):
    raise unittest.SkipTest("Installer tests require Python 3.11+; run the full suite with a supported interpreter")
import tomllib
from unittest.mock import patch

import install
from install_test_support import InstallFixture, PYTHON_PATH_ARGV_V40, retained_v38_plan


class InstallTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform != "win32", "POSIX interpreter symlink fixture")
    def test_explicit_runtime_python_symlink_retargets_next_installed_hook(self):
        import os
        import shlex
        program = self.sources / 'hooks.py'
        program.write_text('import os; print(os.environ["MNEME_PYTHON_EDITION"])\n')
        selector = self.sources / 'current-python'
        first = self.sources / 'python-first'
        second = self.sources / 'python-second'
        for target, edition in ((first, 'first'), (second, 'second')):
            target.write_text('#!/bin/sh\nexport MNEME_PYTHON_EDITION=' + edition + '\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
            target.chmod(0o700)
        selector.symlink_to(first)
        plan = install.prepare(self.project, self.prefix, self.sources / "mnemed",
            self.sources / "mneme-mcp", 18765, program_root=self.sources, python=str(selector))
        install.apply(plan)
        command = install.planned_hook_handlers(plan)['SessionStart'][0]['hooks'][0]['command']
        for target, edition in ((first, b'first'), (second, b'second')):
            selector.unlink()
            selector.symlink_to(target)
            result = subprocess.run(shlex.split(command), capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), edition)
        self.assertEqual(plan['python'], str(selector))

    def test_fresh_native_launch_choices_are_dynamic_but_old_receipts_remain_exact(self):
        current = self.async_plan()
        self.assertEqual(install.runtime_configs(current)[0]['binary'], 'mneme-mcp')
        old = retained_v38_plan({**current, 'config_revision': 38, 'python': sys.executable})
        old['plan_sha256'] = install.plan_hash(old)
        install.validate_plan(old)
        self.assertEqual(install.runtime_configs(old)[0]['binary'], str(self.prefix / 'bin/mneme-mcp'))
        # A retained helper that accepted only 6.1 cannot run the new model.
        old['reader_model'] = 'gpt-6.2-sol'
        old['plan_sha256'] = install.plan_hash(old)
        with self.assertRaisesRegex(ValueError, 'supported reader model'):
            install.validate_plan(old)
        # Payloads are still independently reviewed bytes, not launch selectors.
        native = next(row for row in current['files'] if row['destination'] == 'bin/mneme-mcp')
        self.assertEqual(native['sha256'], install.digest((self.sources / 'mneme-mcp').read_bytes()))

    def test_explicit_python_selector_is_lexical_and_does_not_pin_an_edition(self):
        link = self.sources / 'selected-python'
        link.symlink_to(sys.executable)
        plan = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
            self.sources / 'mneme-mcp', 18765, program_root=self.sources, python=str(link))
        self.assertEqual(plan['python'], str(link))
        handler = install.planned_hook_handlers(plan)['SessionStart'][0]['hooks'][0]
        self.assertEqual(__import__('shlex').split(handler['command'])[0], str(link))
        server = tomllib.loads(install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})[
            'config.toml'].decode())['mcp_servers'][install.SERVER]
        self.assertEqual(server['command'], str(link))
        link.unlink()
        self.assertEqual(install.planned_hook_handlers(plan)['SessionStart'][0]['hooks'][0], handler)
        install.validate_plan(plan)
        self.assertFalse(self.prefix.exists())

    def test_explicit_native_tool_selectors_are_separate_from_artifact_sources(self):
        mcp, native = self.sources / 'selected-mcp', self.sources / 'selected-native'
        mcp.symlink_to(self.sources / 'mneme-mcp')
        native.symlink_to(self.sources / 'mnemed')
        plan = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
            self.sources / 'mneme-mcp', 18765, program_root=self.sources,
            mcp_command=str(mcp), native_command=str(native))
        self.assertEqual(plan['mcp_command'], str(mcp))
        self.assertEqual(plan['native_command'], str(native))
        self.assertEqual(install.runtime_configs(plan)[0]['binary'], str(mcp))
        self.assertEqual(plan['files'][1]['source'], str(self.sources / 'mneme-mcp'))
        mcp.unlink()
        native.unlink()
        install.validate_plan(plan)  # Static configuration is not an edition check.

    def test_windows_default_python_is_selected_at_authoring_not_receipt_replay(self):
        selected = str(self.sources / 'setup-python.exe')
        with patch('install.HOST_PLATFORM', 'windows'), patch.object(sys, 'executable', selected):
            plan = self.plan()
        self.assertEqual(plan['python'], selected)
        before = {'config.toml': None, 'hooks.json': None}
        outputs = install.config_outputs(plan, before)
        with patch.object(sys, 'executable', str(self.sources / 'later-python.exe')):
            self.assertEqual(install.config_outputs(plan, before), outputs)
        server = tomllib.loads(outputs['config.toml'].decode())['mcp_servers'][install.SERVER]
        self.assertEqual(server['command'], selected)

    def test_shared_async_handler_builder_keeps_exact_lifecycle_shape(self):
        events = install.hook_handlers("python hook_launcher.py --config device.json", async_mode=True, recording=True)
        self.assertEqual(set(events), {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "SessionEnd"})
        self.assertEqual(len(events["UserPromptSubmit"]), 2)
        self.assertTrue(events["UserPromptSubmit"][1]["hooks"][0]["async"])
        self.assertEqual(events["PostToolUse"][0]["hooks"][0]["additionalContextLimit"], 0)
        self.assertEqual(events["SessionEnd"][0]["hooks"][0]["timeout"], 3)
        self.assertEqual(len(events["SessionEnd"]), 1)

    def test_retained_revision19_plan_keeps_its_exact_module_inventory(self):
        current = self.plan()
        old = copy.deepcopy(current)
        old["config_revision"] = 19
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        old["files"] = old["files"][:len(install.V19_DESTINATIONS)]
        old["plan_sha256"] = install.plan_hash(old)
        install.validate_plan(old)
        self.assertNotEqual(len(old["files"]), len(install.DESTINATIONS))
        before = {"config.toml": None, "hooks.json": None}
        self.assertEqual(install.config_outputs(old, before), install.config_outputs({**current, "config_revision": 38, "python": sys.executable}, before))

    def test_touchstone_handoff_inventory_is_versioned_on_both_platforms(self):
        self.assertEqual(len(install.V26_DESTINATIONS), 40)
        self.assertEqual(install.V26_DESTINATIONS[-1], ("lib/guidance.py", False))
        self.assertEqual(install.V28_DESTINATIONS,
                         (*install.V26_DESTINATIONS, ("lib/touchstone_handoff.py", False)))
        owner, _ = self.existing_owner()
        for platform in ("posix", "windows"):
            for revision in (26, 27, 28, 29):
                with self.subTest(platform=platform, revision=revision), \
                        patch("install.HOST_PLATFORM", platform), \
                        patch("install.sys.executable", str(self.sources / "python.exe")
                              if platform == "windows" else sys.executable):
                    current = self.existing_plan(owner) if revision in (27, 29) else self.plan()
                    self.assertEqual(current["config_revision"], install.EXISTING_SERVICE_REVISION if revision % 2 else install.CONFIG_REVISION)
                    install.validate_plan(current)
                    old = copy.deepcopy(current)
                    old["config_revision"] = revision
                    if old["config_revision"] < 40: old["python"] = sys.executable
                    old["files"] = old["files"][:len(install.V28_DESTINATIONS if revision >= 28 else install.V26_DESTINATIONS)]
                    old["plan_sha256"] = install.plan_hash(old)
                    install.validate_plan(old)
                    self.assertEqual(old["files"][0]["destination"],
                                     "bin/mnemed.exe" if platform == "windows" else "bin/mnemed")
                    for candidate, wrong_files in ((old, current["files"]), (current, old["files"])):
                        invalid = copy.deepcopy(candidate)
                        invalid["files"] = wrong_files
                        invalid["plan_sha256"] = install.plan_hash(invalid)
                        with self.assertRaisesRegex(ValueError, "installation files are incomplete"):
                            install.validate_plan(invalid)
                    future = copy.deepcopy(current)
                    future["config_revision"] = install.EXISTING_SERVICE_REVISION + 1
                    if future["config_revision"] < 40: future["python"] = sys.executable
                    future["plan_sha256"] = install.plan_hash(future)
                    with self.assertRaisesRegex(ValueError, "unsupported planned configuration revision"):
                        install.validate_plan(future)

    def test_genuine_prior_source_inventory_retains_revision26_and27(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "codex-install-inventory-f516d62.json").read_text())
        self.assertEqual(fixture["schema"], "mneme.installer-inventory-fixture.v1")
        self.assertEqual((fixture["config_revision"], fixture["existing_service_revision"]), (26, 27))
        self.assertEqual(fixture["install_schema"], install.SCHEMA)
        self.assertEqual(install.V26_DESTINATIONS,
                         (("bin/mnemed", True), ("bin/mneme-mcp", True),
                          *(("lib/" + name, False) for name in fixture["programs"])))
        self.assertEqual(list(install.PROGRAMS[:38]), fixture["programs"])

    def test_shared_capture_inventory_has_one_owner_and_explicit_revision(self):
        shared = ("assessment.py", "capture_source.py", "claude_observer.py", "claude_runtime.py",
                  "claude_config.py", "claude_hooks.py")
        self.assertEqual(install.PROGRAMS[39:45], shared)
        self.assertEqual(install.PROGRAMS[45:], ("review_contract.py", "stable_hooks.py", "session_activity.py", "background_state.py", "background_policy.py", "background_adopt.py", "background_config.py"))
        self.assertEqual(len(install.PROGRAMS), len(set(install.PROGRAMS)))
        self.assertEqual(install.V30_DESTINATIONS,
                         (*install.V28_DESTINATIONS, *(("lib/" + name, False) for name in shared)))
        self.assertEqual(install.V32_DESTINATIONS, (*install.V30_DESTINATIONS, ("lib/review_contract.py", False)))
        self.assertEqual(install.V34_DESTINATIONS, (*install.V32_DESTINATIONS, ("lib/stable_hooks.py", False)))
        self.assertEqual(install.V36_DESTINATIONS, (*install.V34_DESTINATIONS, ("lib/session_activity.py", False)))
        self.assertEqual(install.V38_DESTINATIONS, (*install.V36_DESTINATIONS, ("lib/packet_accounting.py", False)))
        self.assertEqual(install.DESTINATIONS, (*install.V36_DESTINATIONS,
            *(("lib/" + name, False) for name in ("background_state.py", "background_policy.py", "background_adopt.py", "background_config.py"))))
        self.assertEqual(install.CONFIG_REVISION, 48)
        self.assertEqual(install.EXISTING_SERVICE_REVISION, 49)

    def test_genuine_revision30_inventory_and_old_plans_do_not_gain_review_module(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "codex-install-inventory-revision30.json").read_text())
        self.assertEqual((fixture["config_revision"], fixture["existing_service_revision"]), (30, 31))
        self.assertEqual(list(install.PROGRAMS[:45]), fixture["programs"])
        self.assertEqual(install.V30_DESTINATIONS,
                         (("bin/mnemed", True), ("bin/mneme-mcp", True),
                          *(("lib/" + name, False) for name in fixture["programs"])))
        owner, _ = self.existing_owner()
        for revision, current in ((30, self.plan()), (31, self.existing_plan(owner))):
            with self.subTest(revision=revision):
                old = copy.deepcopy(current)
                old["config_revision"] = revision
                if old["config_revision"] < 40: old["python"] = sys.executable
                old["files"] = old["files"][:len(install.V30_DESTINATIONS)]
                old["plan_sha256"] = install.plan_hash(old)
                install.validate_plan(old)
                self.assertNotIn("lib/review_contract.py", [item["destination"] for item in old["files"]])
                wrong = copy.deepcopy(old)
                wrong["files"] = current["files"]
                wrong["plan_sha256"] = install.plan_hash(wrong)
                with self.assertRaisesRegex(ValueError, "installation files are incomplete"):
                    install.validate_plan(wrong)

    def test_revision32_inventory_is_frozen_on_both_platforms(self):
        self.assertEqual(len(install.V32_DESTINATIONS), 48)
        self.assertEqual(install.V32_DESTINATIONS[-1], ("lib/review_contract.py", False))
        owner, _ = self.existing_owner()
        for platform in ("posix", "windows"):
            for revision in (32, 33):
                with self.subTest(platform=platform, revision=revision), \
                        patch("install.HOST_PLATFORM", platform), \
                        patch("install.sys.executable", str(self.sources / "python.exe")
                              if platform == "windows" else sys.executable):
                    current = self.existing_plan(owner) if revision == 33 else self.plan()
                    install.validate_plan(current)
                    old = copy.deepcopy(current)
                    old["config_revision"] = revision
                    if old["config_revision"] < 40: old["python"] = sys.executable
                    old["files"] = old["files"][:len(install.V32_DESTINATIONS)]
                    old["plan_sha256"] = install.plan_hash(old)
                    install.validate_plan(old)
                    self.assertNotIn("lib/stable_hooks.py", [row["destination"] for row in old["files"]])
                    self.assertEqual(old["files"][0]["destination"],
                                     "bin/mnemed.exe" if platform == "windows" else "bin/mnemed")
                    for candidate, wrong_files in ((old, current["files"]), (current, old["files"])):
                        invalid = copy.deepcopy(candidate)
                        invalid["files"] = wrong_files
                        invalid["plan_sha256"] = install.plan_hash(invalid)
                        with self.assertRaisesRegex(ValueError, "installation files are incomplete"):
                            install.validate_plan(invalid)

    def test_genuine_revision36_inventory_and_platform_plans_stay_exact(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "codex-install-inventory-revision36.json").read_text())
        self.assertEqual(fixture["schema"], "mneme.installer-inventory-fixture.v1")
        self.assertEqual((fixture["config_revision"], fixture["existing_service_revision"]), (36, 37))
        self.assertTrue(fixture["source_commit"].startswith("6983606a8944"))
        self.assertEqual(list(install.PROGRAMS[:48]), fixture["programs"])
        self.assertEqual(install.V36_DESTINATIONS,
                         (("bin/mnemed", True), ("bin/mneme-mcp", True),
                          *(("lib/" + name, False) for name in fixture["programs"])))
        owner, _ = self.existing_owner()
        for platform in ("posix", "windows"):
            for revision in (36, 37):
                with self.subTest(platform=platform, revision=revision), \
                        patch("install.HOST_PLATFORM", platform), \
                        patch("install.sys.executable", str(self.sources / "python.exe")
                              if platform == "windows" else sys.executable):
                    current = self.existing_plan(owner) if revision == 37 else self.plan()
                    install.validate_plan(current)
                    old = copy.deepcopy(current)
                    old["config_revision"] = revision
                    if old["config_revision"] < 40: old["python"] = sys.executable
                    old["files"] = old["files"][:len(install.V36_DESTINATIONS)]
                    old["plan_sha256"] = install.plan_hash(old)
                    install.validate_plan(old)
                    self.assertNotIn("lib/packet_accounting.py", [row["destination"] for row in old["files"]])
                    self.assertEqual(old["files"][0]["destination"],
                                     "bin/mnemed.exe" if platform == "windows" else "bin/mnemed")
                    for candidate, wrong_files in ((old, current["files"]), (current, old["files"])):
                        invalid = copy.deepcopy(candidate)
                        invalid["files"] = wrong_files
                        invalid["plan_sha256"] = install.plan_hash(invalid)
                        with self.assertRaisesRegex(ValueError, "installation files are incomplete"):
                            install.validate_plan(invalid)

    def test_genuine_revision44_inventory_preserves_every_38_through45_plan(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "codex-install-inventory-revision44.json").read_text())
        self.assertEqual(fixture["source_commit"], "be3fd1240eaade609a1e97078d7288fc9df31a78")
        self.assertEqual((fixture["config_revision"], fixture["existing_service_revision"]), (44, 45))
        self.assertEqual(install.V38_DESTINATIONS, tuple(tuple(row) for row in fixture["destinations"]))
        self.assertEqual(fixture["programs"], [name.removeprefix("lib/")
            for name, executable in install.V38_DESTINATIONS if not executable])
        self.assertNotIn("packet_accounting.py", install.PROGRAMS)
        owner, _ = self.existing_owner()
        for platform in ("posix", "windows"):
            for revision in range(38, 46):
                with self.subTest(platform=platform, revision=revision), patch("install.HOST_PLATFORM", platform), \
                        patch("install.sys.executable", str(self.sources / "python.exe")
                              if platform == "windows" else sys.executable):
                    current = self.existing_plan(owner) if revision % 2 else self.plan()
                    old = retained_v38_plan(current, revision)
                    if revision < 40:
                        old["python"] = sys.executable
                    old["plan_sha256"] = install.plan_hash(old)
                    install.validate_plan(old)
                    self.assertEqual(old["files"][-1]["destination"], "lib/packet_accounting.py")
                    self.assertFalse(any(row["destination"].startswith("lib/background_") for row in old["files"]))
                    for candidate, wrong_files in ((old, current["files"]), (current, old["files"])):
                        bad = copy.deepcopy(candidate)
                        bad["files"] = wrong_files
                        bad["plan_sha256"] = install.plan_hash(bad)
                        with self.assertRaisesRegex(ValueError, "installation files are incomplete"):
                            install.validate_plan(bad)

    def test_background_bundle_missing_helper_refuses_before_publication(self):
        for name in ("background_state.py", "background_policy.py", "background_adopt.py", "background_config.py"):
            with self.subTest(helper=name):
                source = self.sources / name
                original = source.read_bytes()
                source.unlink()
                try:
                    with self.assertRaises(FileNotFoundError):
                        self.plan()
                    self.assertFalse(self.prefix.exists())
                    self.assertFalse((self.project / ".codex").exists())
                finally:
                    source.write_bytes(original)

    def test_current_copied_background_helpers_import_without_source_tree(self):
        plan = install.prepare(self.project, self.prefix, self.sources / "mnemed",
                               self.sources / "mneme-mcp", 18765,
                               program_root=Path(install.__file__).parent)
        install.apply(plan)
        helpers = ("background_state", "background_policy", "background_adopt", "background_config")
        for name in helpers:
            helper = self.prefix / "lib" / (name + ".py")
            row = next(row for row in plan["files"] if row["destination"] == "lib/" + name + ".py")
            self.assertEqual(install.digest(helper.read_bytes()), row["sha256"])
        self.assertFalse((self.prefix / "lib/packet_accounting.py").exists())
        result = subprocess.run([sys.executable, "-E", "-S", "-B", "-c",
            "import importlib, pathlib, sys; root = pathlib.Path(sys.argv[1]); "
            "sys.path[:] = [str(root), *[entry for entry in sys.path if entry and entry != sys.argv[2]]]; "
            "modules = [importlib.import_module(name) for name in sys.argv[3:]]; "
            "assert all(pathlib.Path(module.__file__).parent == root for module in modules)",
            str(self.prefix / "lib"), str(Path(install.__file__).parent),
            *helpers, "reader_worker", "recording_jobs"],
            cwd=self.base, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.project / ".mneme").exists())

    def test_copied_session_store_commits_without_usage_and_reads_without_mutation(self):
        plan = install.prepare(self.project, self.prefix, self.sources / "mnemed",
                               self.sources / "mneme-mcp", 18765,
                               program_root=Path(install.__file__).parent)
        install.apply(plan)
        script = """
import hashlib, pathlib, sys
root, state_root = map(pathlib.Path, sys.argv[1:3])
sys.path[:] = [str(root), *[entry for entry in sys.path if entry and entry != sys.argv[3]]]
import background_state as state
assert pathlib.Path(state.__file__) == root / 'background_state.py'
config = {'state_dir': str(state_root)}
with state.transaction(config, 'installed-fixture', create=True) as store:
    store.save_reader({'active': None, 'future_optional': {'preserved': True}})
    event, fresh = store.bind('user_message', 'turn-1', 'a' * 64)
    assert fresh and store.reserve(event, 'call-1', {}, stage='selector')
    assert store.settle('call-1', {'provider_attempt': True, 'usage': None})
    assert store.allowed(event)
    later, fresh = store.bind('user_message', 'turn-2', 'b' * 64)
    assert fresh and store.allowed(later)
def image():
    return {str(path.relative_to(state_root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in state_root.rglob('*') if path.is_file()}
before = image()
reader = state.read_reader(config, 'installed-fixture')
assert reader['unknown_usage'] is True
assert reader['future_optional'] == {'preserved': True}
with state.inspect_session(config, 'installed-fixture') as store:
    assert store.lookup('user_message', 'turn-1', 'a' * 64) == event
    assert store.allowed(later)
assert image() == before
assert not (root / 'packet_accounting.py').exists()
"""
        result = subprocess.run([sys.executable, "-E", "-S", "-B", "-c", script,
            str(self.prefix / "lib"), str(self.base / "background-state"), str(Path(install.__file__).parent)],
            cwd=self.base, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.project / ".mneme").exists())

    def test_copied_stable_hook_helper_has_standalone_cli(self):
        plan = install.prepare(self.project, self.prefix, self.sources / "mnemed",
                               self.sources / "mneme-mcp", 18765,
                               program_root=Path(install.__file__).parent)
        result = install.apply(plan)
        helper = self.prefix / "lib/stable_hooks.py"
        row = next(row for row in plan["files"] if row["destination"] == "lib/stable_hooks.py")
        self.assertEqual(install.digest(helper.read_bytes()), row["sha256"])
        help_result = subprocess.run(
            [sys.executable, "-E", "-S", "-B", str(helper), "--help"],
            cwd=self.base, capture_output=True, text=True, timeout=5, check=True)
        self.assertIn("{prepare,install,select}", help_result.stdout)
        self.assertEqual(help_result.stderr, "")
        self.assertFalse((self.project / ".mneme").exists())
        self.assertEqual(result["hook_trust"], "requires user review; not granted by installer")
        self.assertEqual(result["service"], "not started")
        self.assertEqual(result["store"], "not initialized")

    def test_revision26_through37_receipts_preserve_outputs_uninstall_and_recovery(self):
        config_dir = self.project / ".codex"
        config_dir.mkdir()
        originals = {"config.toml": b'model = "fixture"\n',
                     "hooks.json": b'{"hooks":{"Stop":[]}}\n'}
        for name, data in originals.items():
            (config_dir / name).write_bytes(data)
        owner, _ = self.existing_owner()
        plans = {revision: self.existing_plan(owner) if revision % 2 else self.plan()
                 for revision in range(26, 38)}
        inventories = {26: install.V26_DESTINATIONS, 28: install.V28_DESTINATIONS,
                       30: install.V30_DESTINATIONS, 32: install.V32_DESTINATIONS,
                       34: install.V34_DESTINATIONS, 36: install.V36_DESTINATIONS}
        # Old plans must not acquire a dependency on a newly packaged helper.
        new_helpers = {name: (self.sources / name).read_bytes() for name in install.PROGRAMS[38:]}
        for name in new_helpers:
            (self.sources / name).unlink()
        for revision, current in plans.items():
            inventory = inventories[revision - revision % 2]
            for destination, _ in inventory[len(install.V26_DESTINATIONS):]:
                name = Path(destination).name
                (self.sources / name).write_bytes(new_helpers[name])
            if revision % 2:
                owner.write_bytes(install.json_bytes(current["existing_service_config"]["config"]))
            with self.subTest(revision=revision):
                prefix = self.prefix.with_name(f"runtime-{revision}")
                current["prefix"] = str(prefix)
                old = copy.deepcopy(current)
                old["config_revision"] = revision
                if old["config_revision"] < 40: old["python"] = sys.executable
                old["files"] = old["files"][:len(inventory)]
                old["plan_sha256"] = install.plan_hash(old)
                outputs = install.config_outputs(old, originals)
                self.assertEqual(outputs, install.config_outputs({**current, "config_revision": revision, "python": sys.executable}, originals))
                result = install.apply(old)
                self.assertEqual((prefix / "lib/touchstone_handoff.py").exists(), revision >= 28)
                self.assertEqual((prefix / "lib/assessment.py").exists(), revision >= 30)
                self.assertEqual((prefix / "lib/review_contract.py").exists(), revision >= 32)
                self.assertEqual((prefix / "lib/stable_hooks.py").exists(), revision >= 34)
                self.assertEqual((prefix / "lib/session_activity.py").exists(), revision >= 36)
                self.assertFalse((prefix / "lib/packet_accounting.py").exists())
                receipt_path = Path(result["receipt"])
                receipt_bytes = receipt_path.read_bytes()
                import hook_trust
                with self.assertRaisesRegex(hook_trust.TrustError, "installed_runtime_changed"):
                    hook_trust.reviewed_definitions(self.project, prefix / "config/service.json",
                                                    bundle_root=self.sources)
                if revision % 2 and owner.exists():
                    owner.unlink()  # Recovery is bound to the receipt, not live owner inputs.
                pending = prefix / "pending.json"
                pending.write_bytes(install.json_bytes(old))
                self.assertEqual(install.recover(pending)["status"], "configured")
                self.assertEqual(receipt_path.read_bytes(), receipt_bytes)
                self.assertFalse(pending.exists())
                self.assertEqual(install.uninstall(receipt_path)["status"], "configuration removed")
                self.assertEqual({name: (config_dir / name).read_bytes() for name in originals}, originals)
                # An interrupted pre-receipt installation must restore those same bytes.
                receipt_path.unlink()
                (config_dir / "config.toml").write_bytes(outputs["config.toml"])
                pending.write_bytes(install.json_bytes(old))
                self.assertEqual(install.recover(pending)["status"], "aborted")
                self.assertEqual({name: (config_dir / name).read_bytes() for name in originals}, originals)
                self.assertFalse(pending.exists())

    @unittest.skipUnless(sys.platform != "win32", "retained POSIX PATH commands")
    def test_revision40_through43_python_commands_preserve_receipt_recovery(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        originals = {'config.toml': b'model = "fixture"\n',
                     'hooks.json': b'{"hooks":{"Stop":[]}}\n'}
        for name, data in originals.items():
            (config_dir / name).write_bytes(data)
        owner, _ = self.existing_owner()
        plans = {revision: self.existing_plan(owner) if revision % 2 else self.plan()
                 for revision in range(40, 44)}
        for revision, plan in plans.items():
            with self.subTest(revision=revision):
                prefix = self.prefix.with_name(f'runtime-{revision}')
                plan.update(config_revision=revision, prefix=str(prefix), python='python3')
                plan = retained_v38_plan(plan)
                plan['plan_sha256'] = install.plan_hash(plan)
                if revision % 2:
                    owner.write_bytes(install.json_bytes(plan['existing_service_config']['config']))
                # Expected command bytes come from the frozen pre-change renderer.
                with patch('install._planned_python_argv',
                           side_effect=lambda plan, args: [*PYTHON_PATH_ARGV_V40, *args]):
                    expected = install.config_outputs(plan, originals)
                self.assertEqual(install.config_outputs(plan, originals), expected)
                self.assertNotEqual(install.config_outputs(
                    {**plan, 'config_revision': install.EXISTING_SERVICE_REVISION if revision % 2
                     else install.CONFIG_REVISION}, originals), expected)
                result = install.apply(plan)
                receipt = Path(result['receipt'])
                receipt_bytes = receipt.read_bytes()
                self.assertEqual(json.loads(receipt_bytes)['installed_configs'], install._output_hashes(expected))
                if revision % 2:
                    owner.unlink()  # Rollback must not reacquire mutable owner inputs.
                pending = prefix / 'pending.json'
                pending.write_bytes(install.json_bytes(plan))
                self.assertEqual(install.recover(pending)['status'], 'configured')
                self.assertEqual(receipt.read_bytes(), receipt_bytes)
                self.assertEqual(install.uninstall(receipt)['status'], 'configuration removed')
                self.assertEqual({name: (config_dir / name).read_bytes() for name in originals}, originals)
                receipt.unlink()
                (config_dir / 'config.toml').write_bytes(expected['config.toml'])
                pending.write_bytes(install.json_bytes(plan))
                self.assertEqual(install.recover(pending)['status'], 'aborted')
                self.assertEqual({name: (config_dir / name).read_bytes() for name in originals}, originals)

    @unittest.skipUnless(sys.platform != "win32", "retained POSIX PATH commands")
    def test_revision40_through43_core_commands_keep_frozen_python_rendering(self):
        current = self.async_plan()
        for revision in range(40, 44):
            plan = {**current, 'config_revision': revision, 'store_registry': {}, 'python': 'python3'}
            with patch('install._planned_python_argv',
                       side_effect=lambda plan, args: [*PYTHON_PATH_ARGV_V40, *args]):
                expected = install.planned_hook_handlers(plan)
            self.assertEqual(install.planned_hook_handlers(plan), expected)
            self.assertIn('core_hook.py', expected['SessionStart'][-1]['hooks'][0]['command'])

    def setUp(self):
        fixture = InstallFixture()
        self.temp = fixture.temp
        self.addCleanup(self.temp.cleanup)
        for name in ("base", "project", "prefix", "sources"):
            setattr(self, name, getattr(fixture, name))

    def historic(self, plan):
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        plan.pop('librarian_effort', None)
        plan['files'] = plan['files'][:len(install.V13_DESTINATIONS)]
        if plan.get('recall_mode') == 'async':
            plan['reader_model'] = 'gpt-5.6-sol'

    def plan(self):
        return install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                               self.sources / 'mneme-mcp', 18765, program_root=self.sources)

    def existing_owner(self, **changes):
        config = {"binary": str(self.sources / "mneme-mcp"),
                  "project_db": str(self.project / ".mneme/codex-memory.db"),
                  "working_directory": str(self.project), "port": 18765,
                  "state_dir": str(self.base / "old-owner-state")}
        config.update(changes)
        path = self.base / "old-service.json"
        path.write_bytes(install.json_bytes(config))
        return path, config

    def existing_plan(self, path):
        return install.prepare(self.project, self.prefix, self.sources / "mnemed",
                               self.sources / "mneme-mcp", 18765, program_root=self.sources,
                               existing_service_config=path)

    def test_explicit_existing_owner_retains_exact_config_and_reuses_without_start(self):
        import service
        path, owner = self.existing_owner()
        db = Path(owner["project_db"])
        db.parent.mkdir()
        db.write_bytes(b"disposable mocked store, never opened")
        state_dir = Path(owner["state_dir"])
        state_dir.mkdir(mode=0o700)
        state = {key: value for key, value in owner.items() if key != "state_dir"}
        state["pid"] = 123
        state_path = state_dir / "mneme-codex-service.json"
        state_path.write_text(json.dumps(state))
        original_state = state_path.read_bytes()
        with patch("service._probe") as probe, patch("service.subprocess.Popen") as spawn:
            plan = self.existing_plan(path)
            self.assertEqual(plan["config_revision"], install.EXISTING_SERVICE_REVISION)
            self.assertEqual(plan["existing_service_config"]["config"], owner)
            install.apply(plan)
            probe.assert_not_called()
            spawn.assert_not_called()
        installed_path = self.prefix / "config/service.json"
        self.assertEqual(json.loads(installed_path.read_text()), owner)
        self.assertEqual(state_path.read_bytes(), original_state)
        self.assertEqual(list((self.prefix / "run").iterdir()), [])
        catalog = [{"db": "project", "name": "project", "state": "open",
                    "configured_path": owner["project_db"]}]
        with patch("service._matches_process", return_value=True), \
                patch("service._probe", return_value=catalog), \
                patch("service.subprocess.Popen") as spawn:
            self.assertEqual(service.ensure_ready(service.load_config(installed_path))["state"], "ready")
            spawn.assert_not_called()
        self.assertEqual(state_path.read_bytes(), original_state)

    def test_fresh_dynamic_service_can_be_retained_without_freezing_an_owner_edition(self):
        initial = self.plan()
        first = install.apply(initial)
        original_service = self.prefix / 'config/service.json'
        original_bytes = original_service.read_bytes()
        self.assertEqual(json.loads(original_bytes)['binary'], 'mneme-mcp')
        install.uninstall(first['receipt'])
        self.prefix = self.base / 'retained-dynamic-runtime'
        with patch('host_platform.shutil.which', side_effect=AssertionError('owner selector resolved during preparation')), \
             patch('service._probe') as probe, patch('service.subprocess.Popen') as spawn:
            retained = self.existing_plan(original_service)
            self.assertEqual(retained['config_revision'], install.EXISTING_SERVICE_REVISION)
            self.assertNotIn('existing_owner_binary', retained)
            install.validate_plan(retained)
            self.assertFalse(self.prefix.exists())
            install.apply(retained)
            probe.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual((self.prefix / 'config/service.json').read_bytes(), original_bytes)
        self.assertEqual(original_service.read_bytes(), original_bytes)

    def test_existing_owner_accepts_exact_named_project_schema(self):
        path, data = self.existing_owner()
        data["database_path"] = data.pop("project_db")
        data["database_name"] = "project"
        path.write_bytes(install.json_bytes(data))
        self.assertEqual(install.runtime_configs(self.existing_plan(path))[0], data)

    def test_cli_exposes_and_prepares_explicit_existing_owner_without_side_effects(self):
        path, _ = self.existing_owner()
        output = self.base / "reviewed-plan.json"
        command = [sys.executable, install.__file__, "prepare",
                   "--project-root", str(self.project), "--prefix", str(self.prefix),
                   "--mnemed", str(self.sources / "mnemed"), "--mcp", str(self.sources / "mneme-mcp"),
                   "--port", "18765", "--existing-service-config", str(path), "--output", str(output)]
        help_result = subprocess.run([sys.executable, install.__file__, "prepare", "--help"],
                                     capture_output=True, text=True, timeout=10, check=True)
        self.assertIn("--existing-service-config", help_result.stdout)
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout)["status"], "prepared")
        prepared = json.loads(output.read_text())
        install.validate_plan(prepared)
        self.assertEqual(prepared["config_revision"], install.EXISTING_SERVICE_REVISION)
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.project / ".codex").exists())

    def test_existing_owner_rejects_foreign_mixed_connect_and_unbounded_inputs(self):
        cases = [
            {"project_db": "/foreign.db"}, {"working_directory": "/foreign"},
            {"port": True}, {"port": 19876}, {"binary": "other-command"},
            {"database_name": "user", "database_path": "/foreign.db"},
            {"mode": "connect", "url": "http://127.0.0.1:18765/"},
            {"unknown": True}, {"state_dir": "relative"},
            {"state_dir": str(self.base) + "/../foreign"}, {"state_dir": ["/bad"]},
            {"state_dir": "/nul\x00state"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                path, _ = self.existing_owner(**changes)
                with self.assertRaises((ValueError, TypeError)):
                    self.existing_plan(path)
                self.assertFalse(self.prefix.exists())
        path, data = self.existing_owner()
        data["database_path"] = data.pop("project_db")
        data["database_name"] = "user"
        path.write_bytes(install.json_bytes(data))
        with self.assertRaisesRegex(ValueError, "exact project"):
            self.existing_plan(path)
        path.write_bytes(b" " * 32769)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            self.existing_plan(path)
        path.write_text('{"binary":"/one","binary":"/two"}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.existing_plan(path)
        path.unlink()
        path.symlink_to(self.sources / "mnemed")
        with self.assertRaisesRegex(ValueError, "canonical"):
            self.existing_plan(path)
        with self.assertRaisesRegex(ValueError, "regular"):
            self.existing_plan(self.sources)

    def test_existing_owner_config_and_native_drift_denied_before_apply_writes(self):
        for target in ("config", "binary"):
            with self.subTest(target=target):
                path, _ = self.existing_owner()
                native = self.sources / "mneme-mcp"
                native.write_text("# original native\n")
                plan = self.existing_plan(path)
                (path if target == "config" else native).write_text("# changed\n")
                with self.assertRaises(ValueError), patch("install.private_write") as write:
                    install.apply(plan)
                write.assert_not_called()
                self.assertFalse(self.prefix.exists())
                self.assertFalse((self.project / ".codex").exists())

    def test_revision21_pin_presence_and_shape_are_fenced_but_uninstall_ignores_live_drift(self):
        path, _ = self.existing_owner()
        plan = self.existing_plan(path)
        for revision, pin in ((20, plan["existing_service_config"]), (21, None),
                              (21, {**plan["existing_service_config"], "unknown": True})):
            candidate = copy.deepcopy(plan)
            candidate["config_revision"] = revision
            if candidate["config_revision"] < 40: candidate["python"] = sys.executable
            if pin is None:
                candidate.pop("existing_service_config")
            else:
                candidate["existing_service_config"] = pin
            candidate["plan_sha256"] = install.plan_hash(candidate)
            with self.assertRaises(ValueError):
                install.validate_plan(candidate)
        result = install.apply(plan)
        path.unlink()
        (self.sources / "mneme-mcp").unlink()
        install.uninstall(result["receipt"])
        self.assertFalse((self.project / ".codex/config.toml").exists())

    def test_revision20_receipt_outputs_and_uninstall_remain_unchanged(self):
        plan = self.plan()
        plan["config_revision"] = 20
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        plan["files"] = plan["files"][:len(install.V20_DESTINATIONS)]
        plan["plan_sha256"] = install.plan_hash(plan)
        self.assertEqual(plan["config_revision"], 20)
        self.assertNotIn("existing_service_config", plan)
        originals = {"config.toml": None, "hooks.json": None}
        outputs = install.config_outputs(plan, originals)
        result = install.apply(plan)
        self.assertEqual(json.loads(Path(result["receipt"]).read_text())["installed_configs"],
                         install._output_hashes(outputs))
        install.uninstall(result["receipt"])
        self.assertFalse((self.project / ".codex/hooks.json").exists())

    def shadow_plan(self):
        codex = self.sources / 'codex'
        codex.write_text('#!/bin/sh\nexit 0\n')
        codex.chmod(0o700)
        return install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                               self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                               recall_mode='shadow', shadow_model='gpt-5.6-sol', shadow_codex=codex)

    def async_plan(self, *, recording_mode="off"):
        codex = self.sources / 'codex'
        codex.write_text('#!/bin/sh\nexit 0\n')
        codex.chmod(0o700)
        return install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                               self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                               recall_mode='async', reader_model='gpt-6.1-sol', reader_codex=codex,
                               recording_mode=recording_mode)

    def test_prepare_has_no_project_or_prefix_side_effects(self):
        plan = self.plan()
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertFalse(self.prefix.exists())
        self.assertEqual(plan['project_db'], str(self.project / '.mneme/codex-memory.db'))
        self.assertEqual(plan['config_revision'], install.CONFIG_REVISION)
        self.assertEqual(plan['recording_mode'], 'off')
        self.assertEqual(plan['recall_mode'], 'reminder')
        self.assertIsNone(plan['shadow_model'])
        self.assertIsNone(plan['shadow_codex'])
        self.assertIsNone(plan['reader_model'])
        self.assertIsNone(plan['reader_codex'])
        self.assertEqual([row['destination'] for row in plan['files']],
                         [destination for destination, _ in install.DESTINATIONS])

    def test_library_helper_is_pinned_and_existing_store_needs_explicit_enrollment(self):
        helper = self.sources / 'library.py'
        helper.write_text('# fixture helper\n')
        fresh = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                                self.sources / 'mneme-mcp', 18765,
                                program_root=self.sources, library_helper=helper)
        self.assertEqual(fresh['library_enrollment'], 'fresh')
        self.assertEqual(fresh['library_helper']['sha256'], install.digest(helper.read_bytes()))
        result = install.apply(fresh)
        self.assertEqual((self.prefix / 'lib/library.py').read_bytes(), helper.read_bytes())
        self.assertEqual(json.loads((self.prefix / 'config/enrollment.json').read_text())['mode'], 'fresh')
        install.uninstall(result['receipt'])

        # A different destination allows another reviewable plan; the store
        # itself is never created or opened by prepare.
        (self.project / '.mneme').mkdir(exist_ok=True)
        (self.project / '.mneme/codex-memory.db').write_bytes(b'fixture')
        with self.assertRaisesRegex(ValueError, 'requires --library-helper'):
            install.prepare(self.project, self.prefix.with_name('runtime2'),
                            self.sources / 'mnemed', self.sources / 'mneme-mcp', 18765,
                            program_root=self.sources, enroll_existing=True)
        plain = install.prepare(self.project, self.prefix.with_name('runtime2'),
                                self.sources / 'mnemed', self.sources / 'mneme-mcp', 18765,
                                program_root=self.sources, library_helper=helper)
        self.assertEqual(plain['library_enrollment'], 'none')
        self.assertIsNone(plain['library_helper'])
        install.validate_plan(plain)
        explicit = install.prepare(self.project, self.prefix.with_name('runtime2'),
                                   self.sources / 'mnemed', self.sources / 'mneme-mcp', 18765,
                                   program_root=self.sources, library_helper=helper,
                                   enroll_existing=True)
        self.assertEqual(explicit['library_enrollment'], 'existing')

    def test_rev5_receipt_shape_remains_known_but_old_plan_cannot_apply(self):
        plan = self.plan()
        plan['config_revision'] = 5
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:9]  # No library wrapper, shadow, or async helpers.
        plan.pop('shadow_model')
        plan.pop('shadow_codex')
        plan.pop('reader_model')
        plan.pop('reader_codex')
        plan.pop('recording_mode')
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
            install.apply(plan)

    def test_rev6_output_retains_exact_legacy_tools_and_cannot_apply(self):
        plan = self.plan()
        plan['config_revision'] = 6
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:10]
        plan.pop('shadow_model')
        plan.pop('shadow_codex')
        plan.pop('reader_model')
        plan.pop('reader_codex')
        plan.pop('recording_mode')
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        server = tomllib.loads(output['config.toml'].decode())['mcp_servers']['mneme_project']
        self.assertEqual(server['enabled_tools'], install.LEGACY_TOOLS)
        self.assertEqual(set(server['tools']), set(install.LEGACY_TOOLS))
        self.assertNotIn('episode', server['tools'])
        with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
            install.apply(plan)

    def test_rev6_receipt_uninstall_keeps_its_five_tool_output(self):
        plan = self.plan()
        result = install.apply(plan)
        plan['config_revision'] = 6
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:10]
        plan.pop('shadow_model')
        plan.pop('shadow_codex')
        plan.pop('reader_model')
        plan.pop('reader_codex')
        plan.pop('recording_mode')
        plan['plan_sha256'] = install.plan_hash(plan)
        outputs = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        for name, data in outputs.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = plan
        receipt['installed_configs'] = install._output_hashes(outputs)
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')

    def test_rev7_receipt_uninstall_keeps_its_pre_shadow_inventory(self):
        current = self.plan()
        result = install.apply(current)
        old = copy.deepcopy(current)
        old['config_revision'] = 7
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        self.historic(old)
        old['files'] = old['files'][:10]
        old.pop('shadow_model')
        old.pop('shadow_codex')
        old.pop('reader_model')
        old.pop('reader_codex')
        old.pop('recording_mode')
        old['plan_sha256'] = install.plan_hash(old)
        install.validate_plan(old)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = old
        output = install.config_outputs(old, {'config.toml': None, 'hooks.json': None})
        for name, data in output.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt['installed_configs'] = install._output_hashes(output)
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')

    def test_rev8_shadow_receipt_uninstalls_with_original_output(self):
        current = self.shadow_plan()
        result = install.apply(current)
        old = copy.deepcopy(current)
        old['config_revision'] = 8
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        self.historic(old)
        old['files'] = old['files'][:11]
        old.pop('reader_model')
        old.pop('reader_codex')
        old.pop('recording_mode')
        old['plan_sha256'] = install.plan_hash(old)
        install.validate_plan(old)
        original = {'config.toml': None, 'hooks.json': None}
        output = install.config_outputs(old, original)
        for name, data in output.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt = Path(result['receipt'])
        body = json.loads(receipt.read_text())
        body['plan'] = old
        body['installed_configs'] = install._output_hashes(output)
        receipt.write_text(json.dumps(body))
        self.assertEqual(install.uninstall(receipt)['status'], 'configuration removed')
        self.assertFalse((self.project / '.codex/hooks.json').exists())

    def test_rev8_pending_recovers_original_shadow_output(self):
        old = self.shadow_plan()
        old['config_revision'] = 8
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        self.historic(old)
        old['files'] = old['files'][:11]
        old.pop('reader_model')
        old.pop('reader_codex')
        old.pop('recording_mode')
        old['plan_sha256'] = install.plan_hash(old)
        expected = install.config_outputs(old, {'config.toml': None, 'hooks.json': None})
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        for name, data in expected.items():
            (config_dir / name).write_bytes(data)
        self.prefix.mkdir()
        pending = self.prefix / 'pending.json'
        pending.write_text(json.dumps(old))
        self.assertEqual(install.recover(pending)['status'], 'aborted')
        self.assertFalse((config_dir / 'config.toml').exists())
        self.assertFalse((config_dir / 'hooks.json').exists())

    def test_all_historical_plan_inventories_and_reminder_outputs_remain_valid(self):
        expected = {
            1: install.LEGACY_DESTINATIONS, 2: install.LEGACY_DESTINATIONS,
            3: install.V3_DESTINATIONS, 4: install.V4_DESTINATIONS,
            5: install.V5_DESTINATIONS, 6: install.V7_DESTINATIONS,
            7: install.V7_DESTINATIONS, 8: install.V8_DESTINATIONS,
        }
        current = self.plan()
        for revision, inventory in expected.items():
            with self.subTest(revision=revision):
                old = copy.deepcopy(current)
                old['files'] = old['files'][:len(inventory)]
                old.pop('reader_model')
                old.pop('reader_codex')
                old.pop('recording_mode')
                if revision < 8:
                    old.pop('shadow_model')
                    old.pop('shadow_codex')
                if revision < 5:
                    old.pop('library_helper')
                    old.pop('library_enrollment')
                if revision < 4:
                    old.pop('recall_mode')
                if revision == 1:
                    old.pop('config_revision')
                    old['python'] = sys.executable
                    self.historic(old)
                else:
                    old['config_revision'] = revision
                    if old["config_revision"] < 40: old["python"] = sys.executable
                    old.pop("tag_stewardship", None)
                    old.pop("tag_guide_id", None)
                    self.historic(old)
                old['plan_sha256'] = install.plan_hash(old)
                install.validate_plan(old)
                outputs = install.config_outputs(old, {'config.toml': None, 'hooks.json': None})
                hooks = json.loads(outputs['hooks.json'])['hooks']
                self.assertEqual(set(hooks), {'SessionStart', 'UserPromptSubmit', 'Stop'})
                self.assertEqual(len(old['files']), len(inventory))

    def test_shadow_requires_explicit_model_and_pinned_absolute_codex(self):
        for options, message in [
            ({'recall_mode': 'shadow'}, '--shadow-model'),
            ({'shadow_model': 'gpt-5.6-sol'}, 'require --recall-mode shadow'),
        ]:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                                **options)
        codex = self.sources / 'codex'
        codex.write_text('# fixture\n')
        codex.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "'codex' or an absolute path"):
            install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                            self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                            recall_mode='shadow', shadow_model='gpt-5.6-sol',
                            shadow_codex=Path('other-codex'))
        self.assertFalse(self.prefix.exists())

    def test_shadow_defaults_to_dynamic_path_selector_without_lookup(self):
        with patch('shutil.which', side_effect=AssertionError('resolved during prepare')):
            plan = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                recall_mode='shadow', shadow_model='gpt-5.6-sol')
        self.assertEqual(plan['shadow_codex'], 'codex')
        hook = install.runtime_configs(plan)[1]
        self.assertEqual(hook['shadow_codex'], 'codex')
        self.assertNotIn('shadow_codex_sha256', hook)

    def test_shadow_bundle_is_dynamic_without_copying_external_codex(self):
        plan = self.shadow_plan()
        self.assertEqual(plan['shadow_codex'], str(self.sources / 'codex'))
        self.assertEqual(plan['files'][10]['destination'], 'lib/shadow.py')
        shadow = next(row for row in plan['files'] if row['destination'] == 'lib/shadow.py')
        self.assertEqual(shadow['sha256'], install.digest((self.sources / 'shadow.py').read_bytes()))
        self.assertFalse(self.prefix.exists())
        result = install.apply(plan)
        hook = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(hook, {
            'schema': 'mneme.codex-hooks.config.v3',
            'project_root': str(self.project),
            'state_dir': str(self.project / '.mneme/codex-hook-state'),
            'service_config': str(self.prefix / 'config/service.json'),
            'memory_mode': 'shadow',
            'shadow_model': 'gpt-5.6-sol',
            'shadow_codex': str((self.sources / 'codex').resolve()),
        })
        codex_hooks = json.loads((self.project / '.codex/hooks.json').read_text())['hooks']
        self.assertEqual(codex_hooks['UserPromptSubmit'][-1]['hooks'][0]['additionalContextLimit'], 0)
        self.assertEqual(codex_hooks['SessionStart'][-1]['hooks'][0]['additionalContextLimit'], 1600)
        self.assertFalse((self.prefix / 'bin/codex-shadow').exists())
        for row in plan['files']:
            self.assertEqual(install.digest((self.prefix / row['destination']).read_bytes()), row['sha256'])
        self.assertEqual(json.loads((self.prefix / 'receipt.json').read_text())['plan'], plan)
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')

    def test_shadow_source_drift_or_invalid_plan_refuses_before_install(self):
        plan = self.shadow_plan()
        changed = copy.deepcopy(plan)
        changed['shadow_model'] = 'not-a-model'
        changed['plan_sha256'] = install.plan_hash(changed)
        with self.assertRaisesRegex(ValueError, 'explicit supported shadow model'):
            install.apply(changed)
        plan['shadow_codex'] = {'source': str(self.sources / 'codex'),
                                'sha256': install.digest((self.sources / 'codex').read_bytes())}
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        hook = install.runtime_configs(plan)[1]
        self.assertEqual(hook['shadow_codex_sha256'], plan['shadow_codex']['sha256'])
        (self.sources / 'codex').write_text('# changed fixture\n')
        with self.assertRaisesRegex(ValueError, 'shadow Codex executable changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())
        plan = self.shadow_plan()
        (self.sources / 'shadow.py').write_text('# changed helper\n')
        with self.assertRaisesRegex(ValueError, 'installation source changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_effort_default_explicit_values_and_current_schema_are_reviewed(self):
        plan = self.async_plan()
        self.assertEqual(plan['librarian_effort'], 'medium')
        self.assertEqual(plan['reader_model'], 'gpt-6.1-sol')
        self.assertIn('lib/target_policy.py', [row['destination'] for row in plan['files']])
        self.assertEqual(plan['files'][len(install.V28_DESTINATIONS)-1]['destination'], 'lib/touchstone_handoff.py')
        self.assertEqual(plan['files'][len(install.V32_DESTINATIONS)-1]['destination'], 'lib/review_contract.py')
        self.assertEqual(plan['files'][len(install.V36_DESTINATIONS)-1]['destination'], 'lib/session_activity.py')
        self.assertEqual(plan['files'][-1]['destination'], 'lib/background_config.py')
        for effort in ('low', 'medium', 'high'):
            altered = copy.deepcopy(plan); altered['librarian_effort'] = effort
            altered['plan_sha256'] = install.plan_hash(altered)
            install.validate_plan(altered)
        for effort in (False, True, 1, [], {}, 'MEDIUM', 'xhigh'):
            altered = copy.deepcopy(plan); altered['librarian_effort'] = effort
            altered['plan_sha256'] = install.plan_hash(altered)
            with self.assertRaisesRegex(ValueError, 'librarian_effort'):
                install.validate_plan(altered)
        altered = copy.deepcopy(plan); del altered['librarian_effort']
        altered['plan_sha256'] = install.plan_hash(altered)
        with self.assertRaisesRegex(ValueError, 'effort is missing'):
            install.validate_plan(altered)
        with self.assertRaisesRegex(ValueError, 'require --recall-mode async'):
            install.prepare(self.project,self.prefix,self.sources/'mnemed',self.sources/'mneme-mcp',18765,
                            program_root=self.sources,librarian_effort='high')
        self.assertFalse(self.prefix.exists())

    def test_revision14_plan_stays_readable_but_cannot_install_old_view_contract(self):
        plan = self.async_plan(recording_mode='automatic')
        old = copy.deepcopy(plan)
        old['config_revision'] = 14
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        old['files'] = old['files'][:len(install.V14_DESTINATIONS)]
        old['plan_sha256'] = install.plan_hash(old)
        install.validate_plan(old)
        original = {'config.toml': None, 'hooks.json': None}
        self.assertEqual(install.config_outputs(old, original),
                         install.config_outputs({**plan, 'config_revision': 17, 'python': sys.executable}, original))
        with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
            install.apply(old)
        self.assertFalse(self.prefix.exists())

    def test_revision13_recovery_output_is_byte_stable_and_cannot_gain_new_policy(self):
        plan = self.async_plan(recording_mode='automatic')
        current = install.config_outputs({**plan, 'config_revision':17, 'python': sys.executable}, {'config.toml':None,'hooks.json':None})
        old = copy.deepcopy(plan); old['config_revision'] = 13; old['python'] = sys.executable; self.historic(old)
        old['plan_sha256'] = install.plan_hash(old)
        install.validate_plan(old)
        self.assertEqual(install.config_outputs(old, {'config.toml':None,'hooks.json':None}),current)
        self.assertEqual(old['reader_model'],'gpt-5.6-sol')
        self.assertEqual(len(old['files']),len(install.V13_DESTINATIONS))
        with self.assertRaisesRegex(ValueError,'prepare a new plan'):install.apply(old)
        injected = copy.deepcopy(old); injected['librarian_effort']='high'
        injected['plan_sha256']=install.plan_hash(injected)
        with self.assertRaisesRegex(ValueError,'old install plan cannot contain librarian effort'):install.validate_plan(injected)
        injected=copy.deepcopy(old);injected['reader_model']='gpt-6.1-sol'
        injected['plan_sha256']=install.plan_hash(injected)
        with self.assertRaisesRegex(ValueError,'supported reader model'):install.validate_plan(injected)
        self.assertFalse(self.prefix.exists())

    def test_async_requires_explicit_model_and_rejects_arbitrary_reader_commands(self):
        for options, message in [
            ({'recall_mode': 'async'}, '--reader-model'),
            ({'reader_model': 'gpt-6.1-sol'}, 'require --recall-mode async'),
            ({'recall_mode': 'async', 'reader_model': 'gpt-5.6-terra'}, '--reader-model'),
            ({'recall_mode': 'async', 'reader_model': 'gpt-6.1-sol',
              'reader_codex': Path('other-codex')}, "'codex' or an absolute path"),
            ({'recall_mode': 'async', 'reader_model': 'gpt-6.1-sol',
              'reader_codex': 'codex --flag'}, "'codex' or an absolute path"),
        ]:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                                **options)
        self.assertFalse(self.prefix.exists())

    def test_async_default_survives_prepare_apply_and_receipt_without_codex_installed(self):
        (self.sources / 'codex').unlink()
        with patch('shutil.which', side_effect=AssertionError('reader resolved during installation')):
            plan = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                recall_mode='async', reader_model='gpt-6.1-sol')
            self.assertEqual(plan['reader_codex'], 'codex')
            install.validate_plan(plan)
            _, hook = install.runtime_configs(plan)
            self.assertEqual(hook['reader_codex'], 'codex')
            self.assertNotIn('reader_codex_sha256', hook)
            result = install.apply(json.loads(json.dumps(plan)))
        saved = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(saved, hook)
        receipt = json.loads(Path(result['receipt']).read_text())
        self.assertEqual(receipt['plan']['reader_codex'], 'codex')
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')

    def test_async_symbolic_reader_plan_rejects_alternate_commands_and_partial_pins(self):
        plan = self.async_plan()
        for reader in ('other-codex', 'codex --flag', './codex', None,
                       {'source': 'codex', 'sha256': 'a' * 64},
                       {'source': str(self.sources / 'codex')},
                       {'source': str(self.sources / 'codex'), 'sha256': None}):
            changed = {**plan, 'reader_codex': reader}
            changed['plan_sha256'] = install.plan_hash(changed)
            with self.subTest(reader=reader), self.assertRaises(ValueError):
                install.validate_plan(changed)

    def test_async_cli_defaults_to_symbolic_reader(self):
        output = self.base / 'reviewed-plan.json'
        command = [sys.executable, install.__file__, 'prepare',
            '--project-root', str(self.project), '--prefix', str(self.prefix),
            '--mnemed', str(self.sources / 'mnemed'), '--mcp', str(self.sources / 'mneme-mcp'),
            '--recall-mode', 'async', '--reader-model', 'gpt-6.2-sol', '--output', str(output)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(output.read_text())
        self.assertEqual(plan['reader_codex'], 'codex')
        self.assertEqual(install.runtime_configs(plan)[1]['reader_model'], 'gpt-6.2-sol')
        self.assertNotIn('reader_codex_sha256', install.runtime_configs(plan)[1])
        self.assertFalse(self.prefix.exists())

    def test_async_bundle_hook_groups_and_uninstall(self):
        plan = self.async_plan()
        self.assertEqual(plan['reader_codex'], str(self.sources / 'codex'))
        self.assertEqual([row['destination'] for row in plan['files'][11:14]],
                         ['lib/reader_worker.py', 'lib/reader_runtime.py', 'lib/reader_contract.py'])
        result = install.apply(plan)
        hook = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(hook, {
            'schema': 'mneme.codex-hooks.config.v8',
            'project_root': str(self.project),
            'state_dir': str(self.project / '.mneme/codex-hook-state'),
            'service_config': str(self.prefix / 'config/service.json'),
            'memory_mode': 'async',
            'reader_model': 'gpt-6.1-sol',
            'librarian_effort': 'medium', 'recording_mode': 'off',
            'tag_stewardship': False, 'tag_guide_id': None,
            'reader_codex': str((self.sources / 'codex').resolve()),
        })
        events = json.loads((self.project / '.codex/hooks.json').read_text())['hooks']
        self.assertEqual(set(events), {'SessionStart', 'UserPromptSubmit', 'Stop',
                                      'PostToolUse', 'Interrupt', 'SessionEnd'})
        self.assertEqual(len(events['UserPromptSubmit']), 2)
        sync_prompt = events['UserPromptSubmit'][0]['hooks'][0]
        background = events['UserPromptSubmit'][1]['hooks'][0]
        self.assertEqual(sync_prompt['additionalContextLimit'], 0)
        self.assertNotIn('async', sync_prompt)
        self.assertEqual(background, {
            'type': 'command', 'command': sync_prompt['command'] + ' --reader-background',
            'timeout': 5, 'async': True,
        })
        self.assertNotIn('additionalContextLimit', background)
        self.assertEqual(events['PostToolUse'][0]['hooks'][0]['additionalContextLimit'], 0)
        self.assertEqual(events['Interrupt'][0]['hooks'][0]['timeout'], 3)
        self.assertEqual(events['SessionEnd'][0]['hooks'][0]['timeout'], 3)
        self.assertEqual(len(events['SessionEnd']), 1)
        self.assertNotIn('async', events['SessionEnd'][0]['hooks'][0])
        for name in ('SessionStart', 'UserPromptSubmit', 'Stop', 'PostToolUse'):
            self.assertEqual(events[name][0]['hooks'][0]['timeout'], 5)
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')

    def test_explicit_selectors_preserve_symlink_and_follow_updates_after_prepare(self):
        for mode in ('async', 'shadow'):
            with self.subTest(mode=mode):
                self.prefix = self.base / ('dynamic-' + mode)
                plan = self.async_plan() if mode == 'async' else self.shadow_plan()
                field = 'reader_codex' if mode == 'async' else 'shadow_codex'
                link = self.sources / ('selected-' + mode)
                link.symlink_to(self.sources / 'codex')
                options = dict(recall_mode=mode)
                options.update(reader_model='gpt-6.1-sol', reader_codex=link) if mode == 'async' else options.update(
                    shadow_model='gpt-5.6-sol', shadow_codex=link)
                prepared = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                    self.sources / 'mneme-mcp', 18765, program_root=self.sources, **options)
                self.assertEqual(prepared[field], str(link))
                self.assertNotIn(field + '_sha256', install.runtime_configs(prepared)[1])
                (self.sources / 'codex').write_text('# updated external executable\n')
                result = install.apply(prepared)
                self.assertEqual(json.loads((self.prefix / 'config/hooks.json').read_text())[field], str(link))
                install.uninstall(result['receipt'])

    def test_async_reader_pin_drift_and_plan_validation(self):
        plan = self.async_plan()
        altered = copy.deepcopy(plan)
        altered['reader_model'] = 'gpt-5.6-terra'
        altered['plan_sha256'] = install.plan_hash(altered)
        with self.assertRaisesRegex(ValueError, 'supported reader model'):
            install.apply(altered)
        plan['reader_codex'] = {'source': str(self.sources / 'codex'),
                                'sha256': install.digest((self.sources / 'codex').read_bytes())}
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        hook = install.runtime_configs(plan)[1]
        self.assertEqual(hook['reader_codex_sha256'], plan['reader_codex']['sha256'])
        (self.sources / 'codex').write_text('# changed fixture\n')
        with self.assertRaisesRegex(ValueError, 'reader Codex executable changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_revision17_retains_exact_session_end_outputs_and_uninstall(self):
        plan = self.async_plan(recording_mode='automatic')
        result = install.apply(plan)
        original = {'config.toml': None, 'hooks.json': None}
        current = install.config_outputs({**plan, "config_revision": 38, "python": sys.executable}, original)
        expected = json.loads(current['hooks.json'])
        end = expected['hooks']['SessionEnd']
        end[0]['hooks'][0]['timeout'] = 5
        command = end[0]['hooks'][0]['command']
        end.append({'hooks': [{'type': 'command', 'command': command + ' --reader-background',
                               'timeout': 5, 'async': True}]})
        plan['config_revision'] = 17
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        plan['files'] = plan['files'][:len(install.V19_DESTINATIONS)]
        plan['plan_sha256'] = install.plan_hash(plan)
        prior = install.config_outputs(plan, original)
        self.assertEqual(prior, {'config.toml': current['config.toml'],
                                 'hooks.json': install.json_bytes(expected)})
        for name, data in prior.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt.update(plan=plan, installed_configs=install._output_hashes(prior))
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')

    def test_automatic_recording_installs_complete_bundle_and_close_wakes(self):
        plan = self.async_plan(recording_mode='automatic')
        self.assertEqual(plan['recording_mode'], 'automatic')
        names = ('turn_observer.py', 'rollout_primitives.py',
                 'recording_contract.py', 'recording_jobs.py', 'routing_memory.py', 'routing_contract.py', 'librarian_policy.py', 'touchstone_contract.py', 'target_policy.py',
                 'misc_binding.py', 'misc_config.py', 'hook_launcher.py', 'tag_config.py',
                 'tag_context.py', 'stewardship.py', 'stewardship_contract.py', 'host_files.py', 'host_process.py', 'host_platform.py',
                 'store_registry.py', 'registry_config.py', 'registry_runtime.py', 'registry_reader.py', 'registry_recording.py', 'core_hook.py', 'guidance.py', 'touchstone_handoff.py',
                 'assessment.py', 'capture_source.py', 'claude_observer.py', 'claude_runtime.py', 'claude_config.py', 'claude_hooks.py', 'review_contract.py', 'stable_hooks.py', 'session_activity.py', 'background_state.py', 'background_policy.py', 'background_adopt.py', 'background_config.py')
        self.assertEqual([row['destination'] for row in plan['files'][-len(names):]],
                         ['lib/' + name for name in names])
        result = install.apply(plan)
        hook = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(hook['schema'], 'mneme.codex-hooks.config.v8')
        self.assertEqual(hook['recording_mode'], 'automatic')
        self.assertEqual(hook['memory_mode'], 'async')
        self.assertEqual(hook['project_root'], str(self.project))
        events = json.loads((self.project / '.codex/hooks.json').read_text())['hooks']
        for name in ('UserPromptSubmit', 'Stop'):
            self.assertEqual(len(events[name]), 2)
            front, back = [group['hooks'][0] for group in events[name]]
            self.assertNotIn('async', front)
            self.assertEqual(back, {'type': 'command',
                                   'command': front['command'] + ' --reader-background',
                                   'timeout': 5, 'async': True})
        for name in ('SessionStart', 'PostToolUse', 'Interrupt', 'SessionEnd'):
            self.assertEqual(len(events[name]), 1)
        for name in names:
            self.assertEqual((self.prefix / 'lib' / name).read_bytes(),
                             (self.sources / name).read_bytes())
        self.assertEqual(result['service'], 'not started')
        self.assertFalse((self.project / '.mneme').exists())
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')

    def test_recording_rejects_invalid_modes_and_non_async_combinations(self):
        for mode in (None, True, 1, [], {}, 'enabled'):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'recording mode'):
                install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                                recording_mode=mode)
        for recall in ('reminder', 'automatic', 'shadow'):
            with self.subTest(recall=recall), self.assertRaisesRegex(ValueError, 'requires --recall-mode async'):
                install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                                self.sources / 'mneme-mcp', 18765, program_root=self.sources,
                                recall_mode=recall, recording_mode='automatic')
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.project / '.codex').exists())

    def test_recording_plan_validation_before_apply(self):
        original = self.plan()
        for mode in (None, True, [], 'enabled', 'automatic'):
            altered = copy.deepcopy(original)
            altered['recording_mode'] = mode
            altered['plan_sha256'] = install.plan_hash(altered)
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'recording'):
                install.apply(altered)
        del original['recording_mode']
        original['plan_sha256'] = install.plan_hash(original)
        with self.assertRaisesRegex(ValueError, 'recording mode'):
            install.apply(original)
        self.assertFalse(self.prefix.exists())

    def test_recording_module_drift_refuses_before_install(self):
        plan = self.async_plan(recording_mode='automatic')
        (self.sources / 'recording_jobs.py').write_text('# changed fixture\n')
        with self.assertRaisesRegex(ValueError, 'installation source changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_revision9_retains_async_output_and_cannot_gain_recording(self):
        plan = self.async_plan(recording_mode='automatic')
        result = install.apply(plan)
        plan['config_revision'] = 9
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:len(install.V9_DESTINATIONS)]
        plan['plan_sha256'] = install.plan_hash(plan)
        with self.assertRaisesRegex(ValueError, 'old install plan cannot contain recording mode'):
            install.validate_plan(plan)
        plan.pop('recording_mode')
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        events = json.loads(output['hooks.json'])['hooks']
        self.assertEqual(len(events['UserPromptSubmit']), 2)
        self.assertEqual(len(events['Stop']), 1)
        self.assertEqual(len(events['SessionEnd']), 1)
        with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
            install.apply(plan)
        for name, data in output.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = plan
        receipt['installed_configs'] = install._output_hashes(output)
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')

    def test_revision10_receipt_uninstalls_without_routing_codec_or_new_plan(self):
        plan = self.async_plan(recording_mode='automatic')
        result = install.apply(plan)
        plan['config_revision'] = 10
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:len(install.V10_DESTINATIONS)]
        plan['plan_sha256'] = install.plan_hash(plan)
        install.validate_plan(plan)
        self.assertNotIn('lib/routing_memory.py', [item['destination'] for item in plan['files']])
        with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
            install.apply(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        for name, data in output.items():
            (self.project / '.codex' / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = plan
        receipt['installed_configs'] = install._output_hashes(output)
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')

    def test_revision9_pending_recovers_original_async_output(self):
        plan = self.async_plan()
        plan['config_revision'] = 9
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['files'] = plan['files'][:len(install.V9_DESTINATIONS)]
        plan.pop('recording_mode')
        plan['plan_sha256'] = install.plan_hash(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        for name, data in output.items():
            (config_dir / name).write_bytes(data)
        self.prefix.mkdir()
        pending = self.prefix / 'pending.json'
        pending.write_text(json.dumps(plan))
        self.assertEqual(install.recover(pending)['status'], 'aborted')
        self.assertFalse((config_dir / 'hooks.json').exists())

    def test_revision11_outputs_keep_exact_pre_save_authorization(self):
        plan = self.async_plan(recording_mode='automatic')
        before = {'config.toml': b'# existing config\n', 'hooks.json': None}
        current = install.config_outputs({**plan, 'config_revision':17, 'python': sys.executable}, before)
        old = copy.deepcopy(plan)
        old['config_revision'] = 11
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        self.historic(old)
        old['plan_sha256'] = install.plan_hash(old)
        output = install.config_outputs(old, before)
        expected = current['config.toml'].replace(
            ('enabled_tools = ' + json.dumps(install.TOOLS)).encode(),
            ('enabled_tools = ' + json.dumps(install.EPISODE_TOOLS)).encode()).replace(
            f'[mcp_servers.{install.SERVER}.tools.save]\napproval_mode = "approve"\n'.encode(), b'').replace(
            f'[mcp_servers.{install.SERVER}.tools.concern]\napproval_mode = "approve"\n'.encode(), b'')
        self.assertEqual(output, {**current, 'config.toml': expected})
        server = tomllib.loads(output['config.toml'].decode())['mcp_servers'][install.SERVER]
        self.assertEqual(server['enabled_tools'], install.EPISODE_TOOLS)
        self.assertEqual(set(server['tools']), set(install.EPISODE_TOOLS))
        self.assertNotIn('save', server['tools'])
        with self.assertRaisesRegex(ValueError, 'old install plan'):
            install.apply(old)

    def test_revision12_keeps_exact_pre_concern_authorization(self):
        plan = self.async_plan(recording_mode='automatic')
        before = {'config.toml': b'# existing config\n', 'hooks.json': None}
        current = install.config_outputs({**plan, 'config_revision':17, 'python': sys.executable}, before)
        old = copy.deepcopy(plan)
        old['config_revision'] = 12
        if old["config_revision"] < 40: old["python"] = sys.executable
        old.pop("tag_stewardship", None)
        old.pop("tag_guide_id", None)
        self.historic(old)
        old['plan_sha256'] = install.plan_hash(old)
        output = install.config_outputs(old, before)
        expected = current['config.toml'].replace(
            ('enabled_tools = ' + json.dumps(install.TOOLS)).encode(),
            ('enabled_tools = ' + json.dumps(install.SAVE_TOOLS)).encode()).replace(
            f'[mcp_servers.{install.SERVER}.tools.concern]\napproval_mode = "approve"\n'.encode(), b'')
        self.assertEqual(output, {**current, 'config.toml': expected})
        server = tomllib.loads(output['config.toml'].decode())['mcp_servers'][install.SERVER]
        self.assertEqual(server['enabled_tools'], install.SAVE_TOOLS)
        self.assertEqual(set(server['tools']), set(install.SAVE_TOOLS))
        self.assertNotIn('concern', server['tools'])
        fresh = tomllib.loads(current['config.toml'].decode())['mcp_servers'][install.SERVER]
        self.assertIn('concern', fresh['enabled_tools'])
        self.assertEqual(fresh['tools']['concern']['approval_mode'], 'approve')

    def test_revision11_receipt_uninstalls_original_bytes_without_save(self):
        plan = self.async_plan(recording_mode='automatic')
        result = install.apply(plan)
        plan['config_revision'] = 11
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['plan_sha256'] = install.plan_hash(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        config_dir = self.project / '.codex'
        for name, data in output.items():
            (config_dir / name).write_bytes(data)
        path = Path(result['receipt'])
        receipt = json.loads(path.read_text())
        receipt['plan'] = plan
        receipt['installed_configs'] = install._output_hashes(output)
        path.write_text(json.dumps(receipt))
        self.assertEqual(install.config_outputs(receipt['plan'], {'config.toml': None, 'hooks.json': None}), output)
        self.assertEqual(install.uninstall(path)['status'], 'configuration removed')

    def test_revision11_pending_recovers_original_bytes_without_save(self):
        plan = self.async_plan(recording_mode='automatic')
        plan['config_revision'] = 11
        if plan["config_revision"] < 40: plan["python"] = sys.executable
        plan.pop("tag_stewardship", None)
        plan.pop("tag_guide_id", None)
        self.historic(plan)
        plan['plan_sha256'] = install.plan_hash(plan)
        output = install.config_outputs(plan, {'config.toml': None, 'hooks.json': None})
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        for name, data in output.items():
            (config_dir / name).write_bytes(data)
        self.prefix.mkdir()
        pending = self.prefix / 'pending.json'
        pending.write_text(json.dumps(plan))
        self.assertNotIn(b'.tools.save]', output['config.toml'])
        self.assertEqual(install.recover(pending)['status'], 'aborted')
        self.assertFalse((config_dir / 'config.toml').exists())
        self.assertFalse((config_dir / 'hooks.json').exists())

    def test_apply_preserves_other_hooks_and_config_uninstall_restores_exactly(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        original = (b'# existing comment\nmodel = "unchanged"\n'
                    b'approval_policy = "on-request"\nsandbox_mode = "workspace-write"\n'
                    b'[mcp_servers.other]\ncommand = "untouched"\n')
        old_hooks = b'{"description":"existing","hooks":{"Stop":[{"hooks":[{"type":"command","command":"echo keep"}]}]}}'
        (config_dir / 'config.toml').write_bytes(original)
        (config_dir / 'hooks.json').write_bytes(old_hooks)
        result = install.apply(self.plan())
        settings = tomllib.loads((config_dir / 'config.toml').read_text())
        self.assertEqual(settings['model'], 'unchanged')
        self.assertEqual(settings['approval_policy'], 'on-request')
        self.assertEqual(settings['sandbox_mode'], 'workspace-write')
        self.assertEqual(settings['mcp_servers']['other'], {'command': 'untouched'})
        server = settings['mcp_servers']['mneme_project']
        self.assertEqual(server['enabled_tools'], install.TOOLS)
        self.assertIn('episode', server['enabled_tools'])
        self.assertIn('save', server['enabled_tools'])
        expected_argv = install.python_hook_argv('python3', [str(self.prefix / 'lib/launcher.py'),
                                          '--service-config', str(self.prefix / 'config/service.json')])
        self.assertEqual([server['command'], *server['args']], expected_argv)
        self.assertEqual(server['startup_timeout_sec'], 30)
        self.assertNotIn('url', server)
        self.assertEqual(set(server['tools']), set(install.TOOLS))
        self.assertEqual(server['tools'], {name: {'approval_mode': 'approve'} for name in install.TOOLS})
        self.assertEqual(set(server), {'command', 'args', 'startup_timeout_sec', 'enabled_tools', 'tools'})
        hooks = json.loads((config_dir / 'hooks.json').read_text())
        self.assertEqual(len(hooks['hooks']['Stop']), 2)
        self.assertIn(str(self.prefix), hooks['hooks']['Stop'][1]['hooks'][0]['command'])
        for event in ('SessionStart', 'UserPromptSubmit'):
            self.assertEqual(hooks['hooks'][event][-1]['hooks'][0]['additionalContextLimit'], 1600)
        for event in ('SessionStart', 'UserPromptSubmit', 'Stop'):
            self.assertEqual(hooks['hooks'][event][-1]['hooks'][0]['timeout'], 5)
        self.assertNotIn('additionalContextLimit', hooks['hooks']['Stop'][-1]['hooks'][0])
        self.assertEqual(result['service'], 'not started')
        hook_config = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(hook_config, {
            'schema': 'mneme.codex-hooks.config.v2',
            'project_root': str(self.project),
            'state_dir': str(self.project / '.mneme/codex-hook-state'),
            'service_config': str(self.prefix / 'config/service.json'),
            'recall_mode': 'reminder',
        })
        self.assertFalse((self.prefix / 'hook-state').exists())
        self.assertEqual(len(json.loads((self.prefix / 'receipt.json').read_text())['plan']['files']), len(install.DESTINATIONS))
        self.assertTrue((self.prefix / 'lib/launcher.py').exists())
        self.assertTrue((self.prefix / 'lib/hook_recall.py').exists())
        self.assertEqual((self.prefix / 'lib/shadow.py').read_bytes(), (self.sources / 'shadow.py').read_bytes())
        self.assertFalse((self.project / '.mneme').exists())
        install.uninstall(result['receipt'])
        self.assertEqual((config_dir / 'config.toml').read_bytes(), original)
        self.assertEqual((config_dir / 'hooks.json').read_bytes(), old_hooks)
        self.assertTrue(self.prefix.exists())

    def _prior_receipt(self, revision):
        original = self.plan()
        result = install.apply(original)
        config_dir = self.project / '.codex'
        originals = {'config.toml': None, 'hooks.json': None}
        old_plan = copy.deepcopy(original)
        old_plan['files'] = old_plan['files'][:6]
        old_plan.pop('shadow_model')
        old_plan.pop('shadow_codex')
        old_plan.pop('reader_model')
        old_plan.pop('reader_codex')
        old_plan.pop('recording_mode')
        old_plan.pop('recall_mode')
        if revision == 1:
            old_plan.pop('config_revision')
            old_plan['python'] = sys.executable
            self.historic(old_plan)
        else:
            old_plan['config_revision'] = revision
            if old_plan["config_revision"] < 40: old_plan["python"] = sys.executable
            old_plan.pop("tag_stewardship", None)
            old_plan.pop("tag_guide_id", None)
            self.historic(old_plan)
        old_plan['plan_sha256'] = install.plan_hash(old_plan)
        legacy = install.config_outputs(old_plan, originals)
        for name, data in legacy.items():
            (config_dir / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = old_plan
        receipt['installed_configs'] = install._output_hashes(legacy)
        receipt_path.write_text(json.dumps(receipt))
        return receipt_path, config_dir

    def test_prior_v3_receipt_can_uninstall_stdio_without_prompt_recall(self):
        original = self.plan()
        result = install.apply(original)
        old_plan = copy.deepcopy(original)
        old_plan['config_revision'] = 3
        if old_plan["config_revision"] < 40: old_plan["python"] = sys.executable
        old_plan.pop("tag_stewardship", None)
        old_plan.pop("tag_guide_id", None)
        self.historic(old_plan)
        old_plan.pop('recall_mode')
        old_plan['files'] = old_plan['files'][:7]
        old_plan.pop('shadow_model')
        old_plan.pop('shadow_codex')
        old_plan.pop('reader_model')
        old_plan.pop('reader_codex')
        old_plan.pop('recording_mode')
        old_plan['plan_sha256'] = install.plan_hash(old_plan)
        originals = {'config.toml': None, 'hooks.json': None}
        old_output = install.config_outputs(old_plan, originals)
        config_dir = self.project / '.codex'
        for name, data in old_output.items():
            (config_dir / name).write_bytes(data)
        receipt_path = Path(result['receipt'])
        receipt = json.loads(receipt_path.read_text())
        receipt['plan'] = old_plan
        receipt['installed_configs'] = install._output_hashes(old_output)
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')
        self.assertFalse((config_dir / 'config.toml').exists())
        self.assertFalse((config_dir / 'hooks.json').exists())

    def test_prior_v1_receipt_can_uninstall_without_new_approvals(self):
        receipt_path, config_dir = self._prior_receipt(1)
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')
        self.assertFalse((config_dir / 'config.toml').exists())
        self.assertFalse((config_dir / 'hooks.json').exists())

    def test_prior_v2_receipt_can_uninstall_http_approval_config(self):
        receipt_path, config_dir = self._prior_receipt(2)
        server = tomllib.loads((config_dir / 'config.toml').read_text())['mcp_servers']['mneme_project']
        self.assertEqual(server['url'], 'http://127.0.0.1:18765/')
        self.assertEqual(set(server['tools']), set(install.LEGACY_TOOLS))
        self.assertEqual(install.uninstall(receipt_path)['status'], 'configuration removed')
        self.assertFalse((config_dir / 'config.toml').exists())

    def test_prior_v2_pending_can_abort_its_http_output(self):
        plan = self.plan()
        result = install.apply(plan)
        old_plan = copy.deepcopy(plan)
        old_plan['config_revision'] = 2
        if old_plan["config_revision"] < 40: old_plan["python"] = sys.executable
        old_plan.pop("tag_stewardship", None)
        old_plan.pop("tag_guide_id", None)
        self.historic(old_plan)
        old_plan['files'] = old_plan['files'][:6]
        old_plan.pop('shadow_model')
        old_plan.pop('shadow_codex')
        old_plan.pop('reader_model')
        old_plan.pop('reader_codex')
        old_plan.pop('recording_mode')
        old_plan.pop('recall_mode')
        old_plan['plan_sha256'] = install.plan_hash(old_plan)
        originals = {'config.toml': None, 'hooks.json': None}
        old_output = install.config_outputs(old_plan, originals)
        for name, data in old_output.items():
            (self.project / '.codex' / name).write_bytes(data)
        Path(result['receipt']).unlink()
        pending = self.prefix / 'pending.json'
        pending.write_text(json.dumps(old_plan))
        self.assertEqual(install.recover(pending)['status'], 'aborted')
        self.assertFalse((self.project / '.codex/config.toml').exists())
        self.assertFalse((self.project / '.codex/hooks.json').exists())

    def test_prior_v3_pending_can_abort_its_stdio_output(self):
        plan = self.plan()
        result = install.apply(plan)
        old_plan = copy.deepcopy(plan)
        old_plan['config_revision'] = 3
        if old_plan["config_revision"] < 40: old_plan["python"] = sys.executable
        old_plan.pop("tag_stewardship", None)
        old_plan.pop("tag_guide_id", None)
        self.historic(old_plan)
        old_plan['files'] = old_plan['files'][:7]
        old_plan.pop('shadow_model')
        old_plan.pop('shadow_codex')
        old_plan.pop('reader_model')
        old_plan.pop('reader_codex')
        old_plan.pop('recording_mode')
        old_plan.pop('recall_mode')
        old_plan['plan_sha256'] = install.plan_hash(old_plan)
        old_output = install.config_outputs(old_plan, {'config.toml': None, 'hooks.json': None})
        for name, data in old_output.items():
            (self.project / '.codex' / name).write_bytes(data)
        Path(result['receipt']).unlink()
        pending = self.prefix / 'pending.json'
        pending.write_text(json.dumps(old_plan))
        self.assertEqual(install.recover(pending)['status'], 'aborted')
        self.assertFalse((self.project / '.codex/config.toml').exists())
        self.assertFalse((self.project / '.codex/hooks.json').exists())

    def test_old_prepared_plans_cannot_silently_change_transport(self):
        for revision in (1, 2, 3):
            with self.subTest(revision=revision):
                plan = self.plan()
                if revision == 1:
                    plan.pop('config_revision')
                    plan['python'] = sys.executable
                else:
                    plan['config_revision'] = revision
                    if plan["config_revision"] < 40: plan["python"] = sys.executable
                    plan.pop("tag_stewardship", None)
                    plan.pop("tag_guide_id", None)
                    self.historic(plan)
                plan['files'] = plan['files'][:7]
                plan.pop('shadow_model')
                plan.pop('shadow_codex')
                plan.pop('reader_model')
                plan.pop('reader_codex')
                plan.pop('recording_mode')
                plan.pop('recall_mode')
                if revision < 3:
                    plan['files'].pop()
                plan['plan_sha256'] = install.plan_hash(plan)
                with self.assertRaisesRegex(ValueError, 'prepare a new plan'):
                    install.apply(plan)
                plan['recall_mode'] = 'automatic'
                plan['plan_sha256'] = install.plan_hash(plan)
                with self.assertRaisesRegex(ValueError, 'old install plan cannot contain recall mode'):
                    install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_changed_config_or_artifact_refuses_before_apply(self):
        plan = self.plan()
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        (config_dir / 'config.toml').write_text('model = "new edit"\n')
        with self.assertRaisesRegex(ValueError, 'changed since prepare'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())
        (config_dir / 'config.toml').unlink()
        (self.sources / 'mnemed').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_changed_launcher_refuses_before_install(self):
        plan = self.plan()
        (self.sources / 'launcher.py').write_text('changed launcher fixture\n')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_changed_recall_helper_refuses_before_install(self):
        plan = self.plan()
        (self.sources / 'hook_recall.py').write_text('changed helper fixture\n')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_recall_mode_is_explicit_and_bound_to_reviewed_plan(self):
        with self.assertRaisesRegex(ValueError, 'recall mode'):
            install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                            self.sources / 'mneme-mcp', 18765, recall_mode=None,
                            program_root=self.sources)
        with self.assertRaisesRegex(ValueError, 'recall mode'):
            install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                            self.sources / 'mneme-mcp', 18765, recall_mode='all',
                            program_root=self.sources)
        plan = install.prepare(self.project, self.prefix, self.sources / 'mnemed',
                               self.sources / 'mneme-mcp', 18765, recall_mode='automatic',
                               program_root=self.sources)
        self.assertEqual(plan['recall_mode'], 'automatic')
        changed = copy.deepcopy(plan)
        changed['recall_mode'] = 'reminder'
        with self.assertRaisesRegex(ValueError, 'plan changed'):
            install.apply(changed)
        changed['plan_sha256'] = install.plan_hash(changed)
        changed['recall_mode'] = 1
        changed['plan_sha256'] = install.plan_hash(changed)
        with self.assertRaisesRegex(ValueError, 'planned recall mode'):
            install.apply(changed)
        result = install.apply(plan)
        hook = json.loads((self.prefix / 'config/hooks.json').read_text())
        self.assertEqual(hook['recall_mode'], 'automatic')
        install.uninstall(result['receipt'])

    def test_uninstall_preserves_subsequent_edits(self):
        result = install.apply(self.plan())
        config = self.project / '.codex/config.toml'
        config.write_text(config.read_text() + '\n# user edit\n')
        with self.assertRaisesRegex(ValueError, 'changed since install'):
            install.uninstall(result['receipt'])
        self.assertIn('user edit', config.read_text())
        self.assertTrue((self.project / '.codex/hooks.json').exists())

    def test_second_config_failure_restores_first_and_keeps_recovery_record(self):
        plan = self.plan()
        original_write = install.private_write
        def fail(path, data):
            if path == self.project / '.codex/hooks.json':
                raise OSError('fixture disk failure')
            original_write(path, data)
        with patch('install.private_write', side_effect=fail):
            with self.assertRaisesRegex(OSError, 'fixture disk failure'):
                install.apply(plan)
        self.assertFalse((self.project / '.codex/config.toml').exists())
        self.assertTrue((self.prefix / 'pending.json').exists())
        self.assertFalse((self.prefix / 'receipt.json').exists())
        self.assertEqual(install.recover(self.prefix / 'pending.json')['status'], 'aborted')
        self.assertFalse((self.prefix / 'pending.json').exists())

    def test_post_replace_failure_is_rolled_back_and_pending_can_be_aborted(self):
        plan = self.plan()
        original_write = install.private_write
        failed = False
        def fail_after_replace(path, data):
            nonlocal failed
            original_write(path, data)
            if path == self.project / '.codex/config.toml' and not failed:
                failed = True
                raise OSError('fixture directory fsync failure')
        with patch('install.private_write', side_effect=fail_after_replace):
            with self.assertRaisesRegex(OSError, 'directory fsync'):
                install.apply(plan)
        self.assertFalse((self.project / '.codex/config.toml').exists())
        self.assertFalse((self.project / '.codex/hooks.json').exists())
        self.assertTrue((self.prefix / 'pending.json').exists())
        self.assertEqual(install.recover(self.prefix / 'pending.json')['status'], 'aborted')

    def test_receipt_post_replace_failure_rolls_back_all_config(self):
        plan = self.plan()
        original_write = install.private_write
        def fail_after_receipt_replace(path, data):
            original_write(path, data)
            if path == self.prefix / 'receipt.json':
                raise OSError('fixture receipt directory fsync failure')
        with patch('install.private_write', side_effect=fail_after_receipt_replace):
            with self.assertRaisesRegex(OSError, 'receipt directory fsync'):
                install.apply(plan)
        self.assertFalse((self.project / '.codex/config.toml').exists())
        self.assertFalse((self.project / '.codex/hooks.json').exists())
        self.assertFalse((self.prefix / 'receipt.json').exists())
        self.assertEqual(install.recover(self.prefix / 'pending.json')['status'], 'aborted')

    def test_recover_finalizes_committed_receipt_with_leftover_pending(self):
        plan = self.plan()
        original_unlink = Path.unlink
        def fail_pending_unlink(path, *args, **kwargs):
            if path == self.prefix / 'pending.json':
                raise OSError('fixture pending cleanup failure')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_pending_unlink):
            result = install.apply(plan)
        self.assertEqual(result['status'], 'configured')
        self.assertEqual(result['pending_recovery'], str(self.prefix / 'pending.json'))
        self.assertTrue((self.prefix / 'pending.json').exists())
        self.assertEqual(install.recover(self.prefix / 'pending.json')['status'], 'configured')
        self.assertFalse((self.prefix / 'pending.json').exists())

    def test_recover_resumes_partial_rollback_after_receipt_replacement(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        old_config = b'model = "retained"\n'
        old_hooks = b'{"hooks":{}}'
        (config_dir / 'config.toml').write_bytes(old_config)
        (config_dir / 'hooks.json').write_bytes(old_hooks)
        plan = self.plan()
        original_write = install.private_write
        def fail_receipt_then_rollback(path, data):
            if path == config_dir / 'hooks.json' and data == old_hooks:
                raise OSError('fixture rollback interrupted')
            original_write(path, data)
            if path == self.prefix / 'receipt.json':
                raise OSError('fixture receipt fsync failure')
        with patch('install.private_write', side_effect=fail_receipt_then_rollback):
            with self.assertRaisesRegex(OSError, 'rollback interrupted'):
                install.apply(plan)
        self.assertEqual((config_dir / 'config.toml').read_bytes(), old_config)
        self.assertNotEqual((config_dir / 'hooks.json').read_bytes(), old_hooks)
        self.assertTrue((self.prefix / 'receipt.json').exists())
        self.assertEqual(install.recover(self.prefix / 'pending.json')['status'], 'aborted')
        self.assertEqual((config_dir / 'hooks.json').read_bytes(), old_hooks)
        self.assertFalse((self.prefix / 'receipt.json').exists())

    def test_uninstall_can_retry_after_second_restore_fails(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        (config_dir / 'config.toml').write_text('model = "retained"\n')
        (config_dir / 'hooks.json').write_text('{"hooks":{}}')
        result = install.apply(self.plan())
        original_write = install.private_write
        def fail_second(path, data):
            if path == config_dir / 'hooks.json':
                raise OSError('fixture second restore failure')
            original_write(path, data)
        with patch('install.private_write', side_effect=fail_second):
            with self.assertRaisesRegex(OSError, 'second restore'):
                install.uninstall(result['receipt'])
        self.assertEqual((config_dir / 'config.toml').read_text(), 'model = "retained"\n')
        self.assertNotEqual((config_dir / 'hooks.json').read_text(), '{"hooks":{}}')
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')
        self.assertEqual((config_dir / 'hooks.json').read_text(), '{"hooks":{}}')

    def test_uninstall_retry_after_second_post_replace_failure(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        (config_dir / 'config.toml').write_text('model = "retained"\n')
        (config_dir / 'hooks.json').write_text('{"hooks":{}}')
        result = install.apply(self.plan())
        original_write = install.private_write
        def fail_after_replace(path, data):
            original_write(path, data)
            if path == config_dir / 'hooks.json':
                raise OSError('fixture restore fsync failure')
        with patch('install.private_write', side_effect=fail_after_replace):
            with self.assertRaisesRegex(OSError, 'restore fsync'):
                install.uninstall(result['receipt'])
        self.assertEqual(install.uninstall(result['receipt'])['status'], 'configuration removed')

    def test_plan_change_or_inconsistent_derived_fields_are_rejected(self):
        original = self.plan()
        for field, value in [('url', 'http://127.0.0.1:18888/'),
                             ('project_db', str(self.base / 'wrong.db')),
                             ('python', '/usr/bin/false')]:
            with self.subTest(field=field):
                plan = copy.deepcopy(original)
                plan[field] = value
                with self.assertRaisesRegex(ValueError, 'plan changed'):
                    install.apply(plan)
        plan = copy.deepcopy(original)
        plan['url'] = 'http://127.0.0.1:18888/'
        plan['plan_sha256'] = install.plan_hash(plan)
        with self.assertRaisesRegex(ValueError, 'URL'):
            install.apply(plan)
        plan = copy.deepcopy(original)
        plan['files'].pop()
        plan['plan_sha256'] = install.plan_hash(plan)
        with self.assertRaisesRegex(ValueError, 'files are incomplete'):
            install.apply(plan)
        self.assertFalse(self.prefix.exists())

    def test_existing_registration_or_symlink_is_not_overwritten(self):
        config_dir = self.project / '.codex'
        config_dir.mkdir()
        (config_dir / 'config.toml').write_text('[mcp_servers.mneme_project]\nurl="existing"\n')
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.plan()
        (config_dir / 'config.toml').unlink()
        (config_dir / 'config.toml').symlink_to(self.sources / 'mnemed')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.plan()


if __name__ == '__main__':
    unittest.main()
