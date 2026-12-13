# Changelog

## v0.1.0 — first public release

`cs` puts idle Claude Code sessions running in Herdr to sleep with `/exit` and resumes them
later, in the same pane, with their original arguments.

### Features

- `cs list`, `cs status`, `cs env`: inventory of sessions, their activity, RAM (PSS), swap
  (SwapPss), last human message and title, with `--sort`, `--env` and `--json`.
- `cs sleep` / `cs wake`: clean `/exit` and resume through `herdr agent start`, with
  `--dry-run`, `--env` and `--yes`. Each operation shows system memory before and after.
- `cs pin` / `cs unpin`: protect a session from ever being put to sleep.
- `cs forget`: drop a registry entry. Uncertain or in-progress states are refused.
- A full-screen curses view (`cs`) for keyboard selection and multi-selection. The numbered
  menu (`cs menu --simple`) is kept as a fallback.
- zsh completion for commands, options, environments and sessions, with their titles.

### Safety and privacy

- Fail-closed checks before every operation:
  - activity reported by both Herdr and Claude Code;
  - pin;
  - quiet transcript;
  - late child processes;
  - empty prompt box (drafts and suggestions told apart), vim insert mode;
  - replayable arguments;
  - consistent working directory;
  - unique UUID.
- Last-moment re-check before `/exit`, a per-session lock, and pending states with
  reconciliation after an interruption.
- Private registry: 0700 directory, 0600 file, atomic writes, never overwritten when
  unreadable.
- Inline JSON for `--mcp-config` and `--settings` is passed to `claude` through private
  files on wake. It no longer reaches the shell history or the process list.

### Known limitations

See "Known limitations" in the README. In particular, only Linux, Herdr and Claude Code are
supported.
