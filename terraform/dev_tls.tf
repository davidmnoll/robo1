# Terraform manages the secret container. Only the dev gateway
# writes certificate material; no secret version passes through Terraform state.
resource "google_secret_manager_secret" "dev_tls" {
  count     = local.is_dev ? 1 : 0
  secret_id = "robo1-dev-caddy-recovery"
  replication {
    auto {}
  }
  lifecycle {
    prevent_destroy = true
  }
  depends_on = [google_project_service.dev_secret_manager]
}

resource "google_project_service" "dev_secret_manager" {
  count              = local.is_dev ? 1 : 0
  project            = var.project_id
  service            = "secretmanager.googleapis.com"
  disable_on_destroy = false
}
