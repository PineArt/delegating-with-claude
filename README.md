# delegating-with-claude

Prepare a compact handoff from Codex's current context, then run a Claude task as an asynchronous job. [SKILL.md](SKILL.md) describes when to use the workflow and how to compose the handoff. The wrapper and its Claude CLI transport are both included in this repository.

## Quick start

From this repository or the installed skill directory, render a handoff locally:

```bash
python scripts/claude_delegate.py start --cd . --context-summary "The wrapper exposes asynchronous job commands." --context-file-ref "scripts/claude_delegate.py :: command entry point" --context-next-step "Summarize the available job commands." --preview-handoff --PROMPT "Describe the command interface."
```

`--preview-handoff` prints the rendered prompt and exits before creating a job or launching Claude. Add `--save-handoff ".tmp/claude-handoff.txt"` to write a copy during preview. On its own, `--save-handoff` writes the file and then proceeds with delegation.

Pass the script to a working Python interpreter, including for `--help`. On Windows, direct execution of a `.py` file depends on its file association. Use `--cd` to select the Claude task's workspace. The examples use the current directory.

## Starting and managing jobs

Keep solution, code, and release reviews in the main Codex thread unless the user separately and explicitly authorizes an external Claude or Opus review. A request to use more subagents does not grant that authorization.

After the user authorizes the code review in this example, run:

```bash
python scripts/claude_delegate.py start --cd . --permission-mode plan --context-file-ref "scripts/claude_jobs.py :: job completion handling" --context-review-item "Check whether stopping a job can duplicate its completion notification." --notify-file ".tmp/claude-job-done.json" --PROMPT "Review the specified behavior and report your findings without editing files."
```

The wrapper defaults to Claude's `bypassPermissions` mode for automation. Choose a permission mode suited to the authorized task and pass `--permission-mode plan` for a read-only review. Claude CLI applies its permission mode separately from instructions in `--PROMPT` and `--context-constraint`. Those instructions describe the requested behavior. Use `--model` and `--effort` only when the user explicitly requests those overrides. Supported effort values are `low`, `medium`, `high`, `xhigh`, and `max`.

`start` returns a local `job_id` and paths for the saved prompt, handoff, logs, and job record. Its `success` means the job was launched. Check the job record for the Claude result. Replace `<job_id>` with the returned ID and `<session_id>` with the Claude `SESSION_ID` from the job record:

```bash
python scripts/claude_delegate.py status "<job_id>"
python scripts/claude_delegate.py wait "<job_id>" --timeout 60
python scripts/claude_delegate.py resume --SESSION_ID "<session_id>" --cd . --permission-mode plan --PROMPT "Clarify your previous finding without editing files."
```

- `status` reads local job records and can show streamed `agent_messages`. When `agent_messages_partial` is `true`, the text is incomplete and can remain partial after a failure or stop. Omit the job ID to list local jobs.
- `wait --timeout <seconds>` can return `timed_out: true` while the job continues. Check again with `status` or `wait`. To terminate a job intentionally, use `python scripts/claude_delegate.py stop "<job_id>"`. If it returns `state: stopping`, keep checking with `status` or `wait` until the job reaches a terminal state.
- `resume` creates a new job for an existing Claude session and refuses a resume while that session already has a running job in the same job store. It sends the new `--PROMPT` by default. Add `--context-on-resume` when you need to send a refreshed handoff.
- `status`, `wait`, and `stop` accept the job ID either as a positional argument or as `--job-id <id>`. All five commands accept `--job-store <path>`. Use the same store throughout. The default is `.claude-delegate-jobs` beside the wrapper's skill files.

The wrapper takes an explicit subcommand and runs jobs asynchronously. For a one-shot call, use `start` followed by `wait`. For synchronous diagnostics of Claude CLI launch, stdin, or JSON parsing, use `python scripts/claude_bridge.py --help` to find the bundled transport's interface, including `--timeout-seconds`.

## Completion and notifications

Check for a terminal `state` of `succeeded`, `failed`, or `stopped`. Read `success`, `agent_messages`, `agent_messages_partial`, and `error` before using the result. Use `paths` to inspect saved stdout, stderr, and the worker log when diagnosing a failure.

Use `--notify-file <path>` with `start` or `resume` to write a terminal-state JSON payload to a file for a caller to watch or poll. A relative `--notify-file` path is resolved against the directory where you run the wrapper. Use `--notify-command <argv>` to run a completion hook. Prefer a JSON argument array such as `["python","scripts/on_done.py"]` with a hook you provide. The hook runs in the job's `--cd` directory with `shell=False` and receives the same JSON on stdin. It has a 30-second default timeout that `--notify-timeout-seconds` can override. On Windows, use a resolvable executable name with its extension or an absolute path for a `.cmd` or `.bat` hook. Notifications do not automatically wake the current Codex chat.

The payload contains `job_id`, `state`, `success`, `SESSION_ID`, `requested_SESSION_ID`, `agent_messages`, `agent_messages_partial`, `error`, `paths`, `finished_at`, and `options`.

The job record's `notification_claimed_at` prevents duplicate notification attempts. `notification_sent_at` marks the end of the attempt, including attempts with delivery failures. Read `notification_errors` in the job record for file or hook errors. A job can reach terminal state before notification delivery finishes. Use `status` to check the job and, if delivery matters, check the destination and the notification fields.

## Updating an installed copy

Codex can load the skill from an installation directory separate from your development checkout. Before syncing, find the path of the `SKILL.md` the target Codex session uses. Inspect the checkout and installed paths for symlinks or junctions and compare their targets. If both paths refer to the same files, changes are already shared.

For separate copies, review the source changes and compare the installed files with their source counterparts. Preserve any intended installation-specific changes. Use the installation manager for managed copies. For an unpacked copy and a documentation-only update, copy only the reviewed `README.md` and `SKILL.md`. Leave `.claude-delegate-jobs` and other local state in place. For an update that changes behavior, use matching versions of the documentation and the bundled scripts.

For a manual sync in PowerShell, run from the checkout after confirming the active installation path. Review the hash output and inspect any differences before copying:

```powershell
$installedSkill = (Resolve-Path -LiteralPath (Read-Host 'Installed delegating-with-claude directory')).Path
Get-Item -LiteralPath $installedSkill | Select-Object FullName, LinkType, Target
Get-FileHash -LiteralPath @('README.md', 'SKILL.md', (Join-Path $installedSkill 'README.md'), (Join-Path $installedSkill 'SKILL.md'))
```

After reviewing the differences, copy the two files and compare their hashes again:

```powershell
Copy-Item -LiteralPath @('README.md', 'SKILL.md') -Destination $installedSkill
Get-FileHash -LiteralPath @('README.md', 'SKILL.md', (Join-Path $installedSkill 'README.md'), (Join-Path $installedSkill 'SKILL.md'))
```

From the installed directory, run `python scripts/claude_delegate.py --help` and repeat the quick-start preview. Both commands run locally without launching Claude. If Codex has already loaded the old skill instructions, start a fresh session and confirm it lists the expected installed `SKILL.md` path.
