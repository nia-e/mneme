"""Disposable auxiliary stores and injected owners/models; no live calls."""
import json
import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import stewardship as subject
from librarian_policy import LibrarianBudget, IDLE_SECONDS
from tag_context import TagContext

from fixture_stewardship import DB, A, B, C, FP, GUIDE, context, target

class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"journal"
        self.budget=LibrarianBudget()

    def journal(self,**kwargs):
        return subject.Journal(DB,root=self.root,now=100000,**kwargs)

    def test_absent_inspection_does_not_create_state(self):
        self.assertEqual(subject.inspect(DB,root=self.root)["outcome"],"absent")
        self.assertFalse(self.root.exists())

    def test_reopen_lease_and_identity(self):
        with self.journal() as journal:
            journal.enqueue([A]);journal.page([B],"continuation")
            with self.assertRaises(BlockingIOError):self.journal()
        with self.journal() as journal:
            self.assertEqual(journal.get("cursor"),"continuation")
            self.assertEqual(journal.candidates(GUIDE,2),[B,A])
        self.assertEqual(subject.inspect(DB,root=self.root)["outcome"],"available")

    def test_unknown_and_corrupt_are_not_reinitialized(self):
        self.root.mkdir()
        path=self.root/(DB+".sqlite3")
        for blob in (b"not sqlite",b""):
            path.write_bytes(blob)
            with self.assertRaises((ValueError,sqlite3.Error)):self.journal()
            self.assertEqual(path.read_bytes(),blob)
        path.unlink()
        with closing(sqlite3.connect(path)) as db:db.execute("CREATE TABLE precious(value TEXT)")
        before=path.read_bytes()
        with self.assertRaises(ValueError):self.journal()
        self.assertEqual(path.read_bytes(),before)

    def test_wrong_owner_and_hardlink_fail_without_reset(self):
        with self.journal() as journal:journal.put("owner",B)
        before=(self.root/(DB+".sqlite3")).read_bytes()
        with self.assertRaises(ValueError):self.journal()
        self.assertEqual((self.root/(DB+".sqlite3")).read_bytes(),before)
        (self.root/(DB+".sqlite3")).unlink()
        with self.journal():pass
        import os
        os.link(self.root/(DB+".sqlite3"),self.root/"alias")
        with self.assertRaises(ValueError):self.journal()

    def test_symlink_aliases_refuse_and_current_inspection_is_read_only(self):
        with self.journal() as journal:
            journal.enqueue([A])
            before=journal.path.read_bytes()
            self.assertEqual(subject.inspect(DB,root=self.root)["outcome"],"available")
            self.assertEqual(journal.path.read_bytes(),before)
        alias=self.root.parent/"alias";alias.symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(ValueError):subject.Journal(DB,root=alias)
        (self.root/(B+".sqlite3")).symlink_to(self.root/(DB+".sqlite3"))
        with self.assertRaises(ValueError):subject.Journal(B,root=self.root)

    def test_cold_share_dirty_and_policy_cursor_are_separate(self):
        with self.journal() as journal:
            journal.page([A,B],"cold-progress")
            journal.enqueue([C]);journal.mark(A,FP,GUIDE,"noop")
            journal.mark(B,FP,GUIDE,"unresolved")
            self.assertTrue(journal.examined(B,FP,GUIDE))
            journal.candidates("c"*64,2)
            self.assertEqual(journal.get("cursor"),"cold-progress")
            self.assertFalse(journal.examined(B,FP,"c"*64))
            journal.page([A,B],None)
            selected=journal.candidates("c"*64,2)
            self.assertEqual(selected[0],A)
            self.assertEqual(len(selected),2)

    def test_finished_cold_sweep_has_cooldown_not_restart(self):
        with self.journal() as journal:
            journal.page([A],None)
            journal.mark(A,FP,GUIDE,"unresolved")
            self.assertFalse(journal.needs_page())
            self.assertEqual(journal.candidates(GUIDE,4),[])

    def test_interrupted_assessment_preserves_unknown_usage_without_blocking_other_work(self):
        with self.journal() as journal:
            token=journal.reserve([target()],GUIDE)
            self.assertIsNotNone(token)
        with self.journal() as journal:
            journal.recover()
            self.assertFalse(journal.examined(A,FP,GUIDE))
            self.assertTrue(journal.deferred(A,FP,GUIDE))
            self.assertEqual(journal.db.execute("SELECT outcome FROM work WHERE id=?",(A,)).fetchone()[0],
                             "interrupted_assessment")
            self.assertIsNotNone(journal.reserve([target(B)],GUIDE))
            row=journal.db.execute("SELECT * FROM usage").fetchone()
            self.assertEqual(row["unknown"],1)
            self.assertEqual((row["attempts"],row["input"],row["output"]),(2,0,0))

    def test_known_usage_and_native_rounds_are_owner_shared(self):
        with self.journal() as journal:
            self.assertTrue(journal.reserve_native(self.budget))
            self.assertFalse(journal.reserve_native(self.budget))
            token=journal.reserve([target()],GUIDE)
            self.assertTrue(journal.settle(token,{"provider_attempt":True,"usage":{"input_tokens":700,"output_tokens":50}}))
        with self.journal() as journal:
            row=journal.db.execute("SELECT * FROM usage").fetchone()
            self.assertEqual((row["attempts"],row["input"],row["output"],row["native_rounds"]),(1,700,50,1))

    def test_unknown_or_malformed_usage_settles_once_without_fabricated_totals(self):
        with self.journal() as journal:
            for usage in (None,{"input_tokens":"unknown","output_tokens":1},
                          {"input_tokens":10**100,"output_tokens":1}):
                token=journal.reserve([target()],GUIDE)
                self.assertIsNotNone(token)
                result={"provider_attempt":True,"usage":usage}
                self.assertTrue(journal.settle(token,result))
                before=tuple(journal.db.execute("SELECT attempts,input,output,unknown FROM usage").fetchone())
                self.assertFalse(journal.settle(token,result))
                after=tuple(journal.db.execute("SELECT attempts,input,output,unknown FROM usage").fetchone())
                self.assertEqual(after,before)
                self.assertEqual(after[1:],(0,0,1))
            self.assertEqual(after[0],3)

    def test_unsettled_claim_prevents_overlap_not_independent_later_work(self):
        with self.journal() as journal:
            first=journal.reserve([target()],GUIDE)
            self.assertIsNotNone(first)
            self.assertIsNone(journal.reserve([target(B)],GUIDE))
            self.assertTrue(journal.settle(first,{"provider_attempt":True,"usage":None}))
            self.assertIsNotNone(journal.reserve([target(B)],GUIDE))

    def test_native_cadence_survives_reopen_without_paid_attempt_quota(self):
        for index in range(128):
            now=100000+index*self.budget.native_seconds
            with subject.Journal(DB,root=self.root,now=now) as journal:
                journal.enqueue([A])
                self.assertTrue(journal.reserve_native(self.budget))
            with subject.Journal(DB,root=self.root,now=now) as journal:
                self.assertFalse(journal.reserve_native(self.budget))
        usage=subject.inspect(DB,root=self.root)["usage"]
        self.assertEqual(usage["native_rounds"],128)
        self.assertEqual(usage["attempts"],0)

    def test_idle_probe_backoff_is_durable_bounded_and_not_a_work_fence(self):
        with self.journal() as journal:
            journal.page([],None)
        accepted=[]
        for index in range(int(4*IDLE_SECONDS/self.budget.native_seconds)):
            now=100000+index*self.budget.native_seconds
            with subject.Journal(DB,root=self.root,now=now) as journal:
                if journal.reserve_native(self.budget):
                    accepted.append(now)
                self.assertLessEqual(float(journal.get("probe_delay")),IDLE_SECONDS)
        self.assertLess(len(accepted),12)
        self.assertEqual(accepted[1]-accepted[0],self.budget.native_seconds)
        self.assertEqual(accepted[2]-accepted[1],2*self.budget.native_seconds)
        self.assertEqual(accepted[-1]-accepted[-2],IDLE_SECONDS)
        with subject.Journal(DB,root=self.root,now=now+self.budget.native_seconds) as journal:
            self.assertLess(journal.now,float(journal.get("next_probe")))
            journal.enqueue([B])
            self.assertTrue(journal.reserve_native(self.budget))

    def test_candidate_enumeration_does_not_spend_persisted_fairness_turn(self):
        with self.journal() as journal:
            journal.page([A],None);journal.enqueue([B])
            self.assertEqual(journal.candidates(GUIDE,2),[A,B])
            self.assertEqual(journal.candidates(GUIDE,2),[A,B])
            journal.served(A)
        with self.journal() as journal:
            self.assertEqual(journal.candidates(GUIDE,2),[B,A])
            self.assertEqual(journal.candidates(GUIDE,2),[B,A])

    def test_unknown_ack_is_history_not_reconstructed_success(self):
        with self.journal() as journal:
            seq=journal.intent(target(),GUIDE,["rust","people"])
        with self.journal() as journal:
            journal.recover()
            self.assertEqual(journal.db.execute("SELECT status FROM intents WHERE seq=?",(seq,)).fetchone()[0],"unknown")
            self.assertFalse(journal.examined(A,FP,GUIDE))
            self.assertTrue(journal.deferred(A,FP,GUIDE))
            # Fresh content can be assessed, but this never updates old history.
            self.assertFalse(journal.examined(A,"c"*64,GUIDE))
            journal.mark(A,"c"*64,GUIDE,"noop")
            self.assertEqual(subject.inspect(DB,root=self.root)["actions"][0]["status"],"unknown")


class FakeOwner:
    ids=[A]
    writes=[]
    lost=False
    changed=False
    reads=[]
    authorizations=0
    def __init__(self,*_):
        self.db_id=DB;self.deadline=time.monotonic()+15;self.remaining_bytes=64000
    def __enter__(self):return self
    def __exit__(self,*_):pass
    def authorize(self):type(self).authorizations+=1
    def page(self,cursor,limit):return self.ids[:limit],None
    def target(self,identifier):
        self.reads.append(identifier)
        self.remaining_bytes-=256
        fp="c"*64 if self.changed else FP
        return target(identifier,fp),fp
    def retag(self,node,tags,guards):
        self.writes.append((node,tags,guards))
        if self.lost:raise TimeoutError()
        return {"db_id":DB,"id":node["id"],"tags":tags,"changed":tags!=node["tags"]}


class FakeRuntime:
    calls=0
    mode="noop"
    def __init__(self):
        self.batches=[];self.timeouts=[]
    def steward(self,targets,context,*,timeout=45):
        self.calls+=1
        self.batches.append([t["id"] for t in targets]);self.timeouts.append(timeout)
        if self.mode=="unknown":return {"provider_attempt":True,"usage":None,"decisions":None}
        if self.mode=="crash":raise RuntimeError()
        return {"provider_attempt":True,"usage":{"input_tokens":100,"output_tokens":10},
                "decisions":[{"id":t["id"],"disposition":self.mode,
                    "tags":["rust","people"] if self.mode=="retag" else t["tags"]} for t in targets]}


class StepTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.config={"tag_stewardship":True,"recording_mode":"automatic","memory_mode":"async",
            "reader_model":"gpt-6.1-sol","librarian_effort":"medium"}
        self.runtime=FakeRuntime();self.accounts=[]
        self.now=100000
        FakeOwner.writes=[];FakeOwner.lost=False;FakeOwner.changed=False;FakeOwner.ids=[A]
        FakeOwner.reads=[];FakeOwner.authorizations=0
        p=patch.object(subject.time,"time",lambda:self.now);p.start();self.addCleanup(p.stop)
        for name,value in (("journal_root",lambda:self.root),("NativeOwner",FakeOwner)):
            p=patch.object(subject,name,value);p.start();self.addCleanup(p.stop)
        p=patch("tag_context.collect",return_value=context());p.start();self.addCleanup(p.stop)

    def step(self,allowed=lambda:True,reserve=lambda _:True):
        return subject.step(self.config,"session",self.runtime,reserve,
            lambda key,result:(self.accounts.append((key,result)) or True),allowed=allowed)

    def resume(self,identifier=A):
        with subject.Journal(DB) as journal:
            journal.put("next_batch",0)
            journal.enqueue([identifier])

    def test_disabled_means_no_native_journal_or_model(self):
        self.config["recording_mode"]="off"
        with patch.object(subject,"NativeOwner") as native:
            self.assertFalse(self.step());native.assert_not_called()
        self.assertEqual(list(self.root.iterdir()),[])
        self.assertEqual(self.runtime.calls,0)

    def test_noop_and_unresolved_are_stable_without_repeated_model(self):
        for mode in ("noop","unresolved"):
            self.runtime.mode=mode
            self.assertTrue(self.step())
            calls=self.runtime.calls
            self.resume()
            self.assertFalse(self.step())
            self.assertEqual(self.runtime.calls,calls)
            with subject.Journal(DB) as journal:
                journal.db.execute("DELETE FROM work");journal.put("next_batch",0);journal.put("next_sweep",0)

    def test_retag_guarded_once_and_lost_ack_never_blind_replay(self):
        self.runtime.mode="retag";FakeOwner.lost=True
        self.assertTrue(self.step());self.assertEqual(len(FakeOwner.writes),1)
        self.assertEqual(subject.inspect(DB)["actions"][0]["status"],"unknown")
        self.resume();self.assertFalse(self.step());self.assertEqual(len(FakeOwner.writes),1)
        FakeOwner.changed=True;self.resume();self.assertTrue(self.step())
        self.assertEqual(len(FakeOwner.writes),2)
        self.assertEqual(subject.inspect(DB)["actions"][-1]["status"],"unknown")

    def test_checked_ack_is_success(self):
        self.runtime.mode="retag"
        self.assertTrue(self.step())
        self.assertEqual(subject.inspect(DB)["actions"][0]["status"],"applied")

    def core_target(self, owner, identifier):
        node = target(identifier)
        if identifier == A:
            node["tags"].append("core")
        return node, FP

    def core_decisions(self, targets, _context):
        self.runtime.calls += 1
        self.runtime.batches.append([node["id"] for node in targets])
        return {"provider_attempt":True,"usage":{"input_tokens":100,"output_tokens":10},
                "decisions":[{"id":node["id"],"disposition":"retag","tags":[*node["tags"],"people"]} for node in targets]}

    def test_core_cleanup_default_allows_protected_preserving_tags_but_false_filters(self):
        with patch.object(FakeOwner, "target", lambda owner, identifier: self.core_target(owner, identifier)), patch.object(self.runtime, "steward", self.core_decisions):
            self.assertTrue(self.step())
            self.assertEqual(len(FakeOwner.writes), 1)
            self.assertIn("core", FakeOwner.writes[0][1])
        # Fresh independent journal exercises strict filtering without changing
        # existing historical receipts or model accounting.
        self.now += 86400
        self.config["core_cleanup"] = False
        FakeOwner.ids = [A, B]
        self.resume(A)
        self.resume(B)
        before = len(FakeOwner.writes)
        with patch.object(FakeOwner, "target", lambda owner, identifier: self.core_target(owner, identifier)), patch.object(self.runtime, "steward", self.core_decisions):
            self.assertTrue(self.step())
        self.assertEqual(self.runtime.batches[-1], [B])
        self.assertEqual([row[0]["id"] for row in FakeOwner.writes[before:]], [B])

    def test_core_cleanup_policy_changed_during_assessment_never_dispatches(self):
        def narrow(targets, ctx):
            result = self.core_decisions(targets, ctx)
            self.config["core_cleanup"] = False
            return result
        with patch.object(FakeOwner, "target", lambda owner, identifier: self.core_target(owner, identifier)), patch.object(self.runtime, "steward", narrow):
            self.assertTrue(self.step())
        self.assertEqual(FakeOwner.writes, [])
        self.assertEqual(len(self.accounts), 1)
        self.assertEqual(subject.inspect(DB)["actions"], [])

    def test_dispatch_cannot_bypass_core_cleanup_or_membership_locus(self):
        core = target()
        core["tags"].append("core")
        with self.assertRaises(ValueError):
            subject._require_background_retag({"core_cleanup":False}, core, ["core","people"])
        for node, tags in ((core,["people"]),(target(),["core","people"])):
            with self.assertRaises(ValueError):
                subject._require_background_retag({}, node, tags)
        for alias in ("Core", "core_", "core:", "ordinary/tag"):
            with self.assertRaises(ValueError):
                subject._require_background_retag({}, target(), [alias])
        subject._require_background_retag({}, core, ["core","people"])
        subject._require_background_retag({"core_cleanup":False}, target(), ["people"])

    def test_provider_unknown_is_charged_and_not_repeated(self):
        self.runtime.mode="crash"
        self.assertTrue(self.step())
        self.assertEqual(len(self.accounts),1)
        self.assertEqual(subject.inspect(DB)["usage"]["unknown"],1)
        self.resume();self.assertFalse(self.step());self.assertEqual(self.runtime.calls,1)

    def test_valid_decision_with_unknown_usage_is_applied_once(self):
        self.runtime.mode="retag"
        original=self.runtime.steward
        def unknown_usage(targets,ctx):
            return {**original(targets,ctx),"usage":None}
        with patch.object(self.runtime,"steward",unknown_usage):
            self.assertTrue(self.step())
        self.assertEqual(len(FakeOwner.writes),1)
        self.assertEqual(subject.inspect(DB)["actions"][0]["status"],"applied")
        self.assertEqual(subject.inspect(DB)["usage"]["unknown"],1)
        self.resume()
        self.assertFalse(self.step())
        self.assertEqual((self.runtime.calls,len(FakeOwner.writes)),(1,1))

    def test_interrupted_assessment_does_not_block_independent_target_next_cadence(self):
        self.runtime.mode="crash"
        self.assertTrue(self.step())
        for _ in range(8):
            self.assertFalse(self.step())
        self.assertEqual(self.runtime.calls,1)
        self.now+=LibrarianBudget().native_seconds
        with subject.Journal(DB) as journal:
            journal.enqueue([B])
        self.runtime.mode="retag"
        self.assertTrue(self.step())
        self.assertEqual(self.runtime.batches,[[A],[B]])
        self.assertEqual([row[0]["id"] for row in FakeOwner.writes],[B])
        self.assertEqual(subject.inspect(DB)["usage"]["unknown"],1)
        self.assertFalse(self.step())
        self.assertEqual(self.runtime.calls,2)

    def test_foreground_priority_and_failed_session_admission(self):
        self.assertFalse(self.step(allowed=lambda:False));self.assertEqual(self.runtime.calls,0)
        self.assertFalse(self.step(reserve=lambda _:False));self.assertEqual(self.runtime.calls,0)

    def test_same_state_unknown_ack_reassesses_later_without_rewriting_history(self):
        self.runtime.mode="retag";FakeOwner.lost=True
        self.assertTrue(self.step())
        with subject.Journal(DB) as journal:
            journal.put("next_batch",0)
            journal.db.execute("UPDATE work SET retry_after=1")
        self.runtime.mode="noop";FakeOwner.lost=False
        self.assertTrue(self.step())
        self.assertEqual(self.runtime.calls,2)
        self.assertEqual(len(FakeOwner.writes),1)
        self.assertEqual(subject.inspect(DB)["actions"][0]["status"],"unknown")

    def test_invalid_cold_head_defers_and_next_candidate_progresses(self):
        FakeOwner.ids=[A,B]
        original=FakeOwner.target
        def get(owner,identifier):
            if identifier==A:raise ValueError("deleted or malformed")
            return original(owner,identifier)
        with patch.object(FakeOwner,"target",get):self.assertTrue(self.step())
        with subject.Journal(DB) as journal:
            self.assertEqual(journal.db.execute("SELECT outcome FROM work WHERE id=?",(A,)).fetchone()[0],"read_deferred")
            self.assertEqual(journal.db.execute("SELECT outcome FROM work WHERE id=?",(B,)).fetchone()[0],"noop")

    def test_resource_defer_is_not_semantic_abstention_and_effort_can_reopen(self):
        original=FakeOwner.target
        def get(owner,identifier):
            node,fp=original(owner,identifier);node["summary"]="detail "*1600
            return node,fp
        self.config["librarian_effort"]="low"
        with patch.object(FakeOwner,"target",get):
            self.assertFalse(self.step());self.assertEqual(self.runtime.calls,0)
            with subject.Journal(DB) as journal:
                row=journal.db.execute("SELECT * FROM work WHERE id=?",(A,)).fetchone()
                self.assertEqual(row["outcome"],"resource_deferred")
                self.assertFalse(journal.examined(A,FP,row["guide"]))
            self.config["librarian_effort"]="high";self.resume()
            self.assertTrue(self.step());self.assertEqual(self.runtime.calls,1)

    def test_empty_passes_cannot_use_up_fresh_dirty_work(self):
        self.assertTrue(self.step())
        initial=subject.inspect(DB)["usage"]
        for _ in range(128):
            self.now+=IDLE_SECONDS
            self.assertFalse(self.step())
        self.assertEqual(self.runtime.calls,1)
        # A new session reuses the same owner journal, cadence and history.
        self.now+=LibrarianBudget().native_seconds
        self.resume(B)
        self.assertTrue(self.step())
        self.assertEqual(self.runtime.batches,[[A],[B]])
        usage=subject.inspect(DB)["usage"]
        self.assertGreater(usage["native_rounds"],128)
        self.assertEqual((usage["attempts"],usage["input"],usage["output"]),
            (initial["attempts"]+1,initial["input"]+100,initial["output"]+10))

    def test_changed_guide_is_detected_after_idle_probe_cooldown(self):
        self.assertTrue(self.step())
        for _ in range(8):
            self.now+=IDLE_SECONDS
            self.assertFalse(self.step())
        with subject.Journal(DB) as journal:
            next_probe=float(journal.get("next_probe"))
            self.assertEqual(next_probe-self.now,IDLE_SECONDS)
            before_guide=journal.get("guide")
        text="Prefer precise topic names supported by each summary."
        changed=TagContext(True,"available",DB,json.dumps({"id":C,"content_fingerprint":"c"*64,
            "text":text,"text_sha256":hashlib.sha256(text.encode()).hexdigest()}),context().vocabulary_json,10)
        with patch("tag_context.collect",return_value=changed):
            self.now=next_probe
            self.assertFalse(self.step())  # Discover policy change without stale-content inference.
            with subject.Journal(DB) as journal:
                self.assertNotEqual(journal.get("guide"),before_guide)
                self.assertTrue(journal.has_work())
            self.now+=LibrarianBudget().native_seconds
            self.assertTrue(self.step())
        self.assertEqual(self.runtime.batches,[[A],[A]])

    def test_large_summaries_fair_at_native_and_model_admission_across_reopens(self):
        cold=[f"{index:026d}" for index in range(1,33)]
        hot=f"{100:026d}"
        FakeOwner.ids=cold
        original_init=FakeOwner.__init__
        original_target=FakeOwner.target
        def get(owner,identifier):
            node,fp=original_target(owner,identifier)
            if identifier==hot:
                fp=hashlib.sha256(str(self.now).encode()).hexdigest()
                node["content_fingerprint"]=fp
            node["summary"]="x"*7168
            owner.remaining_bytes-=len(subject.encoded(node))-256
            return node,fp
        # Exercise both one native slot and several native slots with one
        # actual model slot. Each step closes/reopens the owner journal.
        for read_bytes in (2*len(subject.encoded({**target(),"summary":"x"*7168}))-1,65536):
            with self.subTest(read_bytes=read_bytes):
                with subject.Journal(DB) as journal:
                    journal.db.execute("DELETE FROM work")
                    journal.put("cursor","");journal.put("next_sweep",0)
                    journal.put("next_batch",0);journal.put("next_lane","cold")
                    journal.enqueue([hot])
                def init(owner,*args):
                    original_init(owner,*args);owner.remaining_bytes=read_bytes
                self.runtime.batches.clear();FakeOwner.reads=[]
                with patch.object(FakeOwner,"__init__",init),patch.object(FakeOwner,"target",get):
                    for index in range(4):
                        self.now+=LibrarianBudget().native_seconds
                        with subject.Journal(DB) as journal:journal.enqueue([hot])
                        # Changing hot content keeps hot work genuinely pending.
                        FakeOwner.changed=bool(index%2)
                        first_read=len(FakeOwner.reads)
                        self.assertTrue(self.step())
                        expected=cold[index//2] if index%2==0 else hot
                        self.assertEqual(FakeOwner.reads[first_read],expected)
                        self.assertEqual(self.runtime.batches[-1],[expected])

    def test_examined_cold_scan_and_oversized_head_leave_hot_room(self):
        # Stable no-op/unresolved cold heads count as actual scan progress;
        # they cannot keep buying the first read while dirty work waits.
        for mode in ("noop","unresolved"):
            with self.subTest(mode=mode):
                self.runtime.mode=mode
                FakeOwner.ids=[A]
                self.resume(A)
                FakeOwner.changed=not FakeOwner.changed
                self.assertTrue(self.step())
                with subject.Journal(DB) as journal:
                    journal.page([A],None);journal.enqueue([B]);journal.put("next_lane","cold")
                original=FakeOwner.target
                def single(owner,identifier):
                    node,fp=original(owner,identifier)
                    owner.remaining_bytes=16000
                    return node,fp
                self.now+=LibrarianBudget().native_seconds
                with patch.object(FakeOwner,"target",single):
                    self.assertFalse(self.step())
                    self.now+=LibrarianBudget().native_seconds
                    self.assertTrue(self.step())
                self.assertEqual(self.runtime.batches[-1],[B])
        # Individually unrepresentable cold content is deferred, not called a
        # semantic abstention and not allowed to trap the other lane.
        self.config["librarian_effort"]="low"
        with subject.Journal(DB) as journal:
            journal.page([A],None);journal.enqueue([B]);journal.put("next_lane","cold")
        original=FakeOwner.target
        def oversized(owner,identifier):
            node,fp=original(owner,identifier)
            if identifier==A:
                node["summary"]="x"*(16*1024);owner.remaining_bytes=16000
            return node,fp
        with patch.object(FakeOwner,"target",oversized):
            self.now+=LibrarianBudget().native_seconds
            self.assertFalse(self.step())
            with subject.Journal(DB) as journal:
                self.assertEqual(journal.db.execute("SELECT outcome FROM work WHERE id=?",(A,)).fetchone()[0],"resource_deferred")
            self.now+=LibrarianBudget().native_seconds
            self.assertTrue(self.step())
        self.assertEqual(self.runtime.batches[-1],[B])

    def test_high_usage_and_unknown_do_not_block_inference_or_erase_history(self):
        for unknown in (0,1):
            with self.subTest(unknown=unknown):
                with subject.Journal(DB) as journal:
                    epoch=int(self.now//subject.DAY)
                    journal.db.execute("INSERT OR IGNORE INTO usage(epoch) VALUES(?)",(epoch,))
                    journal.db.execute("UPDATE usage SET attempts=?,input=?,output=?,unknown=? WHERE epoch=?",
                        (10**9,10**12,10**11,unknown,epoch))
                    journal.enqueue([B]);journal.put("next_batch",0)
                    before=tuple(journal.db.execute("SELECT attempts,input,output,unknown FROM usage WHERE epoch=?",(epoch,)).fetchone())
                self.runtime.mode="retag"
                FakeOwner.changed=bool(unknown)
                before_calls=self.runtime.calls
                before_writes=len(FakeOwner.writes)
                self.assertTrue(self.step())
                self.assertIn(B,FakeOwner.reads)
                self.assertEqual(self.runtime.calls,before_calls+1)
                self.assertGreater(len(FakeOwner.writes),before_writes)
                with subject.Journal(DB) as journal:
                    after=tuple(journal.db.execute("SELECT attempts,input,output,unknown FROM usage WHERE epoch=?",(epoch,)).fetchone())
                    self.assertEqual(after,(before[0]+1,before[1]+100,before[2]+10,before[3]))

    def test_native_io_deadline_does_not_shorten_existing_provider_deadline(self):
        for effort in ("low","medium","high"):
            self.config["librarian_effort"]=effort
            self.resume()
            self.assertTrue(self.step())
            self.assertEqual(self.runtime.timeouts[-1],45)


class NativeOwnerTests(unittest.TestCase):
    def test_real_host_adapter_uses_complete_summary_and_strong_owner_guards(self):
        from service import ConnectConfig
        from target_policy import TargetPolicy
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);service_path=root/"service.json";service_path.write_text("{}")
            database=root/".mneme/codex-memory.db"
            policy=TargetPolicy("project","project",str(database),None,str(root),str(service_path))
            service=ConnectConfig("http://127.0.0.1:12345/","project",str(database))
            calls=[]
            class Client:
                timeout=1
                def connect(self):return self
                def close(self):pass
                def owner_capabilities(self):return {"retag_content_guards":True,"tag_vocabulary":True}
                def call_tool(self,name,args):
                    calls.append((name,args))
                    if name=="databases":return [{"db":"project","name":"project","state":"open","configured_path":str(database),"db_id":DB}]
                    if name=="get":return {**target(),"db_id":DB,"status":"active","memory_kind":{"kind":"semantic"},
                        "summary":"s"*4096,"summary_truncated":False,"content_fingerprint_codec":subject.CODEC}
                    if name=="retag":return {"db_id":DB,"id":A,"tags":args["tags"],"changed":True}
            config={"service_config":service_path,"project_root":root}
            with patch("target_policy.policy_for",return_value=(policy,service)),patch("mcp_client.McpClient",return_value=Client()):
                with subject.NativeOwner(config,LibrarianBudget()) as owner:
                    owner.authorize();node,fp=owner.target(A)
                    self.assertEqual(len(node["summary"]),4096)
                    receipt=owner.retag(node,["rust","people"],[{"id":B,"content_fingerprint":GUIDE}])
                    self.assertEqual(subject._acknowledgement(receipt,DB,node,["people","rust"]),"applied")
            self.assertEqual(calls[1],("get",{"db":"project","expected_db_id":DB,"id":A,"body":False}))
            self.assertEqual(calls[2][1]["expected_content_fingerprint"],FP)
            self.assertEqual(calls[2][1]["guard_nodes"],[{"id":B,"content_fingerprint":GUIDE}])

    def test_old_or_malformed_owner_capabilities_fail_without_catalog_fallback(self):
        owner=object.__new__(subject.NativeOwner);owner.remaining_bytes=4096
        from unittest.mock import Mock
        owner.client=Mock()
        for result in ({},{"retag_content_guards":1,"tag_vocabulary":True}):
            owner.client.owner_capabilities.return_value=result
            with self.assertRaises(ValueError):owner.authorize()
        owner.client.list_tools.assert_not_called()


if __name__=="__main__":unittest.main()
