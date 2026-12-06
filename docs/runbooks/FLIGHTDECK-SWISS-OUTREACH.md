# Swiss Outreach daily signals

The GitOps manifest declares `rbx-flightdeck-swiss-outreach` suspended. It uses
the FlightDeck image selected by the application overlay and has no database
or Kubernetes API credential. Its only write target is the Swiss Outreach
intake route on the cluster-local FlightDeck Service. The workstream's human
decision, approval and manual contact sequence applies to the signals in its
existing UI.

The collector uses the official public ETH AI Center calendar, the Meetup
calendar feeds for Cloud Native Computing Switzerland and Artificial
Intelligence Zug, and the OpenTelemetry Rust releases API. It records source
statuses and filters out past calendar entries and releases older than 14
days. A source failure preserves the last positive observations. Dates in
the Signals view are evidence for review. Confirm the current event status
in its source before taking action.

## Verify the staged manifests

Render `apps/prod/rbx-flightdeck` with `kubectl kustomize`. Confirm that
`rbx-flightdeck-swiss-outreach` is suspended, selects the same image revision as
the Deployment and mounts only its dedicated token. Verify that the web pod
gets the token hash and exact workstream ID as optional references. The
manifest ships no secret values.

## Activation prerequisites

1. Confirm that the selected FlightDeck image ships
   `scripts/swiss-outreach/collect.ts` and migration
   `008_swiss_outreach_signals.sql`.
2. Verify the exact workspace and ID of the `PERSONAL_CONFIDENTIAL` workstream
   with key `swiss-outreach`. After authorization, provision
   `swiss-outreach@system.flightdeck.invalid` in the actor registry and give it
   one `mission_access` grant for that workstream. Keep this service identity
   out of the OIDC allowlist and workspace membership.
3. Provision a dedicated Secret in namespace `rbx-flightdeck` named
   `rbx-flightdeck-swiss-outreach`. Its `token` is 32 random bytes encoded as
   unpadded base64url. Its `token-sha256` is lowercase hex SHA-256 of that
   encoded token. Its `workstream-id` is the confirmed UUID. Use the approved
   secret flow and keep values out of logs and shell history. Optional
   Deployment references take effect on a web pod rollout.
4. With the CronJob still suspended, run the collector with `--preview` in an
   authorized environment and check the source statuses. After authorization
   for a one-off write, run the staged Job and verify the receipt against the
   workstream's Signals view and audit record. Repeat the same batch to check
   deduplication. Verify that a failure to reach one source appears as
   `PARTIAL`, and that no new decisions, actions, or ledger movements exist.
5. Enable the schedule through a separately authorized GitOps change. Verify
   the first scheduled run under `Europe/Zurich` at 08:00.

Pause recurring execution by restoring `suspend: true` in GitOps. Revoke the
dedicated mission grant when the intake must reject further writes immediately.
Keep existing signal history available for human review.
