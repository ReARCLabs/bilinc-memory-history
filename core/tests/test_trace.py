import json
import os
import tempfile
import unittest
from pathlib import Path

from bilinc_memory import http, trace

SID = {"session_id": "s-1", "prompt_id": "p-1", "tool_use_id": "tu-1"}


class TraceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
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
            return {"data": {"projectName": "Mosswick"}}
        return {"data": {"results": [{"status": "stored"} for _ in body["events"]]}}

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
                return {"data": {"projectName": "Mosswick"}}
            return {"data": {"results": []}}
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
        trace.flush(request=self._minting())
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
