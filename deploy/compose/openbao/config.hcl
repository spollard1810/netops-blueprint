# OpenBao (open-source, Vault-compatible API): the one secret store for job credentials.
# Plain HTTP only on the internal `secrets` network, which only Caddy shares; every client reaches it as
# https://openbao.netops.internal through Caddy's internal CA. Data is encrypted at rest. Single-node integrated storage (raft).
ui           = true
api_addr     = "https://openbao.netops.internal"
cluster_addr = "http://openbao:8201"
storage "raft" {
  path    = "/openbao/file"
  node_id = "openbao-1"
}
listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
  # Caddy forwards the client address; trust it only from private addresses (Docker may be moved to any of them).
  x_forwarded_for_authorized_addrs  = "172.16.0.0/12,192.168.0.0/16,10.0.0.0/8"
  x_forwarded_for_reject_not_present = false
}
# Only inside this container: makes an administrator token from the recovery key (Vault.token in tools/setup/services.py),
# so a lost administrator account can always be replaced from the server. The network listener above refuses this.
listener "tcp" {
  address     = "127.0.0.1:8210"
  tls_disable = true
  disable_unauthed_generate_root_endpoints = false
}
# Unlocks itself at every start with the key in state/foundation/compose.env. A company key service (Azure Key Vault,
# AWS KMS, an HSM) can take its place: https://openbao.org/docs/configuration/seal/
seal "static" {
  current_key_id = "1"
  current_key    = "env://OPENBAO_SEAL_KEY"
}
# Every login and every secret read, with secrets and tokens hashed. Read it: sh automation/openbao.sh audit
# OpenBao refuses requests it cannot log, so a full disk stops secret access.
audit "file" "log" {
  description = "who used which secret"
  options {
    file_path = "/openbao/logs/audit.log"
  }
}
