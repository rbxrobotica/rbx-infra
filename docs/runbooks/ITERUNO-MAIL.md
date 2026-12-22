# Institutional mail onboarding for iteruno.com

Use this checklist to recover or provision a domain on the shared mail service. The MX handles incoming messages. Authenticated submission uses a separate outbound relay. Both can sign mail with different selectors. A correct MX or an accepted submission alone does not establish external delivery.

## Inventory and custody

| Item | Intended configuration |
| --- | --- |
| Domain | Active local delivery, global address list enabled, no backup MX, no relay-all or unknown-recipient relay, no added rate limit |
| Limits | 400 aliases, 10 mailboxes, 3,072 MiB default, 10,240 MiB maximum per mailbox and 10,240 MiB total |
| Human mailbox | `info@iteruno.com`, display name Iteruno, 3,072 MiB |
| Exact alias | `leandro@iteruno.com` delivers to `info@iteruno.com`. Accept mail from external senders. Keep it receive-only and hidden from the webmail sender list. |
| Reports | `dmarc@rbxsystems.ch`, existing active mailbox |

1. Inspect existing objects first. Create only missing objects. The requested reference domain `zugbrief.com` was absent on 2026-12-18. The three active domains all used the limits above. See [inventory](../../bootstrap/ansible/group_vars/mail_servers.yml) and [ownership rules](../adr/ADR-0005-mail-provisioning-hybrid-iac-gui.md). Inventory records intent. The current role does not reconcile these objects automatically.
2. Add the domain, then create the human mailbox in the administrative UI. Use the encrypted vault entry `rbx/mail/iteruno-info-password` directly in the password and confirmation fields. Do not include it in command arguments, transcripts or Git. Verify mailbox login over TLS before adding the exact alias. Verify the webmail login separately. Coordinate any required restart of the shared webmail service with its other users.
3. Reuse the domain signing key if it exists. Generate a signing key on the mail server only when absent. Keep the private key inside the protected service and its encrypted backups. Restore it during disaster recovery or rotate with a new selector and DNS overlap. Publish only the public TXT value.
4. Verify the sending domain with the outbound relay. The current relay is Postmark. Confirm the relay selector and public key against the versioned DNS records. Configure an aligned return path only with the relay's confirmed name and target. The apex SPF does not control a different envelope domain. Never replace the mail server selector with the relay selector.

## Refresh the webmail domain list

This is a separate maintenance window. It requires approval to interrupt shared webmail, calendars and contacts. It does not require a software upgrade or DNS publication. Do not restart the mail transport or change domain visibility.

On 2026-12-18 at 22:04 UTC the mail host reported four active source domains and three configured domains. Only Iteruno was absent. The HTTPS landing page returned 200 with a trusted certificate. The SOGo 5.12.5-3 container started on October 18. Its startup script builds the domain list from the mail database. A successful landing page alone cannot verify login.

1. From this checkout, run the [read-only check](../../scripts/check-iteruno-webmail.py) through an approved SSH route to the mail host. The check keeps the generated configuration on that host. It contains credentials. Do not print or commit it.

   ```sh
   ssh "$MAIL_HOST" python3 -I -B - before < scripts/check-iteruno-webmail.py
   ```

2. Require exit 0. Record the inventory fingerprint, container ID, image ID and start time. Check recent service errors, in-flight sessions, shared service owners and recovery access. Verify a recoverable encrypted backup of the current configuration and database. Hold if there is another change, an active incident, missing recovery evidence or a changed baseline. A second run with `before --inventory "$FINGERPRINT"` must still pass immediately before the window.
3. Only with operator approval, from `/opt/mailcow-dockerized`, use [the documented single-service restart](https://docs.mailcow.email/manual-guides/SOGo/u_e-sogo/) with `docker compose restart sogo-mailcow`. Do not pull, recreate or update the stack. The same container and image should return with a new start time.
4. Allow up to two minutes, checking every 15 seconds. Use the saved fingerprint. Require exit 0, the same source inventory, the exact domain set, user sources and HTTPS 200.

   ```sh
   ssh "$MAIL_HOST" python3 -I -B - after --inventory "$FINGERPRINT" < scripts/check-iteruno-webmail.py
   ```

5. Confirm a real webmail login and inbox read for the new mailbox and an existing control mailbox. Verify SMTP and IMAP separately. Observe errors for ten minutes. A missing domain, new 5xx errors or failed control login stops acceptance.

If the service fails, stop attempts and check database readiness, startup logs and the existing mounts without collecting secrets. Preserve the old configuration backup. Restarting again regenerates the list from the same source and cannot roll it back. Obtain explicit recovery approval before restoring a proven configuration or making a corrective change. Never downgrade the domain database, delete the mailbox or change MX to recover webmail.

## DNS review and release

The desired [domain records](../../infra/terraform/dns/spaceship_domains.tf) and [report authorization](../../infra/terraform/dns/rbxsystems_ch.tf) keep the existing MX and monitoring-only DMARC policy. The receiving zone authorizes reports from this domain only. Keep a single SPF policy at the apex and preserve unrelated TXT records.

| Name | Type | Expected answer |
| --- | --- | --- |
| `iteruno.com` | MX | `10 mail.rbxsystems.ch.` |
| `iteruno.com` | TXT | `v=spf1 mx include:spf.mtasv.net ~all` |
| `dkim._domainkey.iteruno.com` | TXT | One RSA 2048 public key, split into DNS strings of 255 and 165 bytes |
| `20261222202135pm._domainkey.iteruno.com` | TXT | Postmark public DKIM, one 224-byte string |
| `pm-bounces.iteruno.com` | CNAME | `pm.mtasv.net.` |
| `_dmarc.iteruno.com` | TXT | `v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1` |
| `iteruno.com._report._dmarc.rbxsystems.ch` | TXT | `v=DMARC1` |

### Outbound relay

The relay must accept the sender before an external test can succeed. Confirm the account and sending domain in [Postmark's domain settings](https://postmarkapp.com/support/article/how-do-i-verify-a-domain). An SMTP 250 from the relay and a local Sent copy can precede an asynchronous rejection. Check the relay's delivery events and SMTP API errors for the exact recipient and time.

The account listed only `rbxsystems.ch` before adding `iteruno.com` on 2026-12-22. The new domain showed both records as **inactive**. DNS ownership verification is pending. Its public values are now the versioned defaults. A clean checkout proposes both DKIM selectors and the [custom return path](https://www.postmarkapp.com/support/article/910-how-do-i-add-a-custom-return-path) without private variable files. Check the following before rollout.

* Leave the three Iteruno relay inputs unset on both workstations. Explicit empty strings are different from omitted values. Check environment and local overrides privately. Stop if a planned record or public key differs from the dashboard.
* Keep the existing MX and one apex SPF. Confirm that no record of any type occupies the new CNAME owner. Verify the TXT and CNAME externally before checking **Sender Signatures → iteruno.com → DNS Settings**. Require both statuses to be verified. Check that the existing sending domain retains its own verified status. Never send a verification link to a third party.
* Change the selector and key together. The label `dkim` is reserved for the mail server. A rotation requires a reviewed overlap record for the old selector while messages are in flight. The override variables alone do not create this overlap.
* For an approved retirement after the relay stops signing and processing queued bounces, set both `dkim_iteruno_com_selector` and `dkim_iteruno_com` to empty strings and `enable_iteruno_postmark_return_path` to false together. Review the resulting deletions first. Keep the server selector, alias, MX and mailbox intact.

Run the [mock plan tests](../../infra/terraform/dns/tests/iteruno_mail.tftest.hcl) from a clean DNS directory with the locked provider installed, no credentials, no live state or variable files, and a disposable passphrase. All runs use the mock provider and target only the relevant records because the mock does not support unrelated imports.

```sh
TF_VAR_dns_state_passphrase="$(openssl rand -hex 32)" \
  tofu test -filter=tests/iteruno_mail.tftest.hcl
```

### Production change control

Use the [encrypted DNS state workflow](DNS-STATE.md). Review the diff before merge and obtain explicit approval before changing production DNS. Generate a fresh plan in a private directory with locking enabled. Stop for any unrelated change or mismatched live answer.

On 2026-12-22 at 20:25 UTC a read of the primary confirmed a single active apex TXT, the original relay-only SPF at TTL 3600, with no comments or disabled entries. The new DKIM names, bounce CNAME owner and report authorization name had no records, including disabled entries. Recheck immediately before publication.

The first scoped preview on 2026-12-18 with provider 1.5.0 proposed **a delete followed by create** for the existing apex TXT set. Reject any plan containing this replacement. A failure between operations could remove SPF. For a change without a deliberate gap, coordinate a single DNS writer, re-read the entire apex TXT set including disabled records and comments, and require the exact reviewed baseline. After approval, use one [authoritative RRset replacement](https://doc.powerdns.com/authoritative/http-api/zone.html) preserving all other values and TTL. Verify the primary immediately. Run a new locked plan with refresh against the reviewed configuration. After the SPF update expect exactly four additions covering the two DKIM TXT sets, the return-path CNAME and the external report authorization TXT. Require zero deletions or replacements, unchanged MX and DMARC, and matching key fingerprints. Review and apply the new plan only within the approved scope. Confirm convergence with a fresh plan. Keep raw plans and state outside Git.

## Acceptance and rollback

Query each authority and both public recursive resolvers. Allow for cached answers, including negative responses. Compare the concatenated TXT bytes without surrounding quotes, inserted spaces or a trailing newline. The mail service and the rendered plan matched SHA-256 `390d07175f4c2e6a921cc89360f8deda46cbd6cd0a6b594b8089d224d1925f22` on 2026-12-18. Recompute after any planned key rotation.

```sh
for server in ns1.rbxsystems.ch ns2.rbxsystems.ch 1.1.1.1 8.8.8.8; do
  echo "$server"
  dig @"$server" +short MX iteruno.com
  dig @"$server" +short TXT iteruno.com
  dig @"$server" +short TXT _dmarc.iteruno.com
  dig @"$server" +short TXT iteruno.com._report._dmarc.rbxsystems.ch
  dig @"$server" +short CNAME pm-bounces.iteruno.com
  for selector in dkim 20261222202135pm; do
    dig @"$server" +short TXT "$selector._domainkey.iteruno.com" | python3 -c '
import hashlib, shlex, sys
expected = {
    "dkim": "390d07175f4c2e6a921cc89360f8deda46cbd6cd0a6b594b8089d224d1925f22",
    "20261222202135pm": "9421216640f6b14ecbc7a2493215e0d81d29d302c93c4b3f1bbf9635e4426822",
}
rows = sys.stdin.read().splitlines()
if len(rows) != 1:
    sys.exit("Expected a single DKIM answer for " + sys.argv[1])
actual = hashlib.sha256("".join(shlex.split(rows[0])).encode("ascii")).hexdigest()
if actual != expected[sys.argv[1]]:
    sys.exit("Unexpected DKIM answer for " + sys.argv[1])
print(sys.argv[1], actual)' "$selector" || exit 1
  done
done
```

The relay TXT must match SHA-256 `9421216640f6b14ecbc7a2493215e0d81d29d302c93c4b3f1bbf9635e4426822` over the exact unquoted ASCII string without a newline. Require one CNAME to `pm.mtasv.net.`. Submit one uniquely titled message over authenticated SMTP to the designated external test inbox. Confirm the recipient's own Authentication-Results show SPF, DKIM and DMARC passing. Record the envelope domain, aligned signing domain, selector, UTC time and folder. Reply to the mailbox and test the alias independently. Confirm delivery via IMAP or webmail. Save sanitized results only. One inbox delivery does not guarantee future placement.

If validation fails, hold outbound use. Check relay authorization, signature alignment, queues and the two authoritative answers. For rollback, review a reverse diff and obtain approval. Restore the prior SPF `v=spf1 include:spf.mtasv.net ~all` with the same single-update procedure. Preserve other TXT values, the MX, DMARC policy, existing relay selectors and mailbox data. Keep the public signing key available for in-flight mail until signing has stopped and queued deliveries have cleared. Remove only new records that are no longer needed. Disable the alias or mailbox separately if approved. Export and verify the data before any deletion.

## Observations on 2026-12-18

The service confirmed the active domain, default selector `dkim`, active 3,072 MiB mailbox and an exact alias with no send-as grant. Both authorities and both public resolvers returned the expected MX and DMARC, relay-only SPF, and NXDOMAIN for the mail server's DKIM and report authorization.

| UTC | Probe | Result |
| --- | --- | --- |
| 18:18:24 | Authenticated submission on 587 and read-only IMAP on 993 | TLS 1.3 with certificate validation, SMTP AUTH 235, IMAP login and INBOX examination OK |
| 18:19:55–18:19:56 | One internal message from the mailbox to the alias | Delivered to INBOX. The server logged local delivery with DSN 2.0.0. The message's DKIM signature verified offline with the exact public TXT in this change. |
| 18:20:23 | Unauthenticated SMTP from the operator workstation to the public MX on port 25 | The connection negotiated TLS 1.3. The inbound reputation filter rejected this client via Spamhaus ZEN with 550 5.7.1 at RCPT for both addresses. No message data was sent. This tests the source IP policy and cannot establish delivery from an external mail provider. |
| 21:52:53 | Two authorities and two public resolvers | All four agreed on MX, DMARC, the original relay-only SPF and the absence of the server selector, report authorization and proposed return-path CNAME. |
| 21:55:23–21:55:29 | Gmail to the institutional mailbox | A single inbound message arrived in INBOX over TLS 1.3. The receiving service reported SPF, DKIM and DMARC pass for Gmail. This verifies inbound delivery only. |

The internal message did not traverse the outbound relay or use a public DKIM lookup. The incoming Gmail results authenticate Gmail. Relay domain authorization, production DNS changes, webmail login and delivery from Iteruno to Gmail remain unverified. Keep reputation controls in place during testing.

## Observations on 2026-12-22

The account dashboard opened after an incognito login. The relay accepted the domain registration. Verification of the new selector and return path requires DNS publication. At 20:23 UTC, both authorities, Cloudflare and Google returned the existing MX, relay-only SPF and monitoring DMARC policy. All four returned NXDOMAIN for the four proposed additions. No production DNS change, webmail restart or outbound test was performed in this check.

At 20:26 UTC, a full locked preview with the current main DNS configuration and this change showed four new records plus replacement of the apex SPF (five creates, one delete). No unrelated changes or drift appeared. The public key fingerprints matched both intended selectors. This preview fails the no-deletion requirement. Do not apply it.
