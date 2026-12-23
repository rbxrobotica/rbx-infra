# Economicus mailbox source

The mail worker uses the existing Iteruno mailbox. The infrastructure operator
owns the one-time source copy. [Infra #479](https://github.com/rbxrobotica/rbx-infra/pull/479)
owns the reader grant, ExternalSecret, worker and alerts. The application team
owns [Economicus #53](https://github.com/rbxrobotica/economicus/pull/53), its
migration and its image. Coordinate one writer for each step.

| Location | Purpose |
| --- | --- |
| `pass` entry `rbx/mail/iteruno-info-password` | Existing credential, first line only |
| `rbx-ia-br/economicus-email-secrets` | Operator-created Opaque source, one key `iteruno-info-password` |
| `economicus/economicus-email-secrets` | ESO-managed target, same key |
| `/run/secrets/email/iteruno-info-password` | Read-only file in the mail worker |

The general `economicus-secrets` is consumed wholesale by the web application
and the migration Job. Keep the password out of it. A Kubernetes Secret is a
sensitive copy. Limit namespace access, including pod creation and exec, and
protect database snapshots. Base64 provides no confidentiality.

## Prepare without activating

1. Keep the consumer PR on hold throughout staging. Both Argo applications
   track main automatically. A merge of that PR may start real IMAP and SMTP
   activity as soon as its dependencies reconcile. Sync waves do not order
   different Argo applications.
2. Verify the mailbox is still in service with its existing credential. Review
   the cluster identity against a trusted inventory or another verified admin
   route. Use a private, trusted kubeconfig. Set `EXPECTED_UID` to that
   cluster's kube-system namespace UID and `RBX_CONTEXT` to its context.
   Do not derive the identity check solely from the connection under test.
3. Run the read-only command below from the repository root. It checks the
   control plane, namespace status, store, current app mirror, pre-rollout
   reader role and absence of the new source, mirror and worker. It does
   not call pass. With an existing SSH tunnel to the Kubernetes API, append
   `--tunnel-port "$LOCAL_PORT"`. TLS verification stays enabled.

```bash
set +x
ulimit -c 0
python3 -I -B scripts/stage-economicus-email-source.py \
  --kubeconfig "$HOME/.kube/config-rbx" --context "$RBX_CONTEXT" \
  --cluster-uid "$EXPECTED_UID"
```

4. Only with explicit operator approval to create the source, repeat that
   command with `--create-source`. Use a trusted workstation with core dumps
   disabled, protected swap and a metadata-only audit policy for Secrets.
   The helper reads the first line through a pipe, rechecks the gates and
   submits a single create request over stdin. The API rejects a concurrent
   create with the same name. There is no cross-resource transaction, so
   keep other operators and rollouts paused for this step. Do not run the
   manual shell pipeline in parallel.
5. Verify the name, type and single key name only. Never print or log values.
   Use the same checked context and route. If creation times out or returns
   an ambiguous result, stop and inspect metadata. Never overwrite, retry
   blindly or run the full bootstrap role.

## Connect and verify separately

- Confirm the approved application image containing `mail-worker` and the
  email schema have reached production before authorizing the consumer PR.
  Review the import window, outbound queue, and first-contact sender routing
  with the application operator. Keep exactly one owner of each send path.
- Run the tests below against the combined Git tree. Set
  `EXPECT_MAIL_WORKER=1` for the second command when validating the consumer
  release. The standalone staging branch also checks the pre-worker state.
- After approved activation verify the reader's named `get` grant, the
  target ExternalSecret's Ready condition and worker readiness. Check
  sync age, authentication errors, outbox age and alert delivery. A healthy
  HTTP endpoint alone does not prove a working mailbox.
- Use only an explicitly approved test recipient for an end-to-end check,
  with one outbound item, one Sent copy and one reply. Keep message content
  and credential values out of receipts.

```bash
python3 -B -m unittest discover -s scripts/tests -p 'test_stage_economicus_email_source.py' -v
python3 -B -m unittest discover -s scripts/tests -p 'test_economicus_mail_manifests.py' -v
```

## Stop or rotate

Before connection, leave the source unconsumed and the rollout on hold.
If removal is necessary, verify no consumers and obtain explicit approval
for that exact source. After connection, use an approved GitOps change to
stop the worker, confirm it has exited and reconcile any uncertain sends
against Sent before resuming. Preserve the mailbox, queue and recovery entry.
Argo pruning is disabled for Economicus, so reverting files alone may leave
the worker running. For retirement, separately review cleanup of the worker,
mirror, reader grant and source in that order. For rotation coordinate the
mailbox, pass and source update, then verify ESO refresh, mount propagation
and authentication. The create-only helper refuses existing credentials.
