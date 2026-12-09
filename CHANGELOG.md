# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added

- Host detail overlay (`^d`): a scrollable overlay showing the effective
  ssh configuration for the selected host — the output of `ssh -G <target>`,
  which is what `~/.ssh/config` resolves to after all `Host`/`Match` blocks
  (user, hostname, port, identity files, proxies, …). The probe runs off the
  UI thread and never connects (`ssh -G` prints and exits), so it is instant
  and side-effect free; failures and non-zero exits are shown inline.
  `↑↓`/`PgUp`/`PgDn`/wheel scroll, `esc`/`q`/`^d` close, and `--demo` shows
  the command instead of running it.
- `--json`: the host list (favorites first, then A→Z — the same order as
  `-l`) as a JSON array, one object per host with every field the picker
  knows plus a `favorite` boolean. Read-only and offline, so it is a safe
  structured view of `~/.ssh/config` for scripts and tooling.
- `--check`: a read-only linter for `~/.ssh/config` that prints one
  `file:line: severity: message` per finding and never rewrites or connects.
  It flags hosts whose keyword is silently overridden by an earlier wildcard
  block (ssh is first-match-wins), `IdentityFile`s that don't exist on disk,
  keyword/`Host` lines with no value (all **warn**), and duplicate exact
  `Host` blocks that ssh merges on purpose (**note**). Exit status is `1`
  when any warn is found, `0` otherwise, so it fits CI/pre-commit hooks.
- File sync (`^s`): pull direction — `F6` (or `x`) copies the selected remote
  files into the local panel's current directory with the same rsync pipeline
  as the `F5` push (per-file results, live progress, demo preview). The local
  panel refreshes after a pull so the new files are visible.
- File-sync transfer status now shows an ETA (estimated time remaining) next
  to the transfer speed while a transfer is in progress, parsed from rsync's
  own `--info=progress2` output. The ETA disappears when rsync can't estimate
  it (e.g. speed is still zero at the very start).
- File sync (`^s`): both panels now show the modification date of every entry,
  in an ls-style column between the name and the size — `MMM DD HH:MM` for a
  file touched in the last six months (or dated in the future), `MMM DD  YYYY`
  for an older one. Local dates come from `stat`, remote ones from the
  `rsync --list-only` listing (read as the remote host's local time). The
  ☐/name/date/size columns are fitted to the panel width and rows no longer
  wrap: a too-narrow panel first drops the size column, then shortens the date
  to `MMM DD`, and only then clips the name with an ellipsis. The date column
  disappears entirely when a listing carries no usable mtime.

### Fixed

- File sync (`^s`): the transfer readout finished at 0% instead of 100%, and the
  transferred-bytes / speed / ETA figures stayed empty. `_PROGRESS_RE` only
  accepted a bare size unit (`41.94M`), but `build_transfer_cmd` always passes
  `-h` and rsync's human formatter prints two-character units — `32.8KB`,
  `1.05MB`, `1.53GB` — with a trailing `B` on the no-`-h` raw form (`4,096B`).
  No real progress sample matched, so `parse_progress` returned `None` for
  every line, `xfr#` never advanced `done`, and the readout sat at zero until
  the transfer ended. The size and speed units now accept every spelling rsync
  prints (including `kB`/`KB` for speed and exabyte), and a new `_rsync_number`
  tells digit grouping from a decimal point by group width rather than by
  locale, so `4,096B` is 4096 bytes while `41,94M` is still 41.94 MB. Verified
  against verbatim rsync 3.5.2 output; the previous tests used `10.00M`, a
  spelling real rsync never emits, which is why they passed while the readout
  stayed at 0%.
- File sync (`^s`): transfer progress was not displayed live. The status box
  only updated once rsync exited — on the itemize-only path
  (old rsync without `--info=progress2`, or before the remote version probe
  finished) nothing rendered mid-transfer at all, and on the progress path the
  render was throttled inside the blocking read loop, so updates landed late
  or never while rsync was slow. Rendering now happens on the UI thread: the
  worker only updates shared render state and posts a coalesced `_SyncUpdate`
  message (throttled to ~4 Hz), so the status box ticks live for both paths and
  the read loop never blocks the UI. The `done/total` counter is also capped at
  `total`, since rsync's `xfr#` counts every item (including directory
  creations) rather than just the selected files.
- File sync (`^s`): the last progress sample before rsync went quiet could be
  lost. The ~4 Hz render throttle *discarded* an update that arrived too soon
  after the previous one instead of deferring it, so when the final chunk was
  followed by a pause (or by exit) the status box stayed frozen on an older
  snapshot — the counter and percentage lagged behind the transfer. A
  throttled update now arms a one-shot timer for the remainder of the interval
  (at most one pending), so the newest state always reaches the screen.
- Host detail (`^d`): the `ssh -G` probe now resolves the same config file
  ssh-wiz listed the host from. A spawned `ssh` reads `~/.ssh/config` on its
  own and does **not** honor `$SSH_CONFIG`, so when that variable (or the
  demo/test config) pointed elsewhere the overlay showed a different
  user/port/hostname than the picker. `build_ssh_g_cmd` now passes
  `-F <SSH_CONFIG>` only when the path differs from the default
  `~/.ssh/config`; the default case omits `-F` so the overlay still matches a
  real `ssh` connect exactly (including the system `/etc/ssh/ssh_config`).
  The overlay title is also a label (`<user@host:port> — effective config`)
  rather than a fake `ssh -G <display>` command line.
- File sync (`^s`): the remote panel never showed a file size. The listing runs
  `rsync --list-only -h`, whose size field is rsync's own human form (`11,04K`),
  and `parse_rsync_listing` passed it to `int()` — every remote size silently
  became 0 and the column was skipped. Sizes now go through the same SI parser
  as the progress samples (`_parse_listing_size`), so the two panels agree, and
  locale digit grouping (`42.621.440`) is accepted too.
- `FileList.render` measured its rows against the widget's *outer* size, so the
  two rows it drew last landed under the panel's round border. Row count and
  row width now subtract the border/padding gutter.
- `build_transfer_cmd(direction="down")`: absolute remote sources (e.g.
  `/var/log/syslog`) were stripped of their leading slash and silently fetched
  from the remote home instead. The down path was unreachable from the UI
  before `F6`, so this never surfaced.

- File-sync screen (`^s`): the active panel was never highlighted, so there
  was no way to tell whether the cursor was on the local (left) or remote
  (right) side. The `FileList.active` flag was a plain Python attribute that
  never matched the `.--active` CSS selector, so the highlight was silently
  dropped. It is now a real Textual reactive that toggles the `--active`
  class: the focused panel gets an accent border and a bold, primary-coloured
  path bar (the other panel stays dim), and both follow the cursor across
  `Tab`/panel switches.
- Extra hosts with a port (`user@host:port` in `~/.config/ssh-wiz/hosts`):
  the port is no longer embedded in the ssh target. ssh cannot resolve
  `host:port` as a hostname, so connecting (TUI, CLI, `^y` copy) failed
  with "Could not resolve hostname", and file sync was broken too — rsync
  splits its `user@host:path` URL at the first colon, so the port became
  part of the remote path. The port now travels to ssh as `-p` only, as
  the documentation promised.
- The rsync ssh shell is no longer re-split with `.split()` for the remote
  version probe and F8 delete: extra ssh args containing spaces
  (e.g. `-o "SendEnv=A B"`) are passed through as real argv.
- `--demo` is only recognized before the first positional argument, so
  `ssh-wiz web1 echo --demo` no longer loses the `--demo` from the remote
  command.
- F8 delete of an empty-named entry is rejected instead of skipping the
  confirmation prompt (an empty name would target the directory itself).
- `-p/--password` now falls back to `PubkeyAuthentication=no` when the
  user's options file has no PubkeyAuthentication option, instead of
  silently connecting with default auth.
- `local_rsync_version()` is probed once and cached for the process
  lifetime instead of running a subprocess on the UI thread on every F5.
- `start_demo()` raises if the demo is already running instead of
  clobbering the saved real paths.
- Shell completion: bash/zsh now offer host completions after the long
  flags `--password`/`--tmux` too, and the fish script lists the missing
  `--demo` and `-V/--version` flags.

### Removed

- File sync (`^s`): the transfer progress bar. It duplicated what the status
  box already shows live — the `done/total` counter, speed, ETA and percentage
  — and cost four rows of screen space between the panels and the status box.
  The status box is now the single transfer readout; nothing else about the
  rsync pipeline changed.
- `usage.json` recording: connect timestamps were written on every
  connect but never read by the app (usage-based ranking was dropped
  before 1.3.0, leaving the recording dead). `record_use`/`load_usage`
  and the file are gone; pre-existing `usage.json` files are simply
  ignored.

## [1.3.1] - 2026-10-07

Patch release: the add-host wizard's `ssh-copy-id` step no longer trips
servers when the local ssh agent holds several keys.

### Fixed

- Add-host wizard: `ssh-copy-id` now runs with `-o PubkeyAuthentication=no`,
  so ssh skips publickey auth and goes straight to the password prompt.
  Previously a crowded ssh agent offered every identity first and the server
  could disconnect with "Too many authentication failures" before the password
  was even asked for.

## [1.3.0] - 2026-10-07

Feature release: an add-host wizard (`^a`) that onboards a new host end to
end — pick or generate a key, install it, verify key auth, and append a
backed-up `~/.ssh/config` block — plus a batch of performance and correctness
fixes to the picker and the file-sync screen.

### Added

- Add-host wizard (`^a`): a form (host, port, user, optional alias, key) that
  walks through onboarding a host in staged steps. Pick an existing keypair or
  generate a per-host ed25519 key, install it with `ssh-copy-id` (the password
  is entered on the handed-over terminal), verify key auth with a `BatchMode`
  probe (no config write on failure unless confirmed), then back up
  `~/.ssh/config` to `.bak` and append the host block. A live preview shows the
  exact block that will be written and warns about earlier `Host` patterns that
  would shadow it. Any failure keeps the form open so you can retry in place;
  `esc`/`q` cancels without touching anything.
- Host/port validation in the wizard: the port field is digits-only (letters
  can't be typed or pasted) and the host is validated as an IPv4/IPv6 address
  or a DNS name, with a subtle red tint on a field while it holds an unusable
  value and a clear error on submit.
- Pure, unit-tested onboarding helpers: `NewHost`, `valid_host`/`valid_port`,
  `build_copyid_cmd`, `build_probe_cmd`, `classify_probe`, `find_ssh_keys`,
  `generate_key`, `backup_ssh_config`, `render_config_block`,
  `config_has_host`, `wildcard_shadows` and `append_host_to_config`.

### Fixed

- Remote file listing broken when the ssh config sets `ControlPath=%t` (a
  regression in 1.2.0).
- Keys leaking to the background host list while an overlay screen (help /
  confirm / add-host / file-sync) is active: the app-level key handler now
  ignores non-quit keys while such a screen is on the stack, so the wizard and
  other overlays own the keyboard.

### Changed

- Performance: config file reads are cached by mtime; the local directory
  listing runs off the UI thread; `FileList.filtered` is cached; the command
  preview re-lays out only when the command changes; the transfer status is
  throttled and capped; the sync screen reuses one SSH connection; and textual
  is imported only when the TUI actually starts (faster `--version`/CLI).

## [1.2.0] - 2026-10-06

Feature release: twin-panel file sync (`^s`) pushes chosen files from the
local filesystem to the selected host over rsync, with in-panel delete and
hidden-file toggling.

### Added

- Twin-panel file sync (`^s`) — a Midnight-Commander-style local/remote file
  picker. Browse the local tree on the left and the selected host's filesystem
  on the right (via `rsync --list-only`), toggle entries with space, navigate
  directories with Enter/left, select a batch with `*`/`/`, then press `F5`
  (or `c`) to push the chosen local files into the remote panel's current
  directory. Transfer uses `rsync -a --itemize-changes` (incremental, preserves
  metadata) with the host's key auth, and streams a per-file result list with a
  text progress indicator. Requires `rsync` on the remote host; if it is not
  present a clear message is shown instead of running the command.
- `F8` deletes the file/dir under the cursor in the active panel (locally, or via
  `ssh … rm -rf` when the remote panel is active), with a per-result status line.
  The remote path is passed to the remote shell as `$1` (not interpolated into the
  command), so names with spaces/quotes/globs need no quoting and cannot inject a
  command; a guard also refuses to build a command unless the path is a real file
  (it can never be empty or `/`), so a missing name can never become `rm -rf -- /`.
- `h` shows or hides hidden ('dot') files and directories in both panels at once
  (hidden entries are hidden by default). The local path bar shows a `(hidden)`
  marker while they are visible.
- Vertical separator between the two panels, the remote path bar now shows the
  host as `user@host`, and a shortcut legend runs along the bottom of the screen.
- Selected entries use a low-contrast indicator: the check turns green while the
  name stays normally coloured, so only the icon marks a selection. The cursor
  row gets a *subtle* blue background (not the harsh white of `reverse`) so you
  always know where you are without a glaring highlight bar.
- `build_transfer_cmd` core helper (unit-tested) that assembles the rsync
  command from a host and pick-as-is sources with a trailing-slash destination
  so a file drops into `dest/file` and a directory into `dest/dir/`

### Notes

- Sync is local → remote push only for now; remote → local pull is a possible
  follow-up. Key auth only — no password prompt.

## [1.1.0] - 2026-10-06

Feature release since the first tag. Each `~/.ssh/config` host now offers
one picker entry per `User`, a demo mode for screenshots, and smarter
shell completion.

### Added

- One picker entry per user: a host listed under several `User` blocks gets
  one row each — the first (what plain `ssh <host>` uses) keeps the host
  name, later users connect as `user@host` while the config still applies
  (port, identityfile, …)
- `--demo` mode: run the picker against built-in fake sample data (RFC 2606
  `example.*` domains, TEST-NET addresses) with no real config or
  connections; Enter previews the ssh command instead of running it
- Tailscale auto-categorization: bare IPs in `100.64.0.0/10` land in a
  `TAILSCALE` tab unless a user rule matches first
- `^g` opens `~/.config/ssh-wiz/categories` in `$EDITOR` and reloads
- Single-stage `user@host` shell completion (`--complete-hosts`): the host
  argument completes as one connectable token offering only real
  `user@host` couples (same fuzzy filter as the TUI), instead of a user
  followed by a host

### Changed

- Hosts are now ordered alphabetically within each category (the ALL view
  groups them A→Z) and the identityfile column no longer gets a separator
- `^o` options panel, a live ssh-command preview below the tabs, a
  full-screen key help overlay (`?`/`F1`), and tmux-aware hint lines
- `find_host` resolves a completed `user@host` back to its entry, including
  the first/default user whose target is the bare host name

## [1.0.0] - 2026-10-05

First release.

### Added

- Textual TUI host picker: fuzzy filter, favorites, usage-based ranking,
  per-category tabs, ALL view triaged into per-category sections
- Connect modes: password (`-o PubkeyAuthentication=no`), per-host tmux
  session, ad-hoc `user@host`, remote command passthrough
- CLI: direct connect, `-l` ranked list, `-f` toggle favorite, `-p`/`-t`
  modes, `--version`
- Shell completion for bash, zsh and fish (`--completion <shell>`) with
  fuzzy host matching
- Config files: `~/.config/ssh-wiz/hosts` (extra hosts with per-host ssh
  args), `~/.config/ssh-wiz/categories` (glob rules with colors),
  `~/.local/state/ssh-wiz/usage.json` (connect stats)
- Robustness: corrupted usage state is dropped instead of crashing, IPv6
  and `[v6]:port` targets, ssh-compatible comment parsing, `$SSH_CONFIG`
  support
- Test suite (unit + Textual pilot tests) and ruff lint config
