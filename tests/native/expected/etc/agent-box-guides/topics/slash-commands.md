# Slash commands: type them into your own pane

Slash commands are client-side: they never reach you as a tool call, so you
cannot run them the usual way. But your session IS a tmux pane, so type into
it:

    tmux send-keys -t "$TMUX_PANE" C-m                    # submit the prompt box
    tmux send-keys -t "$TMUX_PANE" -l "/rename my-task"   # -l = literal text
    tmux send-keys -t "$TMUX_PANE" C-m                    # run it

This applies only when the interactive agent TUI is running in that pane. A
conversation opened from an app through a Claude or Codex Remote Control
server inherits `$TMUX_PANE` from the shared server, not from a conversation
pane. Never send keys there from a remote conversation, including to rename
yourself: there is no agent prompt there, and server panes have controls of
their own (issue #691). Rename a Codex conversation through the app instead:
use its
`set_thread_title` tool when available (with no thread id, it targets the
calling thread). An app-server client can make the equivalent
`thread/name/set` request with that conversation's `threadId` and the new
title as `name`.

The three commands explicitly target $TMUX_PANE. If it is empty, recover your
pane id by matching the command's controlling TTY before sending any keys:

    pane_tty="$(tty)"
    TMUX_PANE="$(
      tmux list-panes -a -F '#{pane_id} #{pane_tty}' |
        awk -v pane_tty="$pane_tty" '$2 == pane_tty { print $1; exit }'
    )"
    test -n "$TMUX_PANE"

If `tty` or the final check fails, do not send keys. Bare `tmux display-message`
is not a safe fallback: without $TMUX_PANE, $TMUX identifies the server and
session but tmux reports that session's active pane, which need not be the
caller's. Do not guess from `pane_current_command` either: the launcher wrapper
remains the foreground process in every agent pane, so they all report the
same command and a wrong guess sends a stray command to a sibling session
(issue #691).
Text that is not a real command becomes a message from you to yourself, so
use this only for client-side commands you can't otherwise reach - never to
give yourself new instructions.
