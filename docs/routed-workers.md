# Routed workers

Source adapters choose the conversation and implement ingress, authorization
and replies for their own transport. Agent Box runs the turn, serializes input
per conversation and stores the exact native conversation ID. Antigravity is
the first harness to use this interface.

To start a conversation, generate a unique 32-character lowercase hexadecimal
route ID. Submit its first message to the queue and start an Agent Box session
with `agent-box-session add NAME --profile PROFILE --origin webhook
--route-start ROUTE_ID`. The profile must use `agy` for this worker.
`agent-box-session route candidates` includes the stored route IDs. Before
submitting a follow-up to a stopped session, use `agent-box-session route wake
NAME ROUTE_ID`. The wake command checks the binding and uses the shared worker
capacity policy.

- `agent-box-routed-worker submit ROUTE_ID SOURCE` takes a JSON object with
  `message_id` and `prompt` on stdin. Retries with the same route, source and
  message ID reuse the existing turn.
- `agent-box-routed-worker poll SOURCE` returns that source's running and ready
  events. A ready event contains the final text in `reply` or an error code in
  `error`. The adapter translates each into its transport's response.
- `agent-box-routed-worker confirm SOURCE SEQ` confirms a pickup notification.
  Add `--delivered` after the transport accepts the result. Until then the
  ready event remains available for retry without re-running the agent.
- `agent-box-routed-worker discard SOURCE` clears that source's queue and
  results. It leaves the native conversation and other sources' events intact.

Adapters under one Linux user share the routing database. Source names separate
mailboxes within that user's trust boundary. An unfinished turn can run again
if its process was interrupted before recording the result.
