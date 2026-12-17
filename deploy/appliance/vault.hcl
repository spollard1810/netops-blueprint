ui = true
disable_mlock = true
api_addr = "https://vault:8200"
storage "file" { path = "/data" }
listener "tcp" {
  address = "0.0.0.0:8200"
  tls_cert_file = "/tls/server.crt"
  tls_key_file = "/tls/server.key"
  tls_client_ca_file = "/tls/ca.crt"
  tls_require_and_verify_client_cert = true
  tls_min_version = "tls12"
}
