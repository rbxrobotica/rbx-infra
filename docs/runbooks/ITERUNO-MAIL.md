# Institutional email domain onboarding (iteruno.com)

The institutional mail service accepts inbound SMTP for configured domains and submits outbound mail through the configured transactional relay. Use the administrative interface for human-login mailboxes, and track domains, required aliases and DNS in the infrastructure inventory. The example below uses the same service settings as the existing active domains.

## Provisioning and custody

- Confirm the domain is absent before creating it. On December 18, 2026, `iteruno.com` and `zugbrief.com` were absent from the active mail service. The three active domains had identical limits: 400 aliases, 10 mailboxes, 3,072 MiB default mailbox quota, 10,240 MiB maximum mailbox quota and 10,240 MiB domain quota, global address list enabled, backup MX and relay-all/unknown-only disabled.
- Add `iteruno.com` with those parameters; create the human mailbox `info@iteruno.com` with the standard default quota and add `leandro@iteruno.com` as an exact alias delivering to `info@iteruno.com`. Preserve existing objects if present. The mailbox credential is stored in the encrypted operator vault at `rbx/mail/iteruno-info-password`.
- Generate the mail server's domain DKIM key using its default selector and use only the exported **public** TXT value in DNS. Preserve any distinct transactional relay DKIM selector. DKIM private signing material remains in the mail service backup and must be included in a tested recovery procedure.
- Confirm that the transactional relay has an authorized sender domain and publishes its exact DKIM and aligned Return-Path records if that relay requires them. The current outbound SMTP configuration uses Postmark. The MX authorization in SPF covers the mail server, while the relay include covers Postmark. Keep one SPF policy at the zone apex.
- DMARC begins at `p=none` with aggregate reports delivered to the established `dmarc@rbxsystems.ch` mailbox. The destination zone also needs the specific cross-domain reporting authorization (TXT at `iteruno.com._report._dmarc.rbxsystems.ch`).

## DNS and verification

Review the infrastructure diff and a DNS plan before an explicitly authorized production apply. Use the [DNS-state runbook](DNS-STATE.md) and existing encrypted state backend. On December 18, the public MX and DMARC already matched the intended values. The existing SPF covered only the relay, and the mail server DKIM and cross-domain DMARC authorization were absent. The relay DKIM resource has optional inputs and its existence must be verified independently.

```sh
dig @1.1.1.1 +short MX iteruno.com
dig @1.1.1.1 +short TXT iteruno.com
dig @1.1.1.1 +short TXT dkim._domainkey.iteruno.com
dig @1.1.1.1 +short TXT _dmarc.iteruno.com
dig @1.1.1.1 +short TXT iteruno.com._report._dmarc.rbxsystems.ch
```

Check the provider-specific public signing selector as well. Submit a uniquely identified test through authenticated SMTP submission from the mailbox to the designated test inbox. Read the recipient's received authentication results and folder disposition. Verify SPF pass, DKIM pass with the sender's domain aligned to the From address, and DMARC pass; reply to `info@iteruno.com` and send an independent test to the alias. Verify delivery in the mailbox using IMAP or webmail. Record only the sanitized authentication receipt and timestamps. Email authentication and inbox placement are distinct observations.

## Rollback and status

Rollback DNS by reverting the approved DNS commit and reviewing a plan for just its changes before applying. Retain the mailbox and its data during a DNS rollback. Disable the new alias or mailbox separately only if required by an approved rollback; export and verify data before deletion. Do not remove shared MX, relay credentials, existing signing keys or other domains.

**Qualification status:** initial inspection complete. Mail service provisioning, exact public DKIM reconciliation, production DNS change and external delivery tests are pending administrative access and the operator's DNS approval.
