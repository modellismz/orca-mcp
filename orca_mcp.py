"""MCP server that exposes the Orca CLI over Streamable HTTP.

Anyone who can reach the port and holds the token has full control of this machine: every Orca
command is available, including `orca terminal`. Access is limited by who can connect, not by
which commands they can run. See README.md.
"""

import argparse
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, TypedDict

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from orca_oauth import OAuth

CONFIG_DIR = Path(os.environ.get("ORCA_MCP_CONFIG_DIR") or Path(__file__).resolve().parent / "config")
DEFAULT_PORT = 8765
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 900
MAX_OUTPUT_BYTES = 100_000  # kept per stream; the rest is read and dropped
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]

call_log = logging.getLogger("orca_mcp.calls")
call_log.propagate = False


# --- Running orca -------------------------------------------------------------------------------


class OrcaResult(TypedDict):
    exit_code: int | None  # None when the command timed out
    timed_out: bool
    stdout: str
    stderr: str
    truncated: bool  # stdout or stderr was longer than the cap


def child_env() -> dict[str, str]:
    """Drop ORCA_* so commands never act as the Orca chat or terminal that started this server."""
    return {k: v for k, v in os.environ.items() if not k.startswith("ORCA_") or k == "ORCA_USER_DATA_PATH"}


def run_orca(
    args: list[str], timeout: float = DEFAULT_TIMEOUT, stdin: str = "", max_output: int = MAX_OUTPUT_BYTES
) -> OrcaResult:
    """Run the Orca binary with args as a literal argv. No shell is involved."""
    started, clock = datetime.now(timezone.utc), time.monotonic()
    exit_code: int | None = None
    timed_out = False
    try:
        try:
            stdin_bytes = stdin.encode()
            proc = subprocess.Popen(
                [os.environ.get("ORCA_CLI_COMMAND") or "orca", *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env(),
                cwd=Path.home(),
                start_new_session=True,  # own process group, so a timeout also kills its children
            )
        except (OSError, ValueError) as error:  # no such binary, argument too long, NUL byte
            raise ToolError(f"Could not start orca: {error}") from error
        out, err = bytearray(), bytearray()

        def drain(stream: Any, kept: bytearray) -> None:
            while chunk := stream.read1(65536):
                kept += chunk[: max_output + 1 - len(kept)]

        def feed() -> None:
            try:
                with proc.stdin as pipe:
                    pipe.write(stdin_bytes)
            except BrokenPipeError:
                pass  # the command did not read its stdin

        io = [
            threading.Thread(target=drain, args=(proc.stdout, out), daemon=True),
            threading.Thread(target=drain, args=(proc.stderr, err), daemon=True),
            threading.Thread(target=feed, daemon=True),
        ]
        for thread in io:
            thread.start()
        try:
            exit_code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_group(proc)
        # A background process left by the command can hold the pipes open; don't wait for it.
        for thread in io:
            thread.join(1)
        return OrcaResult(
            exit_code=exit_code,
            timed_out=timed_out,
            stdout=out[:max_output].decode(errors="replace"),
            stderr=err[:max_output].decode(errors="replace"),
            truncated=len(out) > max_output or len(err) > max_output,
        )
    finally:
        call_log.info(
            json.dumps(
                {
                    "time": started.isoformat(timespec="milliseconds"),
                    "argv": args,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "seconds": round(time.monotonic() - clock, 3),
                },
                ensure_ascii=False,
            )
        )


def kill_group(proc: subprocess.Popen[bytes]) -> None:
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # also reaches children that ignored SIGTERM
    except ProcessLookupError:
        pass
    proc.wait()


def orca_json(args: list[str], timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Run an Orca command with --json and return its `result`, or raise with Orca's own message."""
    done = run_orca([*args, "--json"], timeout)
    try:
        reply = json.loads(done["stdout"])
    except json.JSONDecodeError:
        reason = "timed out" if done["timed_out"] else f"exit code {done['exit_code']}"
        raise ToolError(
            f"orca {' '.join(args[:2])} gave no usable JSON ({reason}, truncated={done['truncated']}): "
            f"{(done['stderr'] or done['stdout'])[:2000]}"
        ) from None
    if not reply.get("ok"):
        raise ToolError(f"orca {' '.join(args[:2])}: {reply.get('error', {}).get('message', reply)}")
    return reply["result"]


# --- Tools --------------------------------------------------------------------------------------

mcp = MCPServer(
    "orca_mcp",
    instructions=(
        "Controls Orca, a multi-agent IDE, on a remote machine. To give work to one of its bots, use "
        "orca_list_bots then orca_send_to_bot. For anything else, find the command with orca_help and run "
        "it with orca. Commands run on the Orca machine: file paths, terminals and the desktop are that "
        "machine's, not yours."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


@mcp.tool(title="Run an Orca command", annotations=ToolAnnotations(destructive_hint=True, open_world_hint=True))
def orca(
    args: Annotated[
        list[str],
        Field(
            description='Arguments after `orca`, one per element, passed literally with no shell: ["agent", "list", '
            '"--json"]. Do not quote or escape values. Write --flag=value when a value starts with "-".'
        ),
    ],
    timeout_seconds: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_TIMEOUT,
            description="The command is killed after this long. Raise it for commands that wait, and set their own "
            "--timeout lower than this.",
        ),
    ] = DEFAULT_TIMEOUT,
    stdin: Annotated[
        str, Field(description="Text for the command's standard input, e.g. with `--body-file -`. Not logged.")
    ] = "",
) -> OrcaResult:
    """Run any Orca CLI command on the Orca machine and return its exit code, stdout and stderr.

    Look up unfamiliar commands with orca_help first. Most commands accept --json. Each stream is cut at
    100 KB with truncated=true; ask for less with --limit or a narrower command. There is no terminal, so
    a command that needs a person at the keyboard should be run through `orca terminal create --command`.
    """
    return run_orca(args, timeout_seconds, stdin)


@mcp.tool(title="Orca command help", annotations=READ_ONLY)
def orca_help(
    command: Annotated[
        str, Field(description='Command path such as "terminal send" or "bot". Empty lists every command.')
    ] = "",
) -> str:
    """Return `orca <command> --help`: usage, flags, notes and examples for a command or command group."""
    path = command.split()
    if path[:1] == ["orca"]:
        path = path[1:]
    if any(word.startswith("-") for word in path):
        raise ToolError("Give only the command words, without flags.")
    done = run_orca([*path, "--help"])
    return done["stdout"] or done["stderr"]


@mcp.tool(title="List Orca bots", annotations=READ_ONLY)
def orca_list_bots() -> dict[str, Any]:
    """List the bots on the Orca machine: name, what each is for, and whether it is paused."""
    return orca_json(["bot", "list"])


@mcp.tool(title="List a bot's items", annotations=READ_ONLY)
def orca_list_items(
    bot: Annotated[str, Field(description="Bot name from orca_list_bots.")],
    include_closed: Annotated[bool, Field(description="Also list finished and cancelled items.")] = False,
) -> dict[str, Any]:
    """List the work items a bot is tracking, newest change first, with status and links."""
    return orca_json(["bot", "item", "list", f"--bot={bot}", *(["--all"] if include_closed else [])])


@mcp.tool(
    title="Send a message to a bot", annotations=ToolAnnotations(destructive_hint=True, open_world_hint=True)
)
def orca_send_to_bot(
    bot: Annotated[str, Field(description="Bot name from orca_list_bots.")],
    message: Annotated[str, Field(min_length=1, description="What to tell the bot.")],
    wait_seconds: Annotated[
        int,
        Field(
            ge=0,
            le=600,
            description="Wait up to this long for the bot to finish and return its reply. 0 returns once the "
            "message is accepted.",
        ),
    ] = 0,
) -> dict[str, Any]:
    """Send a message to a bot's Home chat, as if its owner had typed it, and optionally wait for the reply.

    A busy bot takes the message after its current turn. If status is not "done", don't send again: call
    orca with ["agent", "wait", request_id] or ["agent", "read", session_id] to get the reply later.
    """
    chats = orca_json(["bot", "chats", f"--bot={bot}"])["chats"]
    home = next((c for c in chats if c.get("home") and not c.get("closed")), None)
    if home is None:
        raise ToolError(f"{bot} has no open Home chat. See `orca bot chats --bot {bot} --all`.")
    session_id = f"orca_session_id:{home['id']}"
    sent = orca_json(["agent", "send", f"--id={session_id}", f"--text={message}"])
    request_id = sent["receipt"]["requestId"]
    result = {"bot": bot, "session_id": session_id, "request_id": request_id, "status": sent["status"], "reply": None}
    if wait_seconds:
        # The message is already sent, so a failed wait or read must not look like a failed send.
        try:
            waited = orca_json(
                ["agent", "wait", f"--request-id={request_id}", f"--timeout={wait_seconds}"], wait_seconds + 15
            )
            result["status"] = waited["status"]
            if waited["status"] == "done":
                entries = orca_json(["agent", "read", f"--id={session_id}"])["entries"]
                said = [e["text"] for e in entries if e.get("role") == "assistant" and e.get("text")]
                result["reply"] = said[-1] if said else None
        except ToolError as error:
            result["wait_error"] = str(error)
    return result


# --- Who can connect ----------------------------------------------------------------------------


class RequireToken:
    """ASGI wrapper that refuses every request without the server token or an OAuth token.

    Only the OAuth sign-in pages, which are on when `oauth` is given, are open to everyone.
    """

    def __init__(self, app: Any, token: str, oauth: OAuth | None = None) -> None:
        self.app = app
        self.token = token.encode()
        self.oauth = oauth

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        received, path = dict(scope["headers"]), scope["path"]
        if received.get(b"x-forwarded-proto") == b"http":  # Cloudflare serves http:// too
            return await refuse(send, 403, "Use https://. A token sent over http:// is not encrypted, so change it.")
        if self.oauth and self.oauth.serves(path):
            return await self.oauth.app(scope, receive, send)
        scheme, _, given = received.get(b"authorization", b"").partition(b" ")
        given = given.strip() if scheme.lower() == b"bearer" else b""
        if not (
            hmac.compare_digest(given, self.token)
            or (self.oauth and self.oauth.accepts(given.decode("latin-1")))
        ):
            challenge = self.oauth.challenge(path, bool(given)) if self.oauth else "Bearer"
            return await refuse(send, 401, "Missing or wrong bearer token", challenge)
        if path == "/":  # the address without /mcp works too
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self.app(scope, receive, send)


async def refuse(send: Any, status: int, reason: str, challenge: str = "") -> None:
    headers = [(b"content-type", b"text/plain")]
    if challenge:
        headers.append((b"www-authenticate", challenge.encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": f"{reason}\n".encode()})


def load_token(path: Path) -> str:
    """Read the token, creating it (0600) on first run."""
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(secrets.token_urlsafe(32) + "\n")
        print(f"Created a new token in {path}", file=sys.stderr)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        sys.exit(f"{path} is readable by other users. Delete it to get a new token, then restart.")
    token = path.read_text().strip()
    if len(token) < 32:
        sys.exit(f"{path} holds no usable token (under 32 characters). Delete it to get a new one, then restart.")
    return token


def tailscale_ip() -> str:
    try:
        found = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10, check=True)
        return found.stdout.split()[0]
    except (OSError, subprocess.SubprocessError, IndexError) as error:
        sys.exit(f"Could not get this machine's Tailscale address ({error}). Start Tailscale or pass --host.")


def check_host(host: str, allow_public: bool) -> None:
    """Allow loopback and tailnet addresses; anything else is reachable by strangers and needs the flag."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        sys.exit(f"--host must be an IP address, not {host!r}.")
    if not (allow_public or ip.is_loopback or any(ip in net for net in TAILNET)):
        sys.exit(
            f"Refusing to listen on {host}: it is not a loopback or Tailscale address, and this server gives full "
            "control of the machine over unencrypted HTTP. Pass --allow-public-bind if you really mean it."
        )


def host_checks(netloc: str, public_host: str | None) -> TransportSecuritySettings | None:
    """Accept the tunnel's public name in the Host header. None keeps the SDK's checks for the bind address."""
    if not public_host:
        return None
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", public_host):
        sys.exit(f"--public-host must be a bare lowercase host name such as mcp.example.com, not {public_host!r}.")
    return TransportSecuritySettings(
        allowed_hosts=[public_host, f"{netloc}:*", "127.0.0.1:*", "localhost:*"],
        allowed_origins=[f"https://{public_host}"],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Expose the Orca CLI to MCP clients over Streamable HTTP.")
    parser.add_argument(
        "--host",
        default=os.environ.get("ORCA_MCP_HOST"),
        help="default: the Tailscale address, or 127.0.0.1 with --public-host",
    )
    parser.add_argument("--port", type=int, default=os.environ.get("ORCA_MCP_PORT", DEFAULT_PORT))
    parser.add_argument(
        "--public-host",
        default=os.environ.get("ORCA_MCP_PUBLIC_HOST"),
        metavar="NAME",
        help="serve a tunnel on this machine that publishes https://NAME",
    )
    parser.add_argument(
        "--allow-public-bind", action="store_true", help="allow an address that is neither loopback nor Tailscale"
    )
    options = parser.parse_args()
    host = options.host or ("127.0.0.1" if options.public_host else tailscale_ip())
    check_host(host, options.allow_public_bind)
    netloc = f"[{host}]" if ":" in host else host
    security = host_checks(netloc, options.public_host)

    os.umask(0o077)  # the call log holds full arguments
    token = load_token(CONFIG_DIR / "token")
    call_log.addHandler(
        RotatingFileHandler(
            CONFIG_DIR / "calls.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8", errors="backslashreplace"
        )
    )
    call_log.setLevel(logging.INFO)

    app = RequireToken(
        mcp.streamable_http_app(stateless_http=True, host=host, transport_security=security),
        token,
        OAuth(CONFIG_DIR / "oauth.json", token, options.public_host) if options.public_host else None,
    )
    print(f"Orca MCP server: http://{netloc}:{options.port}/mcp (token in {CONFIG_DIR / 'token'})", file=sys.stderr)
    if options.public_host:
        print(f"Public address, once the tunnel is up: https://{options.public_host}/mcp", file=sys.stderr)
    uvicorn.run(app, host=host, port=options.port, ws="none", timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
