# agent-box

[![Launch on AWS Lightsail](https://img.shields.io/badge/Launch-AWS_Lightsail-ff9900)](https://defangdevs.github.io/agent-box/#launch)
[![Launch on Azure](https://img.shields.io/badge/Launch-Azure-0078d4)](https://defangdevs.github.io/agent-box/#azure-launch)
[![CI](https://github.com/defangdevs/agent-box/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/defangdevs/agent-box/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

agent-box gives you a browser terminal for Claude Code, Codex, and Antigravity
on a Linux server you control. Start a task, close your laptop, and the agent
keeps working. Open the same link on your phone to check progress or answer
a question.

Each tab runs a separate session. You can ask one agent to fix a failing
test, have another review the diff, and use a shell to try the fix yourself.

![Workspace tabs for main, codex-2, and claude-3. Closing a session takes a second click to confirm.](docs/workspace-tab-close.png)

## Start your first session

For a cloud deployment, you'll need a cloud account and your own login for
the coding agent. The server and agent usage are billed separately.

1. Open the [AWS Lightsail](https://defangdevs.github.io/agent-box/#launch)
   or [Azure](https://defangdevs.github.io/agent-box/#azure-launch) launch page.
   **Save the generated password before leaving the page.** The AWS form
   includes its hash. On Azure, paste the password into **Web Password**.
2. Choose a region and deploy. When setup finishes, open **Outputs** and
   follow `WebURL` on AWS or `webUrl` on Azure. Sign in with the username
   you chose (default `workspace`) and the password you saved.
3. In **Settings > Connections**, sign in to your coding agent. This starts
   your first session. Connect GitHub here too if you need a private repo.
4. Open the session and try a task like this one.

   > Clone defangdevs/agent-box from GitHub. Find the code that starts a
   > session after sign-in and explain how it works.

Use **+** to start another session or the grid to see all sessions at once.

You can also use [EC2](docs/reference.md#ec2), [Google Compute Engine](deploy/gcp/README.md),
[Hetzner Cloud](deploy/hetzner/README.md), [NixOS](docs/reference.md#nixos),
or a [local VM](docs/reference.md#vm-image).

## Rough edges

- **Reboots and updates can interrupt commands.** Check what finished
  before resuming a task.
- **Agents can overwrite each other's edits.** Use a separate
  [Git worktree](docs/reference.md#sessions) for each parallel task.
- **Antigravity starts a new conversation after a restart.** It also lacks
  Remote Control, WhatsApp, and webhook support.
- **Cloud charges continue after you disconnect.** Back up your work, then
  delete the AWS stack or Azure resources when you no longer need the box.

## Security model

By default, agents can run commands without asking for approval. Sessions
under one Linux user share files and can read each other's credentials.
Limit the access you grant. Use [separate Linux users](https://github.com/defangdevs/agent-box/wiki/Users-vs-Sessions)
when people or projects need separate credentials.

See the [reference guide](docs/reference.md) for session commands, file
transfers, webhooks, configuration, and [security details](docs/reference.md#security-model).

## License

The flake and module use the [MIT license](LICENSE). Each coding agent has
its own terms.
