# MinIO Lifecycle Controller

Lightweight, standalone daemon that continuously reconciles bucket lifecycle policies through S3-compatible MinIO APIs. No Kubernetes, UI, database, or Docker socket required.

## Behavior

- Discover existing and newly created buckets on each sweep.
- Reconcile two independent policy types:
  - **Non-current versions**: one enabled, bucket-wide `NoncurrentVersionExpiration` with the configured `NoncurrentDays` (default: 1).
  - **Current objects**: optional `Expiration.Days` (disabled by default).
- Merge existing raw XML instead of replacing unrelated rules. Retain transitions, filters, delete-marker cleanup, and other MinIO-specific lifecycle actions.
- For non-current expiry, prefer an existing enabled, unrestricted rule; correct it in place and eliminate duplicate non-current actions even in scoped or disabled rules. If a duplicate rule also contains other actions, retain those actions and its filter. This is intentionally authoritative for non-current expiry across the bucket.
- For current expiry, reconcile unrestricted current-object rules while retaining scoped current-object rules and distinct delete-marker and purge-all actions.
- Do not enable, suspend or otherwise modify bucket versioning. By default manage `Enabled` and `Suspended` buckets, because suspended buckets can still contain older versions.
- Read-only audit by default; enforce mode must be enabled explicitly.
- Run immediately, then sleep for the configured interval between sweeps. SIGTERM/SIGINT stops the daemon gracefully between bucket operations. Individual API calls have a timeout.
- Log JSON messages to stderr; export Prometheus metrics, health and readiness endpoints.

**Caution:** lifecycle policy changes can cause MinIO to permanently delete already eligible object versions. Check exclusions, backups, object lock and data-retention requirements first. Current-object expiry on unversioned buckets permanently deletes current objects; opt-in is required via `CONTROLLER_EXPIRATION_SCOPE=all`. A disabled policy setting stops managing that action; it does not remove previously installed rules.

## Quick start (Docker)

```bash
cp .env.example .env
# Set your real endpoint and credentials in .env.
docker compose up -d --build
docker compose logs -f
```

By default, the daemon audits only. To perform one audit and return an exit code:

```bash
docker compose run --rm lifecycle-controller --once
```

To enforce after reviewing audit results, set `CONTROLLER_MODE=enforce` in your private .env and recreate the container:

```bash
docker compose up -d --force-recreate
```

For direct Docker:

```bash
docker build -t minio-lifecycle-controller:local .
docker run --rm --env-file .env minio-lifecycle-controller:local --once
docker run -d --name lifecycle-controller --restart unless-stopped \
  --env-file .env -p 127.0.0.1:9090:9090 minio-lifecycle-controller:local
```

Set `CONTROLLER_EXPIRATION_DAYS=30`, for example, to enable the optional current-object expiration policy. A versioned object's current version normally becomes hidden by a delete marker when expired; non-current expiry subsequently removes its older versions. The actual deletion is performed asynchronously by MinIO, not by this daemon; one day is not an exact 24-hour deletion SLA.

## Kubernetes / OKD

Deploy with the [Helm chart](charts/minio-lifecycle-controller). It supports arbitrary non-root UIDs on OKD, a read-only filesystem, a single replica, existing Secrets, ENV/YAML configuration, health probes and an internal metrics Service. No special SCC or cluster RBAC is required.

## Configuration

All settings can be supplied through environment variables. No config file is necessary. For one target:

| ENV | Default | Description |
|---|---|---|
| MINIO_ENDPOINT | required | S3 API origin, e.g. https://minio.example.com |
| MINIO_ACCESS_KEY | required | Access key |
| MINIO_SECRET_KEY | required | Secret key |
| MINIO_SESSION_TOKEN | unset | Optional STS session token |
| MINIO_REGION | us-east-1 | Signing region |
| MINIO_TARGET_NAME | minio | Target label |
| MINIO_CA_FILE | unset | Path to custom trusted CA PEM, if needed |
| CONTROLLER_MODE | audit | audit or enforce |
| CONTROLLER_INTERVAL_SECONDS | 300 | Seconds between sweeps |
| CONTROLLER_TIMEOUT_SECONDS | 30 | Timeout per S3 request |
| CONTROLLER_NONCURRENT_DAYS | 1 | Positive integer, or off to disable |
| CONTROLLER_EXPIRATION_DAYS | off | Positive integer, or off to disable |
| CONTROLLER_EXPIRATION_SCOPE | versioned | versioned or all |
| CONTROLLER_VERSIONING_STATUSES | Enabled,Suspended | Managed states for versioned policies |
| CONTROLLER_RULE_ID_PREFIX | minio-lifecycle-controller | ID prefix when creating a rule |
| CONTROLLER_INCLUDE_BUCKETS | * | Comma-separated glob patterns |
| CONTROLLER_EXCLUDE_BUCKETS | empty | Comma-separated glob patterns; excludes win |
| CONTROLLER_ALLOW_INSECURE_HTTP | false | Explicit opt-in for plaintext HTTP |
| CONTROLLER_METRICS_HOST | 0.0.0.0 | Metrics bind address |
| CONTROLLER_METRICS_PORT | 9090 | Set to 0 to disable HTTP endpoints |

## Multiline YAML through ENV

Set `CONTROLLER_CONFIG_YAML` in Docker Compose as a block (see [compose.multicluster.yaml](compose.multicluster.yaml)):

```yaml
environment:
  PROD_ACCESS_KEY: ${PROD_ACCESS_KEY}
  PROD_SECRET_KEY: ${PROD_SECRET_KEY}
  DEV_ACCESS_KEY: ${DEV_ACCESS_KEY}
  DEV_SECRET_KEY: ${DEV_SECRET_KEY}
  CONTROLLER_CONFIG_YAML: |
    mode: audit
    interval_seconds: 300
    policy:
      expiration_days: 30
      noncurrent_days: 1
      expiration_scope: versioned
      versioning_statuses: [Enabled, Suspended]
    exclude_buckets: ["backups-*", "velero-*"]
    targets:
      - name: prod
        endpoint: https://minio-prod.example.com
        access_key_env: PROD_ACCESS_KEY
        secret_key_env: PROD_SECRET_KEY
        exclude_buckets: ["critical-*"]
      - name: dev
        endpoint: https://minio-dev.example.com
        access_key_env: DEV_ACCESS_KEY
        secret_key_env: DEV_SECRET_KEY
```

The same content may optionally be read from a mounted file using `CONTROLLER_CONFIG_FILE`. File and YAML ENV are mutually exclusive. Individual controller ENV settings override YAML settings. Targets in YAML use explicitly named credential environment variables; a separate `MINIO_ENDPOINT` is mutually exclusive with the targets list. You can set target-specific `region`, `ca_file`, `session_token_env`, `allow_insecure_http`, and include/exclude glob lists. Global and target inclusion filters must both match; any matching exclusion wins.

No credentials are included in YAML examples or written to disk by the controller. Prefer a secret injection mechanism rather than exposing credentials in container inspection or committed config.

## IAM permissions

Use a dedicated service account, not the MinIO root account. For audit, bucket-scoped `s3:GetBucketVersioning` and `s3:GetLifecycleConfiguration` plus `s3:ListAllMyBuckets` are needed. Add `s3:PutLifecycleConfiguration` only for enforce mode. Restrict resource ARNs to the buckets the controller should manage. No object read, write, or delete API permissions are necessary. Bucket lifecycle writes can indirectly cause irreversible deletion.

Example enforce policy for all buckets; narrow the resource list as appropriate:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListAllMyBuckets"],
      "Resource": ["arn:aws:s3:::*"]
    },
    {
      "Effect": "Allow",
      "Action": [
        "s3:GetBucketVersioning",
        "s3:GetLifecycleConfiguration",
        "s3:PutLifecycleConfiguration"
      ],
      "Resource": ["arn:aws:s3:::*"]
    }
  ]
}
```

## Metrics / exit codes

- `GET /metrics`: `minio_lifecycle_buckets{target,status}`, `minio_lifecycle_results_total{target,status}`, `minio_lifecycle_last_sweep_timestamp_seconds`, and `minio_lifecycle_last_sweep_success`.
- `GET /healthz`: process HTTP listener is alive.
- `GET /readyz`: 200 after a complete, successful sweep; 503 before the first sweep or after an error. Audit drift is not an API failure.
- `--once`: 0 compliant/successfully remediated, 2 audit drift, 1 errors or conflicts.
- Daemon mode continues after per-target/bucket failures and retries on the next sweep. Metrics contain only target names and aggregated outcomes.

Do not expose metrics publicly without access control.

## Operational notes

The S3 Lifecycle PUT API replaces the whole policy document and has no conditional update. The controller reads the current XML, edits only the chosen actions, checks the document again before writing, and reads back after applying. A residual race with another lifecycle writer remains. Run only one enforcing instance for any bucket and avoid competing IaC controllers. Protect rules requiring different non-current retention using exclusions or separate deployments. Existing scoped current expiry and unrelated purge-all/lock policies can still cause different actual retention.

The controller uses Python and botocore's S3 Signature V4 signer for raw XML requests so unrecognized MinIO lifecycle actions are not lost through an SDK model. TLS verification is on by default; plaintext HTTP requires explicit opt-in. No object listing is required. No authentication material is included in application messages by design.

## Development and image releases

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
docker build -t minio-lifecycle-controller:local .
```

CI runs unit tests, validates the Helm chart and builds amd64/arm64 container images on main, pull requests and version tags. On a stable version tag such as `v0.1.0`, CI also publishes a versioned multi-platform Docker image and a version-matched OCI Helm chart to GHCR.

```sh
docker pull ghcr.io/eldarsudden/minio-lifecycle-controller:v0.1.0
helm pull oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller --version 0.1.0
```

No live MinIO deployment is needed for unit tests; perform a staging integration test before production.
