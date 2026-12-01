# RBX DNS OpenTofu state

The DNS root is `infra/terraform/dns` in `rbxrobotica/rbx-infra`. Its default workspace uses database `rbx_tofu_dns` and schema `rbx_dns` on `jaguar`. The native PostgreSQL backend takes an advisory lock for operations that write state. OpenTofu encrypts both state and saved plans with AES-GCM before storage. The PowerDNS database is separate and uses no credentials from this runbook.

## Workstation setup

1. Install OpenTofu from an official release and verify its checksum. Both RBX workstations were qualified with 1.12.6. Keep both on the same tested release.
2. Verify strict SSH host-key checking for `jaguar` and the PowerDNS primary. The wrapper uses `root@161.97.147.76` for `jaguar` and `pantera` for PowerDNS. Set `RBX_DNS_STATE_SSH_HOST` or `RBX_DNS_POWERDNS_SSH_HOST` if the local SSH host aliases differ. Each workstation connects to both hosts directly.
3. Provision `pg-user`, `pg-password`, and `state-passphrase` in the GPG-encrypted, non-Git `pass` store under `~/.local/share/rbx-dns-state/pass`. Use the workstation's own PostgreSQL login and the shared state encryption passphrase. The existing `rbx/dns/pdns-api-key` stays in the normal password store. Store an independently recoverable copy of the encryption passphrase in approved encrypted custody.
4. On rbx-local, run `scripts/rbx-dns-key-unlock` if the dedicated DNS SSH agent key has expired. The helper checks the expected public fingerprint before loading the key for up to one hour. ThinkCentre can use its existing `pantera` SSH identity.

## Daily operation

From the repository root on an up-to-date checkout:

```sh
scripts/dns-tofu.sh init -input=false -lockfile=readonly
scripts/dns-tofu.sh plan -input=false -lock-timeout=30s
```

The wrapper opens private loopback SSH forwards, requires PostgreSQL TLS and uses the workstation's own credentials. State reads and backend initialization only require access to `jaguar`. Use the same wrapper and a reviewed, saved plan for an authorized apply. Keep locking enabled. If a lock is held, identify and coordinate with its owner. PostgreSQL releases its advisory lock when the database session ends.

## Bootstrap and migration

1. On `jaguar`, run `scripts/dns-tofu-backend.sql` as a PostgreSQL administrator. Set separate SCRAM passwords from an authenticated administrator session and provision the workstation stores. The operational roles can read and update state rows and use the ID sequence. They cannot drop the schema, delete state rows, or alter other roles.
2. Coordinate a freeze on the legacy local backend. Confirm its state lineage and current serial without printing the payload. Encrypt its backup at the source with an approved GPG recipient, copy the ciphertext off the source host, and verify a test decryption matches the source checksum. Use a private work area for state, plans and logs. Review any alternate local copies separately.
3. Reconcile a working copy using the pre-migration root with a local backend. Import the already-published `powerdns_record.kulinaryos_uat_a["test.erp"]` using the import ID in the DNS module. Persist an audited refresh-only plan to update the production ERP mapping. Include the declared `powerdns_record.live_kulinaryos_com_a` at its existing state address and confirm the full plan shows no provider changes before publishing state.
4. Confirm the new database state table is empty and the frozen state checksum is unchanged. From a clean checkout with the remote configuration run `scripts/dns-tofu.sh init -reconfigure -input=false -lockfile=readonly`. Publish the reconciled file once with `scripts/dns-tofu.sh state push /private/path/to/reconciled.tfstate`. Leave the normal lineage, serial and locking checks enabled.
5. Verify encrypted storage and compare the decrypted lineage and resource mappings from both machines. OpenTofu 1.12.6 starts a new lineage when pushing into an empty PostgreSQL backend. Compare resources and outputs with the reconciled source and record both lineage histories. Verify a competing OpenTofu plan fails to acquire the lock and succeeds after normal release. Run a full plan from both machines and confirm the public DNS answers, including `live.kulinaryos.com`. Archive the frozen local state outside the old working root once these checks pass.

## Recovery

Retain encrypted snapshots outside `jaguar`. For a point-in-time backup, pipe `scripts/dns-tofu.sh state pull` to GPG for an approved recipient and record the snapshot timestamp and checksum. Test decryption and inspect lineage, serial and resource inventory in a private workspace. Restore first into an isolated backend and review a plan before using a recovery snapshot for production. Keep PostgreSQL credentials, encryption material, state files, plans and raw logs outside Git.

- [OpenTofu PostgreSQL backend](https://opentofu.org/docs/language/settings/backends/pg/)
- [OpenTofu state and plan encryption](https://opentofu.org/docs/language/state/encryption/)
