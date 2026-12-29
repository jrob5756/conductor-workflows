# Conductor Workflows

Public workflow registry for [Conductor](https://github.com/microsoft/conductor), plus a plugin marketplace that exposes workflows as skills.

## Workflows

| Name | Description |
|------|-------------|
| `conductor-release` | Cut a `microsoft/conductor` release when changelog fragments are pending: audit every commit since the last release and fill changelog gaps, compile the changelog, bump the patch version (or `version`), open the release PR, merge it once CI passes, tag the merge commit to trigger the Release workflow and verify the published release. No human gates; nothing is released when only internal changes landed (`force=true` overrides), and `dry_run=true` builds the release in a throwaway worktree without pushing anything |
| `document-review` | Review-only scoring of a markdown document on technical accuracy and readability, with threshold short-circuit |
| `pr-review` | Review open pull requests for repository fit and implementation quality in isolated worktrees. A PR that conflicts with its base pauses before review to ask the author to resolve it, resolve it here with a verified merge commit, or review anyway. Reuse passing CI, approve or retry runs only when needed, and reconcile current checks without duplicate findings. Follow-up runs track distinct earlier findings. Fixed points get a fix-confirmed reply and are resolved, unfixed ones are replied to on their original thread (reopened if resolved), and new problems become new inline comments. Validate approved finding coverage and the reviewed head before publishing. Approving also squash-merges once readiness checks pass, and follow-ups where everything was addressed approve and merge automatically; stopped runs remain resumable until explicitly discarded |
| `run-issue` | Analyze one problem `run-monitor` found, from redacted evidence only, and draft a generic issue for an engine bug (`microsoft/conductor`) or a bug in this registry's workflows. A leak check blocks personal or local data and a human gate decides whether it is filed. `run-monitor` launches one per case in the background |
| `run-monitor` | Watch local Conductor runs for failed steps, loops, stalls, crashes, schema repairs and engine tracebacks. Report cost outliers without model calls. A decision model filters other new problems before `run-issue` investigates them in the background |
| `sdd-design` | Solution design document with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge (no implementation plan) |
| `sdd-plan` | Solution design + implementation plan with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge. Optional `design` input switches it to plan-only mode, consuming an existing design document (e.g. one produced by `sdd-design`) |
| `sdd-implement` | Implement a plan epic-by-epic in an isolated git worktree, with epic-level and plan-level review. The coder, fixers, and reviewers can ask human questions when the plan or code cannot settle a decision |
| `ship` | Take an existing GitHub issue to a merged pull request: cuts a worktree, plans behind a human question gate (a plan the planner raised no questions about is approved automatically unless `auto_approve_plan=false`), implements unattended, opens a draft PR, resolves any merge conflicts with the base automatically (before the review and again before CI), reviews it and applies the findings in a separate step, publishes it and waits for CI the way `pr-review` does, then merges exactly the CI-verified commit behind a human gate with full branch and worktree cleanup. Failed CI is fixed automatically up to `max_ci_fix_rounds` times (diagnose the failed jobs, then push a fix or re-run a flaky failure, and wait for CI again) before pausing to offer another fix, a re-run, a merge anyway or a stop; conflicts that survive `max_conflict_rounds` automatic resolutions pause to ask what to do, and `autopilot=true` bypasses every human gate but stops instead of merging when CI still does not pass. A Copilot decision model (`decision_model`, default `microsoft-decision-1-1`, experimental; needs `COPILOT_CLI_ENABLED_FEATURE_FLAGS=DECISIONS_API`) runs the coder on `coder_model_light` for a plan it is at least 85% sure is a small, local change, and re-runs CI without the fixer, once per head and within `max_ci_fix_rounds`, for a failure it is at least 85% sure is flaky or infrastructure. Anything else, or `decision_model=""`, keeps `coder_model` and the CI fixer |

## Usage

```bash
# Add this registry
conductor registry add public jrob5756/conductor-workflows --default

# List workflows
conductor registry list public

# Run a workflow
conductor run sdd-plan --input goal="Design a caching layer"
```

### Release retries

`conductor-release` checks the offline lock and previews the changelog before
starting GPT-6.2 Sol. A publishing run also checks Git identity, GitHub write
access and a dry-run push. `dry_run=true` never attempts a push.

Python gathers commit, PR, diff and fragment evidence. The read-only auditor
proposes edits, which Python checks against every commit and applies only to
`changelog.d/`. An exact retry restores that proposal in a fresh worktree
and returns `audit_reused: true`. The previous tag, target commit, release
version, evidence, workflow and audit script must match. The build, CI,
merge, tag and publication checks are not cached.

The last validated proposal lives in `conductor-release-audit.json` under
`git rev-parse --git-common-dir`. Dry runs use `conductor-release-preview.json`
instead. Removing the corresponding file forces another audit. A branch
already pushed or an open release PR still stops a new release attempt.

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

### Implementation coder model

`sdd-implement` runs each epic's coder and epic fixer on `coder_model`
(default `claude-sonnet-5.5`). Before the coder starts an epic, a Conductor
`type: decision` step asks a Copilot decision model (`decision_model`, default
`microsoft-decision-1-1`, experimental) how complex and risky the epic is: Low,
Medium, or High. Only when it rates the epic High with probability of at least
0.85 does that epic use `coder_model_heavy` (default `claude-opus-5.5`). The
choice holds for every coder and epic fixer round of that epic and is made
again for the next one. Any decision failure keeps `coder_model`. The run's
`coder_model_choices` output lists each epic's model and the reason. Set
`coder_model_heavy=""` or `decision_model=""` to always use `coder_model`. The
decision model needs `COPILOT_CLI_ENABLED_FEATURE_FLAGS=DECISIONS_API` in
Conductor's environment; without it every epic uses `coder_model`.

### Run monitor behavior

`run-monitor` watches the Conductor runs on your machine, one pass per run on
the schedule conductor-service gives it, and turns real problems into GitHub
issues. Detection is deterministic Python and costs no tokens. An agent runs
only for a problem nobody has analyzed yet, in a separate `run-issue` run, and
you approve every issue before it is filed. A pass never waits on a model or a
gate, so later passes keep watching while a draft waits for you.

- **What it detects**: in finished runs, a step that failed the run, MCP
  failures, structured output the engine had to repair, iteration limits the
  engine flags as a possible loop, a step calling the same tool with identical
  arguments `loop_threshold` times in a row, steps costing `cost_outlier_factor`
  times their usual median, and Python tracebacks raised inside the engine. In
  live runs, an agent step silent for `stall_after` while nothing is awaited,
  and tool loops. A background run whose process died without an outcome counts
  as a crash. Runs you stopped and explicit `terminate` steps are not problems.
- **Cost notices**: the pass summary lists up to five of the most expensive
  outliers with the workflow, step, run ID, cost and prior median. `findings`
  includes every outlier. Cost alone never triggers classification or starts
  `run-issue`. A failure or loop in the same run still gets its own fingerprint
  and normal triage.
- **Fingerprints**: each problem is reduced to a fingerprint (detector,
  workflow, step, error type and the shape of the message). A recurrence bumps a
  counter instead of reaching the analyst again, and filed issues carry the
  fingerprint so no later run files it twice.
- **Hand-off**: each queued problem gets its redacted evidence bundle, then a
  Conductor `type: decision` step asks a Copilot decision model
  (`decision_model`, default `microsoft-decision-1-1`, experimental) what that
  same bundle shows. A confident environment problem or noise (or a bug in a
  private workflow, which is never filed) is closed right there, in about a
  second and with no chat session. Every other case goes to a
  detached `run-issue` run, at most `max_open_issues` (default `3`) at once;
  the rest wait in the queue. A `run-issue` run that ends without a decision
  (you stopped it, or it crashed) is noticed on the next poll and the case is
  queued once more. Set `decision_model=""` to send every case to `run-issue`.
  Decision steps need Conductor 0.1.49 or later, run with
  `COPILOT_CLI_ENABLED_FEATURE_FLAGS=DECISIONS_API`; without the flag every
  case goes to `run-issue` and dispatch reports the decision model as
  unavailable.
- **Analysis** (in `run-issue`): the agent reads only a redacted evidence bundle, plus the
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
  once more right before filing. A draft that passes goes to the same decision
  model, which sees only its title and body and is asked whether it reveals a
  person, an internal project or codename, a customer, a private repository or
  host, or a secret. At 50% or more the draft goes back to the analyst by kind
  only, within the same three drafts. If the model is unavailable the draft
  carries on (noted in the state file), and `decision_model=""` turns the
  check off.
- **The gate** (one per `run-issue` run, open on its own dashboard): shows the
  target repository, the semantic leak check's result, the draft and the
  evidence. File it, revise it with
  feedback, skip it (asked again if it recurs), or mute it for good. `autopilot=true` files clean medium- and high-confidence drafts
  without asking and skips the rest; leaving it off is strongly recommended.
- **Supervisor hand-off**: while a supervisor that fixes workflows in place is
  running (one that keeps `~/.conductor/supervisor-monitor/state.json` fresh
  and lists the workflows it watches there), bugs in those workflows are closed
  as handed off instead of filed. Engine bugs are still filed. The other way,
  a run the supervisor judged an engine bug (its `handoffs`) skips the
  decision model, is never handed back, and is reopened once if it was
  already closed without filing it or asking you.
- **Schedule**: each run is one pass. Under conductor-service, set
  `schedule` on the monitor in `~/.conductor/service.yaml` (a duration such as
  `10m`, or `;`-separated cron expressions in local time) and the service runs
  a pass at each occurrence; see "Scheduled monitors" in Conductor's
  `docs/service.md`. `*/15 7-22 * * *` scans every 15 minutes from 07:00 to
  22:59. A failed scan fails the pass, and the service retries it.
- **Startup baseline & state**: the first pass baselines existing runs, so only
  runs that finish later are analyzed (`catch_up=true` analyzes them too).
  State persists at `~/.conductor/run-monitor/state.json` (override with
  `state_file`, reset with `reset_state=true`), with case files beside it,
  readable only by you. `dry_run=true` scans every existing run once and lists
  what it would raise, without queuing or saving anything.

```bash
conductor run run-monitor@public                      # one pass
conductor run run-monitor@public --input stall_after=1h
conductor run run-monitor@public --input dry_run=true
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
or organization policy. If GitHub rejects a fork CI approval with an authorization
error, the workflow pauses **before code review**. Restore the selected account's
access and retry CI, or stop and clean up. Retrying does not switch identities,
and it reuses already passing/running CI. Actual test failures still become
blocking review findings. Permission changes after review begins can still make
later operations fail; publication never blindly retries an uncertain write.

On both first and follow-up reviews, failed GitHub Actions jobs get a diagnosis
before triage. A tool-free agent compares bounded failure excerpts and changed
files with matching jobs in GitHub's attempt and branch history. It separates
the likely cause from whether the PR contributed, states confidence and suggests
a next step. No matching jobs (for example, an approval-only attempt) do not
count as a test run. Missing evidence or a failed diagnosis never clears CI.
Passing CI makes no diagnosis call.

Choose **Rerun failed jobs** on one or more eligible findings instead of
posting them. After you finish triage, the workflow rechecks the open PR,
commit and run attempts, then asks GitHub to rerun only those runs' failed
jobs and dependents. It waits for the new attempts and checks CI again without
repeating code review. Unchanged decisions are kept. Only new or changed
failures need another decision, and a clean retry still leaves approval to
you. There is one retry round per review. External checks and missing or
unverifiable runs cannot be retried here.

GitHub runs no `pull_request` CI on a branch that conflicts with its base, so the
workflow checks for conflicts right after checkout, before any review or CI. A
conflicting PR pauses at a gate with four choices: **ask the author** (posts the
previewed comment and ends the run), **resolve it here**, **review anyway** (CI
reports the conflict as a blocking finding), or stop. Resolving merges the pinned
base into the PR head, never rebasing. A separate step checks the merge commit
contains both sides, has no conflict markers and merges cleanly, then pushes it
without force. On a fork this needs "Allow edits by maintainers". The review then
restarts on the new head. A failed attempt pushes nothing and returns to the gate.

Four inputs control repository-specific policy without changing the workflow:

| Input | Default | Behavior |
|-------|---------|----------|
| `ignored_checks` | `["license/cla"]` | Exact, case-sensitive PR check names excluded from review-time waiting and findings. Pass `[]` to inspect every check, or a different array to replace the default. Exclusions are disclosed in the CI summary. |
| `merge` | `true` | **Approve and merge** squash-merges the reviewed head once a fresh readiness check passes; if something blocks it, a gate shows the blockers and lets you recheck. Set `false` for **Approve only**, which finishes after posting the approval and cleaning up, without merge checks or merging. |
| `auto_approve` | `true` | On a follow-up where every earlier point was addressed and nothing new or failing turned up, approve (and merge, with `merge=true`) without asking. A draft, your own PR, unreadable threads or older comments, or a review left under another `gh` account still asks. Set `false` to always ask. |
| `decision_model` | `microsoft-decision-1-1` | Copilot decision model that may skip the concept review on a first pass (see below). Pass an empty string to always run it. |

```bash
conductor run pr-review@public --input pr=572 --input merge=false
conductor run pr-review@public --input pr=572 --input 'ignored_checks=[]'
conductor run pr-review@public --input pr=572 --input 'ignored_checks=["license/cla","another/check"]'
```

Exclusions never bypass merge requirements or suppress underlying Actions run
failures. A pending or failing required CLA check can therefore still block
merging when `merge=true`; the merge never bypasses checks or branch protections.

CI startup distinguishes passing results reused, runs already in progress,
fork approvals, and retries of failed runs. The workflow still inspects fresh
results after review. Missing Actions runs trigger bounded rediscovery, not
an immediate failure or an assumption that no CI exists. External checks and
required checks are inspected too. If enabled workflows exist but their
applicability cannot be established, the workflow reports that uncertainty
rather than claiming CI passed.

On a first pass, a Copilot decision model reads the PR title, a capped
description, the changed files with their line counts and a short diff
excerpt, and answers two questions: what kind of change it is, and whether
users would notice it. When it is at least 85% sure the change is docs-only,
tests-only, a dependency bump, CI/build or a pure refactor, and at most 15%
that it is user-facing, the concept review is skipped and the code review
starts directly. The skip is shown at triage, at the approval gate and in the
final summary (for example `Concept review skipped: docs_only (decision model,
97%; user-facing 2%).`), never in the posted review. Anything else, including
any decision failure, runs the concept review. Follow-ups bypass this
classifier; choosing a full review from a follow-up always runs the concept
review. The decision step needs `COPILOT_CLI_ENABLED_FEATURE_FLAGS=DECISIONS_API`
in Conductor's environment.

Before a concept review, Python gathers the description, linked issues in
the same repository, project guidance and representative changes. For a
follow-up it compares the last reviewed commit directly with the pinned head
and includes numbered excerpts around earlier feedback. Reviewers inspect
the original files when the excerpts are incomplete or ambiguous.

Routine concept reviews use `gpt-6.2-sol` at medium reasoning; routine
follow-ups use it at high reasoning. More than 12 changed files or 800
added and deleted lines selects `gpt-6.3-astra` at high reasoning. Follow-ups
also use Astra for more than four prior feedback sources, legacy comments,
missing or unchanged comparisons, dropped feedback or unreadable threads.
Binary changes and unavailable diff evidence fall back to Astra. These
rules select a reviewer, not a verdict. They do not change the full code
review, CI, approval or merge policy.

Findings retain identities through triage, wording, and publication. Current
CI results supersede earlier CI assessments; review summaries do not count as
additional findings when their relationship to inline findings is accounted
for. Publication rejects missing or duplicate approved findings and checks
that the pull request is still open at the reviewed head immediately before
posting. A changed head requires a new review.

Generated reviews open with brief appreciation before presenting the findings.
Approvals use a script, not a model, to select a short thank-you by repository
and PR number. It recognizes common title patterns, falls back to the change
category or a general thank-you, and thanks authors for follow-up updates
without claiming that waived findings were resolved. Inline findings keep
their approved severity, and notes you write yourself are posted verbatim.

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
| `workflows` | `pr-review` | The `pr-review` workflow on an existing pull request |
| `workflows` | `sdd-design` | The `sdd-design` workflow |
| `workflows` | `sdd-plan` | The `sdd-plan` workflow |
| `workflows` | `sdd-implement` | The `sdd-implement` workflow |
| `workflows` | `monitor` | Checks a run every 10 minutes (configurable). On a failure, it fixes the cause and resumes the run, unless the failure needs a human |

The plugin includes the Conductor MCP server, and the skills launch workflows
through it. The server resolves workflows from your Conductor registries rather
than from bundled copies, so a skill and its workflow can't drift apart. See
[`plugins/workflows/README.md`](plugins/workflows/README.md).
