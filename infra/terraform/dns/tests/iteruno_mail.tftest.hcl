# Offline plan only. Use the mock provider and a disposable encryption passphrase.
# Target only the relevant resources. Mock plans cannot import the unrelated ERP records.
mock_provider "powerdns" {}

run "routing_and_reports" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_dmarc, powerdns_record.dmarc_crossdomain_iteruno]
  }
  assert {
    condition = (
      one(powerdns_record.iteruno_mx.records) == "10 mail.rbxsystems.ch." &&
      one(powerdns_record.iteruno_spf.records) == "\"v=spf1 mx include:spf.mtasv.net ~all\"" &&
      one(powerdns_record.iteruno_dmarc.records) == "\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\"" &&
      powerdns_record.dmarc_crossdomain_iteruno.name == "iteruno.com._report._dmarc.rbxsystems.ch." &&
      one(powerdns_record.dmarc_crossdomain_iteruno.records) == "\"v=DMARC1\""
    )
    error_message = "Review MX, the single SPF policy and the exact DMARC reporting authorization."
  }
}

run "reviewed_postmark_records" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_postmark_return_path]
  }
  assert {
    condition = (
      powerdns_record.iteruno_mailcow_dkim.name == "dkim._domainkey.iteruno.com." &&
      sha256(replace(trim(one(powerdns_record.iteruno_mailcow_dkim.records), "\""), "\" \"", "")) == "390d07175f4c2e6a921cc89360f8deda46cbd6cd0a6b594b8089d224d1925f22" &&
      powerdns_record.iteruno_dkim[0].name == "20261222202135pm._domainkey.iteruno.com." &&
      powerdns_record.iteruno_dkim[0].type == "TXT" &&
      sha256(trim(one(powerdns_record.iteruno_dkim[0].records), "\"")) == "9421216640f6b14ecbc7a2493215e0d81d29d302c93c4b3f1bbf9635e4426822" &&
      powerdns_record.iteruno_postmark_return_path[0].name == "pm-bounces.iteruno.com." &&
      powerdns_record.iteruno_postmark_return_path[0].type == "CNAME" &&
      one(powerdns_record.iteruno_postmark_return_path[0].records) == "pm.mtasv.net."
    )
    error_message = "Check both public selectors, key fingerprints and the verified relay target."
  }
}

run "reject_bounces_without_signing" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com_selector = ""
    dkim_iteruno_com          = ""
  }
  expect_failures = [var.enable_iteruno_postmark_return_path]
}

run "mail_server_only" {
  variables {
    dkim_iteruno_com_selector           = ""
    dkim_iteruno_com                    = ""
    enable_iteruno_postmark_return_path = false
  }
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }

  assert {
    condition = (
      length(powerdns_record.iteruno_dkim) == 0 &&
      length(powerdns_record.iteruno_postmark_return_path) == 0 &&
      powerdns_record.iteruno_mailcow_dkim.name == "dkim._domainkey.iteruno.com." &&
      sha256(replace(trim(one(powerdns_record.iteruno_mailcow_dkim.records), "\""), "\" \"", "")) == "390d07175f4c2e6a921cc89360f8deda46cbd6cd0a6b594b8089d224d1925f22"
    )
    error_message = "Explicit rollback must keep the mail server public key and omit both relay records."
  }
}

run "relay_enabled" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com_selector           = "testrelay"
    dkim_iteruno_com                    = format("k=rsa;p=%s", join("", [for i in range(392) : "A"]))
    enable_iteruno_postmark_return_path = true
  }
  assert {
    condition = (
      powerdns_record.iteruno_dkim[0].name == "testrelay._domainkey.iteruno.com." &&
      can(regex("^\"k=rsa;p=A{247}\" \"A{145}\"$", one(powerdns_record.iteruno_dkim[0].records))) &&
      powerdns_record.iteruno_postmark_return_path[0].name == "pm-bounces.iteruno.com." &&
      powerdns_record.iteruno_postmark_return_path[0].type == "CNAME" &&
      one(powerdns_record.iteruno_postmark_return_path[0].records) == "pm.mtasv.net."
    )
    error_message = "Keep the long relay key in one TXT RR and use the reviewed return path."
  }
}

run "reject_selector_alone" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com_selector = "testrelay"
  }
  expect_failures = [var.dkim_iteruno_com]
}

run "reject_key_alone" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com = "k=rsa;p=AAAA"
  }
  expect_failures = [var.dkim_iteruno_com]
}

run "reject_selector_collision" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com_selector = "DkIm"
    dkim_iteruno_com          = "k=rsa;p=AAAA"
  }
  expect_failures = [var.dkim_iteruno_com_selector]
}

run "reject_empty_public_key" {
  command = plan
  plan_options {
    target = [powerdns_record.iteruno_mailcow_dkim, powerdns_record.iteruno_dkim, powerdns_record.iteruno_postmark_return_path]
  }
  variables {
    dkim_iteruno_com_selector = "testrelay"
    dkim_iteruno_com          = "k=rsa;p="
  }
  expect_failures = [var.dkim_iteruno_com]
}
