"""Bilinc Trace (opt-in): tell Bilinc which memories this Claude Code session read before each action.

Off until `/bilinc:trace on`. PreToolUse records the start time. PostToolUse and PostToolUseFailure report:
- a successful Bilinc recall: only its `recall_id` (the recalled memories never leave this machine through here);
- a successful Bilinc remember or revise: the key and the new version;
- any other tool (Read, Glob, Grep and LS are skipped): its name, a sha256 of its input (never the input) and whether
  it worked. Failures and interruptions use this format too, without the error text.
Events wait in a local spool file and are sent in batches with a trace-only API key, which cannot read or change
memory. Nothing here ever blocks or fails a session.
"""

import hashlib
import json
import os
import re
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from . import http, paths

try:  # POSIX; elsewhere batches may go twice, and the server keeps one of each (session, tool use, kind)
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

TRACE_KEY_ENVS = ("CLAUDE_PLUGIN_OPTION_TRACE_API_KEY", "BILINC_TRACE_API_KEY")
SKIP_TOOLS = frozenset({"Read", "Glob", "Grep", "LS"})
BATCH = 100
MAX_SPOOL_LINES = 5000
MAX_SPOOL_BYTES = 2 * 1024 * 1024
PRE_MAX_AGE = 3600.0
SEND_TIMEOUT = 5.0
TRACE_SCOPES = ["trace:write"]
_BILINC_TOOL = re.compile(
    r"(?:mcp__(?:plugin_bilinc_)?bilinc(?:[-_][a-z0-9.-]+)?__(?:bilinc_)?|bilinc_)"
    r"(recall|recall_smart|remember|revise)", re.IGNORECASE
)
_RECALL_ID = re.compile(r"rcl_[A-Za-z0-9_]{1,120}")
_VERSION = re.compile(r"v1_[0-9a-f]{8,64}")
_ID = re.compile(r"^[A-Za-z0-9_.:@/+=-]{1,128}$")
_STOP_CODES = frozenset({
    "invalid_api_key", "missing_api_key", "insufficient_scope", "capability_not_entitled",
    "trace_key_changed", "workspace_mismatch",
})
_SAFE_ERRORS = _STOP_CODES | http.RETRYABLE_CODES | {
    "invalid_response", "invalid_request", "tls_unavailable", "cap_reached", "unavailable",
}
# build_client_event validation failures and a conflicting connection cannot be fixed by resending.
_TERMINAL_REASONS = frozenset({
    "not_an_object", "too_large", "kind", "session_id", "prompt_id", "tool_use_id", "at", "ref",
    "tool_name", "input_digest", "outcome", "duration_ms", "taken_by_another_connection",
})


def _key_and_source():
    """(key, source): the plugin setting or env first (a key the user set on purpose), then the saved one."""
    for name in TRACE_KEY_ENVS:
        value = os.environ.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip(), "setting"
    value = http._load_config().get("trace_api_key")
    if isinstance(value, str) and value.strip():
        return value.strip(), "saved"
    return None, None


def trace_key():
    return _key_and_source()[0]


def _save_trace_key(key):
    """Store the trace key next to the memory key in the CLI config (0600), keeping every other field."""
    path = http.config_path()
    if path.exists():
        # Never rebuild a config we could not read: that would drop the login key and every other field.
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise OSError("config not readable")
        if not isinstance(config, dict):
            raise OSError("config not an object")
    else:
        config = {}
    config["trace_api_key"] = key
    paths.atomic_write(path, (json.dumps(config, indent=2) + "\n").encode("utf-8"))
    os.chmod(path, 0o600)


def _hostname():
    try:
        return socket.gethostname().strip()[:63] or "this computer"
    except OSError:
        return "this computer"


def mint_trace_key(request=None):
    """Ask Bilinc for a trace-only key with the saved memory key (from `bilinc login`). Returns (key, error).

    The answer must name exactly the trace:write scope; any other key is refused and nothing is saved.
    """
    request = request or http.request
    memory_key = http.api_key()
    if not memory_key:
        return None, "no_memory_key"
    try:
        body = request(
            "POST",
            http.base_url() + "/api/cloud/trace/key",
            {"Authorization": "Bearer " + memory_key, "Content-Type": "application/json"},
            {"host": _hostname()},
            SEND_TIMEOUT,
        )
    except http.CloudError as error:
        return None, error.code
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    key = data.get("api_key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key.strip() or (data.get("scopes") != TRACE_SCOPES):
        return None, "unexpected_key"
    try:
        _save_trace_key(key.strip())
    except (OSError, paths.UnsafeTarget):
        return None, "save_failed"
    return key.strip(), None


def _dir():
    path = paths.ensure_store() / "trace"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def enabled():
    try:
        return (_dir() / "on").is_file()
    except Exception:
        return False


def _pre_file(tool_use_id):
    return _dir() / ("pre-" + hashlib.sha256(tool_use_id.encode("utf-8")).hexdigest()[:24])


def _ids(payload):
    ids = {name: payload.get(name) for name in ("session_id", "prompt_id", "tool_use_id")}
    return ids if all(isinstance(v, str) and _ID.match(v) for v in ids.values()) else None


def _decode_response(value):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def _result_body(response):
    """Read only the MCP envelope or its first text block. Later text may be retrieved memory."""
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        if "structuredContent" in response:
            body = response["structuredContent"]
            return body if isinstance(body, dict) else None
        if "recall_id" in response or "version" in response:
            return response
        response = response.get("content")
    if isinstance(response, list) and response:
        first = response[0]
        if isinstance(first, dict) and first.get("type") == "text" and isinstance(first.get("text"), str):
            return _decode_response(first["text"])
    return None


def _is_error(value):
    return isinstance(value, dict) and (
        value.get("isError") is True or value.get("is_error") is True or bool(value.get("error"))
    )


def _binding(tool, body, tool_input):
    match = _BILINC_TOOL.fullmatch(tool)
    if not match:
        return None
    if match.group(1).lower() in ("recall", "recall_smart"):
        if isinstance(body, str) and body.startswith("recall_id:"):
            recall_id = body.partition("\n")[0][len("recall_id:"):].strip()
        else:
            recall_id = body.get("recall_id") if isinstance(body, dict) else None
        if isinstance(recall_id, str) and _RECALL_ID.fullmatch(recall_id):
            return {"kind": "recall", "recall_id": recall_id}
    elif isinstance(body, dict):
        version = body.get("version")
        key = tool_input.get("key")
        if (isinstance(version, str) and _VERSION.fullmatch(version) and isinstance(key, str)
                and key.strip() and key.isprintable() and len(key) <= 512 and body.get("key", key) == key):
            return {"kind": "write", "key": key, "entry_version": version}
    return None


def events_for(payload, started_at=None, now=None, *, failed=False):
    """The events one completed or failed tool call reports (a list, maybe empty)."""
    ids = _ids(payload)
    tool = payload.get("tool_name")
    if ids is None or not isinstance(tool, str) or not tool or tool in SKIP_TOOLS:
        return []
    now = time.time() if now is None else now
    at = started_at if isinstance(started_at, (int, float)) else now
    response = _decode_response(payload.get("tool_response"))
    body = _result_body(response)
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    # Errors can echo arbitrary inputs and even valid-looking recall IDs or versions.
    failed = (
        failed or payload.get("hook_event_name") == "PostToolUseFailure"
        or payload.get("is_interrupt") is True or _is_error(payload) or _is_error(response) or _is_error(body)
    )
    if not failed:
        ref = _binding(tool, body, tool_input)
        if ref:
            return [{**ids, "kind": "bind", "at": at, "ref": ref}]
    event = {
        **ids,
        "kind": "tool_event",
        "at": at,
        "tool_name": tool[:128],
        "input_digest": hashlib.sha256(json.dumps(tool_input, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
        "outcome": "error" if failed else "ok",
    }
    if isinstance(started_at, (int, float)) and now >= started_at:
        event["duration_ms"] = round((now - started_at) * 1000.0, 1)
    return [event]


@contextmanager
def _spool_lock():
    """Serialize append and atomic replacement, never holding this lock over HTTP."""
    with open(_dir() / "spool.lock", "a") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _append(events):
    if not events:
        return
    with _spool_lock():
        _append_locked(events)


def _append_locked(events):
    spool = _dir() / "spool.jsonl"
    try:
        # Sending can stop (a revoked key) while hooks keep appending: cap the file here, not only in flush.
        if spool.stat().st_size > MAX_SPOOL_BYTES:
            lines, kept = [], 0
            for line in reversed(spool.read_text(encoding="utf-8").splitlines()[-MAX_SPOOL_LINES // 2:]):
                kept += len(line) + 1
                if kept > MAX_SPOOL_BYTES // 2:
                    break
                lines.append(line)
            lines.reverse()
            paths.atomic_write(spool, ("\n".join(lines) + "\n" if lines else "").encode("utf-8"))
    except OSError:
        pass
    data = "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events).encode("utf-8")
    fd = os.open(str(spool), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _spool_lines(spool):
    return [line for line in spool.read_text(encoding="utf-8").splitlines() if line.strip()]


def _ack(spool, batch, retry):
    with _spool_lock():
        current = _spool_lines(spool)
        # Rotation may have dropped a prefix during the POST. Only remove acknowledged
        # lines still at the head, leaving concurrent appends and unsubmitted lines alone.
        for start in range(len(batch)):
            size = len(batch) - start
            if current[:size] == batch[start:]:
                kept = [batch[i] for i in range(start, len(batch)) if i in retry] + current[size:]
                kept = kept[-MAX_SPOOL_LINES:]
                paths.atomic_write(spool, ("\n".join(kept) + "\n" if kept else "").encode("utf-8"))
                break


def _state():
    try:
        return json.loads((_dir() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state):
    paths.atomic_write(_dir() / "state.json", json.dumps(state).encode("utf-8"))


def _destination_digest(value):
    return hashlib.sha256((http.base_url() + "\0" + value).encode("utf-8")).hexdigest()


def _batch_results(response, positions):
    """Map ordered results back to spool positions, skipping corrupt local lines."""
    data = response.get("results") if isinstance(response, dict) else None
    if data is None and isinstance(response, dict) and isinstance(response.get("data"), dict):
        data = response["data"].get("results")
    # Without one slot per event there is no reliable alignment. Replays are idempotent.
    if not isinstance(data, list) or len(data) != len(positions):
        raise http.CloudError("invalid_response", retryable=True)
    sent = rejected = 0
    retry = set()
    error = None
    for position, result in zip(positions, data):
        status = result.get("status") if isinstance(result, dict) else None
        if status in ("stored", "duplicate"):
            sent += 1
            continue
        reason = result.get("reason") if status == "rejected" else None
        if isinstance(reason, str) and reason in _TERMINAL_REASONS:
            rejected += 1
            continue
        retry.add(position)
        if reason == "cap_reached":
            error = "cap_reached"
        elif error is None:
            error = "unavailable" if reason == "unavailable" else "invalid_response"
    return sent, rejected, retry, error


def _safe_error(code):
    if isinstance(code, str) and (code in _SAFE_ERRORS or re.fullmatch(r"http_[45][0-9]{2}", code)):
        return code
    return "cloud_error"


def _pause(state, code, now, sent):
    code = _safe_error(code)
    failures = int(state.get("failures", 0)) + 1
    state.update({"last_error": code, "last_error_at": now, "failures": failures})
    if code in _STOP_CODES:
        state["stopped"] = True
    else:
        # The runtime caps each key per minute and each session per day.
        floor = 60.0 if code == "cap_reached" else 0.0
        state["next_try"] = now + max(floor, 2.0 ** min(failures, 8))
    _save_state(state)
    return {"sent": sent, "error": code}


def _start_sender(worker, now):
    """Hand the single sender lock to an isolated, time-limited child. No HTTP in the tool hook."""
    import subprocess
    import sys

    if fcntl is None or not enabled() or not trace_key():
        return
    if not (_dir() / "spool.jsonl").stat().st_size:
        return
    with open(_dir() / "flush.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # the active sender checks for new arrivals after each batch
        state = _state()
        if state.get("stopped") or state.get("next_try", 0) > now:
            return
        # POSIX flock follows this open file description across exec. Close our copy
        # without LOCK_UN. The child cannot keep the hook's stdin or output pipes open.
        subprocess.Popen(
            [sys.executable, "-I", worker, "TraceFlush", str(lock.fileno())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(lock.fileno(),), start_new_session=True,
        )


def flush(now=None, request=None, *, _claimed=None):
    """Send what the spool holds, one batch at a time, under a lock; keep what was not answered. Never raises."""
    if not enabled():
        return {"sent": 0}
    now = time.time() if now is None else now
    request = request or http.request
    key = trace_key()
    if not key:
        return {"sent": 0, "error": "missing_trace_key"}
    try:
        lock = _claimed or open(_dir() / "flush.lock", "a")
    except OSError:
        return {"sent": 0}
    try:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return {"sent": 0, "busy": True}
    sent = 0
    try:
        state = _state()
        if state.get("stopped") or state.get("next_try", 0) > now:
            return {"sent": 0, "waiting": True}
        # Only /trace on verifies the workspace. Never replay a retry with an unverified replacement key.
        key_digest = _destination_digest(key)
        if state.setdefault("key_digest", key_digest) != key_digest:
            return _pause(state, "trace_key_changed", now, 0)
        spool = _dir() / "spool.jsonl"
        while True:
            try:
                with _spool_lock():
                    lines = _spool_lines(spool)
                    if not lines:
                        # A new append must either reach this sender or be able to start
                        # the next one. Relinquish the sender before releasing the spool.
                        if fcntl is not None:
                            fcntl.flock(lock, fcntl.LOCK_UN)
                        return {"sent": sent}
                    if len(lines) > MAX_SPOOL_LINES:
                        lines = lines[-MAX_SPOOL_LINES:]
                        paths.atomic_write(spool, ("\n".join(lines) + "\n").encode("utf-8"))
            except OSError:
                return {"sent": sent}
            batch = lines[:BATCH]
            events = {}
            for position, line in enumerate(batch):
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    events[position] = event
            accepted, rejected, retry, error = 0, 0, set(), None
            try:
                if events:
                    # Trace may have been switched off while the previous batch was in flight.
                    if not enabled():
                        return {"sent": sent}
                    response = request(
                        "POST",
                        http.base_url() + "/api/cloud/trace/events",
                        {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                        {"events": list(events.values())},
                        SEND_TIMEOUT,
                    )
                    meta = response.get("_meta") if isinstance(response, dict) else None
                    project = meta.get("projectId") if isinstance(meta, dict) else None
                    if isinstance(project, str) and project:
                        digest = _destination_digest(project)
                        if state.setdefault("project_digest", digest) != digest:
                            return _pause(state, "workspace_mismatch", now, sent)
                    accepted, rejected, retry, error = _batch_results(response, events)
            except http.CloudError as exc:
                return _pause(state, exc.code, now, sent)
            try:
                _ack(spool, batch, retry)
            except OSError:
                return {"sent": sent}
            sent += accepted
            state["sent_total"] = int(state.get("sent_total", 0)) + accepted
            state["rejected_total"] = int(state.get("rejected_total", 0)) + rejected
            if error:
                return _pause(state, error, now, sent)
            for field in ("last_error", "last_error_at", "failures", "next_try"):
                state.pop(field, None)
            _save_state(state)
    finally:
        lock.close()


def _sweep_pre_files(now):
    """Discard orphaned starts when neither completion hook ran."""
    try:
        for entry in os.scandir(_dir()):
            if entry.name.startswith("pre-") and now - entry.stat().st_mtime > PRE_MAX_AGE:
                os.unlink(entry.path)
    except OSError:
        pass


def handle(event, payload, now=None, *, worker=None):
    """The packaged completion hook only spools and hands off. Never raises, never prints."""
    try:
        if not enabled() or not isinstance(payload, dict):
            return None
        tool_use_id = payload.get("tool_use_id")
        if not isinstance(tool_use_id, str) or not _ID.match(tool_use_id):
            return None
        now = time.time() if now is None else now
        if event == "PreToolUse":
            paths.atomic_write(_pre_file(tool_use_id), repr(now).encode("ascii"))
            _sweep_pre_files(now)
            return None
        if event in ("PostToolUse", "PostToolUseFailure"):
            started = None
            pre = _pre_file(tool_use_id)
            try:
                timestamp = float(pre.read_text(encoding="ascii"))
                if 0 <= timestamp <= now:
                    started = timestamp
            except (OSError, ValueError):
                pass
            try:
                pre.unlink()
            except OSError:
                pass
            events = events_for(payload, started, now, failed=event == "PostToolUseFailure")
            if events and enabled():
                _append(events)
            if worker:
                _start_sender(worker, now)
            else:
                flush(now)
    except Exception:  # noqa: BLE001 - a hook must never fail a session
        return None
    return None


def _project_name(status):
    """projectName from /status: under workspace (current API), data or the top level."""
    body = status.get("data") or status
    workspace = body.get("workspace") if isinstance(body.get("workspace"), dict) else {}
    return workspace.get("projectName") or body.get("projectName")


def turn_on(request=None):
    """Check the trace key (its workspace by /status) and start; returns lines to print."""
    request = request or http.request
    key, source = _key_and_source()
    minted = False
    if not key:
        key, error = mint_trace_key(request)
        if not key:
            return False, _mint_failure_lines(error)
        minted = True
    try:
        status = request("GET", http.base_url() + "/api/cloud/status", {"Authorization": "Bearer " + key}, None, SEND_TIMEOUT)
    except http.CloudError as error:
        if minted or error.code not in ("invalid_api_key", "missing_api_key"):
            return False, ["The trace key did not work (%s)." % error.code]
        if source == "setting":
            return False, [
                "The trace key in the plugin setting 'trace_api_key' no longer works.",
                "Clear that setting to let /bilinc:trace on make a new key, or save a new key there.",
            ]
        # The saved trace key was revoked or replaced: get a fresh one once.
        key, mint_error = mint_trace_key(request)
        if not key:
            return False, ["The saved trace key no longer works."] + _mint_failure_lines(mint_error)
        minted = True
        try:
            status = request("GET", http.base_url() + "/api/cloud/status", {"Authorization": "Bearer " + key}, None, SEND_TIMEOUT)
        except http.CloudError as again:
            return False, ["The trace key did not work (%s)." % again.code]
    workspace = paths.display_name(str(_project_name(status) or "?"))
    body = status.get("data") or status
    info = body.get("workspace") if isinstance(body.get("workspace"), dict) else body
    project = info.get("projectId")
    destination = {"key_digest": _destination_digest(key)}
    if isinstance(project, str) and project:
        destination["project_digest"] = _destination_digest(project)
    previous = _state()
    spool = _dir() / "spool.jsonl"
    if previous.get("key_digest") and spool.exists() and spool.stat().st_size:
        # A rotated key may drain the same project's queue. Display names are not unique.
        field = "project_digest" if previous.get("project_digest") else "key_digest"
        if previous[field] != destination.get(field):
            return False, ["Unsent Trace events belong to another or unverified workspace.",
                           "Restore the original workspace's trace key and run /bilinc:trace on again."]
    _save_state(destination)
    (_dir() / "on").write_text("on\n", encoding="utf-8")
    lines = ["Trace is on. Events go to the workspace: %s." % workspace]
    if minted:
        lines.append("A trace-only key for this computer was saved in %s (it cannot read or change memory)." % http.config_path())
    memory_key = http.api_key()
    if memory_key:
        try:
            mine = request("GET", http.base_url() + "/api/cloud/status", {"Authorization": "Bearer " + memory_key}, None, SEND_TIMEOUT)
            other = str(_project_name(mine) or "")
            if other and other != _project_name(status):
                lines.append("Note: your memory key uses another workspace (%s). Recalls and tool events only link within one workspace." % paths.display_name(other))
        except http.CloudError:
            pass
    return True, lines


def _mint_failure_lines(error):
    if error == "no_memory_key":
        return [
            "No trace key found, and no Bilinc login on this computer to make one.",
            "Run `bilinc login` in a terminal, then /bilinc:trace on again.",
            "Or create a trace key on bilinc.space > API keys and save it in the plugin setting 'trace_api_key'.",
            "Never paste a key into the chat.",
        ]
    if error == "capability_not_entitled":
        return ["Trace is not open for your workspace yet."]
    if error == "insufficient_scope":
        return ["Your saved Bilinc key cannot make a trace key (it needs memory write access, and you must still be a member)."]
    if error == "save_failed":
        return ["Got a trace key but could not save it in %s (is it readable and a regular file?)." % http.config_path()]
    if error == "unexpected_key":
        return ["Bilinc answered with a key that is not trace-only; nothing was saved."]
    return ["Could not get a trace key (%s). Try /bilinc:trace on again later." % error]


def turn_off():
    try:
        (_dir() / "on").unlink(missing_ok=True)
    except (OSError, paths.UnsafeStore):
        raise ValueError("Could not turn Trace off. Check store permissions and retry /bilinc:trace off.") from None
    return ["Trace is off. A batch in flight may finish. Unsent events stay local."]


def status():
    state = _state()
    try:
        pending = sum(1 for line in (_dir() / "spool.jsonl").read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        pending = 0
    lines = ["Trace: %s" % ("on" if enabled() else "off"), "Waiting to send: %d" % pending, "Sent: %d" % int(state.get("sent_total", 0))]
    if state.get("rejected_total"):
        lines.append("Rejected: %d" % int(state["rejected_total"]))
    if state.get("last_error"):
        lines.append("Last error: %s%s" % (_safe_error(state["last_error"]), " (sending stopped until /bilinc:trace on)" if state.get("stopped") else ""))
    return lines
