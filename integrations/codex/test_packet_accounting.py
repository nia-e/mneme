"""Durable source-event/call contracts; usage is optional, never admission policy.

The historical filename remains for test discovery. Legacy-format import and
old-writer probes live with the source-bound adoption fixtures; these tests use
only the current background-session store and synthetic disposable state.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import background_state as state


def prompt_digest(prompt):
    return hashlib.sha256(prompt.encode()).hexdigest()


def result(input_tokens=10, output_tokens=2, *, known=True):
    return {"provider_attempt": True,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                      "cached_input_tokens": min(3, input_tokens),
                      "reasoning_output_tokens": min(1, output_tokens)} if known else None}


class SourceEventTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {"state_dir": self.root / "state", "project_root": self.root}
        with self.transaction(create=True):
            pass

    def transaction(self, *, config=None, session="s1", create=False):
        return state.transaction(config or self.config, session, create=create)

    def bind(self, store, kind="user_message", turn="t1", prompt="first task"):
        return store.bind(kind, turn, prompt_digest(prompt))[0]

    def test_identity_survives_many_later_events_and_reopen(self):
        with self.transaction() as store:
            first, created = store.bind("user_message", "t1", prompt_digest("first task"))
            self.assertTrue(created)
            self.assertEqual(store.bind("user_message", "t1", prompt_digest("first task")),
                             (first, False))
            for index in range(2, 260):
                store.bind("user_message", f"t{index}", prompt_digest(str(index)))
        with self.transaction() as store:
            self.assertEqual(store.bind("user_message", "t1", prompt_digest("first task")),
                             (first, False))
            self.assertEqual(store.lookup("user_message", "t1", prompt_digest("first task")), first)
            self.assertIsNone(store.lookup("user_message", "t1", prompt_digest("changed")))
            with self.assertRaises(ValueError):
                store.bind("user_message", "t1", prompt_digest("changed"))
            self.assertTrue(store.allowed(first))

    def test_event_kinds_are_independent_and_old_replay_does_not_advance_latest(self):
        with self.transaction() as store:
            user = self.bind(store)
            ended = self.bind(store, "turn_end")
            self.assertNotEqual(user, ended)
            self.assertEqual(store.latest_end(), ended)
            with self.assertRaises(ValueError):
                self.bind(store, "turn_end", prompt="changed")
            later_user = self.bind(store, turn="t2", prompt="later")
            later_end = self.bind(store, "turn_end", "t2", "later")
            self.assertEqual(self.bind(store), user)
            self.assertEqual(self.bind(store, "turn_end"), ended)
            self.assertEqual(store.latest_user("t2"), (later_user, prompt_digest("later")))
            self.assertIsNone(store.latest_user("t1"))
            self.assertEqual(store.latest_end(), later_end)

    def test_observed_end_is_not_published_until_actual_lifecycle_close(self):
        with self.transaction() as store:
            self.bind(store)
            ended, created = store.bind("turn_end", "t1", prompt_digest("first task"),
                                        publish_end=False)
            self.assertTrue(created)
            self.assertIsNone(store.latest_end())
            store.publish_end(ended)
            self.assertEqual(store.latest_end(), ended)
            store.publish_end(ended)
            self.assertEqual(store.latest_end(), ended)
            with self.assertRaises(ValueError):
                store.publish_end(self.bind(store))

    def test_high_usage_totals_do_not_exhaust_original_or_later_work(self):
        with self.transaction() as store:
            original = self.bind(store)
            # Enough known work to exceed every former packet-token preset.
            for index in range(110):
                self.assertTrue(store.reserve(original, f"call-{index}", {"turn": "t1"}))
                self.assertTrue(store.settle(f"call-{index}", result(500_000, 100_000)))
            self.assertTrue(store.allowed(original))
            self.assertTrue(store.reserve(original, "after-high-usage", {}))
            self.assertTrue(store.settle("after-high-usage", result()))
            later = self.bind(store, turn="t2")
            ended = self.bind(store, "turn_end")
            self.assertTrue(store.allowed(later))
            self.assertTrue(store.allowed(ended))
            view = {}
            store.mirror(view)
            self.assertEqual(view["attempts"], 111)
            self.assertEqual(view["input_tokens"], 55_000_010)
        with self.transaction() as store:
            for event in (original, later, ended):
                self.assertTrue(store.allowed(event))

    def test_unknown_usage_is_retained_telemetry_not_work_poison(self):
        with self.transaction() as store:
            original = self.bind(store)
            self.assertTrue(store.reserve(original, "unknown", {}, stage="routing"))
            self.assertTrue(store.settle("unknown", result(known=False)))
            self.assertTrue(store.allowed(original))
            self.assertTrue(store.reserve(original, "independent-stage", {}, stage="selector"))
            self.assertTrue(store.settle("independent-stage", result()))
            later = self.bind(store, turn="t2")
            self.assertTrue(store.reserve(later, "later", {}))
            self.assertTrue(store.settle("later", result()))
            view = {}
            store.mirror(view)
            self.assertTrue(view["unknown_usage"])
            self.assertTrue(view["routing_usage"]["unknown_usage"])
            self.assertIsNone(view["cached_input_tokens"])
            self.assertIsNone(view["reasoning_output_tokens"])
        with self.transaction() as store:
            self.assertTrue(store.allowed(original))
            self.assertTrue(store.allowed(later))

    def test_routing_and_selector_keep_one_inflight_claim_without_spend_headroom(self):
        with self.transaction() as store:
            user, ended = self.bind(store), self.bind(store, "turn_end")
            self.assertTrue(store.reserve(user, "routing", {"routing": "t1"}, stage="routing"))
            self.assertFalse(store.reserve(ended, "recording", {}, stage="recording"))
            self.assertTrue(store.settle("routing", result(12, 3)))
            self.assertTrue(store.reserve(user, "selector", {"turn": "t1"}))
            self.assertTrue(store.settle("selector", result(10, 2)))
            self.assertTrue(store.reserve(ended, "recording", {}, stage="recording"))
            self.assertTrue(store.settle("recording", result()))
            view = {}
            store.mirror(view)
            self.assertEqual(view["attempts"], 3)
            self.assertEqual(view["routing_usage"]["attempts"], 1)
            self.assertEqual(view["routing_usage"]["input_tokens"], 12)

    def test_late_settlement_stays_with_original_event_and_preserves_new_claim(self):
        with self.transaction() as store:
            original = self.bind(store)
            self.assertTrue(store.reserve(original, "old-call", {"turn": "t1"}))
            self.assertTrue(store.abandon())
            self.assertFalse(store.abandon())
            self.assertFalse(store.reserve(original, "old-call", {"turn": "t1"}))
            later = self.bind(store, turn="t2")
            self.assertTrue(store.reserve(later, "new-call", {"turn": "t2"}))
            self.assertTrue(store.settle("old-call", result(12, 3)))
            self.assertEqual(store.usage(original)["input_tokens"], 12)
            self.assertEqual(store.usage(later)["input_tokens"], 0)
            view = {}
            store.mirror(view)
            self.assertEqual(view["reservation"], {"turn": "t2"})
            self.assertEqual(view["reservation_call_id"], "new-call")
            self.assertTrue(store.settle("new-call", result(7, 2)))
        with self.transaction() as store:
            self.assertTrue(store.settle("old-call", result(12, 3)))
            self.assertTrue(store.settle("new-call", result(7, 2)))
            self.assertEqual(store.usage(original)["input_tokens"], 12)
            self.assertEqual(store.usage(later)["input_tokens"], 7)
            self.assertTrue(store.allowed(original))
            self.assertTrue(store.allowed(later))
            view = {}
            store.mirror(view)
            self.assertEqual(view["input_tokens"], 19)
            self.assertEqual(view["attempts"], 2)

    def test_receipt_replay_ignores_usage_disagreement_but_cannot_reuse_call_id(self):
        with self.transaction() as store:
            event = self.bind(store)
            self.assertTrue(store.reserve(event, "call", {}))
            self.assertTrue(store.settle("call", result()))
            first_receipt = store.db.execute("SELECT receipt FROM calls WHERE id=?", ("call",)).fetchone()[0]
        with self.transaction() as store:
            self.assertTrue(store.settle("call", result()))
            self.assertTrue(store.settle("call", result(11, 2)))
            self.assertTrue(store.settle("call", result(known=False)))
            self.assertEqual(store.db.execute("SELECT receipt FROM calls WHERE id=?", ("call",)).fetchone()[0],
                             first_receipt)
            self.assertFalse(store.reserve(event, "call", {}))
            self.assertFalse(store.settle("not-a-call", result()))
            self.assertEqual(store.usage(event)["input_tokens"], 10)
            self.assertEqual(store.usage(event)["attempts"], 1)

    def test_cancelled_before_provider_does_not_reopen_the_same_claim(self):
        with self.transaction() as store:
            event = self.bind(store)
            self.assertTrue(store.reserve(event, "cancelled", {}))
            self.assertTrue(store.settle("cancelled", {"provider_attempt": False}))
            self.assertFalse(store.reserve(event, "cancelled", {}))
            self.assertFalse(store.settle("cancelled", result()))
            self.assertEqual(store.usage(event)["input_tokens"], 0)
            self.assertTrue(store.allowed(event))
            self.assertTrue(store.reserve(event, "independent", {}))
            self.assertTrue(store.settle("independent", result()))

    def test_settlement_keeps_only_bounded_optional_usage_fields(self):
        with self.transaction() as store:
            event = self.bind(store)
            self.assertTrue(store.reserve(event, "bounded", {}))
            value = result()
            value["usage"].update(unrelated="not accounting" * 1000,
                                  cached_input_tokens={"bad": "type"})
            self.assertTrue(store.settle("bounded", value))
            receipt = store.db.execute("SELECT receipt FROM calls WHERE id=?", ("bounded",)).fetchone()[0]
            self.assertLess(len(receipt), 200)
            self.assertNotIn("unrelated", receipt)
            self.assertIsNone(store.usage(event)["cached_input_tokens"])

    def test_consumed_identity_stays_final_independently_of_unknown_usage(self):
        # The adopter extracts this finality from legacy replay evidence. This
        # fixture tests its current-store meaning, not legacy-format recognition.
        retained = []
        with self.transaction() as store:
            for unknown in (False, True):
                turn = f"legacy-{unknown}"
                event = self.bind(store, turn=turn)
                usage = state.empty_usage()
                usage["unknown_usage"] = unknown
                store.db.execute("UPDATE events SET finality=?,usage=? WHERE id=?",
                                 ("consumed", json.dumps(usage), event))
                store.dirty = True
                retained.append((event, turn))
                self.assertEqual(store.bind("user_message", turn, prompt_digest("first task")),
                                 (event, False))
                self.assertFalse(store.allowed(event))
                self.assertFalse(store.reserve(event, f"replay-{unknown}", {}))
            fresh = self.bind(store, turn="new-turn")
            self.assertTrue(store.allowed(fresh))
        with self.transaction() as store:
            for event, turn in retained:
                self.assertEqual(store.bind("user_message", turn, prompt_digest("first task")),
                                 (event, False))
                self.assertFalse(store.allowed(event))
                with self.assertRaises(ValueError):
                    self.bind(store, turn=turn, prompt="different")
            self.assertTrue(store.allowed(fresh))

    def test_unknown_finality_is_retained_without_disabling_independent_events(self):
        with self.transaction() as store:
            future = self.bind(store, turn="future-turn")
            store.db.execute("UPDATE events SET finality=? WHERE id=?", ("future-finality", future))
            store.dirty = True
            self.assertFalse(store.allowed(future))
            self.assertFalse(store.reserve(future, "do-not-interpret", {}))
            self.assertEqual(store.bind("user_message", "future-turn", prompt_digest("first task")),
                             (future, False))
            current = self.bind(store, turn="current-turn")
            self.assertTrue(store.reserve(current, "current-call", {}))
            self.assertTrue(store.settle("current-call", result()))
        with self.transaction() as store:
            self.assertFalse(store.allowed(future))
            self.assertEqual(store.db.execute("SELECT finality FROM events WHERE id=?", (future,)).fetchone(),
                             ("future-finality",))
            self.assertTrue(store.allowed(current))

    def test_event_identity_includes_host_and_session_domains(self):
        events = []
        for host, session in (("codex", "s1"), ("codex", "s2"), ("claude_code", "s1")):
            config = dict(self.config)
            if host == "claude_code":
                config.update(source_host=host, schema="mneme.claude-hooks.config.v1")
            with self.transaction(config=config, session=session, create=True) as store:
                events.append(self.bind(store))
        self.assertEqual(len(set(events)), len(events))

    def test_invalid_call_identity_and_oversized_payload_do_not_claim_work(self):
        with self.transaction() as store:
            event = self.bind(store)
            for call_id, stage in ((None, "selector"), ("", "selector"),
                                   ("has whitespace", "selector"), ("call", "")):
                with self.subTest(call_id=call_id, stage=stage), self.assertRaises(ValueError):
                    store.reserve(event, call_id, {}, stage=stage)
            with self.assertRaises(ValueError):
                store.reserve(event, "too-large", {"payload": "x" * (state.MAX_CALL_BYTES + 1)})
            self.assertEqual(store.usage(event)["attempts"], 0)
            view = {}
            store.mirror(view)
            self.assertIsNone(view["reservation"])
            self.assertIsNone(view["reservation_call_id"])

    def test_invalid_event_identity_does_not_mint_work(self):
        with self.transaction() as store:
            for args in (("idle", "t1", prompt_digest("x")), ("turn_end", None, prompt_digest("x")),
                         ("turn_end", "", prompt_digest("x")), ("user_message", "t1", "")):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    store.bind(*args)
            self.assertIsNone(store.latest_end())
            self.assertFalse(store.allowed(None))
            self.assertFalse(store.allowed("not-an-event"))


if __name__ == "__main__":
    unittest.main()
