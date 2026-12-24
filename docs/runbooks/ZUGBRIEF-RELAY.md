# Zugbrief SMTP isolation

## Why the destination alone is insufficient

The domain uses the same SMTP endpoint as the shared service. Mailcow selects the transport from the envelope sender. The deployed override selects a credential by destination. Those lookups are independent. Use the [Mailcow domain transport](https://docs.mailcow.email/manual-guides/Postfix/u_e-postfix-relayhost/) for the next hop, and [Postfix sender authentication](https://www.postfix.org/SOHO_README.html) for the credential.

The installed transport form can include submitted fields in the administration log. Keep both credential fields empty there. The [dedicated server token](https://postmarkapp.com/developer/user-guide/send-email-with-smtp) doubles as the SMTP username and password. Put it only in the approved password store and the separate Postfix SASL map. Ensure its server identity, live status and SMTP permission are correct before installation. This separation selects a sender credential within one Postmark account. It does not provide tenant isolation against a compromised account.

## Preparation

* The [inventory](../../bootstrap/ansible/group_vars/mail_servers.yml) declares the local domain. It does not provision the human mailbox. Confirm the local domain and exact address, access for both authorized users, the reviewed MX, single SPF, DMARC, verified return path and dedicated DKIM. Do not grant outbound access yet.
* As administrator, create a sender-dependent transport with destination `[smtp.postmarkapp.com]:587`, no credential fields and no recipient rule. Associate it with `zugbrief.com` only. Inspect the effective destination for the mailbox and two controls. Stop if a mailbox override, another transport or a different TLS policy takes precedence.
* The [role](../../bootstrap/ansible/roles/mailcow-host/tasks/zugbrief.yml) obtains the dedicated token from `pass` on the control host. Its [installer](../../bootstrap/ansible/roles/mailcow-host/files/zugbrief-sasl.sh) reads standard input and stages a root-only hash database under the mounted configuration directory. Hash denotes the lookup format. The database is sensitive and recoverable, so include it only in encrypted backups. Never dump the map or print a query result.
* An empty or missing dedicated entry must defer Zugbrief mail. The second pipeline returns a lookup error before the shared destination can be tried. Other senders retain the existing map. Do not add a wildcard or enable an alternate delivery path. Case, subdomain and lookalike checks matter.

## Verification and change control

Run `bash bootstrap/ansible/roles/mailcow-host/tests/zugbrief-offline.sh` from the checkout on a workstation with the pinned image already available. It uses an isolated disposable Postfix instance, synthetic credentials and a loopback TLS endpoint that always refuses delivery. Confirm both authentication paths, failure with an empty or missing dedicated database, and successful selection of the shared credential for controls.

Obtain separate authorization for a production window. Require a restorable backup, the current shared map fingerprint, an unchanged endpoint, a healthy queue and a reviewed diff. Stop if any shared credential, other sender route or unrelated configuration would change. Run the role in check mode first. Its normal relay handler can restart Postfix when the configuration changes. Do not run a general bootstrap or use that handler outside an approved window. During a scoped activation, install the protected map before the two sender lookup settings. Keep the effective configuration and persistent override consistent. Compare a second check with the expected state and recheck service health.

Confirm the dedicated credential with an in-memory equality check, TLS and SMTP AUTH. Confirm the shared map fingerprint did not change. Use approved owned addresses only for delivery tests. Check the dedicated activity stream, received authentication results, alignment, reply and the separate institutional control. Change only the Zugbrief form destination after incoming mail is proven. Never write message bodies, raw headers, credentials or personal recipients to Git.

## Rollback

Suspend only Zugbrief submission and account for any queued messages first. Removing the sender safeguard while the sender can submit could route it through the shared account. Keep the fail-closed lookup active during investigation. Restore the previous override only in an approved window with that sender held. Recheck the shared path. Preserve the mailbox, transport inventory, credentials and signing records for recovery. Never flush or delete the shared queue.
