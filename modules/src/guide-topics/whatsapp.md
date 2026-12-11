# Personal WhatsApp connection

The settings page's Connections section can link this user's WhatsApp as a
device. Enter the account's phone number with country code, start pairing,
and give the displayed code to WhatsApp's Linked devices screen on the
primary phone. Text must start with `@agent ` (`@` plus this box's Linux user).
When the prefix is set, media must either be captioned that way or sent during
an explicitly opened ten-minute upload window. With an empty prefix, captionless
media is accepted directly. The bridge accepts them only from that
account's Message Yourself chat. The device link belongs to the Linux user and
survives agent session restarts. When you begin work on a WhatsApp message,
acknowledge it with `node ~/.local/share/local-whatsapp/bridge.mjs ack MESSAGE_ID`
(or Claude's `whatsapp_ack` tool). This sends an eyes reaction; a queued message
receives none. Optional text receipts are off by default; set
`LOCAL_WHATSAPP_DEBUG=receipt` in the env store and restart the bridge to enable them.
Use `router` for routing notices only, or `1` or `*` for both kinds.
Separate category names with commas or whitespace.
Agent replies and explicit command responses remain enabled. Node and the bridge
are installed only when
pairing is requested; they are not part of the base image. The supervisor
runs the bridge without spending a session slot. Message text and linked-device
keys are stored in private files under `~/.local/state/local-whatsapp` on this
box; WhatsApp's end-to-end encryption covers the chat transport.

Use **Unlink** on the WhatsApp connection card, or run
`agent-box-whatsapp unlink`, to stop the bridge and erase its linked-device
keys, queued messages and routing state from this box. The optional runtime
stays installed so pairing again does not need another download. WhatsApp may
continue to list the now-inactive device until it is also removed from the
primary phone's Linked devices screen.

A self-chat has no threads, so a router chooses the session for each
message. `agent-box-whatsapp route` asks local-router (a small model through
the first harness to pass a live probe: Claude Haiku, Codex Luna, then
Antigravity's Gemini 4 Hydrogen Low) whether the message continues
one of the sessions the router started, starts a new topic, or starts a new
topic that needs facts from older ones. A new topic starts a new session, with
the profile selected in Connections or the box's default profile; its kickoff
prompt is the message. A follow-up wakes its session if it is stopped or
hibernated. For Claude and Codex, it arrives as an owner request on the
webhook bus. Answer it with the `reply` command it names. The router never chooses a session you started
yourself, and the chat shows no route notice unless `LOCAL_WHATSAPP_DEBUG`
contains the `router` token, `1`, or `*`.
`AGENT_BOX_ROUTER_BACKEND` (`auto`, `claude`, `codex`, `agy`, `anthropic`,
`openai`, `none`) and `AGENT_BOX_ROUTER_MODEL` in the env store override the model;
`AGENT_BOX_WHATSAPP_ROUTER=off` turns routing off.
Antigravity can make the routing decision. WhatsApp worker sessions use
Claude Code or Codex.

For an Antigravity worker, choose a signed-in `HARNESS=agy` profile in
Connections or with `/profile NAME`. New topics open managed `wa-*` sessions.
The worker queues turns in order, sends its final text back to the originating
message, and resumes the same Antigravity conversation on follow-ups,
including after a stop or restart. Its terminal shows turn and reply status.
Antigravity workers are available in automatic routing mode.

To pin one session instead, send `@agent /sessions` to list Claude and Codex
sessions, then `@agent /target NAME`. `@agent /target auto` removes the pin
and routes again. Send `@agent /profile NAME` to change the profile for new
sessions, or `@agent /profile default` to use the default profile. The CLI
equivalents are `agent-box-session whatsapp candidates`, `select NAME`,
`activate NAME`, `clear`, and `spawn PROFILE|default`; `wake NAME` revives any
stopped Claude or Codex session through the same capacity gate. A stopped
pinned session is a cold conversation: the next message asks the shared
capacity policy to reactivate that exact session and resume its native harness
thread. If no slot is available or the pinned session no longer exists, the
message remains queued on the same target instead of starting a replacement.
Pinning a different target does not require pairing again. Restart a running
Claude session after pinning it so it loads the WhatsApp channel.

A normal Codex TUI is registered automatically after its rollout starts, so
WhatsApp resolves the agent-box session name to the real Codex thread ID. A
Codex Remote Control task has its own thread ID, which the box's session name
alone cannot identify. A Claude Remote Control daemon likewise owns several
app-created conversations and cannot be selected as one WhatsApp target. A
Codex task with an active webhook subscription is also
registered automatically; otherwise, from inside the active Codex task run `node
~/.local/share/local-whatsapp/bridge.mjs register codex` once to bind it to
that session name. Repeat after a different task takes over the same session.
For a native image reply,
run `node ~/.local/share/local-whatsapp/bridge.mjs reply-image MESSAGE_ID /absolute/path/picture.png "caption"`. Claude uses
`whatsapp_reply_image` with the message ID, absolute image path, and optional
caption. PNG, JPEG, and WebP files are supported, up to 10 MiB, with at most
20 queued images. The bridge keeps private copies for retries and removes them
after sending. No download link or re-pairing is needed.

For an inbound image, video, or document, add `@agent` at the start of its
caption (a caption containing only `@agent` works). If the prefix is empty,
captionless media is accepted directly. Otherwise, to send captionless media,
first send `@agent /attach`; that opens a ten-minute upload window for this
account's Message Yourself chat. An agent can open the same window with `node
~/.local/share/local-whatsapp/bridge.mjs receive-files`. View-once media is not
imported. Each attachment is limited to 20 MiB and the private inbox to 200
MiB. The bridge gives the agent the local path and metadata but never executes
or extracts the untrusted filename or contents. Files remain private on this
box and are cleaned up with their retained messages. The bridge has no shell
command target.
