# State encryption is specific to OpenTofu (Terraform does not support this block)
terraform {
  encryption {
    key_provider "pbkdf2" "state_key" {
      passphrase = "correct-horse-battery-staple"
    }

    method "aes_gcm" "state_method" {
      keys = key_provider.pbkdf2.state_key
    }

    state {
      method = method.aes_gcm.state_method
    }
  }
}
