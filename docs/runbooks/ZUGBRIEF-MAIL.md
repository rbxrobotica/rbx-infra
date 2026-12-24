# Zugbrief mail

## DNS and relay verification

Incoming mail for `zugbrief.com` uses the shared MX. Outbound mail must authenticate to the dedicated Zugbrief server at the relay. A verified domain permits signing but does not select a server. Keep the mailbox out of outbound use until the sender-specific authentication path and its failure behavior have been verified.

| Name relative to zugbrief.com | Type | Expected answer |
| --- | --- | --- |
| apex | MX | `10 mail.rbxsystems.ch.` |
| apex | TXT | one SPF policy, `v=spf1 include:spf.mtasv.net ~all` |
| _dmarc | TXT | monitoring policy with existing report destination |
| pm-bounces | CNAME | `pm.mtasv.net.` |
| 20261224020258pm._domainkey | TXT | SHA-256 of unquoted ASCII `26495ca69bdfd29174fa624a92768eee7168f54532e3b3c80c332373a4e6290c` |

Use the [encrypted DNS workflow](DNS-STATE.md). Keep the selector and the public TXT together. Omit both inputs to use the reviewed public record. Verify the diff, refresh all resources and inspect the locked, saved plan in a private directory. For initial publication require exactly one create at `powerdns_record.zugbrief_dkim[0]`, TTL 3600, matching name, type and key, no drift and no other changes. A mock or targeted plan never qualifies for publication. Obtain approval before merge and apply. Apply the exact reviewed plan, check convergence and compare both authorities with two public resolvers before requesting verification in the relay dashboard.

The first preview at 2026-12-24 02:08 UTC covered 176 resources with one creation, no drift and no deletions. The relay verified the existing return path. Both authorities and two recursive resolvers returned the MX, SPF, DMARC and CNAME above. External report authorization was absent at the report receiver. That record belongs to a different zone and requires a separate decision. Its absence can affect aggregate reports.

## Operational gates

1. Provision the domain as local delivery only, with the shared limits and no catch-all. Use the mail administration UI for the human mailbox `info@zugbrief.com` under [ADR 0005](../adr/ADR-0005-mail-provisioning-hybrid-iac-gui.md). Keep passwords, server tokens and private keys out of Git and logs. Provide authorized operators access via a protected channel. Never send secrets by mail.
2. Follow [Mailcow routing](https://docs.mailcow.email/manual-guides/Postfix/u_e-postfix-relayhost/) for the domain-specific transport. Confirm the actual credential lookup order in the running MTA. A shared destination alone cannot select the right credential. Use [Postmark authenticated submission](https://postmarkapp.com/developer/user-guide/send-email-with-smtp) with STARTTLS and the dedicated server credential. Keep authentication material out of management forms whose audit log can record the username. Check behavior with the sender mapping absent before enabling delivery.
3. Validate inbound delivery from a controlled external inbox. Confirm the new message in the correct mailbox before changing only the Zugbrief contact route. Test the public form using an owned address. Preserve all other recipients. Confirm individual access for both operators and test webmail separately from IMAP.
4. Use a single controlled outbound recipient. Confirm the dedicated server recorded delivery, then check SPF, aligned DKIM, DMARC, return path, folder and the reply in the original mailbox. Inspect headers for the shared host without copying them into Git. Retain trace headers. Verify the other business units did not change.
5. If any gate fails, hold outbound traffic, preserve the mailbox and restore only the previous contact destination if it was changed. Keep signing DNS available for queued mail. After approved retirement, set both relay inputs to empty strings in a reviewed change and verify the reverse plan removes only the dedicated TXT. Never remove MX or the return path as part of selector rollback.

## Moving the form notification

The public form and the human mailbox use different delivery paths. The contact API reads `SOURCE_ALERT_RECIPIENTS` from the [projected Secret](../../apps/prod/rbx-comms/externalsecret-contact.yml) at process startup. A new [pod template revision](../../apps/prod/rbx-comms/deploy.yml) loads the projected value. It contains no address and cannot select the recipient by itself.

1. Confirm an external message and its reply in the mailbox, test the dedicated relay and confirm access for the operators. Obtain authorization for the source change and the Comms rollout. Confirm a healthy application with both replicas ready, no competing deployment and sufficient capacity for a rolling replacement.
2. In a protected session, compare the source and its projection without logging their contents. Preserve a recoverable encrypted copy of the old route. Require one exact `zugbrief` entry with the expected previous destination. Stop on a missing or duplicate entry, unexpected recipients or drift. Change just its destination in the source using a resource version precondition. Preserve every other byte of the mapping and every unrelated key. Never write the projection by hand.
3. Wait for the controller to refresh, then verify the projected value against the intended source in memory. The refresh interval is 15 minutes. Ensure other environment inputs have not drifted. A replacement pod can pick up the new value as soon as the projection changes. Monitor both owned destinations throughout the transition.
4. Only then merge the reviewed revision change. Automatic reconciliation replaces the Comms pods. Verify two updated, available replicas, the same pinned image, a successful sync and no old replica. Submit one synthetic contact using an owned address. Verify exactly one matching notification in the destination inbox and none at the previous destination. Leave pending messages and visitor acknowledgments untouched.
5. For an approved rollback, compare the current route with the value installed in step 2, restore just the old destination and verify projection again. If pods could have loaded the changed value, roll them through a new reviewed revision. Reverting an annotation alone cannot restore a recipient. Never replay the outbox.
