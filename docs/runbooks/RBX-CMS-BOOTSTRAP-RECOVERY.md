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

3. Verify registry read scope for both immutable commit tags. Reconcile only
   the dependency resources in the earlier waves with a separate authorized
   operation, then confirm the two ExternalSecrets are Ready and the
   PostgreSQL endpoint works using a bounded read-only probe.
4. Before unsuspending the migration in Git, verify the actual CMS database
   state and recovery path. Migration 003 backfills `cms.drafts` and applies
   schema constraints. Size the maintenance window for that write. The
   twenty-minute Job deadline bounds a failed pull or startup. If it expires
   after the process starts, inspect the migration ledger and advisory lock
   before any retry.

Use the Application and Job identities during review. Scope any approval
separately to the hold, namespaced Secret, commissioning checks and actual
migration. Follow the cluster preflight before any workload sync.
