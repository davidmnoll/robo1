# Terraform manages the container and its access policy. Only the dev gateway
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

resource "google_secret_manager_secret_iam_member" "dev_tls_backup" {
  count     = local.is_dev ? 1 : 0
  secret_id = google_secret_manager_secret.dev_tls[0].id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "serviceAccount:${google_service_account.api_vm.email}"
}

resource "google_secret_manager_secret_iam_member" "dev_tls_restore" {
  count     = local.is_dev && var.ci_service_account_email != null ? 1 : 0
  secret_id = google_secret_manager_secret.dev_tls[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${var.ci_service_account_email}"
}
