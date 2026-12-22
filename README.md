# orca-mcp

orca-mcp lets Claude and other AI apps use [Orca](https://orca.dev) on your computer from anywhere. It is a small
server that runs next to Orca and passes requests to the Orca command line over
[MCP](https://modelcontextprotocol.io), the protocol AI apps use to reach outside tools.

```text
Claude app  →  https://orca-mcp.example.com/mcp  →  tunnel  →  orca-mcp on your computer  →  Orca
```

**Everyone runs their own copy**, with their own Orca, their own token and their own address. There is no shared
server to connect to. `orca-mcp.example.com` and `YOUR_TOKEN` in this guide stand for your own values.

> [!WARNING]
> **Anyone who has your token has full control of your computer.** They can run any command as you, without a further
> check. Treat the token like a password, and read [Security](#security) before you put the server on the internet.

- [What it can do](#what-it-can-do)
- [Install it](#install-it) in six steps, or [let your coding agent do it](#for-agents)
- [Connect your apps](#connect-your-apps): claude.ai, Claude Code, Claude Desktop
- [Security](#security)
- [Day to day](#day-to-day): status, updates, stopping it, fixing problems
- [Settings and limits](#settings-and-limits)

## What it can do

An app you connect can do anything the Orca command line can do: message your bots, start and read agents, run
commands in terminals, manage worktrees, open files and schedule automations. For example, you can ask Claude on your
phone to give a bot a task at home and bring back its reply.

The app sees five tools:

| Tool | What it does |
| --- | --- |
| `orca` | Runs any Orca command, given as a list such as `["agent", "list", "--json"]`. Returns the exit code and output. |
| `orca_help` | Shows the help for a command, or lists every command. Read-only. |
| `orca_list_bots` | Lists your bots and what each is for. Read-only. |
| `orca_list_items` | Lists the work items a bot is tracking. Read-only. |
| `orca_send_to_bot` | Sends a message to a bot's Home chat and can wait for the reply. The bot sees it as coming from you. |

New Orca commands work without an update here, because `orca` and `orca_help` pass commands straight through.

What it can't do, or can't do until you set up more:

- **It needs your computer.** The computer has to be on, with Orca running.
- **It can't limit an app to some commands.** Whoever has the token can use all of them.
- **Desktop control** (`orca computer`) needs extra setup. macOS asks for the Accessibility and Screen Recording
  permissions. Linux needs a desktop session and the packages `python3-gi gir1.2-atspi-2.0 at-spi2-core`. See
  [Computer use](https://orca.dev/docs/cli/computer-use).
- **Browser control** (`orca goto`, `orca click` and so on) needs the Orca desktop app. With only the Orca server
  installed, start Orca with `ORCA_BROWSER_EXECUTABLE` set to a Chromium program.
- **It can't answer questions at a keyboard.** Run commands that ask, such as `orca account add`, through
  `orca terminal create --command '…'`.
- **It doesn't transfer files.** Paths in results, such as screenshots, are on the Orca computer.
- **It can't send as an Orca agent.** `orca orchestration send --to bot:<name>` only works inside an Orca chat or
  terminal. Use `orca_send_to_bot`.

## Install it

First choose how your apps will reach the server:

| | Cloudflare tunnel | Tailscale only |
| --- | --- | --- |
| Works with | Everything, including claude.ai and the mobile apps | Claude Code, Claude Desktop and other apps on your own Tailscale devices. **Not claude.ai or the mobile apps.** |
| You need | Your own domain, with its DNS on Cloudflare | Tailscale on both devices |
| On the public internet | Yes, protected by your token | No |

If you don't need claude.ai, Tailscale is the safer choice.

This has been run on Linux under WSL 2. **macOS is untested.** Windows itself is not supported, so use WSL 2 there.

### 1. Get the prerequisites

| You need | macOS | Linux and WSL |
| --- | --- | --- |
| Orca | `brew install --cask stablyai/orca/orca` | [AppImage, `.deb` or `.rpm`](https://orca.dev/docs/install) |
| Its command line | In Orca: Settings → General → Orca CLI. The command is `orca`. | Comes with the `.deb` and `.rpm`. For the AppImage: Settings → General → Orca CLI. The command is **`orca-ide`**. |
| git | `xcode-select --install` | `sudo apt install git` |
| [uv](https://docs.astral.sh/uv/) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | the same |
| `cloudflared`, for Cloudflare | `brew install cloudflared` | [pkg.cloudflare.com](https://pkg.cloudflare.com/index.html) |
| Tailscale, for Tailscale | [tailscale.com/download](https://tailscale.com/download) | the same |

You don't need to install Python. uv downloads the right version.

Check that Orca is running. The output should include `runtimeReachable: true`:

```sh
orca status        # macOS
orca-ide status    # Linux and WSL
```

**On Linux, plain `orca` may be the GNOME screen reader**, which is why Orca uses the name `orca-ide` there.

**On WSL**, install everything in the table inside WSL, including Orca. The server controls the Orca in WSL, not the
one on Windows. Step 5 also needs systemd: if `systemctl --user status` fails, add these lines to `/etc/wsl.conf`,
then run `wsl --shutdown` in PowerShell and open WSL again.

```ini
[boot]
systemd=true
```

**On a machine without a desktop**, `orca-ide serve service install` keeps Orca running. See
[Remote servers](https://orca.dev/docs/remote-servers).

### 2. Get the code

```sh
git clone https://github.com/modellismz/orca-mcp.git ~/orca-mcp
cd ~/orca-mcp
uv sync --frozen --no-dev
```

Keep it in `~/orca-mcp`, because the service files expect it there.

### 3. Create your token and settings

Start the server once. The first start creates your token:

```sh
uv run --frozen --no-dev orca_mcp.py --host 127.0.0.1
```

When it says `Uvicorn running`, press Ctrl+C. Your token is now in `config/token`, readable only by you. Nobody else
has it, and you don't need to send it to anyone.

Your settings go in `config/env`. Git ignores that whole folder.

```sh
# Linux and WSL only
echo 'ORCA_CLI_COMMAND=orca-ide' >> config/env

# Cloudflare only: your own host name, without https://
echo 'ORCA_MCP_PUBLIC_HOST=orca-mcp.example.com' >> config/env
```

### 4. Set up your address

#### With Cloudflare

Pick a name one level below your domain, such as `orca-mcp.example.com`. Cloudflare's free certificate doesn't cover
deeper names such as `orca.mcp.example.com`.

```sh
cloudflared tunnel login                                   # choose your domain in the browser
cloudflared tunnel create orca-mcp                         # prints the tunnel ID
cloudflared tunnel route dns orca-mcp orca-mcp.example.com
```

If your Cloudflare account already has a tunnel called `orca-mcp`, for example a colleague's, use another name in the
last two commands.

Now save the tunnel's settings. Change the first two lines before you run this:

```sh
TUNNEL_ID=PASTE_THE_TUNNEL_ID
PUBLIC_HOST=orca-mcp.example.com

cat > ~/.cloudflared/orca-mcp.yml <<EOF
tunnel: $TUNNEL_ID
credentials-file: $HOME/.cloudflared/$TUNNEL_ID.json
ingress:
  - hostname: $PUBLIC_HOST
    service: http://127.0.0.1:8765
  - service: http_status:404
EOF
cloudflared tunnel --config ~/.cloudflared/orca-mcp.yml ingress validate
```

Don't call the file `config.yml`, because every other tunnel you run would read it too.

Your address is `https://orca-mcp.example.com/mcp`.

#### With Tailscale only

There is nothing to set up. Without `ORCA_MCP_PUBLIC_HOST`, the server listens on your Tailscale address, and only
your Tailscale network can reach it. This prints your address:

```sh
echo "http://$(tailscale ip -4):8765/mcp"
```

If the `tailscale` command isn't found, as can happen with the macOS app, take the `100.…` address from the app and add
`--host 100.x.y.z` when you start the server. On WSL, install Tailscale inside WSL.

### 5. Keep it running

#### Linux and WSL

```sh
mkdir -p ~/.config/systemd/user
cp ~/orca-mcp/systemd/orca-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orca-mcp
loginctl enable-linger                      # keep it running when you log out
```

With Cloudflare, start the tunnel too:

```sh
cp ~/orca-mcp/systemd/orca-mcp-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orca-mcp-tunnel
```

Both restart after a crash and start with the machine. On WSL they run only while WSL is running.

#### macOS (untested)

macOS has no systemd. Run each command in its own terminal window and leave it open:

```sh
cd ~/orca-mcp && uv run --frozen --no-dev orca_mcp.py --public-host orca-mcp.example.com
```

```sh
cloudflared tunnel --no-autoupdate --config ~/.cloudflared/orca-mcp.yml run
```

For Tailscale only, leave out `--public-host …` and the second command. To start them at login you would need to write
a LaunchAgent for each. This repo doesn't include any.

### 6. Check it

```sh
URL=https://orca-mcp.example.com/mcp        # or your Tailscale address from step 4
cd ~/orca-mcp

curl -s -o /dev/null -w '%{http_code}\n' "$URL"
ORCA_MCP_TOKEN=$(cat config/token) uv run --frozen --no-dev examples/client.py "$URL"
```

The first check has no token, so it must print `401`. The second must list the five tools and then your bots. If not,
see [Fix problems](#fix-problems).

## Connect your apps

Some steps ask for your token. Print it on the Orca computer with `cat ~/orca-mcp/config/token`.

### claude.ai and the mobile apps

This needs the Cloudflare setup, because Anthropic's servers call yours. Add it once on claude.ai and it works in the
mobile and desktop apps too.

1. Open [claude.ai/customize/connectors](https://claude.ai/customize/connectors) and choose **Add**, then
   **Add custom connector**.
2. Enter `https://orca-mcp.example.com/mcp`. Leave the sign-in settings as Claude detects them (OAuth), and don't enter
   a client ID or secret.
3. Press **Add**, then **Connect** if it is shown. A page on your own address opens and asks for the **server token**.
   Paste your token and press **Approve**.

Before you paste the token, check that the address bar shows your own host name and that you started the sign-in
yourself. Approving someone else's sign-in gives them your computer.

Claude never sees your token this way. It gets its own, which lasts an hour and renews itself. After 30 days without
use you sign in again.

**On a Team or Enterprise plan**, only an owner or admin can add a connector, under Organization settings → Connectors,
and the whole organization then sees it. Only someone with your token can sign in to it, so don't share the token to
help a colleague connect. They need their own server.

### Claude Code

```sh
claude mcp add --transport http --scope user orca https://orca-mcp.example.com/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
claude mcp list
```

With Tailscale, use your `http://100.x.y.z:8765/mcp` address.

### Claude Desktop

If you added the connector on claude.ai, it is already there. Otherwise Claude Desktop can use the `mcp-remote` bridge,
which needs [Node.js](https://nodejs.org) on that computer. Add this to `claude_desktop_config.json` (Settings →
Developer → Edit Config), then restart the app:

```json
{
  "mcpServers": {
    "orca": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote@0.19.0", "https://orca-mcp.example.com/mcp",
        "--transport", "http-only",
        "--header", "Authorization:${AUTH_HEADER}"
      ],
      "env": { "AUTH_HEADER": "Bearer YOUR_TOKEN" }
    }
  }
}
```

Leave `Authorization:${AUTH_HEADER}` without a space. With a Tailscale address, add `"--allow-http"` to `args`.

### Any other app

Use the Streamable HTTP transport with your address and the header `Authorization: Bearer YOUR_TOKEN`.
[`examples/client.py`](examples/client.py) is a small Python client to start from.

## For agents

Paste this to a coding agent on the computer that runs Orca, after filling in the three values at the top. Everything
else is the same for everyone.

```text
Set up my own orca-mcp server on this computer.

MODE: cloudflare                       (or: tailscale, which ignores the next two)
YOUR_DOMAIN: example.com               (its DNS is on my Cloudflare account)
YOUR_HOSTNAME: orca-mcp.example.com    (one level below YOUR_DOMAIN)

Clone https://github.com/modellismz/orca-mcp.git into ~/orca-mcp and follow "Install it" in its README.md, using my
values in place of the examples.

Rules:
- ~/orca-mcp/config/token gives full control of this computer. Never print it, show it to me, or commit it. Use it
  only inside a command, as $(cat ~/orca-mcp/config/token).
- Never print or commit ~/.cloudflared/cert.pem or the tunnel's .json file.
- If a file, tunnel, DNS record or service you would create already exists, stop and ask me. Don't overwrite or
  delete it.
- Stop and ask me for anything that needs sudo, a browser sign-in, or a choice I haven't made.

Steps:
1. Check that git, uv, the Orca CLI (orca on macOS, orca-ide on Linux) and cloudflared or tailscale are installed, and
   that `orca status` or `orca-ide status` says runtimeReachable: true. On Linux, check `systemctl --user status`.
   Tell me what is missing before you install anything.
2. Clone the repo and run `uv sync --frozen --no-dev` in it.
3. Create the token: start the server with `--host 127.0.0.1`, wait for "Uvicorn running", then stop it.
4. Write ~/orca-mcp/config/env: ORCA_CLI_COMMAND=orca-ide on Linux, and ORCA_MCP_PUBLIC_HOST=YOUR_HOSTNAME in
   cloudflare mode.
5. In cloudflare mode, run `cloudflared tunnel login` if ~/.cloudflared/cert.pem is missing (I will use the browser),
   create the tunnel, route YOUR_HOSTNAME to it, and write ~/.cloudflared/orca-mcp.yml.
6. On Linux, install and start the systemd user services. On macOS, give me the commands to keep running.
7. Check it with step 6 of the README: 401 without the token, and the five tools with it.
8. If Claude Code is installed, add the server to it at user scope, passing the header as
   "Authorization: Bearer $(cat ~/orca-mcp/config/token)".

Finish by telling me the address, what is running, anything that failed, and how to add the address on claude.ai. I
will read the token myself.
```

### Config snippets

The [Claude Code command](#claude-code) and the [Claude Desktop JSON](#claude-desktop) are above. In these, replace
`YOUR_HOSTNAME`, `YOUR_HOME` and `YOUR_TUNNEL_ID`.

`~/orca-mcp/config/env`, read by the `orca-mcp` service. Leave out the second line for Tailscale only:

```sh
ORCA_CLI_COMMAND=orca-ide
ORCA_MCP_PUBLIC_HOST=YOUR_HOSTNAME
```

`~/.cloudflared/orca-mcp.yml`, read by the `orca-mcp-tunnel` service. `YOUR_HOME` is a full path, not `~`:

```yaml
tunnel: YOUR_TUNNEL_ID
credentials-file: YOUR_HOME/.cloudflared/YOUR_TUNNEL_ID.json
ingress:
  - hostname: YOUR_HOSTNAME
    service: http://127.0.0.1:8765
  - service: http_status:404
```

`.mcp.json`, for Claude Code in one project. The token comes from the environment, so the file is safe to commit:

```json
{
  "mcpServers": {
    "orca": {
      "type": "http",
      "url": "https://YOUR_HOSTNAME/mcp",
      "headers": { "Authorization": "Bearer ${ORCA_MCP_TOKEN}" }
    }
  }
}
```

Codex, which also reads the token from the environment:

```sh
codex mcp add orca --url https://YOUR_HOSTNAME/mcp --bearer-token-env-var ORCA_MCP_TOKEN
```

## Security

- **The token is yours alone.** Anyone who has it can run any command on your computer. Don't share it, and don't put it
  in a chat, a ticket, a screenshot or a repo. A colleague who wants this needs their own server.
- **Keep `config/` out of git.** It holds your token, your sign-ins (`oauth.json`), your settings (`env`) and the call
  log (`calls.log`). The repo's `.gitignore` already covers it, so never use `git add -f` on it.
- **Keep `~/.cloudflared/` private too.** `cert.pem` can change the tunnels and DNS of your domain, and the `.json`
  file can run your tunnel.
- **Keep your app's approval prompts on** for `orca` and `orca_send_to_bot`. The app reads bot replies, terminal output
  and web pages, and text in those can try to steer it.
- **Cloudflare can see the traffic.** It decrypts everything on the way through, including the token. Tailscale can't.
- **The call log keeps full commands**, including message text and any secret passed as an argument. Send secrets
  through the `orca` tool's `stdin` where the command supports it. That isn't logged.

### Change the token

Do this at once if the token may have leaked:

```sh
rm ~/orca-mcp/config/token
systemctl --user restart orca-mcp
```

The restart creates a new token. The old one stops working and claude.ai is signed out. Put the new token in every app
that uses it, and connect again on claude.ai. On macOS, stop the server and start it again instead of using
`systemctl`.

If someone else had the token, also look through `config/calls.log` for commands you didn't send. If you need time,
[stop the server](#stop-or-remove-it) first.

### Sign out claude.ai

This signs out every app that used the sign-in page, and keeps your token:

```sh
rm ~/orca-mcp/config/oauth.json
systemctl --user restart orca-mcp
```

Then remove the connector on claude.ai, and add it again if you still want it. Removing it on claude.ai alone doesn't
sign it out here. Its access then ends only after 30 days without use.

## Day to day

```sh
systemctl --user status orca-mcp orca-mcp-tunnel           # is it running?
journalctl --user -u orca-mcp -u orca-mcp-tunnel -f        # what is it doing?
tail -f ~/orca-mcp/config/calls.log                        # which commands were run?
```

### Update it

```sh
cd ~/orca-mcp && git pull && uv sync --frozen --no-dev
cp systemd/orca-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart orca-mcp
```

Your settings are in `config/env`, so copying the service file again doesn't lose them.

### Stop or remove it

```sh
systemctl --user stop orca-mcp-tunnel                      # off the internet until the next restart
systemctl --user disable --now orca-mcp-tunnel orca-mcp    # both off until you enable them again
```

To remove it for good, also remove the connector on claude.ai, run `cloudflared tunnel delete orca-mcp`, delete the DNS
record in the Cloudflare dashboard, and delete `~/orca-mcp`.

### Fix problems

| What you see | What to do |
| --- | --- |
| `401` with a token | The token is wrong or was changed. Compare it with `cat ~/orca-mcp/config/token`. |
| `403`, "Use https://" | Use the `https://` address. If you sent the token over `http://`, [change it](#change-the-token). |
| `421` | The host name differs from `ORCA_MCP_PUBLIC_HOST` in `config/env`. Correct it and restart `orca-mcp`. |
| `502` from Cloudflare | The tunnel works, but the server doesn't. Check `systemctl --user status orca-mcp`. |
| `530` or error 1033 from Cloudflare | The tunnel isn't running. Check `systemctl --user status orca-mcp-tunnel`. |
| "Could not start orca" | The server can't find the Orca command. Put its full path in `ORCA_CLI_COMMAND` in `config/env`. |
| Orca commands fail or hang on Linux | `orca` may be the GNOME screen reader. Set `ORCA_CLI_COMMAND=orca-ide` in `config/env`. |
| "Could not get this machine's Tailscale address" | Start Tailscale. For Cloudflare, set `ORCA_MCP_PUBLIC_HOST` instead. |
| "Too many wrong tokens" on the sign-in page | Wait 15 minutes, or restart `orca-mcp`. |

## Settings and limits

The service reads the environment variables from `config/env`. When you start the server by hand, pass the options.

| Option | Environment variable | Default |
| --- | --- | --- |
| `--public-host` | `ORCA_MCP_PUBLIC_HOST` | none |
| `--host` | `ORCA_MCP_HOST` | `127.0.0.1` with a public host, otherwise the address from `tailscale ip -4` |
| `--port` | `ORCA_MCP_PORT` | `8765` |
| `--allow-public-bind` | none | off |
| none | `ORCA_MCP_CONFIG_DIR` | `config/` in this folder |
| none | `ORCA_CLI_COMMAND` | `orca` from `PATH` |

- **Port:** if you change it, change it in `~/.cloudflared/orca-mcp.yml` too.
- **Host name:** requests for any name other than the public host are refused, even with the token. So are requests to
  the `http://` address, because the token would travel unencrypted.
- **Sign-in page:** on only with a public host. Only claude.ai, claude.com and apps on your own device can use it.
- **Address:** the server refuses to listen on anything but this computer or Tailscale, unless you pass
  `--allow-public-bind`. The token would then travel unencrypted. The tunnel doesn't need this option.
- **Time:** a command is stopped after 60 seconds, or up to 900 if the app asks for more with `timeout_seconds`. If the
  app gives up first, the command still runs on.
- **Output:** each of stdout and stderr is cut at 100 KB, with `truncated: true`. The command still finishes.
- **Log:** `config/calls.log` has one line per command, with the time, arguments, exit code and duration. It is kept to
  about 20 MB.

## Tests

```sh
uv run pytest
```

They use a fake `orca`, so they never touch the real one.
