# Conductor Workflows

Sample workflow registry for [Conductor](https://github.com/microsoft/conductor), plus a plugin marketplace that exposes workflows as skills.

## Workflows

| Name | Description |
|------|-------------|
| `document-review` | Review-only scoring of a markdown document on technical accuracy and readability, with threshold short-circuit |
| `inbox-answer` | Research one Teams or Outlook question with read-only access to code, work items, eng.ms and Microsoft 365, and draft a sourced reply. The draft appears as a card in your Teams self chat with an **Open reply** link that prefills the chat, or as an Outlook reply draft. Nothing is sent |
| `inbox-monitor` | Watch Teams 1:1 chats, @mentions and Outlook mail addressed to you with token-free scripts. A small model picks the questions worth researching, and each becomes a detached `inbox-answer` run. Progress and drafts appear as cards in your Teams self chat, edited in place, and reactions overrule the gate, rate drafts or mute threads. Nothing is sent to anyone else |
| `pr-monitor` | Monitor a GitHub repository's open pull requests and spawn detached `pr-review` workflows when a new non-draft PR is created (or moves from draft to ready) or a previously reviewed PR is updated and stays quiet for the debounce buffer (default 60m) |
| `pr-review` | Review open pull requests for repository fit and implementation quality in isolated worktrees. Reuse passing CI, approve or retry runs only when needed, and reconcile current checks without duplicate findings. Follow-up runs track distinct earlier findings. Fixed points get a fix-confirmed reply and are resolved, unfixed ones are replied to on their original thread (reopened if resolved), and new problems become new inline comments. Validate approved finding coverage and the reviewed head before publishing. Approval and squash-merge require separate decisions; stopped runs remain resumable until explicitly discarded |
| `run-monitor` | Watch local Conductor runs with token-free scripts for failed steps, loops, stalls, crashes, schema repairs, engine tracebacks and cost outliers. Each new problem is fingerprinted, redacted and analyzed by an agent that drafts a generic issue for an engine bug (`microsoft/conductor`) or a bug in this registry's workflows. A leak check blocks personal or local data, and a human approves every issue before it is filed |
| `sdd-design` | Solution design document with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge (no implementation plan) |
| `sdd-plan` | Solution design + implementation plan with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge. Optional `design` input switches it to plan-only mode, consuming an existing design document (e.g. one produced by `sdd-design`) |
| `sdd-implement` | Implement a plan epic-by-epic in an isolated git worktree, with epic-level and plan-level review. The coder, fixers, and reviewers can ask human questions when the plan or code cannot settle a decision |
| `ship` | Take an existing GitHub issue to a merged pull request: cuts a worktree, plans behind a human question gate, implements unattended, opens a draft PR, resolves any merge conflicts with the base automatically (before the review and again before CI), reviews it and applies the findings in a separate step, publishes it and waits for CI the way `pr-review` does, then merges exactly the CI-verified commit behind a human gate with full branch and worktree cleanup. Failed CI, or conflicts that survive `max_conflict_rounds` automatic resolutions, pauses to ask what to do, and `autopilot=true` bypasses every human gate but stops instead of merging when CI does not pass |

## Usage

```bash
# Add this registry
conductor registry add sample /path/to/conductor-workflows --default

# List workflows
conductor registry list sample

# Run a workflow
conductor run sdd-plan --input goal="Design a caching layer"
```

### Implementation questions

`sdd-implement` enables human escalation by default. The coder, both fixers,
and both reviewers can pause to ask questions that affect their implementation
or verdict. Answers return to the same agent, preserving completed work.
You can revise answers, skip questions, or abort; aborting leaves any
uncommitted work in place. Question gates do not change the existing
review-round cap behavior.

Set `--input allow_human_escalation=false` for an unattended run with no
question gates.

### Implementation worktree

`sdd-implement` always works in a git worktree, never in the checkout you launch
it from. Launched inside a linked worktree, it uses that one. Otherwise it uses
the plan's branch (`feature/<plan file stem>`, or `--input branch=...`) in
`<repo>.worktrees/`, cutting it from a freshly fetched `origin/<default branch>`
the first time. Re-running the same plan reuses that worktree, so a partly
done plan continues where it stopped. A plan file the worktree lacks
(uncommitted or unpushed) is copied in and committed on the branch with the
first epic. The workflow never pushes, opens a pull request, or removes the
worktree. The run's output reports its `worktree_path` and `branch`.

### PR monitor behavior

Run `pr-monitor` from the repository checkout you want to watch (typically with
`--web-bg` or `/workflows:pr-monitor`). Each poll uses deterministic Python
scripts (zero LLM tokens) and launches ready pull requests as detached
`conductor run ... --web-bg` instances of `pr-review`, so human gates in one
review never block monitoring or other PRs.

- **New PRs**: Newly opened non-draft PRs, and draft PRs that transition to
  ready-for-review, spawn a `pr-review` run immediately (or after
  `new_pr_buffer` when configured).
- **Previously reviewed PRs**: A PR you previously reviewed or commented on
  (matched across all `gh` logins on the host) triggers a follow-up `pr-review`
  when new commits are pushed, when your review is explicitly re-requested, or
  (for non-approved reviews) when someone replies to your threads or comments.
  Plain comments after an `APPROVED` review do not re-trigger unless new
  commits or a re-review request arrive. Every new commit or reply resets the
  `re_review_buffer` debounce timer (default `60m`) so authors pushing multiple
  commits aren't reviewed mid-push.
- **Startup baseline**: By default (`catch_up=false`), open non-draft PRs
  present on first startup are baselined so only new PRs, draft-to-ready
  transitions, and subsequent updates on reviewed PRs spawn reviews. Pass
  `catch_up=true` to immediately queue existing unreviewed PRs and reviewed PRs
  whose updates already passed `re_review_buffer`.
- **Filtering & deduplication**: Excludes your own PRs (`include_own_prs=false`)
  and bots (`include_bots=false`) by default; optionally restrict with
  `only_requested=true`. Tracks active `pr-review` runs via `conductor status`
  and caps concurrency with `max_concurrent_reviews` (default `3`, FIFO). State
  persists at `~/.conductor/pr-monitor/<host>__<owner>__<repo>.json` (override
  with `state_file`, reset with `reset_state=true`).

```bash
conductor run pr-monitor@sample --web-bg
conductor run pr-monitor@sample --web-bg --input poll_interval=10m --input re_review_buffer=60m
conductor run pr-monitor@sample --input catch_up=true --input dry_run=true --input max_polls=1
```

### Run monitor behavior

`run-monitor` watches the Conductor runs on your machine (typically with
`--web-bg` or `/workflows:run-monitor`) and turns real problems into GitHub
issues. Detection is deterministic Python and costs no tokens. An agent runs
only for a problem nobody has analyzed yet, and you approve every issue before
it is filed.

- **What it detects**: in finished runs, a step that failed the run, MCP
  failures, structured output the engine had to repair, iteration limits the
  engine flags as a possible loop, a step calling the same tool with identical
  arguments `loop_threshold` times in a row, steps costing `cost_outlier_factor`
  times their usual median, and Python tracebacks raised inside the engine. In
  live runs, an agent step silent for `stall_after` while nothing is awaited,
  and tool loops. A background run whose process died without an outcome counts
  as a crash. Runs you stopped and explicit `terminate` steps are not problems.
- **Fingerprints**: each problem is reduced to a fingerprint (detector,
  workflow, step, error type and the shape of the message). A recurrence bumps a
  counter instead of reaching the analyst again, and filed issues carry the
  fingerprint so no later run files it twice.
- **Analysis**: the agent reads only a redacted evidence bundle, plus the
  installed engine source and, for this registry's own workflows, the workflow
  file. It classifies the problem as an `engine` bug (filed in
  `microsoft/conductor`), a `workflow` bug (filed in
  `jrob5756/conductor-workflows`), an `environment` problem, or `noise`, checks
  newer releases and existing issues, and drafts a generic issue or a comment on
  a duplicate.
- **Privacy**: tool arguments and results, prompts, messages, reasoning, inputs
  and outputs are never read into the evidence. What remains passes through a
  redactor that replaces home directories, usernames, hosts, logins, names,
  emails, tokens, IPs, private repositories, paths, hashes and identifiers with
  placeholders. Workflows outside this registry are anonymized, and their own
  bugs are never filed. A leak check then scans each draft for every removed
  value and the same patterns. It asks for a new draft (three at most) and runs
  once more right before filing.
- **The gate**: shows the target repository, the draft and the evidence. File
  it, revise it with feedback, skip it (asked again if it recurs), mute it for
  good, or stop. `autopilot=true` files clean medium- and high-confidence drafts
  without asking and skips the rest; leaving it off is strongly recommended.
- **Startup baseline & state**: the first run baselines existing runs, so only
  runs that finish later are analyzed (`catch_up=true` analyzes them too).
  State persists at `~/.conductor/run-monitor/state.json` (override with
  `state_file`, reset with `reset_state=true`), with case files beside it,
  readable only by you. `dry_run=true` scans every existing run once and lists
  what it would raise, without queuing or saving anything.

```bash
conductor run run-monitor@sample --web-bg
conductor run run-monitor@sample --web-bg --input poll_interval=10m --input stall_after=1h
conductor run run-monitor@sample --input dry_run=true
```

### Inbox monitor behavior

`inbox-monitor` watches Teams and Outlook (typically with `--web-bg` or
`/workflows:inbox-monitor`) and drafts replies to questions research can
answer. It needs `agency` signed in to the Teams, Mail and M365 MCP servers.
Polling is deterministic Python and costs no tokens; a small model sees only
messages that pass the rules, and the expensive model only researches what
the small one picks.

- **What it watches**: new messages in Teams 1:1 chats (`include_direct`),
  @mentions of you in group chats, meeting chats and channels
  (`include_mentions`), and Focused mail with you on the To line
  (`include_mail`, internal senders only unless `internal_mail_only=false`).
  Messages from you, bots and automated senders are ignored. Each poll costs
  one ListChats call, one mention search and one mail query, plus message
  reads only for 1:1 chats with something new.
- **Rules before any model**: a thread waits until it has been quiet for
  `settle` (default `10m`). It is dropped if you reply or read it first, so
  chats you are actively in are left alone. After a draft, the thread cools
  down for `cooldown` (default `2h`).
- **The gate**: one batched call to `gate_model` (default `claude-haiku-4.5`,
  no tools) decides which messages ask something research could answer.
  Social messages, scheduling, acknowledgements, requests for actions and
  decisions only you can make are skipped.
- **Research**: each chosen thread becomes a detached `inbox-answer` run with
  `research_model` (default `gpt-6.1-sol`), at most `max_concurrent_research`
  at once (default `2`) and `max_research_per_hour` (default `6`); the rest
  wait in the queue. The researcher has read-only tools only (no shell):
  local checkouts under `repos_dir`, Azure DevOps (`ado_organization`),
  GitHub's read-only endpoint, eng.ms, and Microsoft 365 search. Before
  delivering, the run checks the thread again and drops the draft if you
  already answered.
- **Cards**: every thread gets one card in your Teams self chat, edited in
  place: *Skipped* (with the gate's reason), *Queued*, *Researching* (with a
  link to the run's dashboard), then *Draft ready* with the draft, the sources
  as links, and the model, tokens and time. **Open reply** opens the Teams
  chat with the draft in the compose box; you review it and press Send. For
  mail, a reply-all draft is saved in the Outlook conversation instead.
  Channel mentions link to the thread. Cards collapse or disappear once you
  reply or read the thread.
- **Reactions**: 👍 on a skipped card researches it anyway (and the gate sees
  that correction next time), 👍 or 👎 on a draft rates it (👎 also stops
  follow-ups on that thread), and 🔇 mutes the thread.
- **Teams cache**: when the teams plugin's `teams_cache.py` is installed, the
  monitor reads your identity and channel teams from it and keeps it warm with
  the chats and messages it fetches anyway. Set `teams_cache=off` to skip it.
- **Startup baseline & state**: the first run baselines what is already there
  (`catch_up=true` looks back 24 hours instead). State persists at
  `~/.conductor/inbox-monitor/state.json` (mode `0600`, since it holds message
  previews; override with `state_file`, reset with `reset_state=true`).
  `dry_run=true` looks back 24 hours, runs the gate and reports what it would
  research or skip, without posting cards or starting runs.

Run `inbox-answer` on its own to research one chat or email:

```bash
conductor run inbox-monitor@sample --web-bg
conductor run inbox-monitor@sample --web-bg --input include_mail=false --input settle=5m
conductor run inbox-monitor@sample --input dry_run=true
conductor run inbox-answer@sample --input chat_id='19:...@unq.gbl.spaces'
```

### PR review behavior

Run `pr-review` from the repository containing an open pull request. Closed
and merged pull requests stop before review. Each invocation owns a separate
worktree; starting another review does not remove an earlier checkout.

GitHub authentication is checked automatically before any review or worktree
starts. Preflight tries the active stored account first, then other accounts
on the target host, selecting the first with repository write access. Public
read access alone is insufficient for this workflow's CI and publishing actions.
You are prompted only if no usable account is found or GitHub refuses the PR
read: authenticate or repair permissions, then choose **Retry**, or stop
without starting a review.

The selected identity is pinned for PR discovery, prior-review lookup, checkout,
CI, publication, and merging. Credentials are loaded into command environments,
never workflow outputs or checkpoints; `gh`'s global active account is unchanged.
Review agents are instructed to use the same authenticated command wrapper.
Checkout fetches use HTTPS and a command-local GitHub credential helper, without
changing your remotes or global Git configuration.
An explicitly supplied `GH_TOKEN`/`GITHUB_TOKEN` (or the corresponding enterprise
token) takes precedence and is never silently replaced by a stored credential.
Changing that environment token requires a new run.

Repository write permission is a preflight check, not a guarantee of token scopes
or organization policy. If GitHub rejects a CI approval/rerun with an authorization
error, the workflow pauses **before code review**. Restore the selected account's
access and retry CI, or stop and clean up. Retrying does not switch identities,
and it reuses already passing/running CI. Actual test failures still become
blocking review findings. Permission changes after review begins can still make
later operations fail; publication never blindly retries an uncertain write.

Two inputs control repository-specific policy without changing the workflow:

| Input | Default | Behavior |
|-------|---------|----------|
| `ignored_checks` | `["license/cla"]` | Exact, case-sensitive PR check names excluded from review-time waiting and findings. Pass `[]` to inspect every check, or a different array to replace the default. Exclusions are disclosed in the CI summary. |
| `merge` | `true` | Offer merge-readiness inspection and a separate human-confirmed merge after approval. Set `false` to finish after review/approval and cleanup, without merge checks or prompts. |

```bash
conductor run pr-review@sample --input pr=572 --input merge=false
conductor run pr-review@sample --input pr=572 --input 'ignored_checks=[]'
conductor run pr-review@sample --input pr=572 --input 'ignored_checks=["license/cla","another/check"]'
```

Exclusions never bypass merge requirements or suppress underlying Actions run
failures. A pending or failing required CLA check can therefore still block
merging when `merge=true`. Enabling merge does not authorize an automatic merge;
the separate human gate is retained.

CI startup distinguishes passing results reused, runs already in progress,
fork approvals, and retries of failed runs. The workflow still inspects fresh
results after review. Missing Actions runs trigger bounded rediscovery, not
an immediate failure or an assumption that no CI exists. External checks and
required checks are inspected too. If enabled workflows exist but their
applicability cannot be established, the workflow reports that uncertainty
rather than claiming CI passed.

Findings retain identities through triage, wording, and publication. Current
CI results supersede earlier CI assessments; review summaries do not count as
additional findings when their relationship to inline findings is accounted
for. Publication rejects missing or duplicate approved findings and checks
that the pull request is still open at the reviewed head immediately before
posting. A changed head requires a new review.

Generated reviews open with brief appreciation before presenting the findings.
Approvals use a short LGTM or equivalent and thanks tailored to the contribution,
without claiming that waived findings were resolved. Inline findings keep their
approved severity, and notes you write yourself are posted verbatim.

On a follow-up run, fixed points are confirmed and their threads resolved when
you approve, comment or post a note. To resolve them without publishing
anything else, choose **Resolve the fixed threads, post nothing else**;
**Post nothing** leaves every thread as it was.

Stopping through the dashboard retains the checkpoint and worktree for
resumption. It is not the same as choosing **Post nothing**, which follows the
workflow's cleanup path. Keep retained worktrees until you resume or explicitly
discard their runs; discarding a worktree makes checkpoints depending on it
unusable. Cleanup warnings identify resources that could not safely be removed.

To discard a retained run, first stop its runner/dashboard and do not resume it
concurrently. From this registry checkout, supply the exact worktree path
reported by the run:

```bash
python3 workflows/pr-review/scripts/discard.py \
  /path/to/target-repository '/path/to/target-repository.worktrees/pr-123-<id>' \
  --acknowledge-discard
```

Discard verifies ownership, the reviewed head, and runner liveness. It refuses
active or uncertain owners and legacy worktrees without ownership records.
Add `--allow-dirty` only when you also intend to delete uncommitted, untracked,
and ignored files. It does not override ownership or changed-head checks.

The owned-worktree lifecycle requires Linux (`/proc`) or macOS (`ps`/`sysctl`), plus `flock`.
Automatic discard cannot verify ownership across boots or PID namespaces and
refuses those cases; inspect retained resources manually rather than bypassing
the checks. A still-live dashboard is conservatively treated as an active owner.

## Plugin marketplace

This repo is also a plugin marketplace, so workflows can be invoked as skills
from Copilot CLI / VS Code and Claude Code.

```text
/plugin marketplace add jrob5756/conductor-workflows
/plugin install workflows@conductor-workflows
```

Then invoke a workflow directly. Every skill is manual only, so the model never
starts a workflow on its own:

```text
/workflows:ship 123
/workflows:sdd-plan Add OAuth2 login
/workflows:monitor
```

| Plugin | Skill | Runs |
|--------|-------|------|
| `workflows` | `ship` | The `ship` workflow, in the background. Returns a run ID and dashboard URL |
| `workflows` | `pr-monitor` | The `pr-monitor` workflow, watching the current repository and spawning `pr-review` runs |
| `workflows` | `pr-review` | The `pr-review` workflow on an existing pull request |
| `workflows` | `inbox-monitor` | The `inbox-monitor` workflow, watching Teams and Outlook and drafting replies to questions in your self chat |
| `workflows` | `run-monitor` | The `run-monitor` workflow, watching your local Conductor runs and drafting issues for the bugs it finds |
| `workflows` | `sdd-design` | The `sdd-design` workflow |
| `workflows` | `sdd-plan` | The `sdd-plan` workflow |
| `workflows` | `sdd-implement` | The `sdd-implement` workflow |
| `workflows` | `monitor` | Checks a run every 10 minutes (configurable). On a failure, it fixes the cause and resumes the run, unless the failure needs a human |

The plugin includes the Conductor MCP server, and the skills launch workflows
through it. The server resolves workflows from your Conductor registries rather
than from bundled copies, so a skill and its workflow can't drift apart. See
[`plugins/workflows/README.md`](plugins/workflows/README.md).
