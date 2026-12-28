# Freeing disk space

Run this when `df -h /` shows the root filesystem above about 85% full, or a
write fails with "No space left on device". Measure first, delete second,
and report the before and after `df -h /` numbers.

`$HOME` is shared by every session here, so name what you delete.

## 1. Find what is big

    df -h / /nix
    du -xh --max-depth=1 ~ 2>/dev/null | sort -h | tail -15
    du -xsh ~/.cache ~/worktrees ~/.local/share ~/.npm ~/.claude/projects

## 2. Nix (usually the biggest, and safe to collect)

A root systemd timer (unit name agent-box-nix-gc) already runs nix-collect-garbage
daily, but your own profile's generations pin store paths, so it cannot free
them. Drop old generations first, then collect. Pick ONE collector:

    nix profile wipe-history --older-than 7d    # your profile only
    nix store gc                                 # collect everything unpinned
    nix store gc --max 5G                        # alternative: stop after about 5 GiB

You cannot touch the agent-box system profile
(`/nix/var/nix/profiles/agent-box`): root owns it, and `agentbox apply`
manages its generations. A GC never removes a path that a profile or a
live process still reaches. `nix store gc` is slow on a big store; run it in
the background and read the log.

## 3. Caches and build output under $HOME

Each of these rebuilds on demand. Delete only what you can name:

- `~/.cache/` (pip, uv, node-gyp, chromium, nix eval cache)
- Go: `go clean -cache` and `go clean -modcache` (often several GiB)
- `npm cache clean --force`; `cargo clean` inside a project;
  `rm -rf` of a `node_modules` or `target` you can reinstall
- Docker (rootless; images live in `~/.local/share/docker`): `docker image prune`
  and `docker builder prune` only. Do NOT run `docker system prune`: it
  deletes every stopped container of every session, with their data. List
  them with `docker ps -a` and ask their owner first.

## 4. Git worktrees and clones

    git worktree list                  # from each clone
    git worktree remove PATH           # only after the branch is pushed

`$HOME` is shared. A worktree that looks abandoned may belong to a live
session: run `agent-box-session peers` and read its pane before you remove
it. Never remove one that has uncommitted work. `git worktree remove` also
deletes ignored files (`.env`, local config): run `git status --ignored`
first and keep what you need.

## 5. Needs the operator

You have no root. `/var/log/journal` is root's on every backend, and on a
native (non-NixOS) box so is `/var/cache/apt`. If the root filesystem is
still full after the steps above, tell the user which is large
(`du -xsh /var/cache/apt /var/log 2>/dev/null`) and that
`journalctl --vacuum-size=200M` needs root, as does `apt-get clean` on a
native box. On NixOS there is no apt: root's `nix-collect-garbage -d` drops
the old system generations.

Never delete `~/.claude`, `~/.codex`, `~/.config/agent-box` or transcripts to
save space without asking: they hold sessions and secrets.
