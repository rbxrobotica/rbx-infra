# PowerDNS API — reached via SSH tunnel to pantera
# ssh -f -N -L 18081:127.0.0.1:8081 root@149.102.139.33
#
# Credentials are NOT passed as Terraform variables.
# The provider reads PDNS_SERVER_URL and PDNS_API_KEY directly from env.
# Use scripts/dns-tofu-env.sh as the entrypoint for all tofu invocations.

# Cluster ingress IP (tiger)
variable "k3s_ingress_ip" {
  description = "Public IP of the k3s cluster ingress"
  type        = string
  default     = "158.220.116.31"
}

# DKIM CNAMEs, filled after Postmark domain setup.
# Leave empty ("") to skip record creation until values are available.
#
# WARNING, verified live 2026-07-29: every variable below is still "" and unset
# in terraform.tfvars, so all five `pm._domainkey.*` resources have count = 0 and
# have NEVER been created. The DKIM that actually signs RBX mail today was made
# outside Terraform and does not match this model in any respect:
#
#   modelled here:  CNAME  pm._domainkey.rbxsystems.ch
#   actually live:  TXT    20260503181522pm._domainkey.rbxsystems.ch
#
# Postmark generates a timestamp-based selector per domain and serves the key as
# a TXT record. Filling these variables would therefore NOT adopt the working
# record; it would publish a second, wrongly named CNAME beside it.
#
# To bring DKIM under Terraform, model the real selector and record type instead
# of setting these. See docs/PLAN-dns-email-architecture.md, DKIM Configuration.

variable "dkim_rbxsystems_ch" {
  description = "DKIM CNAME target for rbxsystems.ch (from Postmark)"
  type        = string
  default     = ""
}

variable "dkim_tx_rbxsystems_ch" {
  description = "DKIM CNAME target for tx.rbxsystems.ch (from Postmark)"
  type        = string
  default     = ""
}

variable "dkim_strategos_gr" {
  description = "DKIM CNAME target for strategos.gr (from Postmark)"
  type        = string
  default     = ""
}

variable "dkim_tx_strategos_gr" {
  description = "DKIM CNAME target for tx.strategos.gr (from Postmark)"
  type        = string
  default     = ""
}

variable "dkim_rbx_ia_br" {
  description = "DKIM CNAME target for rbx.ia.br (from Postmark)"
  type        = string
  default     = ""
}

variable "dkim_zugbrief_com_selector" {
  description = "Optional relay selector override. Omit both inputs to use the reviewed Zugbrief selector and public key."
  type        = string
  default     = null

  validation {
    condition = var.dkim_zugbrief_com_selector == null ? true : var.dkim_zugbrief_com_selector == "" || (
      lower(var.dkim_zugbrief_com_selector) != "dkim" &&
      can(regex("^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$", var.dkim_zugbrief_com_selector))
    )
    error_message = "Use the relay's DNS label. The dkim selector is reserved for the mail server."
  }
}

variable "dkim_zugbrief_com" {
  description = "Unquoted, single-line Postmark DKIM TXT value for zugbrief.com (k=rsa;p=...)"
  type        = string
  default     = null

  validation {
    condition = (
      (var.dkim_zugbrief_com_selector == null) == (var.dkim_zugbrief_com == null) &&
      (var.dkim_zugbrief_com_selector == "") == (var.dkim_zugbrief_com == "")
    )
    error_message = "Supply the relay selector and TXT together, omit both for the reviewed records or set both to empty strings to remove this DNS record."
  }

  validation {
    condition = var.dkim_zugbrief_com == null ? true : var.dkim_zugbrief_com == "" || (
      can(regex("^[ -~]+$", var.dkim_zugbrief_com)) &&
      !can(regex("[\"\\\\]", var.dkim_zugbrief_com)) &&
      can(regex("(^|;) *p *= *[A-Za-z0-9+/]+={0,2} *(;|$)", var.dkim_zugbrief_com))
    )
    error_message = "Paste the unquoted DKIM TXT on one ASCII line with a non-empty public key (p=)."
  }
}

variable "dkim_iteruno_com_selector" {
  description = "Optional relay selector override. Omit both inputs to use the reviewed Iteruno selector and public key."
  type        = string
  default     = null

  validation {
    condition = var.dkim_iteruno_com_selector == null ? true : var.dkim_iteruno_com_selector == "" || (
      lower(var.dkim_iteruno_com_selector) != "dkim" &&
      can(regex("^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$", var.dkim_iteruno_com_selector))
    )
    error_message = "Use the relay's DNS label. The dkim selector is reserved for the mail server."
  }
}

variable "dkim_iteruno_com" {
  description = "Unquoted, single-line Postmark DKIM TXT value for iteruno.com (k=rsa;p=...)"
  type        = string
  default     = null

  validation {
    condition = (
      (var.dkim_iteruno_com_selector == null) == (var.dkim_iteruno_com == null) &&
      (var.dkim_iteruno_com_selector == "") == (var.dkim_iteruno_com == "")
    )
    error_message = "Supply the relay selector and TXT together, omit both for the reviewed records or set both to empty strings to disable relay signing."
  }

  validation {
    condition = var.dkim_iteruno_com == null ? true : var.dkim_iteruno_com == "" || (
      can(regex("^[ -~]+$", var.dkim_iteruno_com)) &&
      !can(regex("[\"\\\\]", var.dkim_iteruno_com)) &&
      can(regex("(^|;) *p *= *[A-Za-z0-9+/]+={0,2} *(;|$)", var.dkim_iteruno_com))
    )
    error_message = "Paste the unquoted DKIM TXT on one ASCII line with a non-empty public key (p=)."
  }
}

variable "enable_iteruno_postmark_return_path" {
  description = "Publish the domain-specific return path confirmed in the relay dashboard."
  type        = bool
  default     = true
  nullable    = false

  validation {
    condition     = !var.enable_iteruno_postmark_return_path || var.dkim_iteruno_com != ""
    error_message = "Disable the custom return path when disabling relay signing."
  }
}
