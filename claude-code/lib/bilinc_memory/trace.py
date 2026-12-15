"""Bilinc Trace (opt-in): tell Bilinc which memories this Claude Code session read before each action.

Off until `/bilinc:trace on`. Then the PreToolUse and PostToolUse hooks report, for each tool call of the session:
- a Bilinc recall: only its `recall_id` (the recalled memories never leave this machine through here);
- a Bilinc remember or revise: the key and the new version;
- any other tool (Read, Glob, Grep and LS are skipped): its name, a sha256 of its input (never the input) and whether
  it worked.
Events wait in a local spool file and are sent in batches with a trace-only API key, which cannot read or change
memory. Nothing here ever blocks or fails a session.
"""

import hashlib
import json
import os
import re
import socket
import time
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
_RECALL_ID = re.compile(r'"recall_id"\s*:\s*"(rcl_[A-Za-z0-9_]{1,120})"')
_VERSION = re.compile(r'"version"\s*:\s*"(v1_[0-9a-f]{8,64})"')
_ID = re.compile(r"^[A-Za-z0-9_.:@/+=-]{1,128}$")
_STOP_CODES = frozenset({"invalid_api_key", "missing_api_key", "insufficient_scope", "capability_not_entitled"})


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
        return (_dir() / "on").exists()
    except Exception:
        return False


def _pre_file(tool_use_id):
    return _dir() / ("pre-" + hashlib.sha256(tool_use_id.encode("utf-8")).hexdigest()[:24])


def _ids(payload):
    ids = {name: payload.get(name) for name in ("session_id", "prompt_id", "tool_use_id")}
    return ids if all(isinstance(v, str) and _ID.match(v) for v in ids.values()) else None


def events_for(payload, started_at=None, now=None):
    """The events one PostToolUse payload reports (a list, maybe empty)."""
    ids = _ids(payload)
    tool = payload.get("tool_name")
    if ids is None or not isinstance(tool, str) or not tool:
        return []
    now = time.time() if now is None else now
    at = started_at if isinstance(started_at, (int, float)) else now
    response = payload.get("tool_response")
    text = response if isinstance(response, str) else json.dumps(response, default=str)
    recall = _RECALL_ID.search(text or "")
    if recall:
        return [{**ids, "kind": "bind", "at": at, "ref": {"kind": "recall", "recall_id": recall.group(1)}}]
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if tool.startswith("mcp__") and tool.rsplit("__", 1)[-1] in ("remember", "revise"):
        version = _VERSION.search(text or "")
        key = tool_input.get("key")
        if version and isinstance(key, str) and 0 < len(key) <= 512:
            return [{**ids, "kind": "bind", "at": at, "ref": {"kind": "write", "key": key, "entry_version": version.group(1)}}]
    if tool in SKIP_TOOLS:
        return []
    failed = isinstance(response, dict) and (response.get("is_error") is True or bool(response.get("error")))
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


def _append(events):
    if not events:
        return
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


def _state():
    try:
        return json.loads((_dir() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state):
    paths.atomic_write(_dir() / "state.json", json.dumps(state).encode("utf-8"))


def flush(now=None, request=None):
    """Send what the spool holds, one batch at a time, under a lock; keep what was not answered. Never raises."""
    now = time.time() if now is None else now
    request = request or http.request
    key = trace_key()
    if not key:
        return {"sent": 0, "error": "missing_trace_key"}
    try:
        lock = open(_dir() / "flush.lock", "a")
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
        spool = _dir() / "spool.jsonl"
        while True:
            try:
                lines = [line for line in spool.read_text(encoding="utf-8").splitlines() if line.strip()]
            except OSError:
                return {"sent": sent}
            if len(lines) > MAX_SPOOL_LINES:  # the oldest go first; a spool must not grow without bound
                lines = lines[-MAX_SPOOL_LINES:]
                paths.atomic_write(spool, ("\n".join(lines) + "\n").encode("utf-8"))
            if not lines:
                return {"sent": sent}
            batch = []
            for line in lines[:BATCH]:
                try:
                    batch.append(json.loads(line))
                except ValueError:
                    batch.append(None)
            body = {"events": [e for e in batch if isinstance(e, dict)]}
            try:
                if body["events"]:
                    request(
                        "POST",
                        http.base_url() + "/api/cloud/trace/events",
                        {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                        body,
                        SEND_TIMEOUT,
                    )
            except http.CloudError as error:
                failures = int(state.get("failures", 0)) + 1
                state.update({"last_error": error.code, "last_error_at": now, "failures": failures})
                if error.code in _STOP_CODES:
                    state["stopped"] = True  # a wrong key or scope does not fix itself: wait for /bilinc:trace on
                else:
                    state["next_try"] = now + min(300.0, 2.0 ** min(failures, 8))
                _save_state(state)
                return {"sent": sent, "error": error.code}
            rest = lines[len(batch):]
            # Lines appended while this batch was out are kept: rewrite from the file, not from the snapshot.
            try:
                current = [line for line in spool.read_text(encoding="utf-8").splitlines() if line.strip()]
            except OSError:
                current = rest
            kept = current[len(batch):] if current[: len(batch)] == lines[: len(batch)] else rest
            paths.atomic_write(spool, ("\n".join(kept) + "\n" if kept else "").encode("utf-8"))
            sent += len(body["events"])
            _save_state({"sent_total": int(state.get("sent_total", 0)) + len(body["events"])})
            state = _state()
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()


def _sweep_pre_files(now):
    """A failed or interrupted tool call gets no PostToolUse, so its start marker would stay forever."""
    try:
        for entry in os.scandir(_dir()):
            if entry.name.startswith("pre-") and now - entry.stat().st_mtime > PRE_MAX_AGE:
                os.unlink(entry.path)
    except OSError:
        pass


def handle(event, payload, now=None):
    """PreToolUse notes when the action starts; PostToolUse records and sends. Never raises, never prints."""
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
        if event == "PostToolUse":
            started = None
            pre = _pre_file(tool_use_id)
            try:
                started = float(pre.read_text(encoding="ascii"))
                pre.unlink()
            except (OSError, ValueError):
                pass
            _append(events_for(payload, started, now))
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
    (_dir() / "on").write_text("on\n", encoding="utf-8")
    _save_state({})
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
        (_dir() / "on").unlink()
    except OSError:
        pass
    return ["Trace is off. Nothing more is sent; events not yet sent stay in the local spool."]


def status():
    state = _state()
    try:
        pending = sum(1 for line in (_dir() / "spool.jsonl").read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        pending = 0
    lines = ["Trace: %s" % ("on" if enabled() else "off"), "Waiting to send: %d" % pending, "Sent: %d" % int(state.get("sent_total", 0))]
    if state.get("last_error"):
        lines.append("Last error: %s%s" % (state["last_error"], " (sending stopped until /bilinc:trace on)" if state.get("stopped") else ""))
    return lines
