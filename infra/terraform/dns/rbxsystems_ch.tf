# Zone: rbxsystems.ch
# Primary nameserver: pantera (149.102.139.33) — ns1.rbxsystems.ch
# Secondary: eagle (167.86.92.97) — ns2.rbxsystems.ch

resource "powerdns_zone" "rbxsystems_ch" {
  name         = "rbxsystems.ch."
  kind         = "Master"
  account      = ""
  soa_edit_api = "DEFAULT"

  # nameservers must match what PowerDNS has in state (set at zone creation).
  # Actual NS records with TTL control are managed via powerdns_record below.
  # Changing this attribute forces zone replacement — do not remove or reorder.
  nameservers = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

# --- NS + Glue ---

resource "powerdns_record" "rbxsystems_ch_ns" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "rbxsystems.ch."
  type    = "NS"
  ttl     = 86400
  records = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

resource "powerdns_record" "ns1_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "ns1.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = ["149.102.139.33"]
}

resource "powerdns_record" "ns1_aaaa" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "ns1.rbxsystems.ch."
  type    = "AAAA"
  ttl     = 3600
  records = ["2a02:c207:2256:6730::1"]
}

resource "powerdns_record" "ns2_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "ns2.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = ["167.86.92.97"]
}

resource "powerdns_record" "ns2_aaaa" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "ns2.rbxsystems.ch."
  type    = "AAAA"
  ttl     = 3600
  records = ["2a02:c207:2252:7581::1"]
}

# --- Web ---

resource "powerdns_record" "rbxsystems_ch_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

resource "powerdns_record" "www_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "www.rbxsystems.ch."
  type    = "CNAME"
  ttl     = 3600
  records = ["rbxsystems.ch."]
}

# --- Email: root domain (rbxsystems.ch) ---

resource "powerdns_record" "rbxsystems_ch_mx" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "rbxsystems.ch."
  type    = "MX"
  ttl     = 3600
  # MX points to the Mailcow server (lince, 5.182.33.93) so inbound @rbxsystems.ch
  # lands in the mailboxes (readable via SOGo). Outbound still relays via Postmark.
  # See docs/runbooks/DNS-TROUBLESHOOTING.md and PLAN-dns-email-architecture.md.
  records = ["10 mail.rbxsystems.ch."]
}

resource "powerdns_record" "rbxsystems_ch_spf" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=spf1 include:spf.mtasv.net ~all\""]
}

resource "powerdns_record" "rbxsystems_ch_dmarc" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "_dmarc.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\""]
}

# DKIM — created only after Postmark provides the value
resource "powerdns_record" "rbxsystems_ch_dkim" {
  count = var.dkim_rbxsystems_ch != "" ? 1 : 0

  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "pm._domainkey.rbxsystems.ch."
  type    = "CNAME"
  ttl     = 3600
  records = [var.dkim_rbxsystems_ch]
}

# --- Email: transactional subdomain (tx.rbxsystems.ch) ---
# Sender-only. MX handles Postmark bounce processing. No A record.

resource "powerdns_record" "tx_rbxsystems_ch_mx" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "tx.rbxsystems.ch."
  type    = "MX"
  ttl     = 3600
  records = ["10 inbound.postmarkapp.com."]
}

resource "powerdns_record" "tx_rbxsystems_ch_spf" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "tx.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=spf1 include:spf.mtasv.net ~all\""]
}

resource "powerdns_record" "tx_rbxsystems_ch_dmarc" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "_dmarc.tx.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\""]
}

resource "powerdns_record" "tx_rbxsystems_ch_dkim" {
  count = var.dkim_tx_rbxsystems_ch != "" ? 1 : 0

  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "pm._domainkey.tx.rbxsystems.ch."
  type    = "CNAME"
  ttl     = 3600
  records = [var.dkim_tx_rbxsystems_ch]
}

# --- DMARC cross-domain authorization ---
# Allows strategos.gr to send DMARC aggregate reports to dmarc@rbxsystems.ch.
# Required by RFC 7489 §7.1 when report destination is a different domain.

resource "powerdns_record" "dmarc_crossdomain_strategos" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "strategos.gr._report._dmarc.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1\""]
}

# Same authorization for merovelis.com.
resource "powerdns_record" "dmarc_crossdomain_merovelis" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "merovelis.com._report._dmarc.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1\""]
}

# Authorize aggregate reports from iteruno.com to the existing report mailbox.
resource "powerdns_record" "dmarc_crossdomain_iteruno" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "iteruno.com._report._dmarc.rbxsystems.ch."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1\""]
}

# --- Internal tooling ---

resource "powerdns_record" "grafana_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "grafana.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Robson Frontend v2 (en locale via host detection)
resource "powerdns_record" "robson_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "robson.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Strategos UI legacy alias during migration.
# Canonical authenticated Strategos entrypoint: app.merovelis.com/strategos
resource "powerdns_record" "app_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "app.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

resource "powerdns_record" "strategos_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "strategos.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Flight Deck (weekly mission planning; apps/prod/rbx-flightdeck)
resource "powerdns_record" "flightdeck_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "flightdeck.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Kairos operator for the RBX Market Graph bounded context.
resource "powerdns_record" "kairos_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "kairos.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Reserved legacy auth alias during migration. Canonical auth is auth.merovelis.com.
resource "powerdns_record" "auth_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "auth.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Eden IDP Portal
resource "powerdns_record" "eden_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "eden.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Eden IDP API
resource "powerdns_record" "api_eden_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "api.eden.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Comms (Phase 1 domain relocation: ADR-0004) ---

# rbx-comms-console UI
resource "powerdns_record" "comms_rbxsystems_ch_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "comms.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# rbx-comms API
resource "powerdns_record" "api_comms_rbxsystems_ch_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "api.comms.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Commerce ---

resource "powerdns_record" "commerce_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "commerce.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Eden System Creator ---

resource "powerdns_record" "creator_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "creator.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Maestro ---

resource "powerdns_record" "agents_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "agents.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

resource "powerdns_record" "maestro_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "maestro.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- RBX Ledger (internal finance operations console) ---

resource "powerdns_record" "ledger_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "ledger.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- CMS (content management for rbx-robotica-frontend) ---

resource "powerdns_record" "cms_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "cms.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}# --- RBX Portal (exec operational-readiness portal) ---

resource "powerdns_record" "portal_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "portal.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Eden Outbox (agent-outbox PR ledger UI) ---

resource "powerdns_record" "outbox_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "outbox.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Plausible (self-hosted web analytics for rbx.ia.br + rbxsystems.ch) ---

resource "powerdns_record" "plausible_rbxsystems_ch" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "plausible.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Headscale (sovereign mesh control plane on eagle, ADR-0011) ---
# A DNS name on purpose: relocating the control plane off-provider later
# is a record change here plus one SQLite copy, transparent to nodes.

resource "powerdns_record" "headscale_a" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "headscale.rbxsystems.ch."
  type    = "A"
  ttl     = 3600
  records = ["167.86.92.97"]
}

resource "powerdns_record" "headscale_aaaa" {
  zone    = powerdns_zone.rbxsystems_ch.name
  name    = "headscale.rbxsystems.ch."
  type    = "AAAA"
  ttl     = 3600
  records = ["2a02:c207:2252:7581::1"]
}
