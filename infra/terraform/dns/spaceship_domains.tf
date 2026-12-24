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

# Public site of the permanent Iteruno survey, served by the iteruno pods
# (apps/prod/iteruno/ingress-pesquisa.yml).
resource "powerdns_record" "iteruno_pesquisa" {
  depends_on = [powerdns_record.iteruno_www]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "pesquisa.iteruno.com."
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

# Public relay verification record. See docs/runbooks/ZUGBRIEF-MAIL.md.
locals {
  zugbrief_relay_selector = var.dkim_zugbrief_com_selector == null ? "20261224020258pm" : var.dkim_zugbrief_com_selector
  zugbrief_relay_txt      = var.dkim_zugbrief_com == null ? "k=rsa;p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCXs2YzHAttsrx8WSIijk8v9jT3/rXHnKwpdSsX7wbnraTH6j1o8qrXNUItE0KmkBJpy6xHtixPgSFMQNt//m+lgO1aF5DUv88d+Pg5UzFV3QxQwF97D986w4iW7IgquBiP3S8VktKBVur/hz8mxo5DslaYnQBBiFqArMxs5BW6vwIDAQAB" : var.dkim_zugbrief_com
}

resource "powerdns_record" "zugbrief_dkim" {
  count      = local.zugbrief_relay_selector != "" && local.zugbrief_relay_txt != "" ? 1 : 0
  depends_on = [powerdns_record.zugbrief_dmarc]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "${local.zugbrief_relay_selector}._domainkey.zugbrief.com."
  type    = "TXT"
  ttl     = 3600
  records = [join(" ", [for part in regexall(".{1,255}", local.zugbrief_relay_txt) : jsonencode(part)])]
}

# Postmark Return-Path, so bounces and SPF align with zugbrief.com.
resource "powerdns_record" "pm_bounces_zugbrief_com" {
  depends_on = [powerdns_record.zugbrief_dmarc]

  zone    = powerdns_zone.spaceship["zugbrief.com"].name
  name    = "pm-bounces.zugbrief.com."
  type    = "CNAME"
  ttl     = 3600
  records = ["pm.mtasv.net."]
}

# --- Email: iteruno.com. The shared mail server and the outbound relay
# have independent DKIM selectors. See docs/runbooks/ITERUNO-MAIL.md.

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

# One TXT RR, split into two DNS character-strings. Only public key material.
resource "powerdns_record" "iteruno_mailcow_dkim" {
  depends_on = [powerdns_record.iteruno_dmarc]

  zone = powerdns_zone.spaceship["iteruno.com"].name
  name = "dkim._domainkey.iteruno.com."
  type = "TXT"
  ttl  = 3600
  records = [
    "\"v=DKIM1;k=rsa;t=s;s=email;p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtgr7FxmzNAYrmvGKDxBtnUCDTjpBcmGwUenE2u+FJOfPf4EsWfJ5Tm3zyX7X23Vcnrm8qfV1z2VoorZPt+jBDJvDI8Jp0/esNo2Ib13KiMeFRzAeJdK8CJ/0SKQxKz1hNTbIv6AeasFRbRSzUsUfRUqwjAS0EIrV+G7PXVljxUI7J/wMhjW30Ey\" \"LiE+8cvCYh/6ECQFL3+MCa+9HhAn8KVQHM9ZcHFwpr6butqv3HNRN6TXhwlRvme675RAL+i7pIhYhKsoeqVxw1iwJpLkkGzEz2u7s2Xpc/joAnSnHpXf9j2gwAkIfFlf9Nnld3WPcMcDfnpYNcty02vVgZQBgdQIDAQAB\"",
  ]
}

# Public records from the iteruno.com relay dashboard on 2026-12-22.
# Keep these defaults in Git so a clean recovery needs no workstation tfvars.
locals {
  iteruno_relay_selector = var.dkim_iteruno_com_selector == null ? "20261222202135pm" : var.dkim_iteruno_com_selector
  iteruno_relay_txt      = var.dkim_iteruno_com == null ? "k=rsa;p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDDJcTobr2SLhF73iLy2TrLSR9KkkHQm9IG2yiLxY2EUui3mTQrcDVV4Vdu5KjqLjqSKC85Td9BJ1ys3fh2b0NfmMiPq5XmnydY0oSNr0Dbv326LzAHeQ59UtaXWwbGua8DLDDBBeG4fcA8cbOJ1kCy5SbLAz/c6d5AbMByS8yK0QIDAQAB" : var.dkim_iteruno_com
}

# Preserve the existing relay resource address and the independent Mailcow key.
resource "powerdns_record" "iteruno_dkim" {
  count      = local.iteruno_relay_selector != "" && local.iteruno_relay_txt != "" ? 1 : 0
  depends_on = [powerdns_record.iteruno_mailcow_dkim]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "${local.iteruno_relay_selector}._domainkey.iteruno.com."
  type    = "TXT"
  ttl     = 3600
  records = [join(" ", [for part in regexall(".{1,255}", local.iteruno_relay_txt) : jsonencode(part)])]
}

# Bounce processing uses a separate owner name and leaves the apex MX intact.
resource "powerdns_record" "iteruno_postmark_return_path" {
  count      = var.enable_iteruno_postmark_return_path ? 1 : 0
  depends_on = [powerdns_record.iteruno_dkim]

  zone    = powerdns_zone.spaceship["iteruno.com"].name
  name    = "pm-bounces.iteruno.com."
  type    = "CNAME"
  ttl     = 3600
  records = ["pm.mtasv.net."]
}
