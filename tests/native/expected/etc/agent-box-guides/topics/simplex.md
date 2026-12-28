# Optional SimpleX Chat connection (pairing only so far)

`agent-box-simplex` is a privacy-first alternative to WhatsApp: no phone number,
no account. This first slice (issue #1237) installs and pairs it. Routing
messages to sessions, replies, voice notes and files are not built yet, so an
owner message is dropped, never stored.

- `agent-box-simplex pair` downloads the checksum-pinned official `simplex-chat`
  binary into `~/.local/share/simplex-chat/` (about 100 MB, once), prints a
  one-time invitation link, and waits ten minutes for the owner to open it in
  the SimpleX app. The first contact that connects is pinned by its numeric
  `contact_id` (display names are not unique) in `~/.local/state/simplex-chat/owner.json`.
- `agent-box-simplex serve` runs the daemon on loopback and deletes every other
  contact and refuses every group invitation.
- `agent-box-simplex status` prints JSON; `agent-box-simplex unlink` stops the
  daemon and erases the keys and the database. The binary stays installed.
- The WebSocket API on 127.0.0.1 (`AGENT_BOX_SIMPLEX_PORT`, default
  `40000 + uid % 10000`) has no authentication, and the daemon sends its events
  to the FIRST client that connects. Another Linux user on this host could
  connect to it, so treat SimpleX here as owner-only on single-user boxes
  until a later slice closes that.
- The daemon is not yet supervised by the box: run `serve` yourself.
