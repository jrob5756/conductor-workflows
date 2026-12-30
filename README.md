# Conductor Workflows

Public workflow registry for [Conductor](https://github.com/microsoft/conductor), plus a plugin marketplace that exposes workflows as skills.

## Workflows

| Name | Description |
|------|-------------|
| `conductor-release` | Cut a `microsoft/conductor` release when changelog fragments are pending: audit every commit since the last release and fill changelog gaps, compile the changelog, bump the patch version (or `version`), open the release PR, merge it once CI passes, tag the merge commit to trigger the Release workflow and verify the published release. No human gates; nothing is released when only internal changes landed (`force=true` overrides), and `dry_run=true` builds the release in a throwaway worktree without pushing anything |
| `document-review` | Review-only scoring of a markdown document on technical accuracy and readability, with threshold short-circuit |
| `pr-review-basic` | Review an open PR in an isolated worktree. Parallel reviewers check project fit, code and tests. Preview the consolidated feedback and decide whether to post it as one comment review. |
| `run-issue` | Analyze one problem `run-monitor` found, from redacted evidence only, and draft a generic issue for an engine bug (`microsoft/conductor`) or a bug in this registry's workflows. A leak check blocks personal or local data and a human gate decides whether it is filed. `run-monitor` launches one per case in the background |
| `run-monitor` | Watch local Conductor runs for failed steps, loops, stalls, crashes, schema repairs and engine tracebacks. Report cost outliers without model calls. A decision model filters other new problems before `run-issue` investigates them in the background |
| `sdd-design` | Solution design document with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge (no implementation plan) |
| `sdd-plan` | Solution design + implementation plan with technical and readability review cycles, a fixer agent applying targeted revisions between rounds, and a human gate when reviews don't converge. Optional `design` input switches it to plan-only mode, consuming an existing design document (e.g. one produced by `sdd-design`) |
| `sdd-implement` | Implement a plan epic-by-epic in an isolated git worktree, with epic-level and plan-level review. The coder, fixers, and reviewers can ask human questions when the plan or code cannot settle a decision |
| `ship` | Take an existing GitHub issue to a merged pull request: cuts a worktree, plans behind a human question gate (a plan the planner raised no questions about is approved automatically unless `auto_approve_plan=false`), implements unattended, opens a draft PR, resolves any merge conflicts with the base automatically (before the review and again before CI), reviews it and applies the findings in a separate step, publishes it and waits for CI on the published head, then merges exactly the CI-verified commit behind a human gate with full branch and worktree cleanup. Failed CI is fixed automatically up to `max_ci_fix_rounds` times (diagnose the failed jobs, then push a fix or re-run a flaky failure, and wait for CI again) before pausing to offer another fix, a re-run, a merge anyway or a stop; conflicts that survive `max_conflict_rounds` automatic resolutions pause to ask what to do, and `autopilot=true` bypasses every human gate but stops instead of merging when CI still does not pass. A Copilot decision model (`decision_model`, default `microsoft-decision-1-1`, experimental; needs `COPILOT_CLI_ENABLED_FEATURE_FLAGS=DECISIONS_API`) runs the coder on `coder_model_light` for a plan it is at least 85% sure is a small, local change, and re-runs CI without the fixer, once per head and within `max_ci_fix_rounds`, for a failure it is at least 85% sure is flaky or infrastructure. Anything else, or `decision_model=""`, keeps `coder_model` and the CI fixer |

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

### Basic PR review

From a checkout of the target repository, with Git, Python 3, and `gh`
signed in to an account with write access:

```bash
conductor run pr-review-basic@public --input pr=123
```

The plugin command remains `/workflows:pr-review 123`. For direct callers,
replace the old `pr-review@public` reference with `pr-review-basic@public`
or use the MCP tool `pr_review_basic`. The only input is `pr` (a number,
`owner/repo#number`, or an HTTPS PR URL). No extra review plugins are needed.

The [workflow](workflows/pr-review-basic/workflow.yaml) checks out a pinned
PR head beside the repository in `<repo>.worktrees/`. Three read-only
reviewers run in parallel. A fourth agent combines their feedback. The
workflow removes its checkout before asking you to **Post review** or
**Dismiss without posting**. It posts nothing if the review is clean.

Only added lines receive inline comments. Other findings appear in the
review body. The workflow checks the PR is still open and both the base and
head match the reviewed commits before posting. It never changes CI,
approves, merges, or tracks follow-ups. This example accepts UTF-8 patches
up to 120,000 bytes and requires Linux or macOS for worktree ownership checks.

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
| `workflows` | `pr-review` | The `pr-review-basic` workflow on an existing pull request |
| `workflows` | `sdd-design` | The `sdd-design` workflow |
| `workflows` | `sdd-plan` | The `sdd-plan` workflow |
| `workflows` | `sdd-implement` | The `sdd-implement` workflow |
| `workflows` | `monitor` | Checks a run every 10 minutes (configurable). On a failure, it fixes the cause and resumes the run, unless the failure needs a human |

The plugin includes the Conductor MCP server, and the skills launch workflows
through it. The server resolves workflows from your Conductor registries rather
than from bundled copies, so a skill and its workflow can't drift apart. See
[`plugins/workflows/README.md`](plugins/workflows/README.md).
