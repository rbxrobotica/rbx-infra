# Spaceship DNS migration, inventoried 2026-11-04.
# Keep parking records until each site has its own cutover.
# Delegate only after both RBX nameservers serve signed zones and the matching
# DS records have been prepared at Spaceship.
# DNSSEC keys/metadata are outside the PowerDNS provider 1.5 zone schema.

locals {
  spaceship_domains = toset([
    "initelo.com",
    "iteruno.com",
    "satwake.com",
    "verentir.com",
    "zugbrief.com",
  ])
}

resource "powerdns_zone" "spaceship" {
  for_each = local.spaceship_domains

  name         = "${each.key}."
  kind         = "Master"
  account      = ""
  soa_edit_api = "DEFAULT"
  nameservers  = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

resource "powerdns_record" "spaceship_ns" {
  for_each = local.spaceship_domains

  zone    = powerdns_zone.spaceship[each.key].name
  name    = powerdns_zone.spaceship[each.key].name
  type    = "NS"
  ttl     = 86400
  records = ["ns1.rbxsystems.ch.", "ns2.rbxsystems.ch."]
}

resource "powerdns_record" "spaceship_parking_a" {
  for_each = local.spaceship_domains

  # Both RRsets update the same SOA. Serialize these groups to avoid concurrent
  # PowerDNS/PostgreSQL serial updates while creating a zone.
  depends_on = [powerdns_record.spaceship_ns]

  # Sites already cut over answer from the k3s Ingress; the others keep the
  # registrar's parking addresses.
  zone    = powerdns_zone.spaceship[each.key].name
  name    = powerdns_zone.spaceship[each.key].name
  type    = "A"
  ttl     = 300
  records = contains(["initelo.com", "iteruno.com", "zugbrief.com"], each.key) ? ["158.220.116.31"] : ["34.216.117.25", "54.149.79.189"]
}

resource "powerdns_record" "initelo_www" {
  depends_on = [powerdns_record.spaceship_parking_a]

  zone    = powerdns_zone.spaceship["initelo.com"].name
  name    = "www.initelo.com."
  type    = "CNAME"
  ttl     = 300
  records = ["initelo.com."]
}

resource "powerdns_record" "iteruno_www" {
  depends_on = [powerdns_record.spaceship_parking_a]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "www.iteruno.com."
  type    = "CNAME"
  ttl     = 300
  records = ["iteruno.com."]
}

resource "powerdns_record" "zugbrief_www" {
  depends_on = [powerdns_record.spaceship_parking_a]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "www.zugbrief.com."
  type    = "CNAME"
  ttl     = 300
  records = ["zugbrief.com."]
}

# --- Email: zugbrief.com, served by the shared Mailcow on lince and relayed
# through Postmark, like rbx.ia.br (docs/runbooks/MAIL-IMPLEMENTATION-STATUS.md).
# The domain must also exist in Mailcow and as a Postmark sender domain; the
# DKIM record is created only once Postmark has issued its target.

resource "powerdns_record" "zugbrief_mx" {
  depends_on = [powerdns_record.zugbrief_www]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "zugbrief.com."
  type    = "MX"
  ttl     = 3600
  records = ["10 mail.rbxsystems.ch."]
}

resource "powerdns_record" "zugbrief_spf" {
  depends_on = [powerdns_record.zugbrief_mx]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "zugbrief.com."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=spf1 include:spf.mtasv.net ~all\""]
}

resource "powerdns_record" "zugbrief_dmarc" {
  depends_on = [powerdns_record.zugbrief_spf]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "_dmarc.zugbrief.com."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\""]
}

resource "powerdns_record" "zugbrief_dkim" {
  count      = var.dkim_zugbrief_com != "" ? 1 : 0
  depends_on = [powerdns_record.zugbrief_dmarc]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "pm._domainkey.zugbrief.com."
  type    = "CNAME"
  ttl     = 3600
  records = [var.dkim_zugbrief_com]
}

# --- Email: iteruno.com, same path as zugbrief.com: shared Mailcow on lince,
# outbound relayed through Postmark. The domain and its mailboxes must also
# exist in Mailcow (GUI) and as a Postmark sender domain. Postmark publishes
# DKIM as a TXT at <selector>._domainkey, so that record is created only once
# both variables are set.

resource "powerdns_record" "iteruno_mx" {
  depends_on = [powerdns_record.iteruno_www]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "iteruno.com."
  type    = "MX"
  ttl     = 3600
  records = ["10 mail.rbxsystems.ch."]
}

resource "powerdns_record" "iteruno_spf" {
  depends_on = [powerdns_record.iteruno_mx]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "iteruno.com."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=spf1 mx include:spf.mtasv.net ~all\""]
}

resource "powerdns_record" "iteruno_dmarc" {
  depends_on = [powerdns_record.iteruno_spf]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "_dmarc.iteruno.com."
  type    = "TXT"
  ttl     = 3600
  records = ["\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\""]
}

resource "powerdns_record" "iteruno_dkim" {
  count      = var.dkim_iteruno_com_selector != "" && var.dkim_iteruno_com != "" ? 1 : 0
  depends_on = [powerdns_record.iteruno_dmarc]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "${var.dkim_iteruno_com_selector}._domainkey.iteruno.com."
  type    = "TXT"
  ttl     = 3600
  records = ["\"${var.dkim_iteruno_com}\""]
}
