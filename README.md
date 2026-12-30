# Apps Sentinel

![Apps Sentinel: Monitor, Detect, Propose, Resolve](assets/app-sentinel-icon.png)

A lightweight Python agent that checks application health
and proposes fixes for owner approval.



## Try the offline demo

Python 3.12 is tested in CI. No pip installation or credentials are needed.

```sh
python demo.py
python -m unittest discover -s tests -v
python scan.py validate --config config.example.json
```

The demo exercises the scanner with three synthetic workflow scenarios:
healthy, failed and unavailable. It makes no network requests.

Run `python provider_preview.py` to replay synthetic provider and app outcomes.
It shows the digest feature, SMTP acceptance, provider access and dated policy
notices separately. The preview uses local fixtures and creates no repair drafts.
Its receipt history and one-hour notice cache last for one replay.

## Save a scan checkpoint

`python scan.py plan --state-issue 7 --preview-episodes` previews failure episodes.
In a deliberately configured private controller, `python scan.py checkpoint
--state-issue 7` persists the observed checkpoint to the owner-controlled state
issue using `STATE_TOKEN`. Use a single POSIX host for state writes. The local
lock prevents overlapping checkpoint runs for the same issue on that host.
The normal scan and plan commands remain read-only.

## Draft a fix for owner review

A scan makes zero model calls. To draft from a current repair candidate,
use your active config, private state issue number, and trusted draft request.
The request supplies the incident ID, pinned base SHA, reviewed paths, and
test-only approval scope.

```sh
python draft.py --state-issue 7 --request request.json --answer candidate.json
python draft.py --state-issue 7 --request request.json --openrouter public-context.json
```

The OpenRouter option sends your reviewed synthetic symptom and selected public
code lines to the free router. Use a public monitored source repository and its
current public branch head. OpenRouter can select a different free model for
each attempt. Review all excerpts before opting in.

```json
{
  "symptom": "The synthetic fixture emits the old value",
  "excerpts": [{"path": "app.py", "start": 1, "end": 1}]
}
```

Supply `READ_TOKEN` and, for the hosted option, `OPENROUTER_API_KEY` through
your local environment. Use a dedicated unfunded OpenRouter account with paid
routing and auto top-ups disabled. Keep keys, private issue details, logs, and
customer data out of the context file. Use the manual answer file for private
incidents. Check [OpenRouter's published limits](https://openrouter.ai/docs/api_reference/limits)
before enabling the hosted option.

One invocation sends at most one completion request on `openrouter/free`.
An unavailable route, billing block, rate limit, or invalid edit ends the
attempt. A successful draft prints the review proposal as JSON. For the hosted
option, the reported model ID appears on stderr when available. Review the
rendered diff and approval scope before using the proposal.

## Current scope

Implemented: configuration validation, owner identity checks, read-only
GitHub access, workflow freshness checks, repository JSON checks and
a preview scan command.

A passing workflow does not prove the application works correctly.
JSON checks verify configured fields and output freshness; they do not
validate field types, value ranges or the deployed application's behavior.
Scheduling, proposal emails and repair execution are not implemented yet.

## Check application output

Add this check to an application's `checks` list, replacing the example
repository, file path and fields with those used by your application:

```json
{
  "id": "output",
  "kind": "repo_json",
  "repo": "example-owner/example-app",
  "path": "docs/now.json",
  "required_fields": ["temperature"],
  "timestamp_field": "measured_at",
  "max_age_hours": 2
}
```

The file is read from the repository's default branch.
Required fields must exist and must not be null. Nested fields use dots,
such as `weather.temperature`. The timestamp must include a timezone.
Stale output or missing values fail; unavailable evidence is unknown.

## Exercise a repair and recovery offline

Run `python3 repair_demo.py` from the repository root. The fixture
check opens a failure episode, builds a patch from a pinned source
blob, and captures an email containing the exact diff and a private
fixture issue link. A second scan keeps the episode. A repeated
proposal and delivery reuse their receipts. The demo reads owner
feedback, replaces the proposal, accepts approval of the replacement,
reruns its pinned check, and confirms that the original failure
clears after a simulated release.

The fixture uses data-only validation. It does not execute proposed
Python, call a model, contact GitHub, or send mail. The fixture
validation profile only covers the synthetic JSON target.

With a version 4 state issue, register and reconcile reviews through
`review_cycle.py`. Checkpointing, review, delivery and execution
receipts share a local writer lock. Run a single writer host per
private state issue. Delivery of a current episode requires exact
validation, and a started delivery without a receipt is treated as
uncertain. Before running a live pilot, configure a private control
issue and verified mail destination, and supply isolated validation
for the Weather App producer patch.

## Weather pilot

`config.weather.example.json` shows the opt-in check for the published
`docs/now.json` weather output. Use your own private control repository name.
The check distinguishes fresh station readings from a forecast fallback and
checks the observation time independently of publication time. Pilot drafts
may edit `pipeline/fetch_obs.py`. The recovery probe reads the same public
JSON contract from the deployed site.

Run `python3 -B weather_monitor.py` to check the deployed JSON from
the public site. It emits only the app ID, status and a fixed reason.
Exit codes are 0 for fresh station readings, 1 for an observed failure
or fallback, and 2 when the response cannot establish the state. A
failure here concerns station readings. Forecasts can still be usable.

The private control workflow requests an hourly check at minute 27 UTC.
GitHub may delay or drop runs. The job summary records station health.
The private Weather alert thread receives a comment when a problem
starts, changes category or clears. An unknown result cannot confirm
recovery. Workflow success means the check and reporting completed.
The public workflow remains available for manual and push diagnostics.
The private workflow uses a pinned Sentinel revision. Review and update
that pin when changing the probe. Repair approvals stay separate.


On December 13, 2026, the pilot detected stale station readings while
forecasts remained usable. The monitor’s first live run recorded the
failure. Weather App merged a Verified change that moves publisher starts
to minutes 7, 22, 37, and 52. A [manual publisher run](https://github.com/uros-simcic/weather-app/actions/runs/49141182770)
restored fresh station readings. The live page displayed the 18:20
station observation, published at 18:33 Ljubljana time on December 13.
This verifies recovery after the manual run. Scheduled publishing on
the new cadence remains unverified.

[First live monitor run](https://github.com/uros-simcic/apps-sentinel/actions/runs/49115073806) ·
[Verified publisher change](https://github.com/uros-simcic/weather-app/commit/1456a08cdaeb5c4071ae1d2a69a22403e5bbc07e)

## Planned security checks

Each scheduled scan will read open Dependabot alerts for monitored repositories.
For changed public packages with a known version, Sentinel can cross-check OSV.
Python Security Response Team advisories cover the deployed interpreter.
A matching entry in CISA's Known Exploited Vulnerabilities catalog raises priority.

For each match, record the advisory, component, observed version, evidence
location, prerequisites, existing controls and available fix. Distinguish an
affected version from confirmed application impact. Record missing evidence
or unavailable feeds explicitly. Group advisory aliases into one finding.

Review changes to credentials, approval handling, private data destinations
and CI permissions when the proposed patch touches them. Check the exact
third-party action revision and its permissions when it changes. Verify a fix
with a focused regression check and the app's normal tests.

Notify the owner privately when a finding becomes actionable or materially
changes. Keep private dependency names, source and logs out of public lookups.
