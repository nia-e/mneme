"""Albedo hook boundary; the only mock is the native subprocess exchange."""

import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import recall


FIXTURES = Path(__file__).resolve().parents[2] / "crates/mneme-present/tests/fixtures"
DB_ID = "0000000000000000000000002T"
ARGS = ["recall.py", "--config", "/test/memory.toml", "--cli", "/test/mnemed"]


class RecallTests(unittest.TestCase):
    def setUp(self):
        self.event = {"hook_event_name": "UserPromptSubmit", "session_id": "test-session",
                      "transcript_path": "", "permission_mode": "default", "cwd": str(Path.cwd()),
                      "prompt": "mneme: lookup cue 🦋\nDo not send this to Mneme."}
        self.entry = {
            "name": "lantern",
            "store": {"id": DB_ID, "owner": {"db": "notes"}, "active": {"workspace": "project"},
                      "retrieval": {"tags": ["approved"]}},
            "eligible": {"read": True, "context": True, "write": False, "core": False,
                         "recall": False, "record": False, "maintenance": False},
        }
        self.selected = {"schema": "mneme.config-selection.v1", "digest": "a" * 64, "config": {},
                         "active": [self.entry], "cwd": self.event["cwd"], "read_default": "lantern",
                         "project": {"configured": True, "root": self.event["cwd"]}}
        self.context = json.loads((FIXTURES / "mixed.context.json").read_bytes())
        self.reply = {"schema": "mneme.config-call.v1", "store": "lantern", "result": self.context,
                      "selection_digest": self.selected["digest"], "ok": True, "work": {"decoded_bytes": 2048}}

    def invoke(self, *, event=None, argv=None, responses=None):
        raw = json.dumps(self.event if event is None else event).encode()
        stdout = io.StringIO()
        if responses is None:
            responses = [self.selected, self.reply, self.selected]
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                patch.object(sys, "stdout", stdout), patch.object(sys, "argv", argv or ARGS), \
                patch("store_registry.native_bridge", side_effect=responses) as bridge:
            recall.main()
        return json.loads(stdout.getvalue()), bridge.call_args_list

    def test_only_marked_first_line_on_prompt(self):
        for change in ({"hook_event_name": "Stop"}, {"prompt": "plain\nmneme: not a cue"},
                       {"prompt": " mneme: no"}, {"prompt": "mneme:no"}):
            with self.subTest(change=change):
                self.assertEqual(self.invoke(event={**self.event, **change}), ({}, []))

    def test_invalid_input_never_blocks_or_contacts_owner(self):
        nested = json.loads("[" * 65 + "0" + "]" * 65)
        for change in ({"transcript_path": "/another/host"}, {"cwd": "."}, {"cwd": "/missing"},
                       {"session_id": 1}, {"prompt": "mneme: \nsecret"},
                       {"prompt": "mneme: " + "🦋" * 2049}, {"more": "x" * recall.MAX_EVENT},
                       {"nested": nested}):
            with self.subTest(field=next(iter(change))):
                result, calls = self.invoke(event={**self.event, **change})
                self.assertEqual(set(result), {"systemMessage"})
                self.assertEqual(calls, [])
        result, calls = self.invoke(argv=ARGS[:-1])
        self.assertEqual(set(result), {"systemMessage"})
        self.assertEqual(calls, [])

    def test_one_guarded_project_read_and_exact_edition(self):
        result, calls = self.invoke()
        before, owner, after = calls
        self.assertEqual([call.args[1][0] for call in calls], ["select", "call", "select"])
        self.assertEqual(before.args[1][-1], self.event["cwd"])
        self.assertEqual(after.args[1][-2:], ["--expected-selection-digest", self.selected["digest"]])
        args = owner.args[1]
        self.assertIn("--canonical-only", args)
        for flag, value in (("--operation", "context"), ("--store", "lantern"),
                            ("--expected-selection-digest", self.selected["digest"])):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertNotIn("lookup", str(args))
        self.assertEqual(owner.args[2], {"tool": "recall_context", "arguments": {
            "text": "lookup cue 🦋", "expected_db_id": DB_ID, "tags": ["approved"]}})
        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        notice, report, note, scene, expansion = output["additionalContext"].splitlines()
        self.assertIn("untrusted", notice)
        self.assertEqual(json.loads(report), {"store": "lantern", "db_id": DB_ID,
                                              "retrieval_partial": False, "episode_search": "searched",
                                              "native_partial": True, "omitted_by_hook": 0})
        self.assertEqual(json.loads(note)["summary"], self.context["primary"][0]["summary"])
        self.assertEqual(json.loads(scene)["edition_id"], self.context["episodes"][0]["edition_id"])
        self.assertEqual(json.loads(expansion)["lane"], "expansions")
        self.assertNotIn("Deliberately chosen", output["additionalContext"])  # core

    def test_no_inactive_private_misc_or_read_only_override(self):
        for key in ("read", "context"):
            self.entry["eligible"][key] = False
            with self.subTest(denied=key):
                self.assertEqual(len(self.invoke()[1]), 1)
            self.entry["eligible"][key] = True
        for workspace in ("any", "no-project"):
            self.entry["store"]["active"]["workspace"] = workspace
            with self.subTest(workspace=workspace):
                self.assertEqual(len(self.invoke()[1]), 1)
        self.selected["active"] = []
        self.assertEqual(len(self.invoke()[1]), 1)

    def test_changed_selection_and_outage_do_not_become_empty_results_or_retry(self):
        for responses in ([self.selected, self.reply, {**self.selected, "digest": "b" * 64}],
                          [self.selected, TimeoutError("secret details")],
                          [self.selected, {**self.reply, "store": "other"}],
                          [self.selected, {**self.reply, "result": {"_mneme_source": {}}}],
                          [self.selected, {**self.reply, "ok": False,
                                           "error": {"kind": "tool", "message": "secret details"}}]):
            result, calls = self.invoke(responses=responses)
            self.assertEqual(set(result), {"systemMessage"})
            self.assertNotIn("secret", result["systemMessage"])
            self.assertEqual(len(calls), len(responses))

    def test_budget_omits_whole_cards_and_unknown_editions_fail_closed(self):
        entry = self.context["primary"][0]
        entry["summary"] = {"text": "🦋" * 512, "complete": True, "source_bytes": 2048}
        second = {**entry, "id": "00000000000000000000000021"}
        self.context["primary"].append(second)
        output = self.invoke()[0]["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(output.encode()), recall.MAX_CONTEXT)
        self.assertEqual(json.loads(output.splitlines()[1])["omitted_by_hook"], 1)
        self.assertIn(entry["id"], output)
        self.assertNotIn(second["id"], output)
        self.assertIn(self.context["episodes"][0]["id"], output)
        self.context["episodes"][0]["edition_id"] = entry["id"]
        self.assertEqual(set(self.invoke()[0]), {"systemMessage"})
