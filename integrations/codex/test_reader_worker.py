"""Local-state and fake-runtime tests; no Codex, Mneme service or provider."""
from __future__ import annotations

import json
import hashlib
import secrets
import sqlite3
from contextlib import closing
import host_files
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
import reader_worker as reader
from reader_test_support import PublicationHandoff

CARD_A = {"id": "01K123456789ABCDEFGHJKMNPQ", "summary": "A surprising link",
          "status": "active", "source": "test", "fingerprint": "a"}
CARD_B = {"id": "01K123456789ABCDEFGHJKMNPR", "summary": "A contradiction",
          "status": "active", "source": "test", "fingerprint": "b"}
PROJECT_DB = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def seed_accounting(data, mutate):
    """Test-only fixture writer. Production intentionally ignores JSON spend edits.

    Legacy tests describe a near-limit/paid state by mutating the familiar view;
    materialize that fixture in the canonical DB, not a writable JSON mirror.
    """
    ledger = data["_store"]
    fields = reader.background_state.FIELDS
    before = {key: data.get(key) for key in (*fields, "reservation")}
    mutate(data)
    changes = {key: data.get(key) for key in fields if data.get(key) != before[key]}
    reservation_changed = data.get("reservation") != before["reservation"]
    if not changes and not reservation_changed:
        return
    active = data.get("active") or {}
    kind = "turn_end" if active.get("closed") else "user_message"
    packet, _ = ledger.bind(kind, active.get("turn", "fixture"),
                           active.get("request", hashlib.sha256(b"fixture").hexdigest()))
    if changes:
        aggregate, routing = ledger._totals()
        aggregate.update(changes)
        ledger._save_totals(aggregate, routing)
        usage = ledger.usage(packet)
        usage.update(changes)
        ledger.db.execute("UPDATE events SET usage=? WHERE id=?", (json.dumps(usage), packet))
    if reservation_changed:
        ledger.db.execute("DELETE FROM calls WHERE status='reserved'")
        payload = data.get("reservation")
        if payload is not None:
            call_id = ("recording:" + payload["recording"] if "recording" in payload
                       else "fixture:" + secrets.token_hex(16))
            stage = "routing" if "routing" in payload else "recording" if "recording" in payload else "selector"
            ledger.db.execute("INSERT INTO calls(id,event,stage,payload_version,payload,status) VALUES (?,?,?,?,?,'reserved')",
                              (call_id, packet, stage, 1, json.dumps(payload)))
    ledger.dirty = True


def reserve_recording(config, session, key, packet=None):
    """Exercise the shared claim protocol without retaining the removed callback API."""
    def reserve(data):
        store = data["_store"]
        event = (store.bind("turn_end", packet["turn"], packet["request"], publish_end=False)[0]
                 if packet is not None else store.latest_end())
        claimed = store.reserve(event, "recording:" + key, {"recording": key}, stage="recording")
        return claimed, claimed
    ok, claimed = reader._state(config, session, reserve, create=False)
    return bool(ok and claimed)


class FakeRuntime:
    instances = []
    result = {"selected_ids": [CARD_A["id"]], "reason": "selected",
              "usage": {"input_tokens": 10, "output_tokens": 2},
              "elapsed_ms": 4, "provider_attempt": True}

    def __init__(self, config, scratch_dir):
        self.calls = []
        self.closed = False
        self.instances.append(self)

    def select(self, dialogue, cards):
        self.calls.append((dialogue, cards))
        return dict(self.result)

    def close(self):
        self.closed = True


class WorkerIdleClock:
    """Advance the worker's idle timeout on sleeps, not on slow ledger I/O.

    Patch reader.time only; lock deadlines and thread waits keep their real clocks.
    """
    time = staticmethod(time.time)

    def __init__(self):
        self.elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class ReaderStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = {"state_dir": self.root / "state", "service_config": self.root / "service.json",
                       "project_root": self.root, "reader_model": "gpt-6.1-sol", "librarian_effort": "medium"}
        self.config["service_config"].write_text(json.dumps({"mode": "connect",
            "url": "http://127.0.0.1:18766/", "database_name": "project",
            "database_path": str(self.root / ".mneme" / "codex-memory.db")}))
        FakeRuntime.instances.clear()
        FakeRuntime.result = {"selected_ids": [CARD_A["id"]], "reason": "selected",
                              "usage": {"input_tokens": 10, "output_tokens": 2},
                              "elapsed_ms": 4, "provider_attempt": True}

    def load_config(self, **changes):
        from hooks import _config
        value = {key: str(self.config[key]) for key in ('project_root', 'state_dir', 'service_config')}
        value.update(schema='mneme.codex-hooks.config.v8', memory_mode='async',
                     recording_mode=self.config.get('recording_mode', 'off'),
                     reader_model=self.config['reader_model'], librarian_effort=self.config['librarian_effort'],
                     reader_codex='codex')
        value.update(changes)
        path = self.root / 'hook.json'
        path.write_text(json.dumps(value))
        return _config(path)

    def test_stewardship_preserves_pending_priority_not_spend_quotas(self):
        reader.notice(self.config, self.event(), True)
        self.assertFalse(reader._stewardship_reserve(self.config, "s1", "stewardship:first"))
        reader.close_turn(self.config, "s1", "t1")
        self.assertTrue(reader._stewardship_reserve(self.config, "s1", "stewardship:second"))
        self.assertTrue(reader._recording_account(self.config, "s1", "stewardship:second",
            {"provider_attempt": True, "usage": None}))
        self.set_state(lambda data: data.update(attempts=10**9, input_tokens=10**12, output_tokens=10**12))
        self.assertTrue(reader._stewardship_reserve(self.config, "s1", "stewardship:third"))
        self.assertTrue(self.state()["unknown_usage"])

    def test_stewardship_snapshot_is_fenced_by_reset_and_trivial_prompt(self):
        reader.notice(self.config,self.event(),True)
        reader.close_turn(self.config,"s1","t1")
        expected=reader._stewardship_snapshot(self.config,"s1")
        self.assertIsNotNone(expected)
        self.assertTrue(reader._stewardship_idle(self.config,"s1",expected))
        reader.reset(self.config,"s1")
        self.assertFalse(reader._stewardship_idle(self.config,"s1",expected))
        self.assertFalse(reader._stewardship_reserve(self.config,"s1","old",expected))
        expected=reader._stewardship_snapshot(self.config,"s1")
        reader.notice(self.config,self.event(turn="t2",prompt="ok"),False)
        self.assertFalse(reader._stewardship_idle(self.config,"s1",expected))
        self.assertFalse(reader._stewardship_reserve(self.config,"s1","old",expected))

    def test_recording_off_dominates_retained_stewardship_flag(self):
        self.config.update(recording_mode="off",memory_mode="async",tag_stewardship=True)
        reader.notice(self.config,self.event(),True)
        reader.close_turn(self.config,"s1","t1")
        with patch("stewardship.step") as step:
            reader.serve(self.config,"s1",runtime_factory=FakeRuntime,idle_seconds=.01)
        step.assert_not_called()

    def event(self, turn="t1", prompt="Design a useful thing"):
        return {"session_id": "s1", "turn_id": turn, "prompt": prompt}

    def test_touchstone_successor_refuses_stale_state_without_resetting_usage(self):
        reader.notice(self.config, self.event(), True)
        path, _ = reader._paths(self.config, "s1")
        stale = self.state()
        stale.update(schema="mneme.codex-reader.state.v1", attempts=3, input_tokens=11,
                     output_tokens=2, reservation={"paid": "old identity"})
        path.write_text(json.dumps(stale))
        before = path.read_bytes()
        ok, _ = reader._state(self.config, "s1", lambda data: (data.update(attempts=0), True))
        self.assertFalse(ok)
        self.assertEqual(path.read_bytes(), before)

    def test_disappeared_reference_redelivers_owner_without_rewriting_content(self):
        from test_touchstone_librarian import card, DB
        original = card()
        original["touchstone"]["references"][0]["resolution"] = "matches_snapshot"
        missing = json.loads(json.dumps(original))
        missing["touchstone"]["references"][0]["resolution"] = "missing"
        for turn, candidate, outcome in (("t1", original, "emitted"),
                                         ("t2", original, "duplicate"),
                                         ("t3", missing, "emitted"),
                                         ("t4", missing, "duplicate")):
            with self.subTest(turn=turn):
                event = self.event(turn)
                reader.notice(self.config, event, True)
                self.set_state(lambda data: data.update(ready={**data["pending"],
                    "cards": [candidate], "db_id": DB, "fence": data["fence"]}))
                result = reader.consume(self.config, event)
                self.assertEqual(result["outcome"], outcome)
                if outcome == "emitted":
                    self.assertEqual(result["cards"][0]["fingerprint"], original["fingerprint"])
                    self.assertEqual(result["displayed"][0]["displayed_view"]["touchstone"], candidate["touchstone"])
        self.assertEqual(len(self.state()["emitted"]), 2)

    def state(self):
        data = reader.background_state.read_reader(self.config, "s1")
        self.assertIsNotNone(data)
        return data

    def set_state(self, mutate, config=None):
        ok, _ = reader._state(config or self.config, "s1", lambda data: (seed_accounting(data, mutate), True))
        self.assertTrue(ok)

    def test_semantic_rebind_discards_optional_views_but_preserves_source_and_call_identity(self):
        old = {**self.config}
        reader.notice(old, self.event(), True)
        pending = self.state()["pending"]
        self.set_state(lambda data: data.update(
            reservation=pending, inflight=pending, ready={**pending, "cards": [CARD_A], "fence": data["fence"]},
            prior="old task context", emitted=[[CARD_A["id"], CARD_A["fingerprint"]]],
            attempts=3, input_tokens=11, output_tokens=2, cached_input_tokens=5,
            reasoning_output_tokens=1), config=old)
        before = self.state()
        service = json.loads(self.config['service_config'].read_text())
        service['database_path'] += '.replacement-owner'
        self.config['service_config'].write_text(json.dumps(service))
        current = {**old}
        current.pop("_reader_config_pin", None)
        ok, _ = reader._state(current, "s1", lambda _data: (None, False))
        self.assertTrue(ok)
        after = self.state()
        for key in ("reservation", "inflight", "attempts", "input_tokens", "output_tokens",
                    "cached_input_tokens", "reasoning_output_tokens", "unknown_usage"):
            self.assertEqual(after[key], before[key], key)
        self.assertIsNone(after["ready"])
        self.assertEqual(after["active"], before["active"])
        self.assertEqual(after["pending"], before["pending"])
        self.assertEqual((after["prior"], after["emitted"]), ("", []))
        self.assertNotEqual(after["generation"], before["generation"])
        self.assertGreater(after["context_generation"], before["context_generation"])
        # The old object's captured pin cannot publish or reserve fresh work.
        self.assertFalse(reader._state(old, "s1", lambda data: (data.update(ready=before["ready"]), True))[0])
        self.assertFalse(reserve_recording(old, "s1", "obsolete-fresh-call"))
        self.assertEqual(self.state(), after)

    def test_config_formatting_and_executable_editions_preserve_session_control(self):
        from hooks import _config
        command = self.root / 'codex'
        command.write_text('first edition')
        self.config = self.load_config(reader_codex=str(command))
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(ready={**data['pending'], 'cards': [CARD_A],
            'fence': data['fence']}, future_optional={'edition': 'kept'}, attempts=123))
        before = self.state()
        hook = self.config['_config_path']
        hook.write_text(json.dumps(json.loads(hook.read_text()), indent=3, sort_keys=True) + '\n')
        service = self.config['service_config']
        service.write_text(json.dumps(json.loads(service.read_text()), indent=4) + '\n')
        command.write_text('replacement executable edition')
        current = _config(hook)
        self.assertEqual(current['_reader_config_pin'], self.config['_reader_config_pin'])
        self.assertEqual(reader._state(current, 's1', lambda data: (None, False)), (True, None))
        self.assertEqual(self.state(), before)
        self.assertEqual(reader.consume(current, self.event())['cards'], [CARD_A])

    def test_missing_optional_diagnostics_are_defaulted_without_losing_future_fields(self):
        reader.notice(self.config, self.event(), True)
        with reader.background_state.transaction(self.config, 's1') as store:
            data = store.load_reader()
            for field in ('counts', 'touched', 'runtime_settings'):
                data.pop(field, None)
            data['future_optional'] = {'revision': 7, 'contents': ['not ours to delete']}
            store.save_reader(data)
        self.assertTrue(reader._state(self.config, 's1', lambda data: (None, False))[0])
        data = self.state()
        self.assertEqual(data['pending']['turn'], 't1')
        self.assertEqual(data['future_optional'], {'revision': 7, 'contents': ['not ours to delete']})
        self.assertEqual(set(data['counts']), {'selected', 'ready', 'emitted', 'dropped', 'failed', 'abstained', 'capacity'})
        self.assertEqual(data['counts']['selected'], 0)
        self.assertEqual(data['attempts'], 0)

    def test_runtime_settings_rotate_context_not_semantic_identity_or_pending_history(self):
        self.config = self.load_config()
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(reservation=data['pending'], inflight=data['pending'],
            ready={**data['pending'], 'cards': [CARD_A], 'fence': data['fence'],
                   'activity_origin': reader._activity_origin(data, data['pending']), 'selection_digest': None},
            emitted=[[CARD_B['id'], CARD_B['fingerprint']]], attempts=500, unknown_usage=True))
        before = self.state()
        current = self.load_config(librarian_effort='high')
        self.assertEqual(current['_reader_config_pin'], self.config['_reader_config_pin'])
        self.assertIsNone(reader._config_current(self.config))
        self.assertTrue(reader._state(current, 's1', lambda data: (None, False))[0])
        after = self.state()
        self.assertNotEqual(after['generation'], before['generation'])
        self.assertEqual(after['context_generation'], before['context_generation'] + 1)
        self.assertNotEqual(after['runtime_settings'], before['runtime_settings'])
        for key in ('active', 'pending', 'inflight', 'reservation', 'ready', 'prior', 'emitted',
                    'attempts', 'unknown_usage', 'config_pin', 'fence', 'epoch'):
            self.assertEqual(after[key], before[key], key)

    def test_runtime_refresh_cannot_acquire_sibling_capture_or_maintenance_grants(self):
        for changes in ({'recording_mode': 'automatic'},
                        {'recording_mode': 'automatic', 'tag_stewardship': True}):
            with self.subTest(changes=changes):
                old = self.load_config(recording_mode='off')
                current = self.load_config(librarian_effort='high', **changes)
                self.assertEqual(current['_reader_config_pin'], old['_reader_config_pin'])
                self.assertIsNone(reader._refresh_runtime_config(old))

    def test_maintenance_policy_revocation_blocks_effects_without_blocking_recall(self):
        for changes in ({'tag_stewardship': False}, {'core_cleanup': False},
                        {'tag_guide_id': CARD_A['id']}, {'recording_mode': 'off'}):
            with self.subTest(changes=changes):
                self.config = self.load_config(recording_mode='automatic', tag_stewardship=True)
                self.config['state_dir'] = self.root / ('maintenance-' + next(iter(changes)))
                self.config = self.load_config(recording_mode='automatic', tag_stewardship=True)
                reader.notice(self.config, self.event(), False)
                reader.close_turn(self.config, 's1', 't1')
                expected = reader._stewardship_snapshot(self.config, 's1')
                self.assertIsNotNone(expected)
                hook = self.config['_config_path']
                value = json.loads(hook.read_text())
                value.update(changes)
                hook.write_text(json.dumps(value))
                self.assertIsNotNone(reader._config_current(self.config))
                self.assertFalse(reader._stewardship_idle(self.config, 's1', expected))
                self.assertFalse(reader._stewardship_reserve(self.config, 's1', 'revoked', expected))
                self.assertEqual(self.state()['attempts'], 0)

    def test_retained_ready_activity_keeps_producer_origin_after_settings_rotation(self):
        self.config = self.load_config()
        reader.notice(self.config, self.event(), True)
        before = self.state()
        self.set_state(lambda data: data.update(ready={**data['pending'], 'cards': [CARD_A],
                                                   'fence': data['fence']}))
        current = self.load_config(librarian_effort='high')
        with patch.object(reader, '_activity_emit') as emitted:
            result = reader.consume(current, self.event())
        self.assertEqual(result['cards'], [CARD_A])
        origin = emitted.call_args.args[4]['origin']
        self.assertEqual(origin, reader._activity_origin(before, before['pending']))
        self.assertNotEqual(origin['generation'], self.state()['generation'])

    def test_future_optional_control_above_old_cap_does_not_block_late_settlement(self):
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(reservation={'recording': 'future-payload'}, attempts=1))
        extra = {'unrecognized_edition_data': 'x' * 20_000}
        with reader.background_state.transaction(self.config, 's1') as store:
            data = store.load_reader()
            data['future_optional'] = extra
            store.save_reader(data)
        self.assertTrue(reader._recording_account(self.config, 's1', 'future-payload',
            {'provider_attempt': True, 'usage': {'input_tokens': 5, 'output_tokens': 2}}))
        self.assertTrue(reader._state(self.config, 's1', lambda data: (data.update(epoch=data['epoch'] + 1), True))[0])
        after = self.state()
        self.assertEqual(after['future_optional'], extra)
        self.assertEqual(after['epoch'], 2)
        self.assertEqual((after['attempts'], after['input_tokens'], after['output_tokens']), (1, 5, 2))
        self.assertIsNone(after['reservation'])

    def test_settings_reload_hands_off_pending_once_to_fresh_runtime(self):
        self.config = self.load_config()
        old = self.config
        reader.notice(old, self.event(), True)
        self.set_state(lambda data: data.update(worker_pid=os.getpid()))
        owner = self
        calls, constructed, handoffs = [], [], []
        class ReloadingRuntime(FakeRuntime):
            def __init__(self, config, scratch):
                super().__init__(config, scratch)
                self.effort = config['librarian_effort']
                constructed.append(self.effort)
            def select(self, dialogue, cards):
                calls.append(self.effort)
                if len(calls) == 1:
                    current = owner.load_config(librarian_effort='high')
                    owner.assertEqual(current['_reader_config_pin'], old['_reader_config_pin'])
                    owner.assertEqual(reader.notice(current, owner.event('t2', 'Next task'), True)['outcome'], 'queued')
                return super().select(dialogue, cards)
        def handoff(config, event, **kwargs):
            handoffs.append((config['librarian_effort'], kwargs))
            owner.assertTrue(FakeRuntime.instances[0].closed)
            reader.serve(config, 's1', runtime_factory=ReloadingRuntime, idle_seconds=.05)
            return {'outcome': 'launched'}
        with patch('hook_recall.collect_reader', return_value={'outcome': 'ok', 'cards': [CARD_A]}), \
             patch.object(reader, 'background', side_effect=handoff):
            reader.serve(old, 's1', runtime_factory=ReloadingRuntime, idle_seconds=.2)
        self.assertEqual(calls, ['medium', 'high'])
        self.assertEqual(constructed, ['medium', 'high'])
        self.assertEqual(handoffs, [('high', {'pending_only': True})])
        state = self.state()
        self.assertEqual((state['attempts'], state['input_tokens']), (2, 20))
        self.assertIsNone(state['pending'])
        self.assertIsNone(state['reservation'])
        self.assertIsNone(state['worker_pid'])

    def test_stale_config_paid_result_settles_then_new_policy_resumes(self):
        for known in (True,False):
            with self.subTest(known=known):
                # A changed unpinned owner is semantic, unlike config whitespace.
                config_a = {**self.config}
                config_a.pop("_reader_config_pin",None)
                reader.notice(config_a,self.event("a"),True)
                holder = {}
                owner = self
                class OldRuntime(FakeRuntime):
                    def select(self,dialogue,cards):
                        service = json.loads(config_a['service_config'].read_text())
                        service['database_path'] += '.replacement-owner'
                        config_a['service_config'].write_text(json.dumps(service))
                        config_b = {**config_a, "librarian_effort": "high"}
                        config_b.pop("_reader_config_pin",None)
                        holder["b"] = config_b
                        owner.assertEqual(reader.notice(config_b,owner.event("b"),True)["outcome"],"queued")
                        return {**self.result,"usage":{"input_tokens":10,"output_tokens":2} if known else None}
                with patch("hook_recall.collect_reader",return_value={"outcome":"ok","cards":[CARD_A]}), \
                     patch("hook_recall.register_reader_concerns") as writes:
                    reader.serve(config_a,"s1",runtime_factory=OldRuntime,idle_seconds=.05)
                writes.assert_not_called()
                config_b = holder["b"]
                state = owner.state()
                owner.assertIsNone(state["reservation"])
                owner.assertIsNone(state["inflight"])
                owner.assertIsNone(state["ready"])
                owner.assertEqual(state["active"]["turn"],"b")
                owner.assertEqual(state["pending"]["turn"],"b")
                owner.assertFalse(reserve_recording(config_a,"s1","old-new-call"))
                with patch("hook_recall.collect_reader",return_value={"outcome":"ok","cards":[CARD_A]}) as native:
                    reader.serve(config_b,"s1",runtime_factory=FakeRuntime,idle_seconds=.05)
                state = owner.state()
                if known:
                    owner.assertTrue(native.called)
                    owner.assertFalse(state["unknown_usage"])
                    owner.assertEqual((state["attempts"],state["input_tokens"],state["output_tokens"]),(2,20,4))
                else:
                    self.assertTrue(native.called)
                    owner.assertTrue(state["unknown_usage"])
                    owner.assertEqual((state["attempts"], state["input_tokens"], state["output_tokens"]), (2,10,2))
                # Independent session ledger for the second subcase.
                self.config['state_dir'] = self.root / 'unknown-receipt-state'

    def test_notice_replay_and_trivial_invalidation(self):
        event = self.event()
        self.assertEqual(reader.notice(self.config, event, True)["outcome"], "queued")
        self.assertEqual(reader.notice(self.config, event, True)["outcome"], "replay")
        self.set_state(lambda data: data.update(ready={**data["pending"], "cards": [CARD_A], "fence": data["fence"]}))
        self.assertEqual(reader.notice(self.config, self.event("t2", "ok"), False)["outcome"], "skipped")
        self.assertIsNone(self.state()["ready"])
        self.assertEqual(reader.consume(self.config, {"session_id": "s1", "turn_id": "t1"})["cards"], [])
        self.assertLessEqual(len(self.state()["active"]["cue"].encode()),
                             reader.MAX_PROMPT + reader.MAX_FRAGMENT + 40)

    def test_once_only_emission_and_epoch(self):
        event = self.event()
        reader.notice(self.config, event, True)
        self.set_state(lambda data: data.update(ready={**data["pending"], "cards": [CARD_A, CARD_B], "fence": data["fence"]}))
        shown = reader.consume(self.config, event)
        self.assertEqual(shown["outcome"], "emitted")
        self.assertEqual([c["id"] for c in shown["cards"]], [CARD_A["id"], CARD_B["id"]])
        self.assertEqual(reader.consume(self.config, event)["outcome"], "empty")
        reader.notice(self.config, self.event("t2", "Another task"), True)
        self.set_state(lambda data: data.update(ready={**data["pending"], "cards": [CARD_A], "fence": data["fence"]}))
        self.assertEqual(reader.consume(self.config, self.event("t2"))["outcome"], "duplicate")
        reader.reset(self.config, "s1")
        self.assertEqual(self.state()["emitted"], [])
        self.assertIsNone(self.state()["ready"])

    def test_stop_reset_end_scrub_without_resetting_budget(self):
        event = self.event()
        reader.notice(self.config, event, True)
        self.set_state(lambda data: data.update(attempts=47, input_tokens=249999, output_tokens=19999))
        reader.close_turn(self.config, "s1", "t1")
        self.assertIsNone(self.state()["pending"])
        self.assertTrue(self.state()["active"]["closed"])
        reader.reset(self.config, "s1")
        self.assertEqual(self.state()["attempts"], 47)
        self.assertIsNone(self.state()["active"])
        reader.notice(self.config, self.event("t2"), True)
        reader.end_session(self.config, "s1")
        state = self.state()
        self.assertTrue(state["ended"])
        self.assertIsNone(state["active"])
        self.assertEqual(state["prior"], "")

    def test_busy_state_skips_instead_of_waiting(self):
        reader.notice(self.config, self.event(), True)
        _, lock = reader._paths(self.config, "s1")
        with lock.open("a+b") as stream:
            host_files.lock_file(stream)
            results = []
            thread = threading.Thread(target=lambda: results.append(reader.consume(self.config, self.event())))
            start = time.monotonic()
            thread.start(); thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(results[0]["outcome"], "busy")

    def test_busy_reset_and_trivial_notice_fence_old_ready(self):
        event = self.event()
        reader.notice(self.config, event, True)
        _, lock = reader._paths(self.config, "s1")
        for index, invalidate in enumerate((lambda: reader.reset(self.config, "s1"),
                                            lambda: reader.notice(self.config, self.event("t2", "ok"), False))):
            if index:
                reader.notice(self.config, event, True)
            previous_context = reader._context_token(self.config, "s1")
            self.set_state(lambda data: data.update(ready={**data["pending"],
                                                        "cards": [CARD_A], "fence": data["fence"]}))
            with lock.open("a+b") as stream:
                host_files.lock_file(stream)
                thread = threading.Thread(target=invalidate)
                thread.start(); thread.join(1)
                self.assertFalse(thread.is_alive())
            self.assertEqual(reader.consume(self.config, event)["cards"], [])
            if index == 0:
                self.assertNotEqual(reader._context_token(self.config, "s1"), previous_context)

    def test_late_stop_does_not_poison_newer_turn_when_state_free(self):
        reader.notice(self.config, self.event("t1"), True)
        reader.notice(self.config, self.event("t2", "new task"), True)
        self.set_state(lambda data: data.update(ready={**data["pending"],
                                                    "cards": [CARD_A], "fence": data["fence"]}))
        reader.close_turn(self.config, "s1", "t1")
        self.assertEqual(reader.consume(self.config, {"session_id": "s1", "turn_id": "t2"})["cards"], [CARD_A])
        self.assertEqual(self.state()["active"]["turn"], "t2")
        self.assertFalse(self.state()["active"]["closed"])

    def test_busy_late_stop_conservatively_drops_newer_ready(self):
        reader.notice(self.config, self.event("t1"), True)
        reader.notice(self.config, self.event("t2", "new task"), True)
        self.set_state(lambda data: data.update(ready={**data["pending"],
                                                    "cards": [CARD_A], "fence": data["fence"]}))
        _, lock = reader._paths(self.config, "s1")
        with lock.open("a+b") as stream:
            host_files.lock_file(stream)
            thread = threading.Thread(target=lambda: reader.close_turn(self.config, "s1", "t1"))
            thread.start(); thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(reader.consume(self.config, {"session_id": "s1", "turn_id": "t2"})["cards"], [])

    def test_busy_matching_stop_suppresses_old_ready(self):
        event = self.event("t1")
        reader.notice(self.config, event, True)
        self.set_state(lambda data: data.update(ready={**data["pending"],
                                                    "cards": [CARD_A], "fence": data["fence"]}))
        _, lock = reader._paths(self.config, "s1")
        with lock.open("a+b") as stream:
            host_files.lock_file(stream)
            thread = threading.Thread(target=lambda: reader.close_turn(self.config, "s1", "t1"))
            thread.start(); thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(reader.consume(self.config, event)["cards"], [])

    def test_busy_matching_then_busy_stale_stop_cannot_restore_ready(self):
        reader.notice(self.config, self.event("t1"), True)
        reader.notice(self.config, self.event("t2", "new task"), True)
        self.set_state(lambda data: data.update(ready={**data["pending"],
                                                    "cards": [CARD_A], "fence": data["fence"]}))
        _, lock = reader._paths(self.config, "s1")
        with lock.open("a+b") as stream:
            host_files.lock_file(stream)
            for turn in ("t2", "t1"):
                thread = threading.Thread(target=lambda value=turn: reader.close_turn(self.config, "s1", value))
                thread.start(); thread.join(1)
                self.assertFalse(thread.is_alive())
        self.assertEqual(reader.consume(self.config, {"session_id": "s1", "turn_id": "t2"})["cards"], [])

    def test_worker_selects_only_original_cards_and_accounts_usage(self):
        reader.notice(self.config, self.event(), True)
        native = {"outcome": "ok", "cards": [CARD_A, CARD_B], "observation": {"schema": 1},
                  "db_id": PROJECT_DB}
        with patch("hook_recall.collect_reader", return_value=native), PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=0.5))
            worker.start()
            try:
                handoff.wait()
                consumed = reader.consume(self.config, self.event())
                self.assertEqual(consumed["cards"], [CARD_A])
                self.assertEqual(consumed["db_id"], PROJECT_DB)
                self.assertNotIn("selection", consumed)
                self.assertNotIn("last_selection", consumed)
                self.assertEqual(self.state()["last_selection"]["selected_ids"], [CARD_A["id"]])
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.state()["attempts"], 1)
        self.assertEqual(self.state()["input_tokens"], 10)
        self.assertEqual(self.state()["output_tokens"], 2)
        self.assertIsNone(self.state()["cached_input_tokens"])
        self.assertIsNone(self.state()["reasoning_output_tokens"])
        self.assertTrue(FakeRuntime.instances[0].closed)
        self.assertNotIn("db_id", FakeRuntime.instances[0].calls[0][1][0])

    def test_ready_capacity_drops_learning_before_recall_and_recall_before_accounting(self):
        from test_routing_memory import binding
        reader.notice(self.config, self.event(), True)
        base = {key: value for key, value in self.state().items()
                if key not in reader.background_state.DERIVED_READER_FIELDS}
        ready = {**base['pending'], 'cards': [{**CARD_A, 'routing_binding': binding()}],
                 'db_id': PROJECT_DB, 'fence': base['fence']}
        trial = {**base, 'ready': ready}
        size = len(json.dumps(trial, ensure_ascii=False, separators=(',', ':')).encode())
        base_size = len(json.dumps(base, ensure_ascii=False, separators=(',', ':')).encode())
        for allowance, keep_card in ((size - 100, True), (base_size + 50, False)):
            self.set_state(lambda data: data.update(ready=None))
            with self.subTest(keep_card=keep_card), patch.object(reader, 'MAX_STATE', allowance):
                self.set_state(lambda data: data.update(ready={**ready, 'cards': list(ready['cards'])},
                                                        input_tokens=13, output_tokens=3))
                state = self.state()
                self.assertEqual((state['input_tokens'], state['output_tokens']), (13, 3))
                if keep_card:
                    self.assertEqual(state['ready']['cards'], [CARD_A])
                    self.assertEqual(state['ready']['db_id'], PROJECT_DB)
                else:
                    self.assertIsNone(state['ready'])
                    self.assertEqual(state['counts']['dropped'], 1)

    def test_unknown_usage_does_not_hide_valid_selection_or_poison_new_work(self):
        reader.notice(self.config, self.event(), True)
        FakeRuntime.result = {"selected_ids": [CARD_A["id"]], "reason": "selected",
                              "usage": None, "provider_attempt": True, "elapsed_ms": 1}
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}), \
             PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(
                self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.2))
            worker.start()
            try:
                handoff.wait()
                self.assertEqual(reader.consume(self.config, self.event())["cards"], [CARD_A])
                self.assertTrue(self.state()["unknown_usage"])
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        reader.reset(self.config, "s1")
        self.assertEqual(reader.notice(self.config, self.event(), True)["outcome"], "replay")
        self.assertEqual(reader.notice(self.config, self.event("t2"), True)["outcome"], "queued")

    def test_stale_completion_discarded(self):
        from hook_recall import _unknown_discovery
        discovery = _unknown_discovery(adapter={"observed_unique_window": 1, "readbacks_attempted": 2, "work_budget_unread": 0, "graph_readback_omitted": 0, "graph_byte_omitted": 0,
                                               "readback_skipped": 0, "byte_budget_omitted": 0, "returned": 1})
        reader.notice(self.config, self.event(), True)
        class SupersedingRuntime(FakeRuntime):
            def select(self, dialogue, cards):
                reader.notice(self.config, {"session_id": "s1", "turn_id": "t2", "prompt": "new task"}, True)
                return dict(FakeRuntime.result)
            def __init__(self, config, scratch_dir):
                super().__init__(config, scratch_dir)
                self.config = config
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A],
                                                              "discovery": discovery}):
            reader.serve(self.config, "s1", runtime_factory=SupersedingRuntime, idle_seconds=0.15)
        self.assertEqual(reader.consume(self.config, self.event())["cards"], [])
        self.assertEqual(self.state()["attempts"], 2)  # newest pending job also ran
        self.assertEqual((self.state()["input_tokens"], self.state()["output_tokens"]), (20, 4))
        self.assertEqual(self.state()["last_selection"]["discovery"], discovery)

    def test_restart_after_reserved_call_halts_only_original_packet(self):
        reader.notice(self.config, self.event(), True)
        def crashed(data):
            data["inflight"] = data["pending"]
            data["reservation"] = data["pending"]
            data["attempts"] = 1
        self.set_state(crashed)
        reader.notice(self.config, self.event("t2", "new work"), True)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}) as native:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=0.15)
        native.assert_called_once()
        self.assertTrue(self.state()["unknown_usage"])
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"]), (2, 10))
        self.assertEqual(self.state()["last_selection"]["origin"]["turn"], "t2")
        self.assertEqual(reader.notice(self.config, self.event(), True)["outcome"], "replay")
        self.assertEqual(reader.notice(self.config, self.event("t3"), True)["outcome"], "queued")

    def test_more_than_eight_candidates_reach_selector(self):
        cards = [{**CARD_A, "id":"01ARZ3NDEKTSV4RRFFQ69G5FA" + str(i)} for i in range(10)]
        runtime = FakeRuntime(self.config, self.root)
        runtime.result = {**FakeRuntime.result, "selected_ids":[cards[-1]["id"]]}
        with patch("hook_recall.collect_reader", return_value={"outcome":"ok", "cards":cards}):
            result = reader._execute(self.config, "Current task: ordinary question", runtime,
                                     lambda: True, set())
        self.assertEqual(len(runtime.calls[0][1]), 10)
        self.assertEqual(result["cards"], [cards[-1]])

    def test_select_publish_consume_more_than_two_cards_in_source_order(self):
        cards = [{**CARD_A, "id": "01ARZ3NDEKTSV4RRFFQ69G5FA" + str(i),
                  "fingerprint": str(i) * 64} for i in range(8)]
        FakeRuntime.result = {**FakeRuntime.result, "selected_ids": [c["id"] for c in reversed(cards)]}
        event = self.event()
        reader.notice(self.config, event, True)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": cards,
                                                              "db_id": PROJECT_DB}), \
             PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(self.config, "s1", runtime_factory=FakeRuntime,
                                                                   idle_seconds=0.3))
            worker.start()
            try:
                handoff.wait()
                self.assertEqual(len(FakeRuntime.instances[0].calls), 1)
                self.assertEqual(self.state()["ready"]["cards"], cards)
                shown = reader.consume(self.config, event)
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(shown["cards"], cards)
        self.assertEqual(len(shown["displayed"]), 8)
        self.assertEqual(len(self.state()["emitted"]), 8)
        self.assertLessEqual(len(shown["context"].encode()), 4096)
        self.assertEqual(reader.consume(self.config, event)["outcome"], "empty")

    def test_budget_omitted_card_not_emitted_and_remains_eligible_next_turn(self):
        oversized = {**CARD_A, "kind": "episode", "episode_id": CARD_A["id"],
                     "edition_id": CARD_A["id"], "revision": 1,
                     "current_edition_id": CARD_A["id"], "occurred": {"kind": "point", "at": 12},
                     "recorded_at": 15, "edition_recorded_at": 20, "thread": "é" * 2300,
                     "recording_session": None, "origins": [{"kind": "lexical"}]}
        event = self.event()
        reader.notice(self.config, event, True)
        self.set_state(lambda data: data.update(ready={**data["pending"], "cards": [oversized, CARD_B],
                                                      "fence": data["fence"]}))
        shown = reader.consume(self.config, event)
        self.assertEqual(shown["cards"], [CARD_B])
        self.assertEqual(shown["budget_omitted_count"], 1)
        self.assertIn("Selected-batch", shown["context"])
        self.assertEqual(self.state()["emitted"], [[CARD_B["id"], CARD_B["fingerprint"]]])
        self.assertEqual(self.state()["last_delivery"]["budget_omitted_count"], 1)
        self.assertEqual(self.state()["counts"]["failed"], 0)
        self.assertEqual(reader.consume(self.config, event)["outcome"], "empty")
        reader.notice(self.config, self.event("t2"), True)
        smaller = {**oversized, "thread": "short"}
        self.set_state(lambda data: data.update(ready={**data["pending"], "cards": [smaller],
                                                      "fence": data["fence"]}))
        self.assertEqual(reader.consume(self.config, self.event("t2"))["cards"], [smaller])

    def test_foreign_duplicate_or_nonstring_selector_ids_refused(self):
        runtime = FakeRuntime(self.config, self.root)
        for ids in ([CARD_A["id"], CARD_A["id"]], [CARD_B["id"]], [{}], [CARD_A["id"], CARD_B["id"]]):
            with self.subTest(ids=ids), patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
                runtime.result = {**FakeRuntime.result, "selected_ids": ids}
                result = reader._execute(self.config, "Current substantive task", runtime, lambda: True, set())
                self.assertEqual(result["cards"], [])

    def test_selection_diagnostic_pool_is_postpack_unseen_and_content_free(self):
        cards = [{**CARD_A, "id": "01ARZ3NDEKTSV4RRFFQ69G5FA" + str(i)} for i in range(9)]
        runtime = FakeRuntime(self.config, self.root)
        runtime.result = {**FakeRuntime.result, "selected_ids": [cards[7]["id"]]}
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": cards}):
            result = reader._execute(self.config, "private current task", runtime, lambda: True,
                                     {(cards[0]["id"], cards[0]["fingerprint"])})
        diagnostic = reader._selection_diagnostic(result, {"turn": "t1"}, True)
        self.assertEqual(diagnostic["pool_stage"], "postpack_unseen")
        self.assertEqual(diagnostic["pool"], [{"id": c["id"], "fingerprint": c["fingerprint"]} for c in cards[1:]])
        self.assertEqual(diagnostic["selected_ids"], [cards[7]["id"]])
        self.assertEqual(diagnostic["seen_count"], 1)
        self.assertFalse(diagnostic["postpack_truncated"])
        self.assertIn(cards[8]["id"], json.dumps(diagnostic))
        for forbidden in ("summary", "source", "private current task", "graph_path", "body"):
            self.assertNotIn(forbidden, json.dumps(diagnostic))
        diagnostic["pool"][0]["fingerprint"] = "diagnostic-only"
        self.assertEqual(cards[1]["fingerprint"], "a")
        self.assertEqual(result["cards"], [cards[7]])

    def test_selection_diagnostic_distinguishes_empty_unavailable_invalid_and_seen(self):
        cases = [(None, set(), None, "native"),
                 ({"outcome": "empty", "cards": []}, set(), [], "native"),
                 ({"outcome": "ok", "cards": [{}]}, set(), [], "filter"),
                 ({"outcome": "ok", "cards": [CARD_A]}, {(CARD_A["id"], "a")}, [], "filter")]
        for native, seen, pool, stage in cases:
            with self.subTest(native=native), patch("hook_recall.collect_reader", return_value=native):
                runtime = FakeRuntime(self.config, self.root)
                result = reader._execute(self.config, "task", runtime, lambda: True, seen)
                trace = reader._selection_diagnostic(result, {}, True)
                self.assertEqual(trace["pool"], pool)
                self.assertEqual(trace["stage"], stage)
                self.assertEqual(trace["selected_ids"], [])
                self.assertEqual(runtime.calls, [])
        self.assertEqual(trace["seen_count"], 1)

    def test_selection_diagnostic_survives_budget_exception_and_invalid_selection(self):
        for reason in ("budget", "exception", "foreign_id", "abstained", "usage_unknown"):
            with self.subTest(reason=reason), patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
                runtime = FakeRuntime(self.config, self.root)
                runtime.result = {**FakeRuntime.result, "selected_ids": [], "reason": reason}
                if reason == "foreign_id":
                    runtime.result.update(selected_ids=[CARD_B["id"]], reason="selected")
                if reason == "usage_unknown":
                    runtime.result["usage"] = None
                if reason == "exception":
                    runtime.select = lambda *_: (_ for _ in ()).throw(RuntimeError("provider failed"))
                result = reader._execute(self.config, "task", runtime, lambda: reason != "budget", set())
                trace = reader._selection_diagnostic(result, {}, True)
                self.assertEqual(trace["pool"], [{"id": CARD_A["id"], "fingerprint": "a"}])
                self.assertEqual(trace["selected_ids"], [])
                self.assertEqual(trace["outcome"], "budget" if reason == "budget" else "abstained" if reason == "abstained" else "unavailable")
                if reason in ("exception", "usage_unknown"):
                    self.assertTrue(result["provider_attempt"])
                    self.assertIsNone(result["usage"])

    def test_selection_diagnostic_malformed_optional_data_cannot_override_identity(self):
        origin = {"generation": "a" * 32, "turn": "t1", "request": "b" * 64, "epoch": 1}
        valid = dict(pool_stage="postpack_unseen", pool=[], selected_ids=[], stage="selector")
        malformed = [[], {**valid, "origin": {"turn": "wrong"}}, {**valid, "body": "private"},
                     {**valid, "pool": object()}, {**valid, "selected_ids": [CARD_A["id"]]},
                     {**valid, "native_outcome": "\ud800"}]
        for details in malformed:
            with self.subTest(details=repr(details)):
                trace = reader._selection_diagnostic({"outcome": "abstained", "selection": details}, origin, False)
                self.assertEqual(trace, {"schema": 1, "origin": origin, "publish_current": False,
                                         "outcome": "abstained", "omitted": "invalid_diagnostic"})
        large_pool = [{"id": CARD_A["id"], "fingerprint": "🦋" * 160} for _ in range(8)]
        trace = reader._selection_diagnostic({"outcome": "abstained", "selection": {**valid, "pool": large_pool}}, origin, True)
        self.assertEqual(trace["omitted"], "byte_cap")
        self.assertLess(len(json.dumps(trace).encode()), reader.MAX_SELECTION_BYTES)

    def test_selection_diagnostic_pressure_sheds_trace_before_useful_ready(self):
        reader.notice(self.config, self.event(), True)
        base = self.state()
        ready = {**base["pending"], "cards": [CARD_A], "fence": base["fence"]}
        expected = {**base, "ready": ready, "input_tokens": 13, "output_tokens": 3}
        cap = len(json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()) + 40
        with patch.object(reader, "MAX_STATE", cap):
            self.set_state(lambda data: data.update(ready=ready, input_tokens=13, output_tokens=3,
                                                     last_selection={"extra": "x" * 500}))
        state = self.state()
        self.assertNotIn("last_selection", state)
        self.assertEqual(state["ready"], ready)
        self.assertEqual((state["input_tokens"], state["output_tokens"]), (13, 3))
        self.assertEqual(state["counts"]["dropped"], 0)

    def test_discovery_is_private_and_does_not_change_selector_payload(self):
        from hook_recall import _discovery
        from fixture_recall_owner import discovery_metadata
        metadata = discovery_metadata()
        metadata["omitted"]["expansion"]["further_tail_unknown"] = True
        discovery = _discovery(metadata, {"observed_unique_window": 2, "readbacks_attempted": 2, "work_budget_unread": 0, "graph_readback_omitted": 0, "graph_byte_omitted": 0,
                                         "readback_skipped": 0, "byte_budget_omitted": 0, "returned": 2})
        runtime = FakeRuntime(self.config, self.root)
        cue = "Current task: retain exact memory policy"
        native = {"outcome": "ok", "cards": [CARD_A, CARD_B]}
        with patch("hook_recall.collect_reader", return_value=native):
            baseline = reader._execute(self.config, cue, runtime, lambda: True, set())
        baseline_payload = json.dumps(runtime.calls[-1], ensure_ascii=False, separators=(",", ":")).encode()
        with patch("hook_recall.collect_reader", return_value={**native, "discovery": discovery}):
            covered = reader._execute(self.config, cue, runtime, lambda: True, set())
        self.assertEqual(json.dumps(runtime.calls[-1], ensure_ascii=False, separators=(",", ":")).encode(), baseline_payload)
        self.assertEqual(covered["cards"], baseline["cards"])
        self.assertEqual(covered["usage"], baseline["usage"])
        self.assertEqual(covered["selection"]["discovery"], discovery)
        diagnostic = reader._selection_diagnostic(covered, {"turn": "t1", "epoch": 1}, False)
        self.assertEqual(diagnostic["discovery"], discovery)
        self.assertFalse(diagnostic["publish_current"])
        self.assertNotIn(cue, json.dumps(diagnostic))
        self.assertNotIn(CARD_A["summary"], json.dumps(diagnostic))
        self.assertNotIn("stamp", json.dumps(diagnostic))

    def test_selection_byte_pressure_sheds_discovery_before_valid_pool(self):
        from hook_recall import _discovery
        from fixture_recall_owner import discovery_metadata
        metadata = discovery_metadata()
        metadata["retrieval"].update(mode="tagged", partial=False,
            work={key: 0 for key in __import__("hook_recall")._TAGGED_WORK_FIELDS})
        metadata["retrieval"]["lanes"]["primary"]["seed_coverage"] = {"strategy": "exact_cosine"}
        discovery = _discovery(metadata, {"observed_unique_window": 8, "readbacks_attempted": 2, "work_budget_unread": 0, "graph_readback_omitted": 0, "graph_byte_omitted": 0,
                                         "readback_skipped": 0, "byte_budget_omitted": 0, "returned": 8})
        pool = [{"id": "01ARZ3NDEKTSV4RRFFQ69G5FA" + str(i), "fingerprint": "a" * 160} for i in range(8)]
        details = dict(pool_stage="postpack_unseen", pool=pool, selected_ids=[p["id"] for p in pool],
                       stage="selector", discovery=discovery)
        origin = {"session": "s" * 160, "turn": "t" * 160, "generation": "a" * 32,
                  "request": "b" * 64, "epoch": 1, "context_generation": 1,
                  "context_token": "c" * 32, "fence": "d" * 32}
        result = {"outcome": "selected", "selection": details}
        raw = {"schema": 1, "origin": origin, "publish_current": True, "outcome": "selected", **details}
        cap = len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()) - 100
        with patch.object(reader, "MAX_SELECTION_BYTES", min(cap, 4096)):
            diagnostic = reader._selection_diagnostic(result, origin, True)
        self.assertEqual(diagnostic["pool"], pool)
        self.assertEqual(diagnostic["selected_ids"], details["selected_ids"])
        self.assertEqual(diagnostic["discovery"]["native"], {"state": "unknown", "reason": "diagnostic_byte_cap"})
        self.assertLessEqual(len(json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":")).encode()), min(cap, 4096))

    def test_state_pressure_sheds_only_discovery_before_ready_and_usage(self):
        from hook_recall import _discovery, _unknown_discovery
        from fixture_recall_owner import discovery_metadata
        reader.notice(self.config, self.event(), True)
        base = self.state()
        ready = {**base["pending"], "cards": [CARD_A], "fence": base["fence"]}
        diagnostic = {"pool_stage": "postpack_unseen", "pool": [], "selected_ids": [], "stage": "selector",
                      "discovery": _discovery(discovery_metadata(), None)}
        expected = {**base, "ready": ready, "input_tokens": 13, "output_tokens": 3,
                    "last_selection": {**diagnostic, "discovery": _unknown_discovery("state_byte_cap")}}
        cap = len(json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()) + 40
        with patch.object(reader, "MAX_STATE", cap):
            self.set_state(lambda data: data.update(ready=ready, input_tokens=13, output_tokens=3,
                                                     last_selection=diagnostic))
        state = self.state()
        self.assertEqual(state["last_selection"]["discovery"]["native"]["reason"], "state_byte_cap")
        self.assertEqual(state["ready"], ready)
        self.assertEqual((state["input_tokens"], state["output_tokens"]), (13, 3))
        self.assertEqual(state["counts"]["dropped"], 0)

    def test_selection_diagnostic_malformed_previous_slot_does_not_break_accounting(self):
        for index, previous in enumerate((None, [], {"origin": None}, {"origin": []},
                                           {"origin": {"epoch": "bad"}})):
            with self.subTest(previous=previous):
                reader.notice(self.config, self.event("t" + str(index)), True)
                self.set_state(lambda data: data.update(last_selection=previous))
                with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
                    reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.01)
                state = self.state()
                self.assertEqual(state["input_tokens"], 10 * (index + 1))
                self.assertEqual(state["counts"]["ready"], index + 1)
                self.assertTrue(state["last_selection"]["publish_current"])
                self.assertEqual(state["last_selection"]["origin"]["turn"], "t" + str(index))

    def test_selection_diagnostic_cancelled_result_keeps_original_identity_and_usage(self):
        for index, cancel in enumerate((lambda: reader.close_turn(self.config, "s1", "t0"),
                                       lambda: reader.reset(self.config, "s1"),
                                       lambda: reader.notice(self.config, self.event("new", "ok"), False))):
            with self.subTest(index=index):
                reader.notice(self.config, self.event("t" + str(index)), True)
                before = self.state()
                class CancellingRuntime(FakeRuntime):
                    def select(inner, dialogue, cards):
                        cancel()
                        return super().select(dialogue, cards)
                with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
                    reader.serve(self.config, "s1", runtime_factory=CancellingRuntime, idle_seconds=.01)
                state = self.state()
                trace = state["last_selection"]
                self.assertFalse(trace["publish_current"])
                self.assertEqual(trace["origin"]["turn"], "t" + str(index))
                for key in ("generation", "context_generation", "epoch", "fence"):
                    self.assertEqual(trace["origin"][key], before[key])
                self.assertEqual(trace["origin"]["request"], before["pending"]["request"])
                self.assertIsNone(state["ready"])
                self.assertEqual(state["input_tokens"], 10 * (index + 1))
                self.assertNotIn("selection", reader.consume(self.config, self.event("t" + str(index))))

    def test_older_selection_does_not_replace_newer_completion_but_settles_usage(self):
        reader.notice(self.config, self.event(), True)
        before = self.state()
        newer = {"schema": 1, "origin": {"generation": before["generation"],
                 "turn": "newer", "epoch": before["epoch"] + 1}, "outcome": "abstained"}
        self.set_state(lambda data: data.update(last_selection=newer))
        owner = self
        class LateRuntime(FakeRuntime):
            def select(inner, dialogue, cards):
                reader.close_turn(owner.config, "s1", "t1")
                return super().select(dialogue, cards)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
            reader.serve(self.config, "s1", runtime_factory=LateRuntime, idle_seconds=.01)
        state = self.state()
        self.assertEqual(state["last_selection"], newer)
        self.assertEqual((state["input_tokens"], state["output_tokens"]), (10, 2))
        self.assertIsNone(state["reservation"])
        self.assertIsNone(state["ready"])

    def test_reader_gets_actual_graph_path_but_ready_stays_original(self):
        path = [{"previous": CARD_A["id"], "target": CARD_B["id"],
                 "from": CARD_A["id"], "to": CARD_B["id"],
                 "kind": "contradicts", "anchor": CARD_A["id"]}]
        native = {"outcome": "ok", "cards": [CARD_A],
                  "observation": {"schema": 1, "learning": "disabled",
                                  "cards": [{"node_id": CARD_A["id"], "graph_path": path}]}}
        runtime = FakeRuntime(self.config, self.root)
        with patch("hook_recall.collect_reader", return_value=native):
            result = reader._execute(self.config, "Current task: check contradiction", runtime,
                                     lambda: True, set())
        self.assertEqual(runtime.calls[0][1][0]["native"]["graph_path"], path)
        self.assertEqual(result["cards"], [CARD_A])
        self.assertNotIn("native", result["cards"][0])

    def test_previously_emitted_candidates_filtered_before_model(self):
        runtime = FakeRuntime(self.config, self.root)
        fresh = {**CARD_A, "id": "01K123456789ABCDEFGHJKMNPS", "fingerprint": "fresh"}
        FakeRuntime.result = {"selected_ids": [fresh["id"]], "reason": "selected",
                              "usage": {"input_tokens": 3, "output_tokens": 1},
                              "elapsed_ms": 1, "provider_attempt": True}
        native = {"outcome": "ok", "cards": [CARD_A, CARD_B, fresh]}
        with patch("hook_recall.collect_reader", return_value=native):
            result = reader._execute(self.config, "Current task: something else", runtime,
                                     lambda: True, {(CARD_A["id"], CARD_A["fingerprint"]),
                                                    (CARD_B["id"], CARD_B["fingerprint"])})
        self.assertEqual([c["id"] for c in runtime.calls[0][1]], [fresh["id"]])
        self.assertEqual(result["cards"], [fresh])
        # A changed fingerprint must remain eligible.
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [{**CARD_A, "fingerprint": "changed"}]}):
            reader._execute(self.config, "Current task: changed memory", runtime,
                            lambda: True, {(CARD_A["id"], CARD_A["fingerprint"])})
        self.assertEqual(runtime.calls[-1][1][0]["fingerprint"], "changed")

    def test_reset_rotates_runtime_without_resetting_ledger(self):
        self.assertEqual(reader.notice(self.config, self.event(), True)["outcome"], "queued")
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}), \
             PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=5))
            worker.start()
            try:
                first = handoff.wait()
                before = self.state()
                self.assertEqual((before["attempts"], before["input_tokens"], before["output_tokens"]), (1, 10, 2))
                self.assertIsNotNone(before["ready"])
                reader.reset(self.config, "s1")
                self.assertEqual(self.state()["context_generation"], before["context_generation"] + 1)
                self.assertEqual(reader.notice(self.config, self.event("t2", "Another substantial task"), True)["outcome"], "queued")
                first.set()
                handoff.wait()
                self.assertEqual((self.state()["input_tokens"], self.state()["output_tokens"]), (20, 4))
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.state()["attempts"], 2)
        self.assertGreaterEqual(len(FakeRuntime.instances), 2)
        self.assertTrue(all(x.closed for x in FakeRuntime.instances))


    def test_recording_uses_shared_reservation_and_settles_only_once(self):
        reader.notice(self.config, self.event(), False)
        reader.close_turn(self.config, "s1", "t1")
        self.assertTrue(reserve_recording(self.config, "s1", "job"))
        self.assertFalse(reserve_recording(self.config, "s1", "second"))
        result = {"provider_attempt": True, "usage": {"input_tokens": 9, "output_tokens": 3,
                  "cached_input_tokens": 7, "reasoning_output_tokens": 2}}
        self.assertTrue(reader._recording_account(self.config, "s1", "job", result))
        self.assertTrue(reader._recording_account(self.config, "s1", "job", result))  # Durable duplicate receipt.
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"], self.state()["output_tokens"]), (1, 9, 3))
        self.assertEqual((self.state()["cached_input_tokens"], self.state()["reasoning_output_tokens"]), (7, 2))
        self.assertTrue(reserve_recording(self.config, "s1", "unknown"))
        reader._recording_account(self.config, "s1", "unknown", {"provider_attempt": True, "usage": None})
        self.assertTrue(self.state()["unknown_usage"])
        self.assertIsNone(self.state()["cached_input_tokens"])
        self.assertIsNone(self.state()["reasoning_output_tokens"])
        self.assertTrue(reserve_recording(self.config, "s1", "later"))

    def test_breakdown_missing_invalid_or_historical_unknown_never_becomes_zero(self):
        reader.notice(self.config, self.event(), False)
        reader.close_turn(self.config, "s1", "t1")
        self.assertEqual((self.state()["cached_input_tokens"], self.state()["reasoning_output_tokens"]), (0, 0))
        for index, fields in enumerate(({}, {"cached_input_tokens": True, "reasoning_output_tokens": 5},
                                      {"cached_input_tokens": 11, "reasoning_output_tokens": -1},
                                      {"cached_input_tokens": 8, "reasoning_output_tokens": 1})):
            with self.subTest(fields=fields):
                if index < 3:
                    self.set_state(lambda data: data.update(cached_input_tokens=0, reasoning_output_tokens=0))
                self.assertTrue(reserve_recording(self.config, "s1", str(index)))
                self.assertTrue(reader._recording_account(self.config, "s1", str(index),
                    {"provider_attempt": True, "usage": {"input_tokens": 10, "output_tokens": 2, **fields}}))
                self.assertIsNone(self.state()["cached_input_tokens"])
                self.assertIsNone(self.state()["reasoning_output_tokens"])
        self.set_state(lambda data: (data.pop("cached_input_tokens"), data.pop("reasoning_output_tokens")))
        self.assertTrue(reserve_recording(self.config, "s1", "old-ledger"))
        self.assertTrue(reader._recording_account(self.config, "s1", "old-ledger", {
            "provider_attempt": True, "usage": {"input_tokens": 10, "output_tokens": 2,
            "cached_input_tokens": 8, "reasoning_output_tokens": 1}}))
        self.assertIsNone(self.state()["cached_input_tokens"])
        self.assertIsNone(self.state()["reasoning_output_tokens"])
        self.assertFalse(self.state()["unknown_usage"])
        self.assertEqual((self.state()["input_tokens"], self.state()["output_tokens"]), (50, 10))

    def routing_run(self, *, baseline=False, change=None, initial=None):
        import routing_contract
        from test_routing_contract import witness, DB
        self.config['recording_mode'] = 'automatic'
        self.config.pop('_reader_config_pin', None)  # Deliberately load a new fixture config.
        config = self.config
        reader.notice(config, self.event(), True)
        if initial:
            self.set_state(initial)
        owner = self

        class Runtime(FakeRuntime):
            def route(self, current, witnesses, *, expected_db_id):
                state = owner.state()
                owner.assertIn('routing', state['reservation'])
                owner.assertEqual(state['routing_usage']['attempts'], 1)
                _, context = routing_contract.prepare(current, witnesses, expected_db_id=expected_db_id)
                history = json.loads(context.snapshot_json)['history']
                value = routing_contract.validate_answer({'judgments': [
                    {'witness': w['id'], 'applicability':'matched', 'current_refs':['c1'],
                     'correction_applicable':False}
                    for w in history]}, context)
                result = {'routing':value, 'reason':'matched', 'provider_attempt':True,
                          'usage':{'input_tokens':13,'output_tokens':3,
                                   'cached_input_tokens':4,'reasoning_output_tokens':1}}
                if change:
                    change(config, result)
                return result

        with patch.object(reader, '_baseline_routing', return_value=baseline), \
             patch('hook_recall.collect_routing_witnesses', return_value={
                 'outcome':'ok','db_id':DB,'witnesses':[witness()]}) as discovery, \
             patch('hook_recall.collect_reader', return_value={
                 'outcome':'ok','cards':[CARD_A], 'db_id':DB}) as collect, \
             patch('recording_jobs.has_work', return_value=False), \
             patch.object(reader, 'background', return_value={'outcome':'not_ready'}):
            reader.serve(config, 's1', runtime_factory=Runtime, idle_seconds=.05)
        return discovery, collect, FakeRuntime.instances[-1]

    def test_stale_routing_settlement_retires_only_old_inflight(self):
        holder = {}
        def changed(config,result):
            service = json.loads(config['service_config'].read_text())
            service['database_path'] += '.replacement-owner'
            config['service_config'].write_text(json.dumps(service))
            new = {**config,"librarian_effort":"high"}
            new.pop("_reader_config_pin",None)
            holder["new"] = new
            self.assertEqual(reader.notice(new,self.event("next"),True)["outcome"],"queued")
        _,_,runtime = self.routing_run(change=changed)
        state = self.state()
        self.assertEqual(len(runtime.calls),0)
        self.assertIsNone(state["reservation"])
        self.assertIsNone(state["inflight"])
        self.assertEqual(state["pending"]["turn"],"next")
        self.assertEqual((state["attempts"],state["input_tokens"],state["output_tokens"]),(1,13,3))
        new = holder["new"]
        with patch("hook_recall.collect_reader",return_value={"outcome":"ok","cards":[CARD_A]}), \
             patch("recording_jobs.has_work",return_value=False), \
             patch.object(reader,"_baseline_routing",return_value=True):
            reader.serve(new,"s1",runtime_factory=FakeRuntime,idle_seconds=.05)
        self.assertFalse(self.state()["unknown_usage"])
        self.assertEqual(self.state()["input_tokens"],23)

    def test_optional_matching_effort_does_not_create_spend_quota(self):
        for effort in ("low", "high"):
            with self.subTest(effort=effort):
                self.config["librarian_effort"] = effort
                self.config["state_dir"] = self.root / effort
                discovery, _, runtime = self.routing_run(initial=lambda d: d.update(input_tokens=10**12))
                self.assertEqual(discovery.call_count, 1)
                self.assertEqual(len(runtime.calls), 1)
                self.assertEqual(self.state()["attempts"], 2)
                self.assertEqual(self.state()["input_tokens"], 10**12 + 23)

    def test_routing_preflight_uses_one_policy_window_and_retains_unknown_work(self):
        from librarian_policy import resolve
        from hook_recall import _bounded_routing_discovery
        from test_routing_contract import witness,DB
        class Runtime:
            def route(self,current,witnesses,*,expected_db_id):
                import routing_contract
                _,ctx = routing_contract.prepare(current,witnesses,expected_db_id=expected_db_id,
                                                  budget=resolve(self_config))
                from test_routing_contract import answer
                return {"routing":routing_contract.validate_answer(answer(ctx),ctx),"reason":"matched",
                        "provider_attempt":True,"usage":{"input_tokens":5,"output_tokens":1}}
        self_config = self.config
        metadata = _bounded_routing_discovery(None)
        with patch("hook_recall.collect_routing_witnesses",return_value={"outcome":"ok","db_id":DB,
                  "witnesses":[witness()],"routing_discovery":metadata}) as collect:
            result = reader._match_routing(self.config,"Inspect scope",Runtime(),lambda:True,lambda result:True)
        kwargs = collect.call_args.kwargs
        self.assertEqual(kwargs["current"],[{"source":"bounded_task_cue","text":"Inspect scope"}])
        self.assertEqual(kwargs["budget"],resolve(self.config))
        self.assertEqual(kwargs["timeout"],resolve(self.config).native_seconds)
        self.assertGreater(kwargs["discovery_plan"]["max_nodes"],8)
        self.assertEqual(result["routing_discovery"],metadata)
        self.assertEqual(result["mode"],"matched")
        with patch("hook_recall.collect_routing_witnesses") as native:
            refused = reader._match_routing(self.config,"x"*6000,Runtime(),lambda:True,lambda result:True)
        native.assert_not_called()
        self.assertEqual(refused["mode"],"input_refused")

    def test_matcher_and_selector_are_reserved_and_charged_exactly_once(self):
        discovery, collect, runtime = self.routing_run()
        self.assertEqual(discovery.call_count, 1)
        self.assertEqual(len(collect.call_args.kwargs['routing_hints']), 1)
        self.assertEqual(len(runtime.calls), 1)
        state = self.state()
        self.assertEqual((state['attempts'], state['input_tokens'], state['output_tokens']), (2,23,5))
        self.assertEqual(state['routing_usage'], {'attempts':1,'input_tokens':13,'output_tokens':3,
            'cached_input_tokens':4,'reasoning_output_tokens':1,'unknown_usage':False})
        self.assertEqual(state['counts']['selected'], 1)
        self.assertEqual(state['counts']['failed'], 0)
        self.assertEqual(state['routing_mode'], 'matched')
        self.assertIsNone(state['reservation'])

    def test_large_attempt_telemetry_does_not_block_matching_or_selection(self):
        _, collect, runtime = self.routing_run(initial=lambda d: d.update(attempts=10**9))
        self.assertEqual(len(collect.call_args.kwargs['routing_hints']), 1)
        self.assertEqual(len(runtime.calls), 1)
        self.assertEqual(self.state()['attempts'], 10**9 + 2)
        self.assertEqual(self.state()['input_tokens'], 23)

    def test_large_token_telemetry_does_not_block_matching_or_selection(self):
        for field in ('input_tokens', 'output_tokens'):
            with self.subTest(field=field):
                self.config['state_dir'] = self.root / field
                _, collect, runtime = self.routing_run(initial=lambda d: d.update({field: 10**12}))
                self.assertEqual(len(collect.call_args.kwargs['routing_hints']), 1)
                self.assertEqual(len(runtime.calls), 1)
                self.assertEqual(self.state()['routing_usage']['attempts'], 1)
                self.assertEqual(self.state()['attempts'], 2)

    def test_known_invalid_matching_output_is_charged_then_uses_baseline(self):
        _, collect, runtime = self.routing_run(change=lambda _c,r: r.update(routing=None, reason='invalid_output'))
        self.assertEqual(collect.call_args.kwargs['routing_hints'], [])
        self.assertEqual(len(runtime.calls), 1)
        self.assertEqual(self.state()['input_tokens'], 23)
        self.assertEqual(self.state()['routing_usage']['input_tokens'], 13)
        self.assertEqual(self.state()['routing_mode'], 'matching_refused')

    def test_failed_matching_settlement_does_not_buy_a_second_provider_call(self):
        original = reader._state
        def busy_settlement(config, session, mutate, **kwargs):
            if mutate.__name__ == 'settle':
                return False, None
            return original(config, session, mutate, **kwargs)
        with patch.object(reader, '_state', side_effect=busy_settlement), \
             patch.object(reader, 'time', WorkerIdleClock()):
            _, collect, runtime = self.routing_run()
        collect.assert_not_called()
        self.assertEqual(runtime.calls, [])
        state = self.state()
        self.assertEqual(state['attempts'], 1)
        self.assertTrue(state['unknown_usage'])  # Abandoned reservation recovered conservatively.
        self.assertTrue(state['routing_usage']['unknown_usage'])
        self.assertIsNone(state['reservation'])

    def test_recording_off_preserves_absent_hint_field_and_skips_matching(self):
        reader.notice(self.config, self.event(), True)
        with patch('hook_recall.collect_routing_witnesses') as discover, \
             patch('hook_recall.collect_reader', return_value={'outcome':'ok', 'cards':[CARD_A]}) as collect:
            reader.serve(self.config, 's1', runtime_factory=FakeRuntime, idle_seconds=.05)
        discover.assert_not_called()
        self.assertNotIn('routing_hints', collect.call_args.kwargs)
        self.assertNotIn('routing_usage', self.state())
        self.assertNotIn('routing_mode', self.state())
        self.assertEqual(self.state()['attempts'], 1)

    def test_unknown_matching_usage_keeps_valid_hints_and_selector(self):
        _, collect, runtime = self.routing_run(change=lambda _c, r: r.update(usage=None))
        self.assertEqual(len(collect.call_args.kwargs['routing_hints']), 1)
        self.assertEqual(len(runtime.calls), 1)
        state = self.state()
        self.assertEqual(state['attempts'], 2)
        self.assertEqual((state['input_tokens'], state['output_tokens']), (10, 2))
        self.assertTrue(state['unknown_usage'])
        self.assertTrue(state['routing_usage']['unknown_usage'])
        self.assertEqual(state['routing_mode'], 'matched')

    def test_cancelled_match_cost_is_settled_but_selector_does_not_run(self):
        _, _, runtime = self.routing_run(change=lambda c,_r: reader.close_turn(c,'s1','t1'))
        self.assertEqual(runtime.calls, [])
        self.assertEqual(self.state()['input_tokens'], 13)
        self.assertEqual(self.state()['attempts'], 1)
        self.assertFalse(self.state()['unknown_usage'])

    def test_generation_change_does_not_erase_matching_usage(self):
        def rotate(config, result):
            reader.end_session(config, 's1')
            reader.reset(config, 's1')
        _, _, runtime = self.routing_run(change=rotate)
        self.assertEqual(runtime.calls, [])
        self.assertEqual(self.state()['input_tokens'], 13)
        self.assertEqual(self.state()['routing_usage']['input_tokens'], 13)
        self.assertFalse(self.state()['unknown_usage'])
        self.assertIsNone(self.state()['reservation'])

    def test_baseline_opportunity_skips_discovery_and_matching(self):
        discovery, collect, runtime = self.routing_run(baseline=True)
        discovery.assert_not_called()
        self.assertEqual(collect.call_args.kwargs['routing_hints'], [])
        self.assertEqual(self.state()['attempts'], 1)
        self.assertEqual(self.state()['routing_mode'], 'baseline_exploration')
        self.assertNotIn('routing_usage', self.state())
        self.assertEqual(len(runtime.calls), 1)

    def test_baseline_hash_ignores_epoch_and_process_replay(self):
        pending = {'turn':'opaque-turn','request':'a'*64, 'epoch':1}
        first = reader._baseline_routing('s1',pending)
        self.assertEqual(first, reader._baseline_routing('s1',{**pending,'epoch':99}))
        choices = {reader._baseline_routing('s1',{**pending,'turn':str(i)}) for i in range(100)}
        self.assertEqual(choices, {False,True})

    def test_empty_recall_retains_small_routing_omission_diagnostic(self):
        with patch('hook_recall.collect_reader', return_value={'outcome':'empty', 'cards':[]}):
            result = reader._execute(self.config, 'current task', FakeRuntime(self.config, self.root),
                lambda:True, set(), routing=lambda:{'mode':'neutral', 'hints':[],
                                                    'omitted_groups':2, 'stop':False})
        self.assertEqual(result['routing_mode'], 'neutral')
        self.assertEqual(result['routing_omitted_groups'], 2)
        self.assertFalse(result['provider_attempt'])

    def test_end_session_drains_recording_using_existing_worker_and_budget(self):
        config = {**self.config, "recording_mode": "automatic"}
        reader.notice(config, self.event(), False)
        pending = [True]
        seen = []
        def step(_config, session, runtime):
            self.assertEqual(session, "s1")
            self.assertTrue(reserve_recording(_config, session, "closed-job", {"turn": "t1", "request": hashlib.sha256(self.event()["prompt"].encode()).hexdigest()}))
            self.assertTrue(reader._recording_account(_config, session, "closed-job", {"provider_attempt": True,
                           "usage": {"input_tokens": 12, "output_tokens": 2}}))
            seen.append(runtime)
            pending[0] = False
            return True
        with patch("recording_jobs.close_turn") as close, \
             patch("recording_jobs.has_work", side_effect=lambda *_: pending[0]), \
             patch("recording_jobs.step", side_effect=step):
            reader.end_session(config, "s1")
            close.assert_called_once_with(config, "s1", ended=True)
            reader.serve(config, "s1", runtime_factory=FakeRuntime, idle_seconds=.1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.state()["attempts"], 1)
        self.assertEqual(self.state()["input_tokens"], 12)
        self.assertIsNone(self.state()["ready"])

    def test_generation_handoff_releases_lease_and_accounts_without_stale_delivery(self):
        for unknown in (False, True):
            with self.subTest(unknown=unknown):
                # Fresh isolated ledger per case; no provider or process launch.
                config = {**self.config, "state_dir": self.root / ("unknown" if unknown else "known"),
                          "recording_mode": "automatic"}
                reader.notice(config, self.event(), True)
                FakeRuntime.result["usage"] = {"input_tokens": 10, "output_tokens": 2,
                                               "cached_input_tokens": 7, "reasoning_output_tokens": 1}
                entered, release = threading.Event(), threading.Event()
                calls, handoffs = [], []
                class Runtime(FakeRuntime):
                    def select(self, dialogue, cards):
                        calls.append(dialogue)
                        if len(calls) == 1:
                            entered.set()
                            self_outer.assertTrue(release.wait(2))
                            if unknown:
                                return {"selected_ids": [], "reason": "usage_unknown",
                                        "provider_attempt": True, "usage": None}
                        return dict(FakeRuntime.result)
                self_outer = self
                def handoff(_config, event, *, pending_only=False):
                    handoffs.append((event, pending_only))
                    reader.serve(config, "s1", runtime_factory=Runtime, idle_seconds=.05)
                    return {"outcome": "launched"}
                original_state = reader._state
                def repeat_publish(*args, **kwargs):
                    value = original_state(*args, **kwargs)
                    if args[2].__name__ == "publish":
                        original_state(*args, **kwargs)
                    return value
                with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}), \
                     patch("hook_recall.collect_routing_witnesses", return_value={"outcome": "empty", "witnesses": []}), \
                     patch("recording_jobs.close_turn"), patch("recording_jobs.has_work", return_value=False), \
                     patch.object(reader, "background", side_effect=handoff), \
                     patch.object(reader, "time", WorkerIdleClock()), \
                     patch.object(reader, "_state", side_effect=repeat_publish):
                    worker = threading.Thread(target=lambda: reader.serve(config, "s1", runtime_factory=Runtime, idle_seconds=.2))
                    worker.start()
                    self.assertTrue(entered.wait(1))
                    reader.end_session(config, "s1")
                    reader.reset(config, "s1")
                    reader.notice(config, self.event("t2", "A genuinely new task"), True)
                    # A current-generation wake cannot take the old held lease.
                    reader.serve(config, "s1", runtime_factory=Runtime, idle_seconds=.01)
                    self.assertEqual(len(calls), 1)
                    release.set(); worker.join(3)
                    self.assertFalse(worker.is_alive())
                data = reader.background_state.read_reader(config, "s1")
                self.assertEqual(handoffs, [({"hook_event_name": "SessionEnd", "session_id": "s1"}, False)])
                self.assertEqual(data["attempts"], 2)
                self.assertEqual(data["input_tokens"], 10 if unknown else 20)
                self.assertEqual(data["unknown_usage"], unknown)
                self.assertEqual(data["cached_input_tokens"], None if unknown else 14)
                self.assertEqual(data["reasoning_output_tokens"], None if unknown else 2)
                if data["ready"] is not None:
                    self.assertEqual(data["ready"]["turn"], "t2")


class PacketAccountingIntegrationTests(unittest.TestCase):
    setUp = ReaderStateTests.setUp
    load_config = ReaderStateTests.load_config
    event = ReaderStateTests.event
    state = ReaderStateTests.state
    load_config = ReaderStateTests.load_config
    set_state = ReaderStateTests.set_state

    def test_large_unknown_usage_does_not_block_selection_end_or_next_event(self):
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(attempts=10**9, input_tokens=10**12,
                                               output_tokens=10**12, unknown_usage=True))
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}) as collect:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.05)
        collect.assert_called_once()
        self.assertEqual(self.state()["last_selection"]["origin"]["turn"], "t1")
        reader.close_turn(self.config, "s1", "t1")
        self.assertTrue(reserve_recording(self.config, "s1", "end-a"))
        self.assertTrue(reader._recording_account(self.config, "s1", "end-a", {
            "provider_attempt": True, "usage": {"input_tokens": 3, "output_tokens": 1}}))
        self.assertEqual(reader.notice(self.config, self.event("t2"), True)["outcome"], "queued")
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.05)
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"], self.state()["output_tokens"]),
                         (10**9 + 3, 10**12 + 23, 10**12 + 5))
        self.assertTrue(self.state()["unknown_usage"])
        self.assertEqual(self.state()["last_selection"]["origin"]["turn"], "t2")

    def test_historical_replay_survives_history_eviction_reset_and_policy_reload(self):
        for index in range(260):
            self.assertEqual(reader.notice(self.config, self.event("packet-" + str(index)), False)["outcome"], "skipped")
        current = {**self.config, "librarian_effort": "high"}
        current.pop("_reader_config_pin", None)
        reader.reset(current, "s1")
        self.assertEqual(reader.notice(current, self.event("packet-0"), True)["outcome"], "replay")
        self.assertEqual(reader.notice(current, self.event("packet-0", "different prompt"), True)["outcome"], "invalid_identity")
        self.assertEqual(reader.notice(current, self.event("new"), True)["outcome"], "queued")
        before = self.state()
        fence = reader._fence(current, "s1")
        self.assertEqual(reader.notice(current, self.event("packet-0"), True)["outcome"], "replay")
        self.assertEqual(self.state()["pending"], before["pending"])
        self.assertEqual(reader._fence(current, "s1"), fence)
        reader.end_session(current, "s1")
        reader.reset(current, "s1")
        self.assertEqual(reader.notice(current, self.event("packet-0"), True)["outcome"], "replay")
        ok, count = reader._state(current, "s1", lambda data: (
            data["_store"].db.execute("SELECT count(*) FROM events WHERE kind='user_message'").fetchone()[0], False))
        self.assertTrue(ok)
        self.assertEqual(count, 261)

    def test_turnless_lifecycle_does_not_create_a_maintenance_source_event(self):
        reader.notice(self.config, self.event(), False)
        reader.close_turn(self.config, "s1", None)
        reader.end_session(self.config, "s1")
        reader.reset(self.config, "s1")
        self.assertFalse(reader._stewardship_reserve(self.config, "s1", "idle-without-end"))
        self.assertFalse(reserve_recording(self.config, "s1", "no-bound-source"))
        ok, count = reader._state(self.config, "s1", lambda data: (
            data["_store"].db.execute("SELECT count(*) FROM events WHERE kind='turn_end'").fetchone()[0], False))
        self.assertTrue(ok)
        self.assertEqual(count, 0)

    def test_old_end_replay_and_recording_settlement_do_not_rewind_latest_packet(self):
        digest = hashlib.sha256(self.event()["prompt"].encode()).hexdigest()
        reader.notice(self.config, self.event(), False)
        reader.close_turn(self.config, "s1", "t1")
        self.assertTrue(reserve_recording(self.config, "s1", "old-recording"))
        reader.notice(self.config, self.event("t2"), False)
        reader.close_turn(self.config, "s1", "t2")
        result = {"provider_attempt": True, "usage": {"input_tokens": 9, "output_tokens": 3}}
        self.assertTrue(reader._recording_account(self.config, "s1", "old-recording", result))
        self.assertTrue(reader._recording_account(self.config, "s1", "old-recording", result))
        reader.close_turn(self.config, "s1", "t1")
        def inspect(data):
            ledger = data["_store"]
            old = ledger.lookup("turn_end", "t1", digest)
            new = ledger.lookup("turn_end", "t2", digest)
            return (ledger.usage(old), ledger.usage(new), ledger.latest_end() == new), False
        ok, (old, new, latest) = reader._state(self.config, "s1", inspect)
        self.assertTrue(ok)
        self.assertEqual((old["attempts"], old["input_tokens"]), (1, 9))
        self.assertEqual((new["attempts"], new["input_tokens"]), (0, 0))
        self.assertTrue(latest)
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"]), (1, 9))

    def test_control_save_failure_rolls_back_claim_before_provider_invocation(self):
        reader.notice(self.config, self.event(), True)
        store_type = reader.background_state.SessionStore
        original_save = store_type.save_reader
        uncommitted = []
        def fail_reserved(store, data):
            if data.get("reservation") is not None:
                uncommitted.append(store.db.execute("SELECT count(*) FROM calls WHERE status='reserved'").fetchone()[0])
                raise OSError("injected control save failure in reservation transaction")
            return original_save(store, data)
        with patch.object(store_type, "save_reader", new=fail_reserved), \
             patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.05)
        self.assertEqual(uncommitted, [1])
        self.assertEqual(sum(len(runtime.calls) for runtime in FakeRuntime.instances), 0)
        self.assertEqual(self.state()["attempts"], 0)
        self.assertIsNone(self.state()["reservation"])
        with reader.background_state.inspect_session(self.config, "s1") as store:
            self.assertEqual(store.db.execute("SELECT count(*) FROM calls").fetchone()[0], 0)
        self.assertEqual(reader.notice(self.config, self.event(), True)["outcome"], "replay")

    def test_failed_settlement_keeps_original_claim_and_retry_settles_once(self):
        reader.notice(self.config, self.event(), False)
        reader.close_turn(self.config, "s1", "t1")
        self.assertTrue(reserve_recording(self.config, "s1", "durable"))
        before = self.state()
        result = {"provider_attempt": True, "usage": {"input_tokens": 9, "output_tokens": 3}}
        with patch.object(reader.background_state.SessionStore, "save_reader", side_effect=OSError("control save failed")):
            self.assertFalse(reader._recording_account(self.config, "s1", "durable", result))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.state()["reservation"], {"recording": "durable"})
        self.assertTrue(reader._recording_account(self.config, "s1", "durable", result))
        self.assertTrue(reader._recording_account(self.config, "s1", "durable", result))
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"], self.state()["output_tokens"]), (1, 9, 3))
        self.assertIsNone(self.state()["reservation"])
        for key in ("active", "pending", "ready", "inflight"):
            self.assertEqual(self.state()[key], before[key])

    def legacy_fixture(self, host, case="legacy_consumed", *, suffix=""):
        # Reuse the immutable prior-writer capsule, not a hand-built facsimile of
        # the old accounting format. Do not import the old runnable test suite.
        import importlib.util
        import background_adopt
        fixtures = Path(__file__).parent / "fixtures" / "background-state-be3fd124"
        spec = importlib.util.spec_from_file_location("reader_prior_fixture", fixtures / "probe.py")
        prior = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prior)
        root = self.root.resolve() / (host + "-" + case + suffix)
        marker = prior.materialize(fixtures / "cases" / host / case, root)
        config = {**self.config, "state_dir": root}
        if host == "claude_code":
            config.update(source_host=host, schema="mneme.claude-hooks.config.v1")
        files = background_adopt.paths(config, marker["session"])
        return config, marker["session"], files

    def test_ordinary_state_and_worker_never_implicitly_adopt_legacy(self):
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config, session, files = self.legacy_fixture(host)
                before = {kind: files[kind].read_bytes() for kind in ("reader", "recording", "database")}
                callbacks = []
                self.assertFalse(reader._state(config, session, lambda data: (callbacks.append(data), True))[0])
                reader.serve(config, session, runtime_factory=FakeRuntime, idle_seconds=.01)
                self.assertEqual(callbacks, [])
                self.assertEqual(FakeRuntime.instances, [])
                self.assertEqual(before, {kind: files[kind].read_bytes() for kind in before})

    def test_explicit_adoption_preserves_consumed_events_not_usage_spend_gates(self):
        import background_adopt
        prompt = "This synthetic historical turn has already been consumed."
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config, session, files = self.legacy_fixture(host)
                legacy_raw = files["reader"].read_bytes()
                planning = background_adopt.configuration(config["state_dir"], host)
                receipt = self.root.resolve() / (host + "-adoption")
                self.assertEqual(background_adopt.apply(background_adopt.plan(planning, session), receipt)["status"], "complete")
                self.assertEqual((receipt / "before-reader").read_bytes(), legacy_raw)
                old = {**self.event("consumed", prompt), "session_id": session}
                self.assertEqual(reader.notice(config, old, True)["outcome"], "replay")
                reader.close_turn(config, session, "consumed")
                self.assertFalse(reader._stewardship_reserve(config, session, "consumed-upkeep"))
                self.assertFalse(reserve_recording(config, session, "consumed-recording", {"turn": "consumed", "request": digest}))
                with reader.background_state.inspect_session(config, session) as store:
                    for kind in ("user_message", "turn_end"):
                        event = store.lookup(kind, "consumed", digest)
                        self.assertIsNotNone(event)
                        self.assertFalse(store.allowed(event))
                # High/unknown retained usage does not consume an unrelated new
                # source. The explicit consumed identities above are the guard.
                fresh = {**self.event("new", "A genuinely new task"), "session_id": session}
                self.assertEqual(reader.notice(config, fresh, True)["outcome"],
                                 "queued" if host == "codex" else "skipped")
                reader.close_turn(config, session, "new")
                self.assertTrue(reserve_recording(config, session, "new-recording"))
                self.assertTrue(reader._recording_account(config, session, "new-recording", {
                    "provider_attempt": True, "usage": None}))
                current = reader.background_state.read_reader(config, session)
                self.assertEqual(current["attempts"], 72)
                self.assertTrue(current["unknown_usage"])

    def test_first_semantic_bind_retires_unproved_adopted_reader_context_only(self):
        import background_adopt
        fields = ("active", "pending", "ready", "prior", "emitted", "last_selection")
        for host in ("codex", "claude_code"):
            for reserved in (False, True):
                with self.subTest(host=host, reserved=reserved):
                    suffix = "-reserved" if reserved else "-ready"
                    config, session, files = self.legacy_fixture(host, "idle", suffix=suffix)
                    original = {kind: files[kind].read_bytes() for kind in ("reader", "recording", "database")}
                    legacy = json.loads(original["reader"])
                    planning = background_adopt.configuration(config["state_dir"], host)
                    receipt = self.root.resolve() / (host + suffix + "-adoption")
                    self.assertEqual(background_adopt.apply(background_adopt.plan(planning, session), receipt)["status"], "complete")
                    # The prior policy is only an opaque legacy byte pin. The
                    # first checked mapping must not reinterpret its task under
                    # this newly selected workspace and recall policy.
                    workspace = self.root.resolve() / (host + suffix + "-workspace")
                    workspace.mkdir()
                    config.update(project_root=workspace, memory_mode="async", recall_mode="automatic")
                    with reader.background_state.transaction(config, session) as store:
                        data = store.load_reader()
                        self.assertNotIn("config_pin", data)
                        self.assertEqual(data["legacy_config_pin"], legacy["config_pin"])
                        original_adoption = dict(data["adoption"])
                        old_generation = data["generation"]
                        old_context_generation = data["context_generation"]
                        active = {**data["active"], "closed": False}
                        pending = {key: active[key] for key in ("turn", "request", "epoch")}
                        # Only the disposable imported control is varied; the
                        # historical capsule and adopter backups stay immutable.
                        data.update(active=active, pending=pending, inflight=pending,
                                    ready={**pending, "fence": data["fence"], "cards": [CARD_A]},
                                    prior="Unproved legacy task context.", emitted=[[CARD_B["id"], "old"]],
                                    last_selection={"origin": {**pending, "generation": old_generation}})
                        if reserved:
                            event = store.lookup("user_message", pending["turn"], pending["request"])
                            self.assertTrue(store.reserve(event, "legacy-inflight-proof", pending))
                        store.save_reader(data)

                    def durable_snapshot():
                        with reader.background_state.inspect_session(config, session) as store:
                            result = {table: store.db.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
                                      for table in ("events", "calls", "recording_jobs", "recording_turns")}
                            result["meta"] = store.db.execute("SELECT aggregate,routing,extra,latest_user,latest_end,workspace FROM meta").fetchall()
                            result["other_control"] = store.db.execute("SELECT * FROM control WHERE kind!='reader' ORDER BY kind").fetchall()
                            return result
                    before = durable_snapshot()
                    observed = []
                    def inspect_bound(data):
                        observed.append({key: data.get(key) for key in (*fields, "inflight")})
                        return None, False
                    self.assertTrue(reader._state(config, session, inspect_bound, create=False)[0])
                    self.assertEqual(len(observed), 1)
                    after = reader.background_state.read_reader(config, session)
                    for key in ("active", "pending", "ready"):
                        self.assertIsNone(observed[0][key])
                        self.assertIsNone(after[key])
                    self.assertEqual(observed[0]["prior"], "")
                    self.assertEqual(observed[0]["emitted"], [])
                    self.assertIsNone(observed[0]["last_selection"])
                    self.assertNotIn("last_selection", after)
                    self.assertEqual(after["inflight"], pending if reserved else None)
                    self.assertEqual(observed[0]["inflight"], pending if reserved else None)
                    self.assertNotEqual(after["generation"], old_generation)
                    self.assertEqual(after["context_generation"], old_context_generation + 1)
                    self.assertEqual(after["legacy_config_pin"], legacy["config_pin"])
                    self.assertEqual(after["config_pin"], reader._config_current(config))
                    for key, value in original_adoption.items():
                        self.assertEqual(after["adoption"][key], value)
                    retirement = after["adoption"]["reader_context_retired"]
                    self.assertEqual(retirement["reason"], "legacy_policy_unverified")
                    self.assertEqual(retirement["generation"], old_generation)
                    self.assertTrue(set(fields) <= set(retirement["fields"]))
                    self.assertEqual(durable_snapshot(), before)
                    # A repeat semantic bind must not retire context again or
                    # alter attribution/history. Ready delivery remains empty.
                    self.assertTrue(reader._state(config, session, lambda data: (None, False), create=False)[0])
                    again = reader.background_state.read_reader(config, session)
                    self.assertEqual((again["generation"], again["context_generation"]),
                                     (after["generation"], after["context_generation"]))
                    delivery = reader.consume(config, {"session_id": session, "turn_id": pending["turn"]})
                    self.assertEqual(delivery["cards"], [])
                    if not reserved:
                        with patch("hook_recall.collect_reader") as collect:
                            reader.serve(config, session, runtime_factory=FakeRuntime, idle_seconds=.01)
                        collect.assert_not_called()
                        self.assertEqual(FakeRuntime.instances, [])
                    self.assertEqual(durable_snapshot(), before)
                    for kind, raw in original.items():
                        self.assertEqual((receipt / ("before-" + kind)).read_bytes(), raw)

    def test_ended_session_abandons_orphan_user_call_before_reserving_end_work(self):
        self.config["recording_mode"] = "automatic"
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(inflight=data["pending"], reservation=data["pending"], attempts=1))
        pending = [True]
        calls = []
        def step(config, session, runtime):
            self.assertTrue(reserve_recording(config, session, "end-after-orphan", {
                "turn": "t1", "request": hashlib.sha256(self.event()["prompt"].encode()).hexdigest()}))
            self.assertTrue(reader._recording_account(config, session, "end-after-orphan", {
                "provider_attempt": True, "usage": {"input_tokens": 7, "output_tokens": 2}}))
            pending[0] = False
            calls.append(True)
            return True
        with patch("recording_jobs.close_turn"), \
             patch("recording_jobs.has_work", side_effect=lambda *_: pending[0]), \
             patch("recording_jobs.step", side_effect=step):
            reader.end_session(self.config, "s1")
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.2)
        self.assertEqual(calls, [True])
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"]), (2, 7))
        self.assertTrue(self.state()["unknown_usage"])
        self.assertIsNone(self.state()["reservation"])

    def test_current_reader_missing_db_and_unknown_schema_refuse_both_hosts(self):
        for host in ("codex", "claude_code"):
            config = ({**self.config, "source_host": host, "schema": "mneme.claude-hooks.config.v1"}
                      if host == "claude_code" else dict(self.config))
            config.pop("_reader_config_pin", None)
            with self.subTest(host=host):
                self.assertTrue(reader._state(config, "s1", lambda data: (None, True))[0])
                path, _ = reader._paths(config, "s1")
                before = path.read_bytes()
                path.with_suffix(".accounting.sqlite3").unlink()
                self.assertFalse(reader._state(config, "s1", lambda data: (None, True))[0])
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(path.with_suffix(".accounting.sqlite3").exists())
                state = json.loads(before)
                state["schema"] = "mneme.unknown-reader.state.v999"
                unknown = json.dumps(state).encode()
                path.write_bytes(unknown)
                self.assertFalse(reader._state(config, "s1", lambda data: (None, True))[0])
                self.assertEqual(path.read_bytes(), unknown)
                self.assertFalse(path.with_suffix(".accounting.sqlite3").exists())

    def test_runtime_reload_during_native_read_requeues_only_unclaimed_source(self):
        for call_present in (False, True):
            with self.subTest(call_present=call_present):
                self.config["state_dir"] = self.root / ("runtime-call" if call_present else "runtime-unclaimed")
                config = self.load_config()
                FakeRuntime.instances.clear()
                runtimes, reads, wakes = [], [], []
                class TaggedRuntime(FakeRuntime):
                    def __init__(self, current, scratch):
                        super().__init__(current, scratch)
                        self.effort = reader.resolve(current).effort
                        runtimes.append(self)
                self.assertEqual(reader.notice(config, self.event(), True)["outcome"], "queued")
                def collect(*args, **kwargs):
                    reads.append(True)
                    if len(reads) == 1:
                        if call_present:
                            # A completed routing call is sufficient to forbid
                            # replay of this event, even without a selector call.
                            with reader.background_state.transaction(config, "s1") as store:
                                data = store.load_reader()
                                active = data["active"]
                                event = store.lookup("user_message", active["turn"], active["request"])
                                self.assertTrue(store.reserve(event, "prior-routing", {"routing": data["inflight"]}, stage="routing"))
                                self.assertTrue(store.settle("prior-routing", {
                                    "provider_attempt": True, "usage": {"input_tokens": 3, "output_tokens": 1}}))
                        raw = json.loads(config["_config_path"].read_text())
                        raw["librarian_effort"] = "high"
                        config["_config_path"].write_text(json.dumps(raw))
                    return {"outcome": "ok", "cards": [CARD_A]}
                def handoff(current, event, **kwargs):
                    wakes.append((reader.resolve(current).effort, event, kwargs))
                    # The retiring worker must release both real leases before
                    # its bounded wake. A synchronous successor proves that.
                    reader.serve(current, "s1", runtime_factory=TaggedRuntime, idle_seconds=.05)
                    return {"outcome": "launched"}
                with patch("hook_recall.collect_reader", side_effect=collect), \
                     patch.object(reader, "background", side_effect=handoff):
                    reader.serve(config, "s1", runtime_factory=TaggedRuntime, idle_seconds=.1)
                self.assertEqual(runtimes[0].effort, "medium")
                self.assertEqual(runtimes[0].calls, [])
                self.assertTrue(all(runtime.closed for runtime in runtimes))
                if call_present:
                    self.assertEqual(wakes, [])
                    self.assertEqual(len(reads), 1)
                    self.assertEqual(sum(len(runtime.calls) for runtime in runtimes), 0)
                    # A later worker may retire the orphaned interpretation, but
                    # must not turn a settled source call into fresh inference.
                    current = self.load_config(librarian_effort="high")
                    with patch("hook_recall.collect_reader") as later:
                        reader.serve(current, "s1", runtime_factory=TaggedRuntime, idle_seconds=.1)
                    later.assert_not_called()
                    state = reader.background_state.read_reader(current, "s1")
                    self.assertEqual((state["attempts"], state["input_tokens"]), (1, 3))
                else:
                    self.assertEqual(len(wakes), 1)
                    self.assertEqual(wakes[0][0], "high")
                    self.assertEqual(len(reads), 2)
                    self.assertEqual([(runtime.effort, len(runtime.calls)) for runtime in runtimes],
                                     [("medium", 0), ("high", 1)])
                    state = reader.background_state.read_reader(config, "s1")
                    self.assertEqual((state["attempts"], state["input_tokens"]), (1, 10))
                self.assertIsNone(state["pending"])
                self.assertIsNone(state["inflight"])
                self.assertIsNone(state["reservation"])
                current = self.load_config(librarian_effort="high")
                self.assertEqual(reader.notice(current, self.event(), True)["outcome"], "replay")

    def test_unknown_usage_does_not_replace_healthy_runtime_for_independent_event(self):
        owner = self
        calls = []
        class UnknownUsageRuntime(FakeRuntime):
            def select(self, dialogue, cards):
                calls.append(self)
                if len(calls) == 1:
                    reader.notice(owner.config, owner.event("t2"), True)
                    return {"selected_ids": [CARD_A["id"]], "reason": "selected",
                            "provider_attempt": True, "usage": None}
                return dict(FakeRuntime.result)
        reader.notice(self.config, self.event(), True)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}), \
             patch.object(reader, "time", WorkerIdleClock()):
            reader.serve(self.config, "s1", runtime_factory=UnknownUsageRuntime, idle_seconds=.1)
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0], calls[1])
        self.assertTrue(calls[0].closed)
        self.assertTrue(self.state()["unknown_usage"])
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"]), (2, 10))
        self.assertEqual(self.state()["last_selection"]["origin"]["turn"], "t2")

class ReaderWakeTests(unittest.TestCase):
    setUp = ReaderStateTests.setUp
    event = ReaderStateTests.event
    set_state = ReaderStateTests.set_state
    state = ReaderStateTests.state
    load_config = ReaderStateTests.load_config

    def after_short_contention(self, operation, *, while_locked=lambda: None):
        """Release a real temporary-file lock only after the caller hit it."""
        _, path = reader._paths(self.config, "s1")
        contended = threading.Event()
        results, errors = [], []
        original_lock = host_files.lock_file
        def observed_lock(*args, **kwargs):
            try:
                return original_lock(*args, **kwargs)
            except BlockingIOError:
                contended.set()
                raise
        def run():
            try:
                results.append(operation())
            except BaseException as error:
                errors.append(error)
        with path.open("rb+") as held:
            original_lock(held)
            with patch.object(host_files, "lock_file", side_effect=observed_lock):
                worker = threading.Thread(target=run)
                worker.start()
                try:
                    self.assertTrue(contended.wait(1), "caller never reached the held lock")
                    self.assertEqual(results, [])
                    while_locked()
                finally:
                    host_files.unlock_file(held)
                    worker.join(2)
                self.assertFalse(worker.is_alive())
        if errors:
            raise errors[0]
        return results[0]

    def assert_leases_available(self):
        lease = reader._paths(self.config, "s1")[0].with_suffix(".worker.lock")
        with lease.open("rb+") as stream:
            host_files.lock_file(stream, blocking=False)
        slot = reader._slot(self.config)
        self.assertIsNotNone(slot)
        os.close(slot)

    def test_notice_contention_stays_immediate_without_late_prompt_admission(self):
        reader.notice(self.config, self.event("t1"), True)
        before = self.state()
        _, path = reader._paths(self.config, "s1")
        with path.open("rb+") as held:
            host_files.lock_file(held)
            with patch.object(host_files, "lock_file_bounded", wraps=host_files.lock_file_bounded) as lock:
                self.assertEqual(reader.notice(self.config, self.event("t2"), True), {"outcome": "busy"})
            self.assertEqual(lock.call_args.kwargs, {"timeout": 0})
        self.assertEqual(self.state(), before)
        # Without the identity lock this may be an ancient replay: it must not
        # invalidate the current packet or acquire admission later.
        self.assertEqual(reader._fence(self.config, "s1"), before["fence"])
        self.assertEqual(reader.consume(self.config, self.event("t1"))["outcome"], "empty")
        self.assertEqual(self.state()["attempts"], 0)

    def test_waiting_state_refuses_rebound_config_without_mutating_control(self):
        reader.notice(self.config, self.event(), True)
        before = self.state()
        original = reader._config_current
        pins = iter((before['config_pin'], None))
        mutations = []
        # Force a semantic rebound while the lock is held, without consulting an
        # old JSON mirror or taking a second advisory reader lock.
        def change_policy():
            database = reader.background_state.paths(self.config, "s1").database
            with closing(sqlite3.connect(database)) as db:
                data = json.loads(db.execute("SELECT payload FROM control WHERE kind='reader'").fetchone()[0])
                data['config_pin'] = 'f' * 64
                db.execute("UPDATE control SET payload=? WHERE kind='reader'", (json.dumps(data),))
                db.commit()
        with patch.object(reader, '_config_current', side_effect=lambda _config: next(pins, None)):
            result = self.after_short_contention(lambda: reader._state(self.config, "s1",
                lambda data: (mutations.append(data), True), lock_timeout=reader.STATE_LOCK_SECONDS),
                while_locked=change_policy)
        self.assertEqual(result, (False, None))
        self.assertEqual(mutations, [])
        after = self.state()
        self.assertEqual(after, {**before, 'config_pin': 'f' * 64})

    def test_waiting_stale_paid_settlement_remains_admitted(self):
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(attempts=1, reservation={"recording": "paid"}))
        def settle(data):
            self.assertEqual(data["reservation"], {"recording": "paid"})
            result = {"provider_attempt": True, "usage": {"input_tokens": 7, "output_tokens": 2,
                                "cached_input_tokens": 3, "reasoning_output_tokens": 1}}
            return data["_store"].settle("recording:paid", result), True
        result = self.after_short_contention(lambda: reader._state(self.config, "s1", settle,
            allow_stale=True, lock_timeout=reader.STATE_LOCK_SECONDS),
            while_locked=lambda: self.config["service_config"].write_text('{"changed":true}'))
        self.assertEqual(result, (True, True))
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"],
                          self.state()["output_tokens"]), (1, 7, 2))
        self.assertIsNone(self.state()["reservation"])

    def test_matching_policy_does_not_repeat_native_validation_under_state_lock(self):
        reader.notice(self.config, self.event(), False)
        with patch.object(reader, "_config_current", wraps=reader._config_current) as current:
            self.assertEqual(reader._state(self.config, "s1", lambda data: (None, False),
                lock_timeout=reader.STATE_LOCK_SECONDS), (True, None))
        current.assert_called_once_with(self.config)

    def test_worker_take_survives_short_contention_and_selects_once(self):
        reader.notice(self.config, self.event(), True)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
            self.after_short_contention(lambda: reader.serve(
                self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.05))
        self.assertEqual(self.state()["attempts"], 1)
        self.assertEqual(sum(len(runtime.calls) for runtime in FakeRuntime.instances), 1)
        self.assertIsNone(self.state()["pending"])

    def test_idle_exit_hands_off_latest_pending_after_releasing_both_leases(self):
        self.config = self.load_config()
        self.config['_background_maintenance'] = True
        reader.notice(self.config, self.event("initial"), False)
        self.set_state(lambda data: data.update(worker_pid=os.getpid()))
        original_state, original_bound, original_background = reader._state, reader._bound_state, reader.background
        wake_results, release_probes = [], []
        ticks = iter((0.0, 0.0, 0.0))
        def state(*args, **kwargs):
            if args[2].__name__ == "expire":
                self.assertEqual(reader.notice(self.config, self.event("late"), True)["outcome"], "queued")
                wake_results.append(original_background(self.config, {
                    "hook_event_name": "Stop", "session_id": "s1"}))
            return original_state(*args, **kwargs)
        def bound(data):
            if data.get("worker_pid") is None and not release_probes:
                # The other slot is held below. A fresh worker needs OUR slot,
                # not just an unlocked per-session lease, before seeing PID=None.
                self.assert_leases_available()
                release_probes.append(True)
            return original_bound(data)
        def wake(config, event, **kwargs):
            self.assertEqual(kwargs, {"pending_only": True})
            self.assert_leases_available()
            # A prompt after the retirement snapshot supersedes its old pending
            # request; the bounded wake must consume latest work, not retarget it.
            self.assertEqual(reader.notice(config, self.event("latest"), True)["outcome"], "queued")
            result = original_background(config, event, **kwargs)
            wake_results.append(result)
            return result
        other_slot = reader._directory(self.config) / "slot-1.lock"
        with other_slot.open("a+b") as held:
            host_files.lock_file(held)
            with patch.object(reader, "_state", side_effect=state), \
                 patch.object(reader, "_bound_state", side_effect=bound), \
                 patch.object(reader, "background", side_effect=wake), \
                 patch.object(reader.time, "monotonic", side_effect=lambda: next(ticks, 301.0)), \
                 patch.object(reader.time, "sleep"), \
                 patch.object(reader.host_process, "spawn", return_value=SimpleNamespace(pid=987654)) as spawn, \
                 patch.object(reader.host_process, "spawned_identity", return_value=None):
                reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=300)
        self.assertEqual(wake_results, [{"outcome": "running"}, {"outcome": "launched"}])
        self.assertEqual(release_probes, [True])
        spawn.assert_called_once()
        self.assertEqual(self.state()["pending"]["turn"], "latest")
        self.assertEqual(self.state()["worker_pid"], 987654)
        self.assertEqual(self.state()["attempts"], 0)
        self.assertEqual(FakeRuntime.instances, [])

    def test_idle_admitted_recording_and_maintenance_do_not_renew_worker(self):
        self.config.update(recording_mode="automatic", _background_maintenance=True)
        reader.notice(self.config, self.event(), False)
        ticks = iter((0.0, 0.0, 0.0))
        with patch("recording_jobs.has_work", return_value=True), \
             patch("recording_jobs.step", return_value=False) as step, \
             patch.object(reader.time, "monotonic", side_effect=lambda: next(ticks, 301.0)), \
             patch.object(reader.time, "sleep"), patch.object(reader, "background") as wake:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=300)
        step.assert_called_once()
        wake.assert_not_called()
        self.assertEqual(self.state()["attempts"], 0)

    def test_idle_pending_with_execution_blocker_does_not_renew(self):
        for index, change in enumerate(({"reservation": {"recording": "paid"}}, {"ended": True})):
            with self.subTest(change=change):
                self.config['state_dir'] = self.root / ('blocked-' + str(index))
                self.config.pop('_reader_config_pin', None)
                reader.notice(self.config, self.event(turn="idle-" + str(index)), True)
                self.set_state(lambda data: data.update(change))
                before = self.state()
                with patch.object(reader, "background") as wake:
                    reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=0)
                wake.assert_not_called()
                for key in ("attempts", "input_tokens", "output_tokens", "unknown_usage", "reservation"):
                    self.assertEqual(self.state()[key], before[key])

    def test_idle_pending_with_large_or_unknown_telemetry_still_renews(self):
        for index, change in enumerate(({"unknown_usage": True}, {"attempts": 10**9})):
            with self.subTest(change=change):
                self.config['state_dir'] = self.root / ('telemetry-' + str(index))
                self.config.pop('_reader_config_pin', None)
                reader.notice(self.config, self.event(turn="idle-" + str(index)), True)
                self.set_state(lambda data: data.update(change))
                with patch.object(reader, "background", return_value={"outcome": "no_config"}) as wake:
                    reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=0)
                wake.assert_called_once()

    def test_capacity_refusal_with_failed_pending_drop_does_not_self_respawn(self):
        reader.notice(self.config, self.event(), True)
        original = reader._state
        def state(*args, **kwargs):
            return (False, None) if args[2].__name__ == "capacity" else original(*args, **kwargs)
        with patch.object(reader, "_state", side_effect=state), patch.object(reader, "_slot", return_value=None), \
             patch.object(reader, "background") as wake:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.1)
        wake.assert_not_called()
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(self.state()["attempts"], 0)
        self.assert_leases_available()

    def test_exhausted_take_wait_does_not_self_respawn(self):
        reader.notice(self.config, self.event(), True)
        original = reader._state
        waits = []
        def state(*args, **kwargs):
            if args[2].__name__ == "take":
                waits.append(kwargs["lock_timeout"])
                return False, None
            return original(*args, **kwargs)
        with patch.object(reader, "_state", side_effect=state), patch.object(reader, "background") as wake:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.1)
        self.assertEqual(waits, [reader.STATE_LOCK_SECONDS])
        wake.assert_not_called()
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(self.state()["attempts"], 0)
        self.assert_leases_available()

    def test_unexpected_runtime_failure_releases_leases_without_wake(self):
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(worker_pid=os.getpid()))
        def fail_runtime(*_):
            raise RuntimeError("runtime failed")
        with patch.object(reader, "background") as wake, self.assertRaisesRegex(RuntimeError, "runtime failed"):
            reader.serve(self.config, "s1", runtime_factory=fail_runtime, idle_seconds=.1)
        wake.assert_not_called()
        self.assertIsNone(self.state()["worker_pid"])
        self.assertEqual(self.state()["attempts"], 0)
        self.assert_leases_available()

    def test_failed_retirement_transaction_releases_leases_without_wake(self):
        reader.notice(self.config, self.event(), True)
        original = reader._state
        def state(*args, **kwargs):
            if args[2].__name__ == "exited":
                self.assertEqual(kwargs["lock_timeout"], reader.STATE_LOCK_SECONDS)
                return False, None
            return original(*args, **kwargs)
        with patch.object(reader, "_state", side_effect=state), patch.object(reader, "background") as wake:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=0)
        wake.assert_not_called()
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(self.state()["attempts"], 0)
        self.assert_leases_available()

    def test_generation_handoff_never_clears_a_newer_worker_pid(self):
        self.config["recording_mode"] = "automatic"
        reader.notice(self.config, self.event(), False)
        self.set_state(lambda data: data.update(worker_pid=987654, worker_identity={"new": True}))
        original = reader._state
        def state(*args, **kwargs):
            return (True, "rotated") if args[2].__name__ == "take" else original(*args, **kwargs)
        def wake(*args, **kwargs):
            self.assertEqual(self.state()["worker_pid"], 987654)
            self.assertEqual(self.state()["worker_identity"], {"new": True})
            self.assert_leases_available()
            return {"outcome": "running"}
        with patch.object(reader, "_state", side_effect=state), patch.object(reader, "background", side_effect=wake) as handoff:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.1)
        handoff.assert_called_once()
        self.assertEqual(self.state()["worker_pid"], 987654)

    def test_recall_only_generation_handoff_keeps_owner_pid_until_runtime_and_leases_close(self):
        self.config = self.load_config()
        reader.notice(self.config, self.event(), True)
        self.set_state(lambda data: data.update(worker_pid=os.getpid(), worker_identity=None))
        generation = self.state()["generation"]
        wakes = []
        original_background = reader.background
        owner = self
        class RotatingRuntime(FakeRuntime):
            def select(self, dialogue, cards):
                reader.end_session(owner.config, "s1")
                reader.reset(owner.config, "s1")
                owner.assertNotEqual(owner.state()["generation"], generation)
                owner.assertEqual(owner.state()["worker_pid"], os.getpid())
                owner.assertEqual(reader.notice(owner.config, owner.event("t2"), True)["outcome"], "queued")
                wakes.append(original_background(owner.config, owner.event("t2")))
                return super().select(dialogue, cards)
        def wake(config, event, **kwargs):
            self.assertEqual(kwargs, {"pending_only": True})
            self.assertTrue(FakeRuntime.instances[0].closed)
            self.assert_leases_available()
            result = original_background(config, event, **kwargs)
            wakes.append(result)
            return result
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}), \
             patch.object(reader, "background", side_effect=wake), \
             patch.object(reader.host_process, "spawn", return_value=SimpleNamespace(pid=987654)) as spawn, \
             patch.object(reader.host_process, "spawned_identity", return_value=None):
            reader.serve(self.config, "s1", runtime_factory=RotatingRuntime, idle_seconds=.5)
        self.assertEqual(wakes, [{"outcome": "running"}, {"outcome": "launched"}])
        spawn.assert_called_once()
        self.assertEqual(self.state()["pending"]["turn"], "t2")
        self.assertEqual(self.state()["worker_pid"], 987654)
        self.assertEqual((self.state()["attempts"], self.state()["input_tokens"]), (1, 10))
        self.assertIsNone(self.state()["ready"])

    def test_recall_only_generation_without_pending_does_not_renew(self):
        reader.notice(self.config, self.event(), False)
        original = reader._state
        def state(*args, **kwargs):
            return (True, "rotated") if args[2].__name__ == "take" else original(*args, **kwargs)
        with patch.object(reader, "_state", side_effect=state), patch.object(reader, "background") as wake:
            reader.serve(self.config, "s1", runtime_factory=FakeRuntime, idle_seconds=.1)
        wake.assert_not_called()
        self.assert_leases_available()


class ReaderConcernTests(unittest.TestCase):
    setUp = ReaderStateTests.setUp
    event = ReaderStateTests.event
    set_state = ReaderStateTests.set_state
    state = ReaderStateTests.state
    load_config = ReaderStateTests.load_config

    def test_notice_after_durable_usage_then_once_only_bound_delivery(self):
        self.config["recording_mode"] = "automatic"
        from fixture_source_turn import concern_row
        row = concern_row(CARD_A["id"], CARD_B["id"])
        nomination = {"kind": "disagreement", "left_id": CARD_A["id"], "right_id": CARD_B["id"],
                      "caveat": "Advice differs", "missing_fact": "Which scope?"}
        class Runtime(FakeRuntime):
            def select(self, dialogue, cards, **kwargs):
                return {**self.result, "selected_ids": [CARD_A["id"], CARD_B["id"]], "concerns": [nomination]}
        native = {"outcome": "ok", "cards": [{**CARD_A, "fingerprint": "a" * 64}, {**CARD_B, "fingerprint": "b" * 64}], "db_id": PROJECT_DB,
                  "concern_endpoints": {e["id"]: e for e in row["notice"]["binding"]["endpoints"]}}
        def register(*args, **kwargs):
            self.assertEqual(self.state()["input_tokens"], 10)
            self.assertIsNone(self.state()["reservation"])
            self.assertTrue(kwargs["allowed"]())
            return [{"shown_text": "Advice differs. Which scope?", "displayed_endpoint_ids": [CARD_A["id"], CARD_B["id"]],
                     "expected_row": row}]
        reader.notice(self.config, self.event(), True)
        with patch("hook_recall.collect_reader", return_value=native), patch("hook_recall.register_reader_concerns", side_effect=register), \
             PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(self.config, "s1", runtime_factory=Runtime, idle_seconds=.5))
            worker.start()
            try:
                handoff.wait()
                result = reader.consume(self.config, self.event())
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(result["concerns"]), 1)
        self.assertIn("Advice differs. Which scope?", result["context"])
        self.assertEqual(self.state()["last_delivery"]["registered_concern_count"], 1)
        self.assertEqual(reader.consume(self.config, self.event())["cards"], [])

    def test_recording_revocation_during_selection_blocks_concern_native_write(self):
        from fixture_source_turn import concern_row
        row = concern_row(CARD_A['id'], CARD_B['id'])
        nomination = {'kind': 'disagreement', 'left_id': CARD_A['id'], 'right_id': CARD_B['id'],
                      'caveat': 'Advice differs', 'missing_fact': 'Which scope?'}
        self.config = self.load_config(recording_mode='automatic')
        owner = self
        class Runtime(FakeRuntime):
            def select(self, dialogue, cards, **kwargs):
                hook = owner.config['_config_path']
                current = json.loads(hook.read_text())
                current['recording_mode'] = 'off'
                hook.write_text(json.dumps(current))
                return {**self.result, 'selected_ids': [CARD_A['id'], CARD_B['id']], 'concerns': [nomination]}
        native = {'outcome': 'ok', 'cards': [{**CARD_A, 'fingerprint': 'a' * 64},
                  {**CARD_B, 'fingerprint': 'b' * 64}], 'db_id': PROJECT_DB,
                  'concern_endpoints': {e['id']: e for e in row['notice']['binding']['endpoints']}}
        def register(*args, **kwargs):
            self.assertEqual(self.state()['input_tokens'], 10)
            self.assertIsNotNone(reader._config_current(self.config))
            self.assertFalse(kwargs['allowed']())
            return []
        reader.notice(self.config, self.event(), True)
        with patch('hook_recall.collect_reader', return_value=native), \
             patch('hook_recall.register_reader_concerns', side_effect=register) as notice, \
             patch('recording_jobs.has_work', return_value=False):
            reader.serve(self.config, 's1', runtime_factory=Runtime, idle_seconds=.05)
        notice.assert_called_once()
        self.assertEqual(self.state()['attempts'], 1)

    def test_invalid_pair_does_not_acquire_maintenance_authority(self):
        class Runtime:
            def select(self, *args, **kwargs):
                return {"selected_ids": [CARD_A["id"]], "reason": "selected", "concerns": [
                    {"kind": "disagreement", "left_id": CARD_A["id"], "right_id": CARD_B["id"],
                     "caveat": "bad", "missing_fact": "scope"}], "provider_attempt": True,
                    "usage": {"input_tokens": 10, "output_tokens": 2}}
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A, CARD_B]}):
            result = reader._execute(self.config, "Resolve task", Runtime(), lambda: True, set())
        self.assertEqual(result["cards"], [])
        self.assertEqual(result["concern_nominations"], [])

    def test_recording_off_surfaces_readonly_caveat_without_native_connection(self):
        from fixture_source_turn import concern_row
        row = concern_row(CARD_A["id"], CARD_B["id"])
        nomination = {"kind": "disagreement", "left_id": CARD_A["id"], "right_id": CARD_B["id"],
                      "caveat": "Advice differs", "missing_fact": "Which scope?"}
        class Runtime(FakeRuntime):
            def select(self, dialogue, cards, **kwargs):
                return {**self.result, "selected_ids": [CARD_A["id"], CARD_B["id"]], "concerns": [nomination]}
        native = {"outcome": "ok", "cards": [{**CARD_A, "fingerprint": "a" * 64}, {**CARD_B, "fingerprint": "b" * 64}],
                  "db_id": PROJECT_DB, "concern_endpoints": {e["id"]: e for e in row["notice"]["binding"]["endpoints"]}}
        self.config["recording_mode"] = "off"
        reader.notice(self.config, self.event(), True)
        with patch("hook_recall.collect_reader", return_value=native), patch("hook_recall.McpClient") as client, \
             patch("hook_recall._project_config") as project_config, PublicationHandoff(reader, "s1") as handoff:
            worker = threading.Thread(target=lambda: reader.serve(self.config, "s1", runtime_factory=Runtime, idle_seconds=.5))
            worker.start()
            try:
                handoff.wait()
                result = reader.consume(self.config, self.event())
            finally:
                reader.end_session(self.config, "s1")
                handoff.finish()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        client.assert_not_called()
        project_config.assert_not_called()
        self.assertIn("Advice differs", result["context"])
        self.assertEqual(len(result["concerns"]), 1)
        self.assertIsNone(result["concerns"][0]["expected_row"])
        self.assertEqual(self.state()["input_tokens"], 10)


class ConditionalEntryWorkerTests(unittest.TestCase):
    def execute(self, changes=None, *, omit=False, orphan=False):
        from test_routing_memory import binding, TARGET, DB
        route = binding()
        card = {**CARD_A, "id": TARGET}
        row = {"node_id": TARGET, "entry_kind": "conditional", "conditional_binding": route,
               "graph_path": None}
        row.update(changes or {})
        if orphan:
            row.pop("entry_kind")
        native = {"outcome": "ok", "cards": [card], "db_id": DB,
                  "observation": {"schema": 1, "learning": "disabled", "cards": [row]}}
        runtime = FakeRuntime({}, None)
        runtime.result = {"selected_ids": [TARGET], "concerns": [], "reason": "selected",
                          "provider_attempt": True, "usage": {"input_tokens": 10, "output_tokens": 2}}
        config = {"service_config": Path("not-opened"), "project_root": Path("not-opened"),
                  "librarian_effort": "medium", "reader_model": "gpt-6.1-sol"}
        prepare = reader.reader_prepare
        def packed(*args, **kwargs):
            prompt, offered = prepare(*args, **kwargs)
            if omit:
                offered["entry_omitted_ids"] = [TARGET]
            return prompt, offered
        with patch("hook_recall.collect_reader", return_value=native), patch.object(reader, "reader_prepare", packed):
            result = reader._execute(config, "Investigate this repository problem", runtime, lambda: True, set())
        return result, runtime, route

    def test_conditional_marker_reaches_selector_binding_only_reaches_emitted_card(self):
        result, runtime, route = self.execute()
        offered = runtime.calls[0][1][0]
        self.assertEqual(offered["native"], {"entry_kind": "conditional"})
        self.assertNotIn("conditional_binding", offered)
        emitted = result["cards"][0]
        self.assertEqual(emitted["conditional_binding"], route)
        self.assertEqual(emitted["entry_kind"], "conditional")
        self.assertNotIn("routing_binding", emitted)
        self.assertNotIn("graph_path", emitted)
        self.assertEqual(result["selection"]["entry_omitted_count"], 0)
        self.assertNotIn("omitted", reader._selection_diagnostic(result, "turn", True))

    def test_malformed_missing_conflicting_binding_keeps_card_not_graph_feedback(self):
        from test_routing_memory import binding
        for changes in ({"conditional_binding": None}, {"conditional_binding": "x" * 2000},
                        {"graph_path": [{"forged": "hop"}]}, {"graph_path": {}},
                        {"routing_binding": binding()}):
            with self.subTest(changes=changes):
                result, runtime, _ = self.execute(changes)
                self.assertEqual(runtime.calls[0][1][0]["native"], {"entry_kind": "conditional"})
                self.assertEqual(len(result["cards"]), 1)
                self.assertNotIn("conditional_binding", result["cards"][0])
                self.assertNotIn("routing_binding", result["cards"][0])
        result, runtime, _ = self.execute({"entry_kind": None})
        self.assertNotIn("native", runtime.calls[0][1][0])
        self.assertNotIn("conditional_binding", result["cards"][0])

    def test_unknown_or_orphan_origin_cannot_salvage_graph_feedback(self):
        from test_routing_memory import binding
        route = binding()
        hop = {k: route["route"][k] for k in ("previous", "target", "from", "to")}
        for entry, orphan in (("future", False), (None, False), (None, True)):
            result, runtime, _ = self.execute({"entry_kind": entry, "graph_path": [hop],
                                              "routing_binding": route}, orphan=orphan)
            self.assertNotIn("native", runtime.calls[0][1][0])
            self.assertEqual(len(result["cards"]), 1)
            for field in ("entry_kind", "routing_binding", "conditional_binding"):
                self.assertNotIn(field, result["cards"][0])

    def test_selector_marker_omission_withholds_feedback_not_card(self):
        result, runtime, _ = self.execute(omit=True)
        self.assertNotIn("native", runtime.calls[0][1][0])
        self.assertEqual(result["selection"]["entry_omitted_count"], 1)
        self.assertEqual(result["selection"]["path_omitted_count"], 0)
        self.assertEqual(result["cards"][0]["entry_kind"], "conditional")
        self.assertNotIn("conditional_binding", result["cards"][0])

    def test_state_pressure_sheds_conditional_authority_before_card_or_usage(self):
        import copy
        from test_routing_memory import binding, TARGET, DB
        card = {**CARD_A, "id": TARGET, "entry_kind": "conditional", "conditional_binding": binding()}
        data = {"ready": {"cards": [card], "db_id": DB}, "input_tokens": 13, "output_tokens": 3}
        core = copy.deepcopy(data)
        core["ready"]["cards"][0].pop("conditional_binding")
        core["ready"]["cards"][0].pop("entry_kind")
        control = {key: value for key, value in core.items()
                   if key not in reader.background_state.DERIVED_READER_FIELDS}
        size = len(json.dumps(control, ensure_ascii=False, separators=(",", ":")).encode())
        with patch.object(reader, "MAX_STATE", size):
            reader._bound_state(data)
            self.assertEqual(data, core)


class MiscReaderWorkerTests(unittest.TestCase):
    """Disposable device config plus an ephemeral, non-enrolled workspace."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.service = self.root / "service.json"
        self.service.write_text(json.dumps({"mode": "connect", "url": "http://127.0.0.1:18766/",
            "database_name": "project", "database_path": "/srv/mneme/misc.db"}))
        binary = self.root / "reader"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)
        import hashlib
        self.static = {"schema": "mneme.codex-hooks.config.v11", "memory_scope": "misc",
            "state_dir": str(self.root / "state"), "service_config": str(self.service),
            "memory_mode": "async", "recording_mode": "automatic", "reader_model": "gpt-6.1-sol",
            "librarian_effort": "medium", "reader_codex": str(binary),
            "reader_codex_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "store_target": {"db_alias": "project", "database_path": "/srv/mneme/misc.db", "db_id": PROJECT_DB},
            "excluded_roots": []}
        self.hook = self.root / "hooks.json"
        self.hook.write_text(json.dumps(self.static))
        self.binding = {"workspace_root": str(self.workspace), "workspace_origin": str(self.workspace)}
        from hooks import _config
        self.config = _config(self.hook, workspace_binding=self.binding)

    def test_detached_command_carries_binding_and_child_reload_keeps_origin(self):
        event = {"session_id": "s1", "turn_id": "t1", "prompt": "Investigate this mechanism"}
        self.assertEqual(reader.notice(self.config, event, True)["outcome"], "queued")
        with patch("reader_worker.host_process.spawn") as spawn:
            spawn.return_value.pid = 12345
            self.assertEqual(reader.background(self.config, event)["outcome"], "launched")
        command = spawn.call_args.args[0]
        self.assertEqual(json.loads(command[command.index("--workspace-binding") + 1]), self.binding)
        with patch.object(reader, "serve") as serve:
            self.assertEqual(reader.main(command[2:]), 0)
        loaded = serve.call_args.args[0]
        self.assertEqual(loaded["workspace_binding"], self.binding)
        self.assertEqual(loaded["project_root"], self.workspace)
        self.assertNotIn("project_root", json.loads(self.hook.read_text()))

    def test_detached_reload_keeps_lexical_origin_and_canonical_root_distinct(self):
        alias = self.root / "workspace-alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        binding = {"workspace_root": str(self.workspace), "workspace_origin": str(alias)}
        with patch.object(reader, "serve") as serve:
            self.assertEqual(reader.main(["--serve", "--config", str(self.hook), "--session-id", "s1",
                "--workspace-binding", json.dumps(binding)]), 0)
        loaded = serve.call_args.args[0]
        self.assertEqual(loaded["workspace_binding"], binding)
        self.assertEqual(loaded["project_root"], self.workspace)

    def test_root_rebind_refuses_state_and_preserves_paid_identity(self):
        reader.notice(self.config, {"session_id": "s1", "turn_id": "t1", "prompt": "Investigate"}, True)
        reader._state(self.config, "s1", lambda d: (seed_accounting(d, lambda value: value.update(attempts=3, input_tokens=21,
            output_tokens=4, reservation={"paid": "original workspace"})), True))
        path, _ = reader._paths(self.config, "s1")
        before = path.read_bytes()
        other = self.root / "other"
        other.mkdir()
        from hooks import _config
        rebound = _config(self.hook, workspace_binding={"workspace_root": str(other), "workspace_origin": str(other)})
        self.assertFalse(reader._state(rebound, "s1", lambda d: (d.update(attempts=0), True))[0])
        self.assertFalse(reader._state(rebound, "s1", lambda d: (None, True), allow_stale=True)[0])
        self.assertEqual(path.read_bytes(), before)

    def test_same_origin_config_drift_never_refunds_paid_usage(self):
        reader.notice(self.config, {"session_id": "s1", "turn_id": "t1", "prompt": "Investigate"}, True)
        reader._state(self.config, "s1", lambda d: (seed_accounting(d, lambda value: value.update(attempts=3, input_tokens=21,
            output_tokens=4, reservation={"paid": "original workspace"})), True))
        self.static["librarian_effort"] = "high"
        self.hook.write_text(json.dumps(self.static))
        from hooks import _config
        current = _config(self.hook, workspace_binding=self.binding)
        self.assertTrue(reader._state(current, "s1", lambda d: (None, False))[0])
        data = reader.background_state.read_reader(current, "s1")
        self.assertEqual((data["attempts"], data["input_tokens"], data["output_tokens"]), (3, 21, 4))
        self.assertEqual(data["reservation"], {"paid": "original workspace"})
        self.assertEqual(data["workspace_binding"], self.binding)
        self.assertIsNone(reader._config_current(self.config))

    def test_exclusion_config_drift_and_new_enrollment_block_provider(self):
        runtime = FakeRuntime(self.config, None)
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}) as read:
            self.static["excluded_roots"] = [str(self.workspace)]
            self.hook.write_text(json.dumps(self.static))
            result = reader._execute(self.config, "Investigate mechanism", runtime, lambda: True, set())
        read.assert_not_called()
        self.assertFalse(result["provider_attempt"])
        self.assertEqual(runtime.calls, [])
        self.hook.write_text(json.dumps({**self.static, "excluded_roots": []}))
        from hooks import _config
        current = _config(self.hook, workspace_binding=self.binding)
        def reserve():
            (self.workspace / ".mneme").mkdir()
            return True
        with patch("hook_recall.collect_reader", return_value={"outcome": "ok", "cards": [CARD_A]}):
            result = reader._execute(current, "Investigate mechanism", runtime, reserve, set())
        self.assertFalse(result["provider_attempt"])
        self.assertEqual(runtime.calls, [])

    def test_child_rejects_tampered_and_oversized_binding_before_work(self):
        arguments = ["--serve", "--config", str(self.hook), "--session-id", "s1", "--workspace-binding"]
        for value in ("null", "[]", '{"workspace_root":"/","workspace_origin":"/tmp"}',
                      "x" * (reader.MAX_WORKSPACE_BINDING + 1)):
            with self.subTest(value=value[:60]), patch.object(reader, "serve") as serve:
                reader.main(arguments + [value])
                serve.assert_not_called()
        with patch("hooks._config", return_value={"memory_scope": "project"}), patch.object(reader, "serve") as serve:
            self.assertEqual(reader.main(arguments + [json.dumps(self.binding)]), 2)
        serve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
