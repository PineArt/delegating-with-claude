---
name: delegating-with-claude
description: Prepare a structured handoff when a task calls for Claude delegation or a local preview of that handoff. External Claude or Opus reviews of solutions, code, or releases require separate, explicit user authorization.
---

## When to use this skill

Use this workflow when the task calls for delegating to Claude with context from the current Codex task, or when the user requests a local handoff preview. Keep solution, code, and release reviews in the main Codex thread unless the user separately and explicitly authorizes Claude or Opus to perform the review. A request to use more subagents does not grant that authorization.

Run the bundled wrapper as `python scripts/claude_delegate.py <subcommand>` from the skill directory, or pass the full script path to Python. On Windows, avoid executing the `.py` file directly because its behavior depends on the file association. For synchronous diagnostics of Claude CLI launch, stdin transport, or JSON parsing, use the bundled `scripts/claude_bridge.py`. See `python scripts/claude_bridge.py --help` for its interface, including `--timeout-seconds`.

## Build the handoff

Summarize the context already established for the current task. Keep the handoff short and actionable, omit unknown fields, and pass the task itself in the required `--PROMPT`. Use `--cd` to select the task workspace. Send the raw prompt alone if the user explicitly requests passthrough.

| Field | Argument | What to include |
| --- | --- | --- |
| `summary` | `--context-summary` | One to three sentences on the task and current state |
| `relevant_files` | Repeat `--context-file-ref` | One relevant path per entry, with a short role after `::` |
| `findings` | Repeat `--context-finding` | Concrete conclusions supported by inspection |
| `constraints` | Repeat `--context-constraint` | Scope, API, architecture, or validation requirements |
| `next_step` | `--context-next-step` | The single most useful next action |
| `repo_facts` | Repeat `--context-repo-fact` | Optional stable project facts |
| `open_questions` | Repeat `--context-open-question` | Optional unresolved questions that affect the task |
| `review_items` | Repeat `--context-review-item` | Optional explicit items for an authorized review |

For an authorized review of several items, pass each item as a separate `--context-review-item`. The wrapper adds numbered items and asks for an assessment, risks, and a recommendation for each. Numbered prose in `--PROMPT` alone leaves that formatting to Claude. Follow the [authorized review example](README.md#starting-and-managing-jobs) and pass `--permission-mode plan`.

The wrapper defaults to `bypassPermissions`. Choose a Claude permission mode appropriate to the authorized task. `--permission-mode` sets the Claude CLI mode. Instructions such as “review only” or “do not edit files” belong in the prompt or handoff and only communicate scope. Set `--model` or `--effort` only when the user explicitly requests an override. Supported effort values are `low`, `medium`, `high`, `xhigh`, and `max`.

For a complex or reusable handoff, preview it with `start --preview-handoff` and the intended task arguments. Preview prints the rendered handoff without launching Claude or creating a job. Combine `--preview-handoff` with `--save-handoff <path>` to save a local copy without launching Claude. See the [quick-start example](README.md#quick-start).

## Manage the job

1. Use `start` for a new job and retain its local `job_id`. Its `success` acknowledges launch.
2. Use `status <job_id>` for local state and `wait <job_id> --timeout <seconds>` to wait for completion. If `wait` returns `timed_out: true`, the job keeps running. Use `stop <job_id>` when you intend to terminate a job. The three commands also accept `--job-id <id>`.
3. Before handing back a result, check the terminal `state`, `success`, and `error`. When `agent_messages_partial` is `true`, treat `agent_messages` as incomplete, including after a failed or stopped job. Inspect the paths in the record for saved logs when needed.
4. For a follow-up Claude turn, use `resume --SESSION_ID <id>` with `--cd`, `--PROMPT`, and the permission mode appropriate to the follow-up. The job sends the new prompt by default. If material context changed, refresh the handoff and use `--context-on-resume`. Use the same `--job-store` throughout. The wrapper refuses a concurrent job for the same session in that store.

Use `--notify-file` to let the caller watch or poll for terminal completion, or `--notify-command` for a completion hook that receives JSON on stdin. Pass the command as a JSON argument array where possible. Async jobs do not automatically wake the current Codex chat. `notification_claimed_at` prevents duplicate attempts, and `notification_sent_at` records a completed delivery attempt even if it failed. Check `notification_errors` for file or hook failures, and use the job record to confirm the result. See [Completion and notifications](README.md#completion-and-notifications) for the payload and hook details.
