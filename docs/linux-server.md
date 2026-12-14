# ocf-py on a Linux server

How to run OCF Sync on a Linux machine without a desktop, for example a
server where coding agents run behind a web UI (T3 Code with Claude Code,
Codex and Antigravity). The server then behaves like the desktop machines:
it writes every changed session into the shared archive, renders its
Markdown, indexes it into the shared Meilisearch index, and shows up under
"Machines" in the desktop apps.

```
agents (Claude Code, Codex, Antigravity) --> ~/.claude, ~/.codex, agy data dirs
                                                  |
                     ocf-sync.service (ocf sync)  |  export, render, index
                                                  v
                             ~/ocf/archive, ~/ocf/archive-md  -->  Meilisearch
                                                  |
                  ocf-archive-push.timer (every 2 min, rclone copy)
                                                  v
                  Google Drive: ocf-archive, ocf-archive-md (shared archive)
```

Tested on Ubuntu 26.04 with systemd user services (December 2026).

## 1. Prerequisites

- The **user that runs the agents**. The service has to read that user's
  `~/.claude`, `~/.codex` and agent data directories, so it runs as that
  user, not as root. Below it is called `agents`; on the reference server
  it is `t3code`.
- `git`, and `rclone` for the shared archive (`sudo apt install rclone`).
- [uv](https://docs.astral.sh/uv/) for Python. It needs no root and brings
  its own Python if the system one lacks `venv`:

  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

- Keep the user's services running without a login session (once, as root):

  ```bash
  sudo loginctl enable-linger agents
  ```

When you work over `ssh` or `su`, `systemctl --user` needs the user's
runtime directory: `export XDG_RUNTIME_DIR=/run/user/$(id -u)`.

## 2. Install

```bash
git clone https://github.com/open-conversation-format/ocf-py.git ~/ocf-py
```

```bash
cd ~/ocf-py && uv sync --extra search
```

The tray app (`ocf app`, extra `app`) is not needed on a server.

## 3. Configure

Store the settings once. With `--save` the command stores them and exits;
the continuous run is the service's job.

```bash
~/ocf-py/.venv/bin/ocf sync --archive ~/ocf/archive --md ~/ocf/archive-md --url https://MEILI-HOST --tools claude-code-cli codex antigravity --save
```

- `--tools`: only the agents installed on the server. The desktop-only
  adapters (`claude-code-app`, `claude-cowork-app`, `cursor`) find nothing
  there anyway.
- The settings live in `~/.local/state/ocf/sync-settings.json`; the
  per-machine manifests, activity log and index backlog under
  `~/.local/state/ocf/sync/`.
- The machine name in the archive is the host name (override with
  `OCF_MACHINE`).

Check them:

```bash
~/ocf-py/.venv/bin/ocf sync --status
```

**API key.** Servers usually have no credential store, so the key goes into
an environment file that only this user can read:

```bash
mkdir -p ~/.config/ocf && cp ~/ocf-py/contrib/systemd/ocf-sync.env.example ~/.config/ocf/ocf-sync.env && chmod 600 ~/.config/ocf/ocf-sync.env
```

Then set `MEILI_MASTER_KEY=...` in that file. A dedicated Meilisearch key
with document add/delete, index creation and settings rights is cleaner than
the master key. Without a key the sync archives and renders, warns, and
indexes the waiting sessions once the key is there and the service restarted.

Where root should manage the key instead, put the same line into
`/etc/ocf/ocf-sync.env`, readable by the agents' user only
(`chown root:agents`, `chmod 640`). The service loads both files; the one in
`~/.config/ocf/` wins when both set the key. ocf-py reads these files too, so
shell commands (`ocf sync --status`, `ocf sync --once`, `ocf index`) use the
same key as the service. `ocf sync --status` names the source, e.g.
`API key from /home/agents/.config/ocf/ocf-sync.env`. Lookup order: `--key`,
the credential store (desktop), `MEILI_MASTER_KEY`, the user's file,
`/etc/ocf/ocf-sync.env`.

## 4. The sync service

```bash
mkdir -p ~/.config/systemd/user && cp ~/ocf-py/contrib/systemd/ocf-sync.service ~/ocf-py/contrib/systemd/ocf-archive-push.* ~/.config/systemd/user/
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now ocf-sync
```

The unit runs `~/ocf-py/.venv/bin/ocf sync` with the environment file from
step 3 and restarts it on failure. It stops cleanly on `systemctl --user
stop ocf-sync` (the machine is then shown as stopped).

## 5. The shared archive (Google Drive via rclone)

The server writes a local archive; a timer copies it into the shared folders
every two minutes. **Copy, never sync**: the shared folders hold every other
machine's sessions too, and `rclone sync` would delete them. Copying is safe
because each session file has one writer. Writing straight into an
`rclone mount` is not recommended (atomic renames, partially written files).

**Connect rclone to Google Drive.** The server has no browser, so rclone's
login callback (`http://127.0.0.1:53682/`) is forwarded from the machine you
sit at. On Windows, port 53682 is often inside a range reserved by Hyper-V /
WSL (`netsh interface ipv4 show excludedportrange protocol=tcp`; "bind ...
Permission denied" when forwarding). Then forward a free local port instead,
e.g. 18682:

```bash
ssh -L 18682:127.0.0.1:53682 agents@SERVER
```

In that session run `rclone config` and answer: `n` (new remote), name
`gdrive`, storage `drive`, client id and secret empty, scope `1` (full
access), advanced config `n`, auto config `y`. rclone prints
`http://127.0.0.1:53682/auth?state=...` and waits.

1. Open that link in your local browser **with the port changed to 18682**
   and sign in to Google.
2. Google redirects to `http://127.0.0.1:53682/?state=...&code=...`, which
   does not load locally. Change the port in the address bar to **18682**
   again and press Enter. (Alternatively run `curl '<that URL>'` on the
   server while rclone waits.) rclone answers "Success".
3. Shared Drive `n`, confirm `y`, quit `q`.

Check that the shared folders are visible, then start the timer:

```bash
rclone lsd gdrive: | grep ocf-archive
```

```bash
systemctl --user enable --now ocf-archive-push.timer
```

The unit copies `~/ocf/archive` to `gdrive:ocf-archive` and `~/ocf/archive-md`
to `gdrive:ocf-archive-md`; adjust the paths in `ocf-archive-push.service`
if the shared folders are elsewhere. Desktop machines see the files once
their Drive client has downloaded them, usually within a minute.

## 6. Watching it

- **Activity** (every line the desktop app shows under "Activity"):

  ```bash
  journalctl --user -u ocf-sync -f
  ```

- **Overview** (settings, machines, recent activity): `~/ocf-py/.venv/bin/ocf sync --status`
- **Copies to Drive**: `journalctl --user -u ocf-archive-push` and
  `systemctl --user list-timers`.
- **On the desktop**: the server appears under "Machines" in `ocf app`
  (status file `ocf-archive/.ocf-machines/<host>.json`).

## 7. Updating

All machines should run the same ocf-py. The sync checks the remote once
an hour and logs "new ocf-py commit(s) on the remote"; it never updates
itself.

```bash
cd ~/ocf-py && git pull && uv sync --extra search && systemctl --user restart ocf-sync
```

## 8. Agents on the server

| Agent | Read from | Notes |
| --- | --- | --- |
| Claude Code (CLI, Agent SDK) | `~/.claude/projects/` | Tool `claude-code-cli`. |
| Codex (CLI, app-server) | `~/.codex/sessions/`, `archived_sessions/` | Codex Desktop's imports of other agents' sessions are skipped by default (`--codex-imports on`). |
| Antigravity (CLI `agy`, ACP) | `~/.gemini/antigravity*/brain/`, T3 Code: `~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/brain/` | Reads `transcript_full.jsonl`; see [`src/ocf/exporters/README.md`](../src/ocf/exporters/README.md#antigravity). |

**T3 Code** drives these agents through their own interfaces, so their
sessions land in the agents' usual places and need no extra adapter. Its
own database (`~/.t3/userdata/statev2.sqlite`) is not read. Messages are
archived verbatim: Antigravity user turns contain T3's
`<t3_code_instructions>` wrapper, resent after every idle pause; the
exporters README explains why.

## 9. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| "Search index skipped: no API key" | `MEILI_MASTER_KEY` missing in `~/.config/ocf/ocf-sync.env` (or `/etc/ocf/ocf-sync.env`); set it, `systemctl --user restart ocf-sync`. Waiting sessions are indexed then. `ocf sync --status` shows which source it found. |
| "Archive not reachable" | `~/ocf/archive` missing or not mounted; the sync retries every round. |
| `systemctl --user` fails over ssh | `export XDG_RUNTIME_DIR=/run/user/$(id -u)`; linger enabled? |
| A session is missing on the desktop | Check `ls ~/ocf/archive`, then `rclone lsf gdrive:ocf-archive`; the desktop Drive client may still be downloading. |
| "OCF Sync is already running" | One sync per user and machine; `systemctl --user status ocf-sync`. |
| Nothing written although an agent was used | `ocf sync --status` (tools list); `ocf list <tool>` shows what the adapter finds. |

To remove everything: `systemctl --user disable --now ocf-sync ocf-archive-push.timer`,
delete the unit files in `~/.config/systemd/user/`, `~/ocf-py`,
`~/.local/state/ocf` and `~/.config/ocf`. The archive on Google Drive stays.
