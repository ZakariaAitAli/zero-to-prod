# Supervised local operations lab

Response roles and procedures: [operations runbook](../runbooks/local-operations.md).

This lab is separate from retained security, recovery, observability, capacity,
availability and delivery projects. It uses `zero-to-prod-operations-lab`, subnet
10.213.24.0/24, loopback API 18085, notifications 18086, Prometheus 19094,
Alertmanager 19095, Grafana 13004 and Jaeger 16690. Authentication is disabled and
internal hops are plaintext, as in the controlled capacity/observability lab;
this is not a public deployment profile.

Prepare patched application images and verify their reports first:

```sh
tools/delivery-lab-local build
tools/delivery-image-gate zero-to-prod-delivery-api:green /absolute/new/api-scan
tools/delivery-image-gate zero-to-prod-delivery-worker:local /absolute/new/worker-scan
tools/operations-lab-local up
tools/operations-lab-experiments .local/reports/operations/new-run 1200
tools/operations-lab-report .local/reports/operations/new-run
```

Set `OPERATIONS_STATE` to an absolute dedicated private directory to relocate
state.

### Evidence contract of `tools/operations-lab-report`

Incomplete evidence is reported as `evidence_complete: false` with the reasons in
`evidence_errors`, and the command exits non-zero; `analysis.json` is still written.
Whether the measured SLO targets were met is a separate result (`run_slo_comparison`):
a run can have complete evidence and miss its targets.

- `database.json` must hold all four counters `jobs`, `succeeded`, `accepted` and
  `fresh` as non-negative integers (not strings, floats, booleans or null). A missing or
  invalid counter makes the evidence incomplete and the dependent ratios unknown; it is
  never read as zero. Counters that contradict each other (`fresh` above `succeeded`,
  `succeeded` above `jobs`, or `succeeded + accepted` above `jobs`) abort the report with
  `inconsistent job counters`.
- Resource evidence contract (owner-approved). The experiment samples every 10 s.
  Coverage is measured against the recorded experiment boundaries, `traffic_start_unix`
  and `traffic_stopped_unix` in `summary.json`, so a late first sample or an early last
  sample is missing coverage. Missing, non-numeric, non-finite or reversed boundaries make
  the evidence incomplete; there is no fallback to the sampled window. Sample timestamps
  must be strictly increasing: a duplicate or backwards timestamp makes the resource
  evidence invalid (it is not sorted and coverage is not computed). A pair of consecutive
  samples is usable when it is at most 30 s apart and both samples list containers;
  anything else is a gap, never zero usage, and only the part of an interval inside the
  boundaries counts. Evidence is incomplete when usable coverage of the experiment is below
  95% (exactly 95% passes) or when any single gap exceeds 30 s (exactly 30 s passes). The
  gaps from the start boundary to the first sample and from the last sample to the stop
  boundary are included. Constants are at the top of `tools/operations-lab-report`.

The application images come from the delivery build; the operations lab does not
silently compile another application. Record the exact IDs, source and scans.
The first start persists selected IDs in private `images.env`; subsequent
recovery commands reuse those pins even if build tags move. Selecting another
release requires a stopped lab and explicit review of its private pins. Secrets are
created in the private `~/.local/state/zero-to-prod/operations-lab` directory,
never in the repository. Builds, clients and earlier labs are outside the timed
resource sample. Stop preserves all volumes, private state and evidence.

The runner sends a nominal four business iterations per second sequentially;
request latency/outages reduce actual arrival rate. Each iteration creates,
requests processing and reads items. It tests API, PostgreSQL, broker and worker
stop/restart under traffic. For each fault it waits for delivered firing alerts,
restarts the affected service, proves a newly accepted job succeeds and waits
for a delivered resolution. These are known-fault scripted drills, not human
MTTA. CPU and memory snapshots are sampled every ten seconds for this project's
containers only. Readiness and create/process/result verification supplement
telemetry, whose scrape cannot see every failed user request.

Existing SLO burn-rate rules retain their original thresholds. `LocalDrill*`
rules use short windows solely to exercise the notification path in bounded
local runs. Prometheus sends to Alertmanager, which posts to an isolated local
receiver. Receipts persist in this project's `notifications` named volume; a
network-isolated setup container assigns it to the non-root receiver. This
avoids relying on host UID translation for private bind mounts. Existing host
notification files are retained but are not imported into the volume. It sends no email, chat, phone notification or third-party message.
A browser gets an active-alert page; `/events` retains raw notification history.
Neither a blank page nor absence of alerts proves the monitoring pipeline is
healthy. The receiver and monitoring share the host and are not independently
available during host loss.

A supervised human exercise should begin from the alert or user symptom without
revealing the injected component. Record the alert, operator acknowledgment,
diagnosis and chosen action, then verify actual business recovery and resolution.
Use a bounded automatic recovery deadline for an unattended drill; expiry is
not operator acknowledgment. Reopening and pasting the alert feed establishes
visibility, not independent diagnosis. This does not establish production on-call coverage.

Always stop with `tools/operations-lab-local stop` after a manually managed drill.
If a runner is killed or its cleanup fails, inspect this project's state and
stop it explicitly. Never prune unrelated projects or remove retained volumes.

The report exits unsuccessfully for incomplete incident/request/resource
evidence and records the reason when the inputs can be read. Missing resource
intervals are unknown rather than zero usage. It compares the observed run
ratios with the documented targets, exposes all response status counts, and
reports accepted-work freshness separately from completed-job freshness.
These short-window comparisons do not establish the 28-day SLO.

For an explicit usage-cost scenario, supply both `--cpu-core-hour-price` and
`--gib-hour-price` to the report, with optional `--currency`. The report records
those inputs alongside its modeled amount. Prices must be finite and
nonnegative; neither a current cloud price nor an actual bill is assumed.
Without prices the monetary estimate is unknown. Storage, network, reserved
capacity, other host workloads and responder time need separate accounting.
