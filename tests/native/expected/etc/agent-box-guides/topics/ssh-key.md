# SSH with a hardware key

By default `SSH_AUTH_SOCK` points at a per-user agent that signs outbound SSH
with the operator's security key, touched in the browser. An operator who sets
their own `SSH_AUTH_SOCK` for the user replaces it; check `echo $SSH_AUTH_SOCK`
(the default path is under `/run/agent-box-sk/`) before relying on the key. The agent holds no
private key and signs only SSH logins. A user with no key enrolled runs no
extra process: the agent starts on the first `ssh` and exits at once.

The operator adds a key in the settings page, under Security keys, from a
browser opened by a DNS name (an IP address cannot be a WebAuthn relying
party). The card then shows an `authorized_keys` line to install on the
server. When `ssh` needs a signature, the touch prompt appears in the open
workspace or settings tab; if no tab is open the request waits about a minute
and then fails. You cannot press the key yourself, so ask the operator to
keep a tab open before you start a long `ssh` or `git push` over SSH.
