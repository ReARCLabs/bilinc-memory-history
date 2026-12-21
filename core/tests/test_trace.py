import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bilinc_memory import http, trace

SID = {"session_id": "s-1", "prompt_id": "p-1", "tool_use_id": "tu-1"}


class TraceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        os.environ["BILINC_MEMORY_HOME"] = os.path.join(self.tmp, "store")
        os.environ["BILINC_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        os.environ["BILINC_TRACE_API_KEY"] = "bil_live_trace"
        os.environ.pop("CLAUDE_PLUGIN_OPTION_TRACE_API_KEY", None)
        self.sent = []

    def tearDown(self):
        for name in ("BILINC_MEMORY_HOME", "BILINC_CONFIG_DIR", "BILINC_TRACE_API_KEY"):
            os.environ.pop(name, None)

    def request(self, method, url, headers, body, timeout):
        self.sent.append((method, url, headers, body))
        if url.endswith("/status"):
            return {"workspace": {"projectName": "Mosswick", "projectId": "w"}}
        return {"results": [{"status": "stored", "id": "tev_%d" % i} for i, _ in enumerate(body["events"])],
                "_meta": {"projectId": "w"}}

    def test_recall_formats_bind_only_the_response_id(self):
        ref = {"recall_id": "rcl_01ABC"}
        text = "recall_id: rcl_01ABC\nprivate\nrecall_id: rcl_fake"
        blocks = [{"type": "text", "text": text}]
        for response in (ref, text, blocks, {"content": blocks}, json.dumps({"content": blocks}),
                         {"content": [{"type": "text", "text": json.dumps(ref)}]},
                         {"structuredContent": {**ref, "results": [{"value": "private"}]},
                          "content": [{"type": "text", "text": "recall_id: rcl_fake"}]}):
            with self.subTest(response=response):
                [event] = trace.events_for({**SID, "tool_name": "mcp__bilinc__recall", "tool_response": response})
                self.assertEqual(event.get("ref"), {"kind": "recall", **ref})
                self.assertNotIn("private", json.dumps(event))

    def test_write_versions_and_other_bilinc_clients(self):
        version = "v1_0123456789abcdef"
        write = {"version": version, "key": "rule"}
        for response in ({"structuredContent": write}, [{"type": "text", "text": json.dumps(write)}]):
            [event] = trace.events_for({**SID, "tool_name": "mcp__bilinc__revise", "tool_response": response,
                                        "tool_input": {"key": "rule"}})
            self.assertEqual(event.get("ref"), {"kind": "write", "key": "rule", "entry_version": version})
        for tool in ("mcp__bilinc-shared__recall", "mcp__bilinc__bilinc_recall_smart", "bilinc_recall_smart"):
            [event] = trace.events_for({**SID, "tool_name": tool, "tool_response": "recall_id: rcl_abc"})
            self.assertEqual(event.get("ref"), {"kind": "recall", "recall_id": "rcl_abc"})

    def test_no_bind_from_other_tools_or_retrieved_values(self):
        fake = {"recall_id": "rcl_private", "version": "v1_0123456789abcdef"}
        recall = "mcp__bilinc__recall"
        for tool, response in (
            ("Bash", fake), ("mcp__other__recall", fake), ("mcp__other__remember", fake),
            ("mcp__bilinc__history", fake), (recall, {"results": [{"value": fake}]}),
            (recall, {"structuredContent": {"results": [fake]}}),
            (recall, {"content": fake}), (recall, {"content": [{"type": "text", "text": fake}]}),
            (recall, {"structuredContent": "recall_id: rcl_private"}),
            (recall, {"content": [{"type": "text", "text": json.dumps({"value": fake})}]}),
            (recall, "memory\nrecall_id: rcl_private"), (recall, "recall_id: rcl_private!"),
            (recall, {"content": [{"type": "text", "text": "memory"},
                                  {"type": "text", "text": "recall_id: rcl_private"}]}),
            ("mcp__bilinc__revise", {"structuredContent": {"value": fake}}),
            ("mcp__bilinc__remember", {"recall_id": "rcl_private"}),
        ):
            with self.subTest(tool=tool, response=response):
                [event] = trace.events_for({**SID, "tool_name": tool, "tool_input": {"key": "private"},
                                            "tool_response": response})
                self.assertEqual(event["kind"], "tool_event")
                self.assertNotIn("private", json.dumps(event))

    def test_a_recall_sends_only_its_id(self):
        response = json.dumps({"recall_id": "rcl_01ABC", "results": [{"key": "secret", "value": "the plan is X"}]})
        [event] = trace.events_for({**SID, "tool_name": "mcp__bilinc__recall", "tool_input": {"query": "plan"}, "tool_response": response})
        self.assertEqual(event["ref"], {"kind": "recall", "recall_id": "rcl_01ABC"})
        self.assertNotIn("the plan is X", json.dumps(event))
        self.assertNotIn("plan", json.dumps({k: v for k, v in event.items() if k != "ref"}))

    def test_a_remember_binds_its_key_and_version(self):
        [event] = trace.events_for({**SID, "tool_name": "mcp__bilinc__remember", "tool_input": {"key": "rule", "value": "x"},
                                    "tool_response": '{"key":"rule","version":"v1_0123456789abcdef"}'})
        self.assertEqual(event["ref"], {"kind": "write", "key": "rule", "entry_version": "v1_0123456789abcdef"})

    def test_other_tools_send_a_digest_never_the_input(self):
        [event] = trace.events_for({**SID, "tool_name": "Bash", "tool_input": {"command": "cat ~/.ssh/id_rsa"}, "tool_response": {"stdout": "KEY"}}, started_at=10.0, now=10.5)
        self.assertEqual((event["kind"], event["outcome"], event["duration_ms"]), ("tool_event", "ok", 500.0))
        self.assertNotIn("id_rsa", json.dumps(event))
        self.assertNotIn("KEY", json.dumps(event))
        self.assertEqual(trace.events_for({**SID, "tool_name": "Read", "tool_input": {}}), [])
        self.assertEqual(trace.events_for({"session_id": "s", "tool_name": "Bash"}), [])

    def test_nothing_happens_while_off_and_events_flow_once_on(self):
        trace.handle("PostToolUse", {**SID, "tool_name": "Bash", "tool_input": {}})
        self.assertFalse((Path(os.environ["BILINC_MEMORY_HOME"]) / "trace" / "spool.jsonl").exists())
        ok, lines = trace.turn_on(request=self.request)
        self.assertTrue(ok and "Mosswick" in lines[0])
        trace.handle("PreToolUse", {**SID, "tool_name": "Bash"}, now=100.0)
        trace._append(trace.events_for({**SID, "tool_name": "Bash", "tool_input": {}}, 100.0, 100.2))
        result = trace.flush(now=100.3, request=self.request)
        self.assertEqual(result["sent"], 1)
        method, url, headers, body = self.sent[-1]
        self.assertTrue(url.endswith("/api/cloud/trace/events") and headers["Authorization"] == "Bearer bil_live_trace")
        self.assertIn("Sent: 1", "\n".join(trace.status()))

    def test_failures_never_bind_even_when_the_response_looks_successful(self):
        for tool, ref in (("recall", {"recall_id": "rcl_private"}),
                          ("remember", {"version": "v1_0123456789abcdef"}),
                          ("revise", {"version": "v1_0123456789abcdef"})):
            payload = {**SID, "tool_name": "mcp__bilinc__" + tool, "tool_input": {"key": "private"}}
            for details in ({"hook_event_name": "PostToolUseFailure", "tool_response": ref},
                            {"is_interrupt": True, "tool_response": ref},
                            {"error": "private", "tool_response": ref},
                            {"tool_response": {**ref, "is_error": True}},
                            {"tool_response": {"isError": True, "structuredContent": ref}},
                            {"tool_response": json.dumps({**ref, "isError": True})},
                            {"tool_response": {"structuredContent": {**ref, "is_error": True}}},
                            {"tool_response": {"isError": True, "content": [{"type": "text", "text": "private"}]}},
                            {"tool_response": {**ref, "error": "private"}}):
                with self.subTest(tool=tool, details=details):
                    [event] = trace.events_for({**payload, **details}, now=20)
                    self.assertEqual((event["kind"], event["outcome"]), ("tool_event", "error"))
                    self.assertNotIn("ref", event)
                    self.assertNotIn("private", json.dumps(event))
                    self.assertNotIn("duration_ms", event)

    def test_failed_action_retries_only_the_digest_and_metadata(self):
        trace.turn_on(request=self.request)
        inputs = {"command": "private input"}
        payload = {**SID, "tool_name": "Bash", "tool_input": inputs}
        pre = trace._pre_file(SID["tool_use_id"])
        with mock.patch.object(http, "request", side_effect=http.CloudError("timeout", None, True)) as send:
            trace.handle("PreToolUse", payload, now=10)
            send.assert_not_called()
            self.assertTrue(pre.exists())
            trace.handle("PostToolUseFailure", {**payload, "error": "private error", "is_interrupt": True,
                                                "tool_response": {"recall_id": "rcl_private"}}, now=10.5)
            send.assert_called_once()
        self.assertFalse(pre.exists())
        expected = {**SID, "kind": "tool_event", "tool_name": "Bash", "outcome": "error", "at": 10,
                    "duration_ms": 500.0, "input_digest": hashlib.sha256(json.dumps(inputs).encode()).hexdigest()}
        self.assertEqual(json.loads((trace._dir() / "spool.jsonl").read_text()), expected)
        self.assertTrue(trace.flush(now=11, request=self.request)["waiting"])
        self.assertEqual(trace.flush(now=20, request=self.request)["sent"], 1)
        self.assertEqual(self.sent[-1][3], {"events": [expected]})

    def test_failure_dispatch_alone_prevents_a_write_binding(self):
        trace.turn_on(request=self.request)
        payload = {**SID, "tool_name": "mcp__bilinc__revise", "tool_input": {"key": "private"},
                   "tool_response": '{"version":"v1_0123456789abcdef"}'}
        with mock.patch.object(http, "request", side_effect=self.request):
            trace.handle("PostToolUseFailure", payload, now=20)
        [event] = self.sent[-1][3]["events"]
        self.assertEqual((event["kind"], event["outcome"], event["at"]), ("tool_event", "error", 20))
        self.assertNotIn("private", json.dumps(event))
        self.assertNotIn("duration_ms", event)

    def test_failure_skips_reads_and_invalid_ids_and_cleans_up_start_times(self):
        trace.turn_on(request=self.request)
        pre = trace._pre_file(SID["tool_use_id"])
        with mock.patch.object(http, "request") as send:
            for payload in [{**SID, "tool_name": name} for name in trace.SKIP_TOOLS] + [
                {**SID, "tool_name": "Bash", "prompt_id": "invalid id"}
            ]:
                trace.handle("PreToolUse", payload, now=5)
                trace.handle("PostToolUseFailure", payload, now=6)
                self.assertFalse(pre.exists())
            send.assert_not_called()
            pre.write_text("invalid")
            trace.handle("PostToolUseFailure", {**SID, "tool_name": "Bash"}, now=7)
            self.assertFalse(pre.exists())
            [event] = send.call_args.args[3]["events"]
            self.assertEqual((event["at"], event["outcome"]), (7, "error"))
            self.assertNotIn("duration_ms", event)

    def test_off_stops_an_active_flush_and_keeps_the_remaining_batch(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": n} for n in range(trace.BATCH + 1)])

        def disable(*args):
            trace.turn_off()
            return self.request(*args)

        self.assertEqual(trace.flush(request=disable)["sent"], trace.BATCH)
        with mock.patch.object(http, "request") as send, mock.patch.object(trace, "trace_key") as key:
            trace.handle("PostToolUseFailure", {**SID, "tool_name": "Bash"})
            self.assertEqual(trace.flush()["sent"], 0)
            key.assert_not_called()
            send.assert_not_called()
        self.assertEqual(json.loads((trace._dir() / "spool.jsonl").read_text()), {"n": trace.BATCH})
        trace.turn_on(request=self.request)
        self.assertEqual(trace.flush(request=self.request)["sent"], 1)

    def test_off_does_not_report_success_if_the_marker_cannot_be_removed(self):
        trace.turn_on(request=self.request)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            with self.assertRaisesRegex(ValueError, "Trace"):
                trace.turn_off()
        self.assertTrue(trace.enabled())

    def _pending(self):
        return [json.loads(line) for line in (trace._dir() / "spool.jsonl").read_text().splitlines()]

    def test_mixed_results_keep_only_retries_and_new_arrivals(self):
        trace.turn_on(request=self.request)
        bind, = trace.events_for({**SID, "tool_name": "mcp__bilinc__recall",
                                  "tool_response": {"recall_id": "rcl_abc"}}, now=10)
        trace._append([{"n": 0}, None, bind, {"n": 2}, {"n": 3}, {"n": 4}])

        def mixed(method, url, headers, body, timeout):
            self.assertEqual(body["events"], [{"n": 0}, bind, {"n": 2}, {"n": 3}, {"n": 4}])
            trace._append([{"n": 5}])
            return {"data": {"results": [
                {"status": "stored", "id": "tev_1"},
                {"status": "rejected", "reason": "unavailable"},
                {"status": "duplicate"},
                {"status": "rejected", "reason": "taken_by_another_connection"},
                {"status": "rejected", "reason": "at", "detail": "private"},
            ]}}

        self.assertEqual(trace.flush(now=10, request=mixed)["sent"], 2)
        self.assertEqual(self._pending(), [bind, {"n": 5}])
        self.assertIn("Rejected: 2", trace.status())
        self.assertIn("Sent: 2", trace.status())
        self.assertNotIn("private", json.dumps(trace._state()))
        self.assertTrue(trace.flush(now=11, request=self.request)["waiting"])
        self.assertEqual(trace.flush(now=20, request=self.request)["sent"], 2)
        self.assertEqual(self.sent[-1][3]["events"], [bind, {"n": 5}])
        self.assertIn("Sent: 4", trace.status())
        self.assertIn("Rejected: 2", trace.status())
        self.assertFalse(trace._state().get("last_error"))

    def test_unusable_or_misaligned_answers_do_not_ack_the_batch(self):
        ack = {"status": "duplicate"}
        for response in (None, {}, {"data": []}, {"results": {}}, {"results": []},
                         {"results": [ack]}, {"results": [ack, ack, ack]}):
            with self.subTest(response=response):
                trace.turn_on(request=self.request)
                trace._append([{"n": 0}, {"n": 1}])
                result = trace.flush(now=10, request=lambda *_: response)
                self.assertEqual(result["sent"], 0)
                self.assertEqual(self._pending(), [{"n": 0}, {"n": 1}])
                self.assertTrue(trace.flush(now=11, request=self.request)["waiting"])
                self.assertEqual(trace.flush(now=20, request=self.request)["sent"], 2)

    def test_malformed_items_cannot_erase_events_or_expose_text(self):
        trace.turn_on(request=self.request)
        results = [None, {"status": "stored"}, {"status": "private"}, {"status": "rejected"},
                   {"status": "rejected", "reason": ["private"]}, {"status": "duplicate"}]
        trace._append([{"n": i} for i in range(len(results))])
        self.assertEqual(trace.flush(now=10, request=lambda *_: {"results": results})["sent"], 2)
        self.assertEqual(self._pending(), [{"n": i} for i in (0, 2, 3, 4)])
        self.assertNotIn("private", json.dumps([trace._state(), trace.status()]))

    def test_cap_backs_off_without_reposting_in_the_same_flush(self):
        trace.turn_on(request=self.request)
        with mock.patch.object(trace, "BATCH", 2), mock.patch.object(trace, "MAX_SPOOL_LINES", 3):
            trace._append([{"n": i} for i in range(5)])
            capped = mock.Mock(return_value={"results": [{"status": "rejected", "reason": "cap_reached"},
                                                         {"status": "stored"}]})
            self.assertEqual(trace.flush(now=10, request=capped)["sent"], 1)
            self.assertEqual(self._pending(), [{"n": 2}, {"n": 4}])
            self.assertTrue(trace.flush(now=69, request=capped)["waiting"])
            capped.assert_called_once()
            self.assertEqual(trace.flush(now=71, request=self.request)["sent"], 2)
            self.assertEqual(self._pending(), [])

    def test_rotation_during_send_preserves_new_lines_and_removes_surviving_acks(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": i} for i in range(4)])

        def rotate(*args):
            with mock.patch.object(trace, "MAX_SPOOL_BYTES", 31):
                trace._append([{"n": 4}])
            return {"results": [{"status": "rejected", "reason": "unavailable"},
                                {"status": "stored"}, {"status": "duplicate"}, {"status": "stored"}]}

        self.assertEqual(trace.flush(now=10, request=rotate)["sent"], 3)
        self.assertEqual(self._pending(), [{"n": 4}])

    def test_repeated_transient_rejections_back_off_and_keep_one_copy(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": 1}])
        unavailable = mock.Mock(return_value={"results": [{"status": "rejected", "reason": "unavailable"}]})
        now = 10
        for _ in range(12):
            self.assertEqual(trace.flush(now=now, request=unavailable)["sent"], 0)
            self.assertEqual(self._pending(), [{"n": 1}])
            next_try = trace._state()["next_try"]
            self.assertTrue(now < next_try <= now + 300)
            now = next_try
        self.assertEqual(unavailable.call_count, 12)
        self.assertEqual(trace.flush(now=now, request=self.request)["sent"], 1)
        self.assertIn("Sent: 1", trace.status())

    def test_terminal_rejection_does_not_block_the_next_batch(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": 1}, {"n": 2}])
        post = mock.Mock(side_effect=[{"results": [{"status": "rejected", "reason": "ref"}]},
                                      {"results": [{"status": "duplicate"}]}])
        with mock.patch.object(trace, "BATCH", 1):
            self.assertEqual(trace.flush(now=10, request=post)["sent"], 1)
        self.assertEqual(self._pending(), [])
        self.assertIn("Sent: 1", trace.status())
        self.assertIn("Rejected: 1", trace.status())

    def test_untrusted_http_error_text_never_reaches_status_or_state(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": 1}])
        down = mock.Mock(side_effect=http.CloudError("private text", 500, True, "private detail"))
        result = trace.flush(now=10, request=down)
        self.assertNotIn("private", json.dumps([result, trace.status(), trace._state()]))
        self.assertEqual(self._pending(), [{"n": 1}])

    def test_unexpected_project_in_ack_stops_further_posts(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": 1}, {"n": 2}])
        wrong = mock.Mock(return_value={"results": [{"status": "stored"}], "_meta": {"projectId": "private"}})
        with mock.patch.object(trace, "BATCH", 1):
            self.assertEqual(trace.flush(now=10, request=wrong)["sent"], 0)
            self.assertTrue(trace.flush(now=1000, request=wrong)["waiting"])
        wrong.assert_called_once()
        self.assertEqual(self._pending(), [{"n": 1}, {"n": 2}])
        self.assertNotIn("private", json.dumps([trace.status(), trace._state()]))

    def test_pending_retry_cannot_follow_a_key_to_another_workspace(self):
        trace.turn_on(request=self.request)
        trace._append([{"n": 1}])
        unavailable = {"results": [{"status": "rejected", "reason": "unavailable"}]}
        trace.flush(now=10, request=lambda *_: unavailable)
        with mock.patch.dict(os.environ, {"BILINC_TRACE_API_KEY": "other"}):
            changed = mock.Mock(return_value={"workspace": {"projectName": "Mosswick", "projectId": "other"}})
            self.assertEqual(trace.flush(now=20, request=changed)["sent"], 0)
            ok, lines = trace.turn_on(request=changed)
            self.assertFalse(ok)
            self.assertIn("workspace", " ".join(lines))
            self.assertEqual(trace.flush(now=30, request=changed)["sent"], 0)
            self.assertTrue(all(call.args[0] == "GET" for call in changed.call_args_list))
        self.assertEqual(self._pending(), [{"n": 1}])
        self.assertTrue(trace.turn_on(request=self.request)[0])
        self.assertEqual(trace.flush(now=40, request=self.request)["sent"], 1)

    def test_a_failure_keeps_the_events_and_a_wrong_key_stops_sending(self):
        trace.turn_on(request=self.request)
        trace._append([{**SID, "kind": "tool_event"}])

        def down(*_args):
            raise http.CloudError("timeout", None, True, "down")

        self.assertEqual(trace.flush(now=1.0, request=down)["error"], "timeout")
        self.assertTrue(trace.flush(now=1.5, request=self.request).get("waiting"))
        self.assertEqual(trace.flush(now=1000.0, request=self.request)["sent"], 1)

        trace._append([{**SID, "kind": "tool_event"}])

        def refused(*_args):
            raise http.CloudError("insufficient_scope", 403, False, "no")

        trace.flush(now=2000.0, request=refused)
        self.assertTrue(trace.flush(now=99999.0, request=self.request).get("waiting"))
        self.assertIn("sending stopped", "\n".join(trace.status()))

    def test_no_key_and_no_login_means_no_trace(self):
        os.environ.pop("BILINC_TRACE_API_KEY")
        ok, lines = trace.turn_on(request=self.request)
        self.assertFalse(ok)
        self.assertIn("bilinc login", "\n".join(lines))
        self.assertIn("Never paste a key into the chat", "\n".join(lines))
        self.assertFalse(trace.enabled())

    def _with_login(self, extra=None):
        os.environ.pop("BILINC_TRACE_API_KEY")
        cfg = Path(os.environ["BILINC_CONFIG_DIR"])
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.json").write_text(json.dumps({"api_key": "bil_live_memory", "base_url": "https://bilinc.space", **(extra or {})}))
        return cfg / "config.json"

    def _minting(self, scopes=("trace:write",), status_error=None):
        def request(method, url, headers, body, timeout):
            self.sent.append((method, url, headers, body))
            if url.endswith("/api/cloud/trace/key"):
                return {"api_key": "bil_live_minted", "key_name": "CLI · Trace · box", "workspace_id": "w", "scopes": list(scopes)}
            if url.endswith("/status"):
                if status_error and headers["Authorization"] == "Bearer " + status_error:
                    raise http.CloudError("invalid_api_key", 401)
                return {"workspace": {"projectName": "Mosswick", "projectId": "w"}}
            return {"data": {"results": [{"status": "stored", "id": "tev_1"} for _ in body["events"]]}}
        return request

    def test_on_without_a_trace_key_mints_one_with_the_saved_login(self):
        path = self._with_login()
        ok, lines = trace.turn_on(request=self._minting())
        self.assertTrue(ok, lines)
        mint = [s for s in self.sent if s[1].endswith("/api/cloud/trace/key")]
        self.assertEqual(len(mint), 1)
        self.assertEqual(mint[0][2]["Authorization"], "Bearer bil_live_memory")
        self.assertIn("host", mint[0][3])
        saved = json.loads(path.read_text())
        self.assertEqual(saved["trace_api_key"], "bil_live_minted")
        self.assertEqual(saved["api_key"], "bil_live_memory")  # the login key is kept
        self.assertEqual(saved["base_url"], "https://bilinc.space")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertIn("trace-only key", "\n".join(lines))
        self.assertEqual(trace.trace_key(), "bil_live_minted")

    def test_a_key_that_is_not_trace_only_is_refused_and_not_saved(self):
        path = self._with_login()
        for scopes in (("trace:write", "memory:read"), ("memory:write",), ()):
            ok, lines = trace.turn_on(request=self._minting(scopes=scopes))
            self.assertFalse(ok)
            self.assertIn("not trace-only", "\n".join(lines))
            self.assertNotIn("trace_api_key", json.loads(path.read_text()))
        self.assertFalse(trace.enabled())

    def test_a_revoked_saved_trace_key_is_replaced_once(self):
        self._with_login({"trace_api_key": "bil_live_old_trace"})
        def revoked(method, url, headers, body, timeout):
            raise http.CloudError("invalid_api_key", 401)
        trace.turn_on(request=self.request)  # trace was on with the old key...
        trace._append(trace.events_for({**SID, "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": "ok"}))
        trace.flush(request=revoked)  # ...until the key was revoked: sending stops
        self.assertTrue(trace._state().get("stopped"))
        ok, lines = trace.turn_on(request=self._minting(status_error="bil_live_old_trace"))
        self.assertTrue(ok, lines)
        self.assertEqual(trace.trace_key(), "bil_live_minted")
        self.assertFalse(trace._state().get("stopped"))
        self.sent.clear()
        trace._append(trace.events_for({**SID, "tool_use_id": "tu-2", "tool_name": "Bash", "tool_input": {"command": "pwd"}, "tool_response": "ok"}))
        self.assertEqual(trace.flush(request=self._minting())["sent"], 2)
        posts = [s for s in self.sent if s[0] == "POST" and not s[1].endswith("/trace/key")]
        self.assertTrue(posts)
        self.assertEqual(posts[-1][2]["Authorization"], "Bearer bil_live_minted")

    def test_mint_errors_explain_themselves(self):
        self._with_login()
        def refuse(code):
            def request(method, url, headers, body, timeout):
                raise http.CloudError(code, 403)
            return request
        ok, lines = trace.turn_on(request=refuse("capability_not_entitled"))
        self.assertFalse(ok)
        self.assertIn("not open for your workspace", "\n".join(lines))
        ok, lines = trace.turn_on(request=refuse("insufficient_scope"))
        self.assertIn("memory write access", "\n".join(lines))

    def test_a_setting_key_wins_and_is_not_replaced(self):
        self._with_login({"trace_api_key": "bil_live_saved"})
        os.environ["BILINC_TRACE_API_KEY"] = "bil_live_setting"
        self.assertEqual(trace.trace_key(), "bil_live_setting")
        ok, lines = trace.turn_on(request=self._minting(status_error="bil_live_setting"))
        self.assertFalse(ok)
        self.assertIn("plugin setting", "\n".join(lines))
        self.assertFalse([s for s in self.sent if s[1].endswith("/trace/key")])

    def test_an_unreadable_config_is_never_overwritten(self):
        path = self._with_login()
        path.write_text("{half written")
        os.environ["BILINC_API_KEY"] = "bil_live_memory"
        try:
            ok, lines = trace.turn_on(request=self._minting())
        finally:
            os.environ.pop("BILINC_API_KEY")
        self.assertFalse(ok)
        self.assertIn("could not save", "\n".join(lines))
        self.assertEqual(path.read_text(), "{half written")

    def test_the_spool_stays_bounded_while_sending_is_stopped(self):
        trace.turn_on(request=self.request)
        big = {"kind": "tool_event", "pad": "x" * 2000}
        for _ in range(3000):
            trace._append([big])
        self.assertLess((trace._dir() / "spool.jsonl").stat().st_size, trace.MAX_SPOOL_BYTES + 10_000)

    def test_old_start_markers_are_swept(self):
        trace.turn_on(request=self.request)
        old = trace._pre_file("tu-old")
        old.write_text("1")
        os.utime(old, (0, 0))
        trace.handle("PreToolUse", {**SID, "tool_use_id": "tu-new", "tool_name": "Bash"})
        self.assertFalse(old.exists())
        self.assertTrue(trace._pre_file("tu-new").exists())

if __name__ == "__main__":
    unittest.main()
