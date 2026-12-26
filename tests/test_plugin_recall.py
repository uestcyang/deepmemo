"""Offline plugin regressions. Only synthetic data and mocked HTTP are used."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import deepmemo_plugin as plugin


def hit(text="value", **kwargs):
    return {"text": text, "score": 0.73125, **kwargs}


def profile(value):
    return io.BytesIO(json.dumps({"profile": value}).encode())


class RecallTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"DEEPMEMO_INSTANCE": "", "HM_MEMCON_BANDIT": "0",
                                      "DEEPMEMO_URL": "https://example.invalid"})
        env.start()
        self.addCleanup(env.stop)
        post = patch.object(plugin, "_http_post", return_value={"results": []})
        self.post = post.start()
        self.addCleanup(post.stop)
        get = patch.object(plugin.urllib.request, "urlopen", side_effect=OSError)
        self.get = get.start()
        self.addCleanup(get.stop)
        self.p = plugin.DeepMemoryProvider()
        self.assertFalse(self.p._memcon_enabled())

    def test_same_query_correction_and_miss(self):
        self.post.return_value = {"results": [hit("old value", status="current")]}
        self.assertIn("old value", self.p.prefetch("lookup"))
        self.post.return_value = {"results": [hit("updated value", status="current")]}
        block = self.p.prefetch("lookup")
        self.assertIn("updated value", block)
        self.assertNotIn("old value", block)
        self.post.return_value = None
        self.assertEqual(self.p.prefetch("lookup"), "")
        self.post.return_value = {"results": [hit("restored value")]}
        self.assertIn("restored value", self.p.prefetch("lookup"))
        self.assertEqual(self.post.call_count, 8)  # two lanes per nonempty query

    def test_empty_and_weak_results(self):
        self.assertEqual(self.p.prefetch(" "), "")
        self.post.assert_not_called()
        self.assertEqual(self.p.prefetch("missing"), "")
        self.assertEqual(self.p._format_recall([hit(score=0.1)]), "")
        self.assertIn("偏弱", self.p._format_recall([hit(score=0.38)]))

    def test_shared_prefix_survives_both_lanes_and_rendering(self):
        prefix = "x" * 401
        a = hit(prefix + "first", fact_key="item::value", status="current")
        b = hit(prefix + "second", payload={"fact_key": "item::value", "status": "retired"})
        self.post.side_effect = lambda url, payload, *args, **kw: {
            "results": [b] if "kinds" in payload else [a]}
        block = self.p.prefetch("lookup")
        for word in ("first", "second", "⚡同槽多版本", "历史记录（retired", "非实时核验"):
            self.assertIn(word, block)
        self.assertNotIn("本会话第2次", block)
        self.assertEqual(len(self.p._hit_counts), 2)

    def test_lane_duplicates_are_not_conflicts(self):
        a = hit(fact_key="topic::item", id="one")
        both = [a, {**a, "score": 0.77}]
        merged, _ = self.p._quota_merge(both, both)
        self.assertEqual(len(merged), 1)
        block = self.p._format_recall(both)
        self.assertNotIn("同槽多版本", block)
        self.assertNotIn("[M2]", block)

    def test_different_ids_preserve_same_text_versions(self):
        block = self.p._format_recall([
            hit(id="one", payload={"subject": "topic", "slot": "item", "status": "current"}),
            hit(id="two", fact_key="topic::item", status="retired")])
        self.assertIn("[M2]", block)
        self.assertEqual(block.count("⚡同槽多版本"), 2)

    def test_scope_separates_common_from_private(self):
        a = hit(fact_key="item::value")
        block = self.p._format_recall([a, {**a, "common": True}])
        self.assertIn("[M2]", block)
        self.assertNotIn("同槽多版本", block)

    def test_conflict_flag_survives_quota(self):
        self.p.MAX_RECALL = 1
        merged, n = self.p._quota_merge([hit("one", fact_key="a::b")],
                                         [hit("two", fact_key="a::b")])
        self.assertEqual(n, 1)
        self.assertIn("⚡同槽多版本", self.p._format_recall(merged, n))

    def test_time_source_status_and_score(self):
        a = hit(payload={"status": "current", "instance": "sample", "machine": "host",
                         "ts_iso": "2001-02-03T04:05:06Z"})
        block = self.p._format_recall([a, hit("change", status="transition"),
                                      hit("event", status="episodic")])
        for field in ("2001-02-03T04:05:06Z", "sample@host", "相似度 0.73125",
                      "历史变更", "历史记录（episodic", "来源未知", "时间未知", "库内未被取代"):
            self.assertIn(field, block)
        self.assertIn("本会话第2次", self.p._format_recall([a]))
        for text in (self.p.system_prompt_block(), block):
            self.assertIn("不增加事实可信度", text)
            self.assertIn("不是置信概率", text)
            self.assertNotIn("✓当前事实", text)
            self.assertNotIn("以最新为准", text)
            self.assertNotIn("优先加权", text)

    def test_malformed_record_fails_closed(self):
        bad = [None, {"text": "bad"}, hit("bad", score=float("nan")), hit("bad", role=4),
               hit("bad", payload=3), hit("bad", score="0.6")]
        merged, _ = self.p._quota_merge(bad, [hit("valid")])
        out = self.p._format_recall(merged)
        self.assertIn("valid", out)
        self.assertNotIn("bad", out)

    def test_session_change_drops_hits_profile_and_feedback(self):
        self.post.return_value = {"results": [hit()]}
        self.p.prefetch("query", session_id="session-a")
        self.assertIn("本会话第2次", self.p.prefetch("query", session_id="session-a"))
        self.get.side_effect = [profile("first"), profile("second")]
        self.assertEqual(self.p._fetch_profile(), "first")
        self.p._miles_last_event = "event"
        self.p.prefetch("", session_id="session-b")
        self.assertFalse(self.p._miles_pending)
        self.assertFalse(self.p._miles_last_event)
        self.assertEqual(self.p._fetch_profile(), "second")
        self.assertNotIn("本会话第", self.p.prefetch("query", session_id="session-b"))

    def test_space_user_and_token_change(self):
        self.get.side_effect = [profile(str(i)) for i in range(4)]
        self.assertEqual(self.p._fetch_profile(), "0")
        for index, field in enumerate(("_space", "_user_id", "_token"), 1):
            self.p._format_recall([hit()])
            setattr(self.p, field, "new")
            self.assertEqual(self.p._fetch_profile(), str(index))
            self.assertNotIn("本会话第", self.p._format_recall([hit()]))

    def test_no_stale_profile_after_failure(self):
        self.get.side_effect = [profile("prior"), OSError(), profile("new")]
        self.assertEqual(self.p._fetch_profile(), "prior")
        self.assertEqual(self.p._fetch_profile(), "prior")
        self.p._profile_ts -= 61
        self.assertEqual(self.p._fetch_profile(), "")
        self.assertEqual(self.p._fetch_profile(), "new")

    def test_late_profile(self):
        def late(*args, **kwargs):
            self.p.prefetch("", session_id="other")
            return profile("stale")
        self.get.side_effect = late
        self.assertEqual(self.p._fetch_profile(), "")
        self.assertIsNone(self.p._profile_cache)

    def test_late_recall_a_b_a(self):
        def late(url, payload, *args, **kwargs):
            if "kinds" not in payload:
                self.p.prefetch("", session_id="b")
                self.p.prefetch("", session_id="a")
            return {"results": [hit("stale")]}
        self.post.side_effect = late
        self.assertEqual(self.p.prefetch("query", session_id="a"), "")
        self.assertFalse(self.p._hit_counts)
        self.assertFalse(self.p._miles_pending)

    def test_sync_turn_changes_context_before_feedback(self):
        self.post.return_value = {"results": [hit("sample")]}
        self.p.prefetch("query", session_id="one")
        self.assertTrue(self.p._miles_pending)
        self.p.sync_turn("query", "answer", session_id="two")
        self.assertFalse(self.p._miles_pending)
        self.assertFalse(self.p._miles_last_event)
        self.assertFalse(self.p._hit_counts)
        self.p.shutdown()
        self.post.reset_mock()
        self.p._run_worker()
        self.assertEqual([c.args[1]["session_id"] for c in self.post.call_args_list],
                         ["two", "two"])

    def test_distinct_long_records_do_not_merge_telemetry(self):
        prefix = "w" * 240
        self.post.return_value = {"results": [hit(prefix + "one"), hit(prefix + "two")]}
        self.p.prefetch("query")
        self.assertEqual(len(next(iter(self.p._miles_pending.values()))["texts"]), 2)
        self.assertTrue(all(isinstance(k, bytes) and len(k) == 32 for k in self.p._hit_counts))

    def test_reinitialize_missing_markers_and_queued_identity(self):
        self.p._worker = Mock()  # Drain the synthetic store synchronously below.
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            (Path(first) / ".deepmemory_space").write_text("alpha")
            (Path(first) / ".deepmemory_token").write_text("synthetic-header")
            self.p.initialize("a", agent_home=first, agent_identity="first")
            self.p._enqueue("sample value", "user")
            self.get.side_effect = [profile("old profile"), OSError()]
            self.assertEqual(self.p._fetch_profile(), "old profile")
            self.p.initialize("b", agent_home=second, agent_identity="second")
            self.assertFalse(self.p.is_available())
            self.assertIsNone(self.p._hdrs())
            self.assertEqual(self.p._fetch_profile(), "")
            self.p.shutdown()
            self.p._run_worker()
            self.post.assert_called_once()
            args, kw = self.post.call_args
            self.assertEqual(args[1]["space"], "alpha")
            self.assertEqual(args[1]["session_id"], "a")
            self.assertEqual(kw["headers"], {"X-Mem-Token": "synthetic-header"})
            self.assertNotIn("synthetic-header", json.dumps(args[1]))


    def bind(self, sid="a"):
        if not hasattr(self, "home"):
            self.temp = tempfile.TemporaryDirectory()
            self.addCleanup(self.temp.cleanup)
            self.home = Path(self.temp.name)
            (self.home / ".deepmemory_space").write_text("test-space")
            (self.home / ".deepmemory_token").write_text("synthetic-header")
            self.p._worker = Mock()
        self.p.initialize(sid, agent_home=self.home, user_id="test-user")

    def test_explicit_stale_sid_does_not_change_active_session(self):
        self.bind()
        self.bind("b")
        self.post.return_value = {"results": [hit()]}
        self.assertIn("[M1]", self.p.prefetch("active query", session_id="b"))
        self.post.reset_mock()
        events = list(self.p._miles_pending)
        generation = self.p._generation
        self.assertEqual(self.p.prefetch("stale query", session_id="a"), "")
        self.p.sync_turn("stale query", "stale reply", session_id="a")
        self.p.on_delegation("task", "result", session_id="a")
        self.assertTrue(self.p._q.empty())
        self.assertEqual(list(self.p._miles_pending), events)
        self.assertEqual(self.p._generation, generation)
        self.assertEqual(self.p._session_id, "b")
        self.post.assert_not_called()
        self.p.sync_turn("active query", "active reply", session_id="b")
        self.assertEqual(self.p._q.qsize(), 2)
        self.assertFalse(self.p._miles_pending)

    def test_note_metadata_cannot_change_sessions(self):
        self.bind("old")
        self.bind("active")
        for sid in ("old", "", None, ["active"]):
            self.p.on_memory_write("add", "slot", "stale note", {"session_id": sid})
        self.assertTrue(self.p._q.empty())
        self.p.on_memory_write("replace", "slot", "new note", {"session_id": "active"})
        self.assertEqual(self.p._q.qsize(), 1)
        self.assertEqual(self.p._q.get_nowait()[2]["session_id"], "active")

    def test_blank_initial_sid_needs_explicit_initialization(self):
        self.bind("")
        self.assertEqual(self.p.prefetch("incoming query", session_id="real"), "")
        self.p.sync_turn("early input", "early output", session_id="real")
        self.post.assert_not_called()
        self.assertTrue(self.p._q.empty())
        self.bind("real")
        self.p.sync_turn("active input", "active output", session_id="real")
        self.assertEqual(self.p._q.qsize(), 2)

    def test_cross_owner_rebind_disables_ambiguous_callbacks(self):
        self.bind()
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / ".deepmemory_space").write_text("other-space")
            (Path(other) / ".deepmemory_token").write_text("other-synthetic-header")
            self.p.initialize("b", user_id="other-user", agent_home=other)
            self.assertFalse(self.p.is_available())
            for sid in ("a", "b", ""):
                self.p.sync_turn("stale message", "stale reply", session_id=sid)
                self.assertEqual(self.p.prefetch("lookup", session_id=sid), "")
            self.p.on_memory_write("replace", "item", "unattributed note")
            self.p.on_delegation("request", "response")
            self.assertEqual(self.p.system_prompt_block(), "")
            self.assertIn("error", json.loads(self.p.handle_tool_call(
                "deepmem_note", {"content": "note"})))
            self.bind()
            self.assertFalse(self.p.is_available())
            self.assertFalse(self.p._miles_pending)
            self.assertTrue(self.p._q.empty())
            self.post.assert_not_called()
            self.get.assert_not_called()

    def test_same_home_changed_authentication_disables_provider(self):
        self.bind()
        (self.home / ".deepmemory_token").write_text("changed-synthetic-header")
        self.bind("b")
        self.assertFalse(self.p.is_available())
        self.p.on_memory_write("add", "topic", "unattributed content")
        self.assertTrue(self.p._q.empty())

    def test_same_sid_latest_profile_request_wins(self):
        self.bind()
        def first(*args, **kwargs):
            self.get.side_effect = [profile("new profile")]
            self.assertEqual(self.p._fetch_profile(), "new profile")
            return profile("old profile")
        self.get.side_effect = first
        self.assertEqual(self.p._fetch_profile(), "")
        self.assertEqual(self.p._fetch_profile(), "new profile")
        self.assertEqual(self.get.call_count, 2)

    def test_historical_fields_override_ambiguous_current(self):
        for record, label in [
            (hit(status="current", payload={"status": "retired"}), "retired"),
            (hit(status="retired", payload={"status": "current"}), "retired"),
            (hit(kind="transition", status="current"), "transition"),
            (hit(status="current", payload={"role": "transition"}), "transition"),
            (hit(status="current", payload={"status": "episodic"}), "conflict"),
        ]:
            with self.subTest(expected=label):
                self.assertEqual(self.p._metadata(record)["status"], label)
                row = self.p._format_recall([record]).split("[M1]", 1)[1]
                self.assertNotIn("current", row)
                self.assertIn("历史", row)

    def test_queue_freezes_nested_metadata_and_drops_invalid_json(self):
        self.bind()
        metadata = {"nested": [{"value": "before"}]}
        self.p.on_memory_write("add", "topic", "valid note", metadata=metadata)
        metadata["nested"][0]["value"] = "after"
        for invalid in ({"invalid": object()}, {"invalid": float("nan")}):
            self.p.on_memory_write("add", "topic", "invalid note", metadata=invalid)
        metadata["cycle"] = metadata
        self.p.on_memory_write("add", "topic", "cyclic note", metadata=metadata)
        self.p.shutdown()
        self.p._run_worker()
        self.post.assert_called_once()
        payload = self.post.call_args.args[1]
        self.assertEqual(payload["metadata"], {"nested": [{"value": "before"}]})

    def test_compatibility_search_preserves_status_and_server_scope(self):
        self.bind()
        self.post.return_value = {"results": [
            hit(status="current", payload={"status": "retired", "ts_iso": "2001-01-01",
                                            "instance": "example", "fact_key": "a::b"}),
            hit("updated", status="current", fact_key="a::b")]}
        answer = json.loads(self.p.handle_tool_call(
            "deepmem_search", {"query": "lookup"}, session_id="a"))
        self.assertEqual(self.p.get_tool_schemas(), [])
        self.assertEqual(answer["count"], 2)
        self.assertEqual(answer["results"][0]["status"], "retired")
        self.assertEqual(answer["results"][0]["when"], "2001-01-01")
        self.assertEqual(answer["results"][0]["instance"], "example")
        self.assertTrue(all(r["multiple_versions"] for r in answer["results"]))
        self.assertNotIn("user_id", self.post.call_args.args[1])
        self.assertEqual(self.post.call_args.kwargs["headers"], {"X-Mem-Token": "synthetic-header"})

    def test_compatibility_rejects_wrong_session_before_http(self):
        self.bind()
        for name, args in (("deepmem_search", {"query": "test"}),
                           ("deepmem_note", {"content": "test"})):
            for supplied in ({"session_id": "b"}, {}):
                out = self.p.handle_tool_call(name, {**args, "session_id": "b"}, **supplied)
                self.assertIn("error", json.loads(out))
        self.post.assert_not_called()

    def test_compatibility_drops_late_response_without_retry(self):
        self.bind()
        def switch(*args, **kwargs):
            self.bind("b")
            return {"results": [hit("stale value")], "ok": True}
        self.post.side_effect = switch
        for name, args in (("deepmem_search", {"query": "test"}),
                           ("deepmem_note", {"content": "test"})):
            self.bind("a")
            self.post.reset_mock()
            out = self.p.handle_tool_call(name, args, session_id="a")
            self.assertIn("error", json.loads(out))
            self.assertNotIn("stale value", out)
            self.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
