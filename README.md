# claude-sessions

**Hibernate your Claude Code sessions, not your workflow.**

`cs` puts idle [Claude Code](https://code.claude.com/docs) sessions running in
[Herdr](https://herdr.dev) panes to sleep with a clean `/exit`, and resumes them later in the
same pane with `claude --resume`, with their original arguments. Each sleeping session gives
back its RAM and swap: from about 100 MiB to 700 MiB per session in our use.

It is a single Python file using only the standard library. There is no daemon and no
background service, and nothing is ever closed automatically.

```
cs — Claude sessions   Env: [all]  home  work                             RAM free 9.3 GiB · swap used 15.3 GiB
     SESSION            STATE            TITLE                                LAST MSG     RAM    SWAP    TOTAL
── Open (6) ──────────────────────────────────────────────────────────────────────────────────────────────────
 [x] work:w3:p1         ○ Idle           Refactor auth middleware                  3 d 290 MiB 310 MiB  600 MiB
  ·  work:w1:p2         ● Busy           Checkout flow tests                      12 h 305 MiB 250 MiB  555 MiB
▶[x] work:w2:p1         ○ Idle           Terraform state cleanup                   6 d 210 MiB 160 MiB  370 MiB
  ·  home:w1:p1         ◆ Pinned         Weekly planning                          28 h 140 MiB  30 MiB  170 MiB
  ·  work:w4:p1         ⊘ Not eligible   Docs search index                        31 d 180 MiB 120 MiB  300 MiB
 [ ] home:w2:p1         ○ Idle           Regex experiments                         4 d  90 MiB  40 MiB  130 MiB
── Sleeping (3) ──────────────────────────────────────────────────────────────────────────────────────────────
 [ ] work:w5:p1         ◌ Sleeping       Invoice export bug                        9 d       -       -        -
 [ ] home:w3:p1         ◌ Sleeping       Zsh prompt tweaks                        40 d       -       -        -
 [ ] work:w6:p1         ◌ Sleeping       Push notification retry                  67 d       -       -        -
───────────────────────────────────────────────────────────────────────────────────────────────────────────────
Selected: 2 · RAM 500 MiB · swap 470 MiB · total 970 MiB      Open: RAM 1.2 GiB · swap 0.9 GiB · total 2.1 GiB
↳ work:w2:p1: eligible for sleep
↑↓ move  Space select  Enter confirm  p pin  e/E environment  r refresh  ? help  q/Esc quit
```
<sub>Full-screen view with fictitious data. States: ○ idle, ● busy, ◆ pinned,
⊘ not eligible (the reason is shown at the bottom), ◌ sleeping.</sub>

## Requirements

Versions actually used and tested:

| Component | Tested with |
|---|---|
| OS | Linux (Ubuntu 24.04 based, kernel 6.17); `/proc` is required |
| Python | 3.12 for real use; the test suite also passes on 3.10 and 3.13 |
| Herdr | 0.7.5 |
| Claude Code | 2.1.346 |
| Shell | zsh 5.9 (only needed for the optional completion) |

Other versions may work but have not been tested. macOS is not supported, because `cs`
reads `/proc`.

## Installation

```sh
git clone https://github.com/tomjoy75/claude-sessions.git ~/.local/share/claude-sessions
command -v cs || ln -s ~/.local/share/claude-sessions/cs ~/.local/bin/cs
cs --version
```

The first command line clones the repository. The second creates the `cs` link only if no
other `cs` command exists. `~/.local/bin` must be in your `PATH`.

Optional zsh completion: put `completion/_cs` in a directory of your `$fpath`. With
oh-my-zsh, for example:

```sh
mkdir -p ~/.oh-my-zsh/custom/completions
ln -s ~/.local/share/claude-sessions/completion/_cs ~/.oh-my-zsh/custom/completions/_cs
```

Open a new shell, then try `cs <Tab>` or `cs wake <Tab>`. Completion lists sessions with
their titles.

### Uninstall

Wake any session you want to keep first. Run `cs list` to see what is still asleep.

```sh
rm -f ~/.local/bin/cs ~/.oh-my-zsh/custom/completions/_cs
rm -rf ~/.local/share/claude-sessions
rm -rf "${XDG_STATE_HOME:-$HOME/.local/state}/cs"   # registry and private argument files
```

Removing the state directory forgets the sleeping sessions. Their conversations stay in
Claude Code (`~/.claude/projects`), and `claude --resume` can still open them by hand.

## Usage

### Full-screen view

Run `cs` in a terminal.

| Key | Action |
|---|---|
| ↑ ↓, PgUp PgDn, Home End | move |
| Space | select or unselect (eligible sessions only) |
| Enter | choose an action for the selection: sleep, wake, or both separately |
| p | pin or unpin the current session |
| e / E | next / previous Herdr environment |
| r | refresh |
| Esc | clear the selection, then quit |
| q | quit |

When you pick an action, `cs` leaves the full-screen view and runs the matching command
unchanged. That command repeats every check, prints a summary, asks `[y/N]` and
shows memory before and after. Press Enter to return to the list.

`cs menu --simple` gives a numbered menu instead. `cs` also falls back to it automatically
when the terminal is smaller than 80×15, when `TERM=dumb`, or when curses fails. In a pipe
or script, `cs` with no arguments prints the inventory.

### Command line

```sh
cs list                          # every session: state, memory, last message, title
cs list --sort total --env work  # biggest first, one Herdr environment
cs status                        # system memory and the share used by Claude sessions
cs sleep --env work --dry-run    # what would be put to sleep, and why not the rest
cs sleep work:w2:p1              # put one session to sleep (asks for confirmation)
cs wake 3f2a9c1e                 # resume it in its pane (UUID prefix)
cs pin work:w2:p1                # never put this session to sleep
cs unpin 3f2a9c1e
cs forget 3f2a9c1e               # drop a registry entry (the conversation is kept)
cs list --json | jq .            # machine-readable output, no arguments included
```

Sessions are named `ENVIRONMENT:PANE` or by a UUID prefix of at least four characters.
`--yes` skips the interactive question for scripts; it never bypasses a check. Each command
also has its own help with examples: run `cs COMMAND --help`.

## How it works

**Sleep.**
1. `cs` checks that the session is eligible (see below).
2. Just before acting, it re-reads the Herdr agent and the screen.
3. It sends `/exit` with `herdr agent prompt`.
4. It confirms that the Claude process has ended and that the pane is back at the same
   shell.

The registry records the pane, terminal, working directory, title and original arguments.
The state goes `exit-pending` → `sleeping`.

**Wake.**
1. `cs` checks that the pane still exists and is at a bare shell prompt, and that no
   process already runs the conversation.
2. It runs `herdr agent start … -- <original arguments> --resume <uuid>`.
3. It verifies that the new process runs in the same pane, terminal and directory, with
   exactly the expected arguments.

The state goes `sleeping` → `wake-pending` → removed.

If something is interrupted (Ctrl-C, crash, timeout), the pending state is kept. A later
command reconciles it with what it actually observes. An uncertain state is never retried
automatically.

## Safety guarantees

`cs` is fail-closed: when in doubt, it refuses and says why. A session is put to sleep only if
all of the following hold:

- both Herdr and Claude Code report it as idle;
- it is not pinned, and it is not the session running `cs`;
- its transcript and sub-agents have not been written to for 60 seconds;
- no child process was started after the session, as a long-running tool or server would be;
- the prompt box is empty: a typed draft is never lost, while greyed-out suggestions are
  recognised as such;
- in vim mode, the prompt is in insert mode;
- its arguments are all known and can be replayed;
- its working directory is the same for Herdr and for the process;
- its UUID is open in exactly one pane.

Each session is protected by a per-session lock, so two `cs` runs cannot act on the same
conversation. Apart from `/exit`, `cs` never types into a session, never sends Esc and never
kills a process.

## Privacy

- The registry (`${XDG_STATE_HOME:-~/.local/state}/cs/sessions.json`) is written
  atomically. Its directory has mode 0700 and the file 0600. Rights that are too open are
  restored, and a symlink or a file owned by someone else is refused. A corrupt or unreadable
  registry is never overwritten.
- Argument values never appear in `cs` output, JSON output or error messages.
- `herdr agent start` types the wake command into the pane's shell, so the command lands in
  your shell history. To keep secrets out of it, inline JSON given to `--mcp-config` or
  `--settings` is written byte for byte to a private file under `…/cs/args/<uuid>/`
  (0700 directories, 0600 files). Only the file's path is typed. This also keeps the value
  out of `/proc/PID/cmdline`.
- These files are kept while a registry entry or a running process refers to them. Once
  nothing does, the next `cs sleep` or `cs wake` removes them.

## Known limitations

- Only Linux, Herdr and Claude Code are supported. Other agents shown by Herdr (Codex…) are
  listed but never acted upon.
- Herdr cannot make sending `/exit` conditional on the agent's state. `cs` re-checks the agent
  and the screen immediately before sending. A keystroke typed in that last instant could
  still be followed by `/exit`.
- Only `--mcp-config` and `--settings` values are moved to private files. Other arguments,
  such as `--append-system-prompt`, `--system-prompt` or `--agents`, are typed as is and
  reach the shell history; `cs wake` warns about them. Keep secrets out of them, or pin such
  sessions with `cs pin`.
- The registry stores the original arguments, secrets included, readable only by your user.
- Shell history written before this version, or by your own manual launches, is not
  cleaned.
- A pane that no longer exists is not recreated: the wake is refused.
- A session whose working directory differs between Herdr and the Claude process is refused.
  This happens when a conversation is resumed from another directory. To fix it, exit the
  session, `cd` to the conversation's project directory and `claude --resume` it there.
- Memory gains are estimates, based on PSS and SwapPss. The before/after system figures
  include everything else running on the machine.

## Development

```sh
python3 -m unittest discover -s tests
```

The tests simulate Herdr with a stateful fake, together with a fake `/proc`, fake Claude
files and anonymised fixtures. They never touch real sessions.

## License

[MIT](LICENSE)
