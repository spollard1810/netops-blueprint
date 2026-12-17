# Disposable lab: volatile storage and single-use CA. Not production storage.
ui = true
disable_mlock = true
disable_cache = true
api_addr = "https://vault:8200"
storage "inmem" {}
listener "tcp" {
  address = "0.0.0.0:8200"
  tls_cert_file = "/tls/server.crt"
  tls_key_file = "/tls/server.key"
  tls_client_ca_file = "/tls/ca.crt"
  tls_require_and_verify_client_cert = true
  tls_min_version = "tls12"
}
