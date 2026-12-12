"""Model-facing Mneme extension: keep native selection and the real client adapter."""

import io
from itertools import product
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import native
from albedo_test_support import DB_ID, DIGEST, context, entry, reply, selection

ID = "00000000000000000000000001"
GLOBAL_ID = "0000000000000000000000002V"
ASK = {"query": "previous task 🦋", "seen": []}
GET = {"store": "lantern", "id": ID}
SAVE = {"store": "lantern", "summary": "A note", "body": "Its body.", "operation_id": "save-1"}
RECEIPT = {"id": ID, "kind": "note", "readback_status": "verified", "replayed": False,
           "db_id": DB_ID, "operation_id": SAVE["operation_id"]}


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.project = entry(recall=True, write=True)
        self.personal = entry("global", GLOBAL_ID, "any", recall=True)
        self.selection = selection(self.personal, self.project)
        self.context = context()

    def invoke(self, action, data, *responses, cwd=None, raw=None):
        digest = "" if action == "open" else DIGEST
        argv = ["native.py", "--config", "/test/memory.toml", "--cli", "/test/mnemed",
                action, cwd or str(Path.cwd()), digest]
        if raw is None:
            if action not in ("open", "prompt"):
                data = json.dumps(data)
            raw = native.encoded(data) + b"\n"
        stream = io.TextIOWrapper(io.BytesIO())
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                patch.object(sys, "stdout", stream), patch.object(sys, "argv", argv), \
                patch("store_registry.native_bridge", side_effect=responses) as bridge:
            status = native.main()
            stream.flush()
        return status, stream.buffer.getvalue().decode(), bridge.call_args_list

    def test_selected_tools_and_grants_match_dispatch(self):
        for read, write, context_ok, recall in product((False, True), repeat=4):
            grants = dict(read=read, write=write, context=context_ok, recall=recall)
            with self.subTest(**grants):
                owner = entry(**grants)
                selected = selection(owner)
                code, payload, _ = self.invoke("open", "", selected, selected)
                self.assertEqual(code, 0)
                view = json.loads(payload)
                self.assertEqual(view["read"], ["lantern"] if read else [])
                self.assertEqual(view["write"], ["lantern"] if read and write else [])
                self.assertEqual(view["automatic"], read and context_ok and recall)
                for action, args, allowed, result in (
                    ("get", GET, read, {"id": ID, "db_id": DB_ID}),
                    ("recall", {"store": "lantern", "query": "x"}, read, self.context),
                    ("save", SAVE, read and write, RECEIPT),
                ):
                    status, _, calls = self.invoke(action, args, selected, reply(owner, result), selected)
                    self.assertEqual(status, 0 if allowed else 2)
                    self.assertEqual(len([c for c in calls if c.args[1][0] == "call"]), int(allowed))
                status, _, calls = self.invoke("prompt", ASK, selected, *(
                    [reply(owner, self.context)] if view["automatic"] else []), selected)
                self.assertEqual(status, 0)
                self.assertEqual(len(calls), 2 + int(view["automatic"]))

    def test_both_owners_project_first_single_prompt_budget_exact_editions(self):
        sample = self.context["primary"][0]
        self.context["primary"].extend({**sample, "id": f"{i:026}"} for i in range(10, 40))
        status, output, calls = self.invoke("prompt", ASK, self.selection, reply(self.project, self.context),
                                            reply(self.personal, self.context), self.selection)
        self.assertEqual(status, 0)
        self.assertLessEqual(len(output.encode()), native.recall.MAX_CONTEXT)
        self.assertEqual([c.args[1][0] for c in calls], ["select", "call", "call", "select"])
        for request in calls:
            flags = request.args[1]
            self.assertEqual(flags[flags.index("--expected-selection-digest") + 1], DIGEST)
            self.assertNotIn(ASK["query"], str(flags))
        for request, name, ident in zip(calls[1:3], ("lantern", "global"), (DB_ID, GLOBAL_ID)):
            flags = request.args[1]
            self.assertIn("--canonical-only", flags)
            self.assertEqual(flags[flags.index("--store") + 1], name)
            self.assertEqual(flags[flags.index("--operation") + 1], "recall")
            self.assertEqual(request.args[2], {"tool": "recall_context", "arguments": {
                "text": ASK["query"], "expected_db_id": ident, "tags": ["approved"]}})
        rows = [json.loads(line) for line in output.splitlines()[1:]]
        self.assertEqual([r["store"] for r in rows if "store" in r], ["lantern", "global"])
        self.assertTrue(all(r["omitted_by_hook"] > 0 for r in rows if "store" in r))
        self.assertEqual([r["edition_id"] for r in rows if "edition_id" in r],
                         [self.context["episodes"][0]["edition_id"]] * 2)

    def test_core_dedup_requires_matching_store_id_and_complete_summary(self):
        self.project["eligible"]["core"] = True
        summary = self.context["primary"][0]["summary"]["text"]
        card = {"id": ID, "summary": summary, "summary_truncated": False}
        section = {"scope": "lantern", "cards": [card, {**card, "summary_truncated": True}], "outcome": "ok"}
        with patch("core_hook.collect_registry_core", return_value=[section]):
            status, data, _ = self.invoke("open", "", self.selection, self.selection)
        self.assertEqual(status, 0)
        seen = json.loads(data)["seen"]
        self.assertEqual(seen, [["lantern", ID, summary]])
        for text, expected in ((summary, 1), ("previous summary", 2)):
            seen[0][2] = text
            status, answer, _ = self.invoke("prompt", {**ASK, "seen": seen}, self.selection,
                                             reply(self.project, self.context), reply(self.personal, self.context),
                                             self.selection)
            self.assertEqual(status, 0)
            self.assertEqual(answer.count('"lane":"primary"'), expected)

    def test_unavailable_not_empty_no_retry_and_no_misc_or_wrong_project_substitution(self):
        misc = entry("misc", "0000000000000000000000002W", "no-project", recall=True)
        other = entry("other", "0000000000000000000000002X", recall=True)
        selected = selection(misc, other, self.personal, self.project)
        status, output, calls = self.invoke("prompt", ASK, selected, TimeoutError("private diagnostic"),
                                            reply(self.personal, self.context), selected)
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 4)
        self.assertEqual(json.loads(output.splitlines()[1])["outcome"], "unavailable, not empty")
        self.assertIn('"store":"global"', output)
        self.assertNotIn("private diagnostic", output)
        selected = selection(misc, self.personal, default="misc")
        status, output, calls = self.invoke("prompt", ASK, selected, reply(self.personal, self.context), selected)
        self.assertEqual((status, len(calls)), (0, 3))
        self.assertNotIn("misc", output)

    def test_rejects_malformed_and_oversized_input_before_native_selection(self):
        for action, bad in [
            ("get", {**GET, "id": 123}), ("get", {**GET, "cwd": "/elsewhere"}),
            ("prompt", {**ASK, "query": "🦋"*2049}), ("prompt", {**ASK, "seen": ["x"]}),
            ("recall", {"store": "missing", "query": "  "}), ("save", {**SAVE, "body": None}),
            ("save", {**SAVE, "body": "x"*16385}), ("save", {**SAVE, "summary": "\0"}),
            ("save", {**SAVE, "operation_id": "a b"}), ("save", {**SAVE, "tool": "forget"}),
            ("save", {**SAVE, "db": "project"}), ("save", {**SAVE, "store": "../project"}),
        ]:
            with self.subTest(action=action, fields=list(bad)):
                status, _, calls = self.invoke(action, bad)
                self.assertEqual((status, calls), (2, []))
        for raw in (b'"unterminated"', b'"'+b'x'*native.MAX_REQUEST+b'"\n',
                    native.encoded('{"id":"a","id":"b","store":"global"}') + b'\n'):
            self.assertEqual(self.invoke("get", None, raw=raw)[::2], (2, []))
        self.assertEqual(self.invoke("get", GET, cwd="/../")[::2], (2, []))

    def test_no_read_leak_or_write_on_selection_drift_or_unknown_store(self):
        changed = {**self.selection, "digest": "b" * 64}
        result = {"db_id": DB_ID, "id": ID, "body": "sensitive"}
        for responses in ([changed], [self.selection, reply(self.project, result), changed],
                          [self.selection, reply(self.project, {**result, "id": GLOBAL_ID})],
                          [self.selection, reply(self.project, {**result, "db_id": GLOBAL_ID})],
                          [self.selection, reply(self.project, {**result, "_mneme_source": {}})]):
            status, answer, calls = self.invoke("get", GET, *responses)
            self.assertEqual(status, 1)
            self.assertNotIn("sensitive", answer)
            self.assertEqual(len(calls), len(responses))
        for selected in (changed, selection(self.personal)):
            status, answer, calls = self.invoke("save", SAVE, selected)
            self.assertEqual((status, len(calls)), (2, 1))
            self.assertIn("did not send", answer)

    def test_verified_save_requires_matching_receipt_and_never_blindly_retries(self):
        for response in [TimeoutError("secret"), *(
                reply(self.project, {**RECEIPT, key: bad}) for key, bad in
                (("readback_status", "unknown"), ("operation_id", "other"), ("db_id", GLOBAL_ID),
                 ("id", None), ("replayed", 1), ("kind", "episode")))]:
            status, answer, calls = self.invoke("save", SAVE, self.selection, response)
            self.assertEqual((status, answer), (1, native.SAVE_UNKNOWN))
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1].args[2], {"tool": "save/verified", "arguments": {
                "db": "notes", "expected_db_id": DB_ID,
                "payload": {key: value for key, value in SAVE.items() if key != "store"}}})
