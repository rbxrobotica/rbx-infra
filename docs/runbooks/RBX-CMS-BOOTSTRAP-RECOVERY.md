# CMS first deployment recovery

At 14:54 BRT on 30 November the CMS Job selected the published backend tag
`sha-8cbe98865f17247069a5e3b27bb53f5fcf29b176`. The matching
[CMS build](https://github.com/rbxrobotica/rbx-cms/actions/runs/32002282062)
published both images and promoted the tags. The Pod was waiting in
`ImagePullBackOff` on tiger, with `FailedToRetrieveImagePullSecret`.
The referenced pull Secret was absent in `rbx-cms`, and the Argo operation
was still open. The CMS and S3 source Secrets existed in `rbx-ia-br`.
The target ExternalSecrets, database Service and workloads had yet to
materialize. The old Job ran at an earlier sync wave than its dependencies.

## Recovery sequence

1. Obtain authority for the staged changes. Reconcile the manual-sync
   Application through the root owner. An existing operation survives a
   change to the auto-sync setting. Terminate that operation separately
   and confirm the old migration Job is absent or fully suspended, with no
   nonterminal migration Pod. The GitOps Job stays suspended.
2. Run the namespaced registry playbook in check mode with the approved
   kubeconfig. Its checks bind the cluster identity, CMS Application,
   Job suspension and Pod state. The apply path is a separate authorized
   operation. It supplies only `rbx-cms/ghcr-pull-secret` and keeps the
   password in memory.

   ```sh
   ansible-playbook -i localhost, bootstrap/ansible/rbx-cms-registry.yml \
     -e kubeconfig_path=/path/to/approved/kubeconfig --check
   ```

3. Verify registry read access and record the digests for both CMS image tags.
   Select only the dependency resources through wave -2 for the authorized
   staging sync. Verify the SecretStore and ExternalSecrets are Ready, the
   target Secrets have the expected keys and the CMS database credentials
   work through the PostgreSQL Service. Wait for that operation to finish
   before advancing.
4. Check the CMS migration ledger and rehearse a restore to an isolated
   PostgreSQL instance. Version 3 with `dirty=false` is the expected state
   for this image. Migration 003 backfills all drafts and alters four
   columns when it is pending. An unexpected version, a dirty ledger or an
   advisory lock blocks rollout until reviewed.
5. With separate approval, release the GitOps hook and run one full sync
   of the reviewed revision with Argo retries disabled. A suspended Sync
   hook keeps a full operation in Running before wave 0. The backend
   also invokes migrations at startup, so keep it out of the staging sync.
   Stop on a failed process, a deadline expiry or a change in the ledger.
   Preserve the logs and inspect the ledger and advisory locks before
   considering another attempt. The Job has no Kubernetes retries.

Use the Application and Job identities during review. Scope any approval
separately to the hold, namespaced Secret, commissioning checks and actual
migration. Follow the cluster preflight before any workload sync.
