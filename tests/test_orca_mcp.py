"""Tests use a fake `orca` binary, so they never touch the real Orca."""

import json
import logging
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError

import orca_mcp

ROOT = Path(__file__).resolve().parent.parent
FAKE_ORCA = f"""#!{sys.executable}
import json, os, subprocess, sys, time
args = sys.argv[1:]
if args[:1] == ["spam"]:
    sys.stdout.write("x" * int(args[1])); sys.stderr.write("done")
elif args[:1] == ["hang"]:
    child = subprocess.Popen(["sleep", "60"])
    print(child.pid, flush=True)
    time.sleep(60)
elif args[:1] == ["background"]:
    subprocess.Popen(["sleep", "20"])
    print("started")
elif args[:1] == ["fail"]:
    print("bad flag", file=sys.stderr); sys.exit(3)
elif args[:2] == ["bot", "chats"]:
    if args[2] != "--bot=Ranger":
        print(json.dumps({{"ok": False, "error": {{"message": "No bot named that"}}}})); sys.exit(1)
    print(json.dumps({{"ok": True, "result": {{"chats": [
        {{"id": "side", "home": False, "closed": False}}, {{"id": "home1", "home": True, "closed": False}}]}}}}))
elif args[:2] == ["agent", "send"]:
    assert args[2] == "--id=orca_session_id:home1" and args[3] == "--text=--now do it", args
    print(json.dumps({{"ok": True, "result": {{"status": "accepted", "receipt": {{"requestId": "r1"}}}}}}))
elif args[:2] == ["agent", "wait"]:
    done = args[3] == "--timeout=5"
    print(json.dumps({{"ok": True, "result": {{"status": "done" if done else "timed_out"}}}})); sys.exit(0 if done else 2)
elif args[:2] == ["agent", "read"]:
    print(json.dumps({{"ok": True, "result": {{"entries": [{{"kind": "message", "role": "assistant", "text": "early"}},
        {{"kind": "message", "role": "assistant", "text": "all done"}}, {{"kind": "tool", "name": "Bash"}}]}}}}))
else:
    print(json.dumps({{"args": args, "stdin": sys.stdin.read(), "cwd": os.getcwd(),
        "orca_env": sorted(k for k in os.environ if k.startswith("ORCA_"))}}))
"""


@pytest.fixture(autouse=True)
def fake_orca(tmp_path, monkeypatch):
    binary = tmp_path / "orca"
    binary.write_text(FAKE_ORCA)
    binary.chmod(0o700)
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(binary))


# --- argv ---


def test_argv_reaches_orca_literally():
    args = ["a b", "$(touch pwned)", "; id", "`id`", "'\"", "", "*", "--text=--now", "line\nbreak", "สวัสดี", "\\"]
    done = orca_mcp.run_orca(args)
    assert json.loads(done["stdout"])["args"] == args
    assert (done["exit_code"], done["timed_out"], done["truncated"]) == (0, False, False)


def test_stdin_is_passed_and_empty_by_default():
    assert json.loads(orca_mcp.run_orca(["x"], stdin="hello")["stdout"])["stdin"] == "hello"
    assert json.loads(orca_mcp.run_orca(["x"])["stdout"])["stdin"] == ""


def test_large_stdin_ignored_by_the_command_does_not_block():
    assert orca_mcp.run_orca(["fail"], stdin="x" * 1_000_000, timeout=10)["exit_code"] == 3


def test_caller_identity_is_not_inherited(monkeypatch):
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "someone")
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_1")
    seen = json.loads(orca_mcp.run_orca([])["stdout"])
    assert set(seen["orca_env"]) <= {"ORCA_USER_DATA_PATH"}
    assert seen["cwd"] == str(Path.home())


def test_nonzero_exit_is_reported():
    done = orca_mcp.run_orca(["fail"])
    assert (done["exit_code"], done["stderr"]) == (3, "bad flag\n")


def test_unstartable_commands_explain_themselves(monkeypatch):
    with pytest.raises(ToolError, match="null byte"):
        orca_mcp.run_orca(["a\0b"])
    monkeypatch.setenv("ORCA_CLI_COMMAND", "/nonexistent/orca")
    with pytest.raises(ToolError, match="No such file"):
        orca_mcp.run_orca(["status"])


# --- timeout and output cap ---


def test_timeout_kills_the_command_and_its_children():
    start = time.monotonic()
    done = orca_mcp.run_orca(["hang"], timeout=1)
    assert time.monotonic() - start < 6
    assert (done["exit_code"], done["timed_out"]) == (None, True)
    child = int(done["stdout"])  # output before the timeout is kept
    state = Path(f"/proc/{child}/stat")
    assert not state.exists() or state.read_text().split()[2] == "Z"


def test_background_child_holding_the_pipes_does_not_block():
    start = time.monotonic()
    done = orca_mcp.run_orca(["background"], timeout=15)
    assert time.monotonic() - start < 6
    assert (done["exit_code"], done["stdout"]) == (0, "started\n")


@pytest.mark.parametrize(("size", "truncated"), [(1000, False), (1001, True), (5_000_000, True)])
def test_output_cap(size, truncated):
    done = orca_mcp.run_orca(["spam", str(size)], max_output=1000)
    assert (len(done["stdout"]), done["truncated"]) == (1000, truncated)
    assert (done["exit_code"], done["stderr"]) == (0, "done")  # the command still ran to its end


# --- tools ---


def test_send_to_bot():
    sent = orca_mcp.orca_send_to_bot("Ranger", "--now do it")
    assert sent["session_id"] == "orca_session_id:home1"
    assert (sent["request_id"], sent["status"], sent["reply"]) == ("r1", "accepted", None)
    assert orca_mcp.orca_send_to_bot("Ranger", "--now do it", 5)["reply"] == "all done"
    slow = orca_mcp.orca_send_to_bot("Ranger", "--now do it", 1)
    assert (slow["status"], slow["reply"]) == ("timed_out", None)
    with pytest.raises(ToolError, match="No bot named"):
        orca_mcp.orca_send_to_bot("nobody", "hi")


def test_help_takes_command_words_only():
    assert json.loads(orca_mcp.orca_help("orca bot list"))["args"] == ["bot", "list", "--help"]
    with pytest.raises(ToolError):
        orca_mcp.orca_help("worktree rm --force")


# --- token and bind address ---


def test_token_is_private_stable_and_refused_when_exposed(tmp_path):
    path = tmp_path / "config" / "token"
    token = orca_mcp.load_token(path)
    assert len(token) >= 40 and orca_mcp.load_token(path) == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    with pytest.raises(SystemExit, match="readable by other users"):
        orca_mcp.load_token(path)


def test_empty_token_file_is_refused(tmp_path):
    path = tmp_path / "token"
    path.touch(0o600)
    with pytest.raises(SystemExit, match="no usable token"):
        orca_mcp.load_token(path)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "100.101.102.103", "fd7a:115c:a1e0::1"])
def test_private_hosts_are_allowed(host):
    orca_mcp.check_host(host, allow_public=False)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "8.8.8.8", "100.128.0.1", "192.168.1.5"])
def test_other_hosts_need_the_flag(host):
    with pytest.raises(SystemExit, match="Refusing"):
        orca_mcp.check_host(host, allow_public=False)
    orca_mcp.check_host(host, allow_public=True)


def test_hostnames_are_refused():
    with pytest.raises(SystemExit, match="IP address"):
        orca_mcp.check_host("example.com", allow_public=True)


# --- the real server process over HTTP ---


@pytest.fixture
def server(tmp_path, request):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = tmp_path / "config"
    proc = subprocess.Popen(
        [sys.executable, ROOT / "orca_mcp.py", "--port", str(port), *getattr(request, "param", ["--host", "127.0.0.1"])],
        env={**os.environ, "ORCA_MCP_CONFIG_DIR": str(config)},
        stderr=subprocess.PIPE,
        text=True,
    )
    output = []
    for line in proc.stderr:
        output.append(line)
        if "Uvicorn running" in line:
            break
    else:
        pytest.fail("server did not start: " + "".join(output))
    token = (config / "token").read_text().strip()
    assert token not in "".join(output)
    yield f"http://127.0.0.1:{port}/mcp", token, config
    proc.terminate()
    proc.communicate(timeout=10)


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}


def test_requests_without_the_token_are_rejected(server):
    url, token, config = server
    accept = {"accept": "application/json, text/event-stream"}
    for auth in [None, "", "Bearer", "Bearer wrong", token, f"Basic {token}", f"Bearer {token}x"]:
        headers = accept if auth is None else {**accept, "authorization": auth}
        reply = httpx2.post(url, json=INITIALIZE, headers=headers)
        assert (auth, reply.status_code) == (auth, 401)
        assert reply.headers["www-authenticate"] == "Bearer"
    for method, path in [("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/"), ("GET", "/.well-known/x")]:
        assert httpx2.request(method, url.replace("/mcp", path)).status_code == 401
    assert (config / "calls.log").read_text() == ""
    assert httpx2.post(url, json=INITIALIZE, headers={**accept, "authorization": f"Bearer {token}"}).status_code == 200


def initialize(url, token=None, **headers):
    headers["accept"] = "application/json, text/event-stream"
    if token:
        headers["authorization"] = f"Bearer {token}"
    return httpx2.post(url, json=INITIALIZE, headers=headers).status_code


# No --host here, so this also checks that --public-host binds to 127.0.0.1.
@pytest.mark.parametrize("server", [["--public-host", "mcp.example.com"]], indirect=True)
def test_public_host_is_accepted_but_still_needs_the_token(server):
    url, token, _ = server
    public = {"host": "mcp.example.com"}
    assert initialize(url, **public) == 401
    assert initialize(url, "wrong", **public) == 401
    assert initialize(url, token, **public) == 200
    assert initialize(url, token, **public, origin="https://mcp.example.com") == 200
    assert initialize(url, token) == 200  # local clients keep working
    assert initialize(url, token, host="evil.example.com") == 421
    assert initialize(url, token, **public, origin="https://evil.example.com") == 403
    assert initialize(url, token, **public, **{"x-forwarded-proto": "https"}) == 200
    assert initialize(url, token, **public, **{"x-forwarded-proto": "http"}) == 403


def test_other_host_names_are_refused_without_public_host(server):
    url, token, _ = server
    assert initialize(url, token, host="mcp.example.com") == 421


@pytest.mark.parametrize("name", ["https://mcp.example.com", "mcp.example.com/mcp", "mcp.example.com:443", "*", "*.a.b", "a"])
def test_public_host_must_be_a_bare_name(name):
    with pytest.raises(SystemExit, match="bare lowercase host name"):
        orca_mcp.host_checks("127.0.0.1", name)


def test_default_bind_is_tailscale_unless_there_is_a_public_host(monkeypatch, tmp_path):
    bound = []
    monkeypatch.setattr(orca_mcp, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(orca_mcp, "tailscale_ip", lambda: "100.64.0.9")
    monkeypatch.setattr(orca_mcp.uvicorn, "run", lambda app, host, port, **_: bound.append((host, port)))
    monkeypatch.setattr(orca_mcp.os, "umask", lambda mask: mask)
    for args in ([], ["--public-host", "mcp.example.com"], ["--public-host", "mcp.example.com", "--host", "100.64.0.9"]):
        monkeypatch.setattr(sys, "argv", ["orca_mcp.py", *args])
        orca_mcp.main()
    assert bound == [("100.64.0.9", 8765), ("127.0.0.1", 8765), ("100.64.0.9", 8765)]


def test_mcp_client_can_call_tools_and_calls_are_logged(server):
    url, token, config = server

    async def session():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                ran = await client.call_tool("orca", {"args": ["bot", "--text=$HOME"], "stdin": '{"a": 1}'})
                failed = await client.call_tool("orca_list_items", {"bot": "x"})
                bad = await client.call_tool("orca", {"args": "bot list"})
                return names, ran, failed, bad

    names, ran, failed, bad = anyio.run(session)
    assert names == {"orca", "orca_help", "orca_list_bots", "orca_list_items", "orca_send_to_bot"}
    seen = json.loads(ran.structured_content["stdout"])
    assert (seen["args"], seen["stdin"]) == (["bot", "--text=$HOME"], '{"a": 1}')
    assert failed.is_error and bad.is_error

    log = config / "calls.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    first = json.loads(log.read_text().splitlines()[0])
    assert (first["argv"], first["exit_code"]) == (["bot", "--text=$HOME"], 0)
    assert first["time"].endswith("+00:00")


def test_timed_out_calls_are_logged():
    records = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(json.loads(record.getMessage()))
    orca_mcp.call_log.addHandler(handler)
    orca_mcp.call_log.setLevel(logging.INFO)
    try:
        orca_mcp.run_orca(["hang"], timeout=0.5)
    finally:
        orca_mcp.call_log.removeHandler(handler)
    assert (records[0]["argv"], records[0]["exit_code"], records[0]["timed_out"]) == (["hang"], None, True)
