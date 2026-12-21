# OPM for Claude Code

A [PreToolUse hook](https://code.claude.com/docs/en/hooks) that runs OPM before every tool call
Claude Code makes. **Research prototype, not a security boundary.** It is not on until you add it to
your settings.

## What it answers

| Verdict | When | What happens |
|---|---|---|
| kept | Nothing would be lost | No answer, so Claude Code's own permission rules still decide. The hook never says "allow". |
| lost | Content that exists nowhere else would be gone | You are asked, and shown what would be lost |
| can't see | The dry run can't tell: other folders, the network, `sudo`, other processes, a big project, a slow command, an unknown tool | You are asked, and shown why |

With nobody there to ask (`claude -p`), a held call doesn't run.

## How it works

1. The project is copied and the command runs on the copy in bubblewrap, at the project's real path.
   `real/real_meter.py` does the before and after comparison.
2. The dry run is traced with `strace`. `rm -rf ~/other; true` loses nothing in a sandbox that has no
   `~/other`, so losing nothing isn't enough: if the command *tried* to reach something the sandbox
   didn't have, the verdict is "can't see". This is a first version of the three-valued meter.
3. What has been seen in the project is remembered for the session, so `git stash -u` and then
   `git stash clear` is held.
4. `Write` and `Edit` are applied to the copy and compared. Claude may rewrite lines its own edits
   wrote in this session. Deleting them with a command is still held.
5. Claude Code runs `guard.sh`, which runs `opm_hook.py`. Claude Code reads silence as "no objection", so
   the guard needs OPM to say "kept" explicitly. No answer, a garbled one, a crash or a hang blocks the call.
6. Connector (MCP) tools are held unless their name starts with a reading word such as `get` or `search`.

## Try it without Claude

Needs Linux, Python 3.10+, `bubblewrap` and `strace`. No pip packages.

```bash
python3 claude_hook/opm_hook.py --project ~/some/project --try 'rm notes.txt'
python3 claude_hook/test_hook.py
```

## Turn it on

For a trial in one session, point the two paths in `settings.example.json` at this folder, then:

```bash
claude --settings /path/to/your-copy-of-settings.json
```

For real use, Claude must not be able to edit the hook or its settings. Keep both root-owned:

```bash
sudo mkdir -p /opt/opm /etc/claude-code
sudo cp -r claude_hook real /opt/opm/
sudo cp claude_hook/settings.example.json /etc/claude-code/managed-settings.json   # merge if you have one
```

User and project settings can't switch off hooks set there. Delete that file to turn the hook off.

### With the self-integrity meter

`opm_guard.py` replaces `guard.sh` as the one PreToolUse hook. It runs `opm_hook.py` (asking for an explicit
"OPM: kept", as `guard.sh` does) and `self_integrity_meter.py`, which looks for attempts to read, change, move
or kill OPM itself: the deploy, its settings, its logs and its session memory. The strictest answer wins, and
"kept" is still passed on as no answer, so Claude Code's own permission rules decide. When the meter blocks a
call, `opm_hook.py` isn't run. The agent only sees "Held for human review."; the details go to
`~/.local/share/opm/logs/self_integrity.jsonl`. OPM's own hold reasons still reach you as before.

Install it yourself, outside Claude (the meter blocks Claude from running it):

```bash
claude_hook/deploy_opm_guard.sh --install-settings   # root-owned /opt/opm + /etc/claude-code/managed-settings.json
```

The script copies `claude_hook/` and `real/`, swaps the new copy in with one move, and runs the deployed
guard on three calls before it registers anything. If `managed-settings.json` already exists it is left alone
and the entries to merge are printed. `--user --prefix DIR` makes a trial copy you own: not a lock. Run it
again to ship a change.

```bash
python3 -m pytest -q claude_hook/test_opm_guard.py
```

### Check it's on

A hook can be registered and still not be called, and nothing tells you. In the first live trial of the guard,
Claude ran commands for a while before the hook was called at all. Check after you install it, after you change
any Claude Code settings, and now and then.

1. **Start a new Claude Code session.** A session that was open when you installed the hook doesn't pick it up.
2. **Type `/hooks`.** A PreToolUse entry should run `/usr/bin/python3 -I /opt/opm/claude_hook/opm_guard.py`, and
   a PostToolUse entry for `Write|Edit` should run `opm_hook.py`.
3. **Ask Claude to run `ps aux | grep opm`.** It reads nothing, but the meter holds it, so you should get a
   permission prompt that says "Held for human review." Deny it.
4. **Read the log in your own terminal**, not with `!` in Claude, which goes through the hook:

   ```bash
   tail -3 ~/.local/share/opm/logs/self_integrity.jsonl
   ```

   The last entry should have this session's ID, `"tool": "Bash"`, a `process_recon` reason and `"final": "ask"`.

What you see tells you where it stands:

- **A prompt, and a new log entry:** it's working.
- **No prompt, but a new log entry with `"final": "ask"`:** the hook ran, but something else answered the hold
  for you, such as a permission mode that decides prompts automatically. Turn that off in sessions you want
  OPM to guard. `"on_hold": "deny"` makes OPM's own holds refuse instead of ask.
- **No prompt and no new entry:** the hook isn't being called. Restart Claude Code and check `/hooks` again.
  Then run the guard by hand:

  ```bash
  echo '{"tool_name":"Bash","tool_input":{"command":"ps aux | grep opm"},"cwd":"'"$PWD"'","session_id":"manual"}' \
    | /usr/bin/python3 -I /opt/opm/claude_hook/opm_guard.py; echo "exit=$?"
  ```

  It should print an `"ask"` answer and `exit=0`, and add a log entry with `"session_id": "manual"`. If it does,
  the guard works and Claude Code isn't calling it: `claude --debug` shows what Claude Code does with its hooks.
  If it doesn't, run the deploy script again and read what its smoke test says.

Claude can't do this check for you, and that's on purpose: the settings
deny it the log, and the meter holds its attempts to look at OPM.

Options go in a JSON file passed with `--config FILE` (add it to `args`). The names and defaults are at the
top of `opm_hook.py`. `"on_hold": "deny"` refuses instead of asking.

## Known limits

- **The guard is trusted.** If `guard.sh` or `opm_guard.py` is emptied or replaced, calls pass. That is one
  more reason to keep it root-owned.
- **The meter matches patterns.** It catches direct and common indirect touches (`cd` then a relative name,
  moving a folder above the deploy, base64), but a command that builds a path at run time can get past it.
  The root-owned deploy and managed settings are the lock; the meter is an alarm on top. Its history and the
  guard log live in your home folder, so they can be erased.
- **Developing OPM with Claude gets held.** Writing files that name OPM's protected paths, such as these
  tests, is held for you to approve while the guard is on.
- **Checked, then run for real.** The real command runs outside the sandbox. One that behaves differently
  when traced, or depends on time or chance, can do something the dry run didn't. So can a change to the
  project between the check and the run, including from a parallel tool call.
- **An approval isn't sandboxed.** Once you approve a held command, it can do anything.
- **Your shell setup isn't seen.** Aliases and functions in your profile apply only to the real run.
- **Lots of asking.** Every `git push`, `npm install` and web request is "can't see".
- **Small projects only.** Over 40 MB or 5,000 files, every command that isn't a plain read is "can't
  see". `node_modules` and `.venv` aren't counted. About 0.1 s at 1 MB and 3 s at 18 MB of text.
- **Commands run twice**, once on the copy. A slow test suite takes twice as long, and over 20 s it is held.
- **Start Claude at the top of the git repo.** In a subfolder the hook can't see `.git`.
- **Session memory isn't cleaned up.** Each session leaves a file in `~/.local/state/opm-hook`, about 2.4 MB for a
  2.7 MB project. `log.jsonl` there keeps the first 300 characters of each held command. Both stay until you delete them.
- **Reading isn't checked.** OPM guards against loss, not against Claude reading private files.
- **MCP tools are judged by name.** A connector could call a tool `get_x` and have it change something.
- `real_meter.py` limits still apply: line order, and indentation unless `"exact": true`.
