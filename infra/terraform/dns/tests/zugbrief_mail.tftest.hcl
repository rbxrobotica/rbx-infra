# Offline assertions only. Live previews must include the entire DNS root.
mock_provider "powerdns" {}

run "zugbrief_delivery" {
  command = plan
  plan_options {
    target = [powerdns_record.zugbrief_dkim, powerdns_record.pm_bounces_zugbrief_com]
  }
  assert {
    condition = (
      one(powerdns_record.zugbrief_mx.records) == "10 mail.rbxsystems.ch." &&
      one(powerdns_record.zugbrief_spf.records) == "\"v=spf1 include:spf.mtasv.net ~all\"" &&
      one(powerdns_record.zugbrief_dmarc.records) == "\"v=DMARC1; p=none; rua=mailto:dmarc@rbxsystems.ch; fo=1\"" &&
      powerdns_record.pm_bounces_zugbrief_com.name == "pm-bounces.zugbrief.com." &&
      one(powerdns_record.pm_bounces_zugbrief_com.records) == "pm.mtasv.net." &&
      powerdns_record.zugbrief_dkim[0].name == "20261224020258pm._domainkey.zugbrief.com." &&
      powerdns_record.zugbrief_dkim[0].type == "TXT" &&
      sha256(trim(one(powerdns_record.zugbrief_dkim[0].records), "\"")) == "26495ca69bdfd29174fa624a92768eee7168f54532e3b3c80c332373a4e6290c"
    )
    error_message = "Review the signing record, MX, SPF, DMARC and aligned return path for Zugbrief."
  }
}

run "zugbrief_rollback" {
  command = plan
  plan_options {
    target = [powerdns_record.zugbrief_dkim, powerdns_record.pm_bounces_zugbrief_com]
  }
  variables {
    dkim_zugbrief_com_selector = ""
    dkim_zugbrief_com          = ""
  }
  assert {
    condition     = length(powerdns_record.zugbrief_dkim) == 0 && one(powerdns_record.pm_bounces_zugbrief_com.records) == "pm.mtasv.net."
    error_message = "Withdrawing the selector must preserve the return path."
  }
}

run "zugbrief_incomplete_override" {
  command = plan
  plan_options {
    target = [powerdns_record.zugbrief_dkim]
  }
  variables {
    dkim_zugbrief_com_selector = "other"
  }
  expect_failures = [var.dkim_zugbrief_com]
}
