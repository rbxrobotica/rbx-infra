terraform {
  required_version = ">= 1.12.6"

  required_providers {
    powerdns = {
      source  = "pan-net/powerdns"
      version = "~> 1.5"
    }
  }

  backend "pg" {
    schema_name          = "rbx_dns"
    skip_schema_creation = true
    skip_table_creation  = true
    skip_index_creation  = true
  }

  encryption {
    key_provider "pbkdf2" "dns" {
      passphrase = var.dns_state_passphrase
    }

    method "aes_gcm" "dns" {
      keys = key_provider.pbkdf2.dns
    }

    state {
      method   = method.aes_gcm.dns
      enforced = true
    }

    plan {
      method   = method.aes_gcm.dns
      enforced = true
    }
  }
}

variable "dns_state_passphrase" {
  type      = string
  sensitive = true
  ephemeral = true
}

provider "powerdns" {
  # server_url and api_key are read from PDNS_SERVER_URL and PDNS_API_KEY env vars.
  # Set them via scripts/dns-tofu-env.sh (reads PDNS_API_KEY from pass).
  # Never hardcode credentials here or in terraform.tfvars.
}
