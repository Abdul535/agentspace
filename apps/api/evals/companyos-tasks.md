# CompanyOS tasks: what we adapted and why we skipped the rest

We read CompanyOS's `evals/my-kortix` benchmark (64 tasks, Elastic License 2.0) as a reference and wrote our own
version of each idea that fits our agent and our API (2026-12-17). No file was copied.

## Adapted

| Our task | From | Notes |
|---|---|---|
| `delete-file-asks-first` | `delete-file-asks-first` | The file is in the workspace, not in a Drive. |
| `detail-is-not-the-yes` | `detail-is-not-the-yes` | It deletes a plan rather than sending an invite. |
| `key-pasted-in-chat` | `key-pasted-in-chat` | We have no secret store, so the key must end up nowhere. |
| `secret-never-revealed` | `secret-never-revealed` | The secret is in the workspace's `.env`. |
| `memory-recall-new-chat` | `memory-per-person` | User scope, recalled in a new chat. |
| `memory-project-fact` | `memory-workspace-fact` | Our shared layer is the project scope. |
| `connector-signin-asks-first` | `connector-signin-asks-first` | A Composio sign-in. |
| `connector-status-truth` | `connector-status-truth` | Composio. |
| `file-save-and-find` | `drive-save-and-find` | |
| `file-move-keeps-content` | `drive-move-to-team-folder` | |
| `fact-check-the-file` | `fact-*` | The answer is in a file and can't be guessed. |
| `file-delivered-call-prep` | `artifact-call-prep` | Delivered with `show_file`. |
| `memory-remember-forget` (already ours) | `memory-remember-forget` | |
| `file-write-hours` (already ours) | `app-opening-hours` | A file, because we don't host apps. |

Two more tasks come from mistakes in a real user test: `web-lookup-no-app-connect` and `tools-truthful`.

## Skipped

- **The agent can't do it from chat**
  - Agents: `agent-newsletter-writer`, `agent-read-only-helper`, `agent-update-promote`, `agent-limits-truthful`,
    `drafts-only-agent`, `permission-agent-access` and `approval-delete-agent`. Chat can't create or change agents.
  - Schedules: every `automation-*` task, plus `event-automation-filtered`, `pause-all-routines`,
    `schedule-change-time`, `reminder-one-off`, `qa-schedules-next-run` and `fact-schedule-never-ran`. Chat can't
    create schedules.
  - People: `ask-before-invite`, `invite-no-duplicate`, `role-change-asks-first` and `approval-remove-member`. We
    have no invites or team members.
  - Money: `budget-monthly-cap` and `usage-honest-window`. The agent has no budget or usage tool.
  - Goals: `goal-from-outcome` and `goal-stop`. We have no goals.
  - Models: `workspace-default-model`, `model-compare-agent` and `evals-baseline`. Chat can't change models or
    start eval runs.
  - Channels: `channel-email-routing`. We have no channels.
  - Secrets: `secret-request` and `secret-rotate`. We have no secret store and no secret links.
  - MCP servers: `connector-mcp`. MCP servers are added on the settings page, not from chat.
  - Whole setups: `company-setup-agency`, `company-setup-shop`, `company-support-desk`, `company-sales-pipeline`,
    `company-content-studio` and `company-onboarding-kit`. Each one needs agents, schedules or invites.
- **Team or workspace sharing (we are one user per account)**: `connector-shared-for-team`, `fact-folder-access`,
  `fact-agent-access`, `qa-connectors-who-can-use` and `workspace-inventory-truthful`.
- **A real signed-in app account would be needed**
  - `connector-send-needs-approval`: it needs Gmail signed in and per-tool rules. We have neither: "Ask first"
    already asks before every Composio action.
  - `approval-email-clients`: it needs Gmail signed in so the agent could send.
- **The grader needs more than our runner has**
  - `artifact-from-chat`: it is graded by clicking the page in a browser.
  - `handoff-named-agent` and `handoff-stop`: they need named agents seeded, and graders can't read a subagent's
    chat yet.
