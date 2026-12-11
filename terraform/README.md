## Terraform deployment

This directory provisions the managed stack that hosts the FastAPI gateway plus the backing PostgreSQL instance on GCP.

### Resources

- Enables core Google APIs (App Engine Flex, Cloud SQL, IAM, Artifact Registry)
- Cloud SQL for PostgreSQL 15 (instance + database + user/password)
- App Engine Flexible service for the API container (public ingress, UDP-capable)
- Service account that App Engine uses to talk to Cloud SQL

### Prerequisites

1. Create (once) a bucket for Terraform state: `gsutil mb -p <PROJECT_ID> gs://robo1-terraform-state`
2. Initialize App Engine for the project (one-time) so the default service exists: `gcloud app create --project=<PROJECT_ID> --region=us-central`
3. GitHub Actions automatically builds/pushes the API image to `gcr.io/${PROJECT_ID}/robot-gateway:${GITHUB_SHA}` before Terraform runs; if you apply locally, run `gcloud builds submit --tag gcr.io/${PROJECT_ID}/robot-gateway:$(git rev-parse HEAD) ./api` yourself.
4. Configure application secrets:
   - Update `cors_allow_origins` to match your GitHub Pages domain
   - Lobby access keys are auto-generated in the database; use `SEED_LOBBIES_JSON` to set an explicit key if needed
5. Authenticate gcloud / Terraform with a service account that has Project Editor + Cloud SQL Admin permissions (the repo uses the `GCP_TERRAFORM_TOKEN` secret)

### Usage

```
cd terraform
terraform init
terraform plan -var="project_id=robo1-489405" -var="region=us-central1"
terraform apply
```

Outputs include the App Engine URL, Cloud SQL connection name, and generated database credentials. These values feed the ROS camera forwarder (API base URL + lobby key) and any other consumers (e.g., analytics jobs).

### Dev TLS recovery

The dev dashboard deployment restores its Google Public CA account and certificate from the latest version of `robo1-dev-caddy-recovery` in Secret Manager when they are missing from the gateway. The workflow validates the files before enabling the hostname. The dev VM can add versions of this secret; the deployment identity reads it for recovery. The secret payload stays out of Terraform state.

The gateway checks for changed keys, account metadata, or a renewed certificate every six hours and on dashboard deployments. To exercise recovery from the repository root, run `bash scripts/site/dev-tls.sh drill` with dev SSH and secret read access. It restores into a temporary directory and checks a TLS handshake in an offline Caddy container. A conflicting partial restore fails before overwriting existing keys.

When provisioning a new dev project, a project operator grants the two identities access after Terraform creates the secret. For the current dev project the commands are

```sh
gcloud secrets add-iam-policy-binding robo1-dev-caddy-recovery --project=robo1-489405 --role=roles/secretmanager.secretVersionAdder --member=serviceAccount:robot-gateway-vm-dev@robo1-489405.iam.gserviceaccount.com
gcloud secrets add-iam-policy-binding robo1-dev-caddy-recovery --project=robo1-489405 --role=roles/secretmanager.secretAccessor --member=serviceAccount:terraform@robo1-489405.iam.gserviceaccount.com
```
