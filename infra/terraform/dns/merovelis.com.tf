# Zone: merovelis.com
# Primary web/auth surface for Merovelis and canonical Strategos app host.

resource "powerdns_zone" "merovelis_com" {
  name         = "merovelis.com."
  kind         = "Master"
  account      = ""
  soa_edit_api = "DEFAULT"

  nameservers = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

# --- NS ---

resource "powerdns_record" "merovelis_com_ns" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "merovelis.com."
  type    = "NS"
  ttl     = 86400
  records = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

# --- Web ---

resource "powerdns_record" "merovelis_com_a" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

resource "powerdns_record" "www_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "www.merovelis.com."
  type    = "CNAME"
  ttl     = 3600
  records = ["merovelis.com."]
}

resource "powerdns_record" "app_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "app.merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Economicus (sales cockpit), apps/prod/economicus.
resource "powerdns_record" "economicus_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "economicus.merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

resource "powerdns_record" "auth_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "auth.merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Isolated Briefing BTC conversion landing (rbx-landing-briefing-btc).
resource "powerdns_record" "briefingbtc_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "briefingbtc.merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# Public Tálamus product site (apps/prod/merovelis).
resource "powerdns_record" "talamus_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "talamus.merovelis.com."
  type    = "A"
  ttl     = 3600
  records = [var.k3s_ingress_ip]
}

# --- Email: root domain (merovelis.com) ---
# Inbound lands on the Mailcow server (lince) as an alias domain of
# rbxsystems.ch. Outbound relays through Postmark, as for rbxsystems.ch.
# TTL 300 while the setup is being tested; raise to 3600 once stable.

resource "powerdns_record" "merovelis_com_mx" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "merovelis.com."
  type    = "MX"
  ttl     = 300
  records = ["10 mail.rbxsystems.ch."]
}

resource "powerdns_record" "merovelis_com_spf" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "merovelis.com."
  type    = "TXT"
  ttl     = 300
  records = ["\"v=spf1 include:spf.mtasv.net ~all\""]
}

resource "powerdns_record" "merovelis_com_dmarc" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "_dmarc.merovelis.com."
  type    = "TXT"
  ttl     = 300
  records = ["\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\""]
}

# Postmark Return-Path, so bounces align with the domain.
resource "powerdns_record" "pm_bounces_merovelis_com" {
  zone    = powerdns_zone.merovelis_com.name
  name    = "pm-bounces.merovelis.com."
  type    = "CNAME"
  ttl     = 300
  records = ["pm.mtasv.net."]
}

# DKIM: pending. Postmark generates a timestamp-based selector and serves the
# key as TXT at <selector>pm._domainkey.merovelis.com. Add the record here with
# the real selector and value once the domain exists in Postmark.
