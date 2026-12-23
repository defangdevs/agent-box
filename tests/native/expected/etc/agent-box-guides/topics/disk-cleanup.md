# Freeing disk space

Run this when `df -h /` shows the root filesystem above about 85% full, or a
write fails with "No space left on device". Measure first, delete second,
and report the before and after `df -h /` numbers.

Third-party SKILL.md files for Linux cleanup exist (for example
`haotianteng/FreeSpace`, `onsager-ai/agent-workbench` `disk-cleanup`), but
none of them knows Nix, and `$HOME` is shared by every session here. Use this
list instead.

## 1. Find what is big

    df -h / /nix
    du -xh --max-depth=1 ~ 2>/dev/null | sort -h | tail -15
    du -xsh ~/.cache ~/worktrees ~/.local/share ~/.npm ~/.claude/projects

## 2. Nix (usually the biggest, and safe to collect)

Your own profile and old generations pin store paths. Dropping old
generations and collecting garbage frees them; anything you still use stays.

    nix profile wipe-history --older-than 7d    # your profile only
    nix store gc                                 # or: nix-collect-garbage
    nix store gc --max 5G                        # stop after about 5 GiB

You cannot touch the agent-box system profile
(`/nix/var/nix/profiles/agent-box`): root owns it, and `agentbox apply`
manages its generations. A GC never removes a path that a profile or a
live process still reaches. `nix store gc` is slow on a big store; run it in
the background and read the log.

## 3. Caches and build output under $HOME

Each of these rebuilds on demand. Delete only what you can name:

- `~/.cache/` (pip, uv, node-gyp, chromium, nix eval cache)
- `npm cache clean --force`; `cargo clean` inside a project;
  `rm -rf` of a `node_modules` or `target` you can reinstall
- `docker system prune` (rootless; images live in `~/.local/share/docker`)

## 4. Git worktrees and clones

    git worktree list                  # from each clone
    git worktree remove PATH           # only after the branch is pushed

`$HOME` is shared. A worktree that looks abandoned may belong to a live
session: run `agent-box-session peers` and read its pane before you remove
it. Never remove one that has uncommitted work.

## 5. Needs the operator

You cannot use apt, and `/var/cache/apt` and `/var/log/journal` are root's.
If the root filesystem is still full after the steps above, tell the user
which of those is large (`du -xsh /var/cache/apt /var/log 2>/dev/null`) and
that `apt-get clean` and `journalctl --vacuum-size=200M` need root.

Never delete `~/.claude`, `~/.codex`, `~/.config/agent-box` or transcripts to
save space without asking: they hold sessions and secrets.
