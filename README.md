# MinIO Lifecycle Controller

Lightweight, standalone daemon that continuously reconciles bucket lifecycle policies through S3-compatible MinIO APIs. No Kubernetes, UI, database, or Docker socket required.

## Behavior

- Discover existing and newly created buckets on each sweep.
- Reconcile independent policy types:
  - **Non-current versions**: one enabled, bucket-wide `NoncurrentVersionExpiration` with `NoncurrentDays`, `NewerNoncurrentVersions`, or both (default: one day, no version count limit).
  - **Current objects**: optional `Expiration.Days` (disabled by default).
  - **Expired delete markers**: optional `Expiration.ExpiredObjectDeleteMarker` (disabled by default), combined with the managed non-current expiry rule when compatible.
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

### 1. Add the Helm repository

The chart is available as a classic Helm repository on GitHub Pages:

```bash
helm repo add minio-lifecycle https://eldarsudden.github.io/minio-lifecycle-controller/
helm repo update
helm search repo minio-lifecycle/minio-lifecycle-controller --versions
```

It is also available as an OCI chart at `oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller`.

### 2. Create the credential Secret

Use a dedicated MinIO service account with the [IAM permissions](#iam-permissions) below. Create the namespace and provision a Secret in that namespace using your secret-management tooling or a private environment file containing `MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY`.

```bash
kubectl create namespace storage
kubectl -n storage create secret generic minio-lifecycle-credentials \
  --from-env-file=/secure/path/minio-credentials.env
```

Skip namespace creation if it already exists. The chart maps individual keys of existing Secrets through `envs.secretMappings`; it does not create credential Secrets. Do not commit credentials or pass them in Helm values.

### 3. Configure and install

Save the following as `values.yaml` (or use [values-singlecluster.yaml](examples/values-singlecluster.yaml)) and replace the endpoint and bucket patterns with your own. The endpoint must be the MinIO S3 API, not the web console.

```yaml
envs:
  secretMappings:
    MINIO_ACCESS_KEY:
      name: minio-lifecycle-credentials
      keyName: MINIO_ACCESS_KEY
    MINIO_SECRET_KEY:
      name: minio-lifecycle-credentials
      keyName: MINIO_SECRET_KEY

env:
  MINIO_ENDPOINT: "https://minio.example.com"
  CONTROLLER_MODE: "audit"
  CONTROLLER_INTERVAL_SECONDS: "300"
  CONTROLLER_TIMEOUT_SECONDS: "30"
  CONTROLLER_NONCURRENT_DAYS: "off"
  CONTROLLER_NONCURRENT_VERSIONS: "1"
  CONTROLLER_EXPIRATION_DAYS: "off"
  CONTROLLER_EXPIRATION_SCOPE: "versioned"
  CONTROLLER_INCLUDE_BUCKETS: "*"
  CONTROLLER_EXCLUDE_BUCKETS: "backups-*,velero-*,critical-*"

metrics:
  enabled: true
  port: 9090
  service:
    enabled: true
```

In this example, the controller audits non-current versions with a retention count of one previous version per object (no age condition) and does not manage current-object expiration. It scans enabled and suspended versioned buckets by default, excluding the listed patterns. For an internal HTTP-only S3 endpoint, explicitly opt in with `CONTROLLER_ALLOW_INSECURE_HTTP: "true"`; prefer HTTPS in production.

Install or upgrade using the classic Helm repository:

```bash
helm upgrade --install lifecycle minio-lifecycle/minio-lifecycle-controller \
  --version 0.6.1 --namespace storage -f values.yaml
```

Alternatively, use the same values with the OCI chart:

```bash
helm upgrade --install lifecycle oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller \
  --version 0.6.1 --namespace storage -f values.yaml
```

The packaged chart uses the matching container image release by default. Override `image.repository`, `image.tag`, and optionally `imagePullSecrets` if you mirror the image to a private registry.

### 4. Check the audit and enable enforcement

```bash
kubectl -n storage rollout status deployment/lifecycle-minio-lifecycle-controller
kubectl -n storage logs -f deployment/lifecycle-minio-lifecycle-controller
```

Readiness indicates that a complete sweep succeeded; audit drift alone is not a readiness failure. Review the audit results and verify the included buckets, retention policies, backups and object lock requirements.

Only after approval of the lifecycle changes, grant `s3:PutLifecycleConfiguration` to the dedicated account, set `CONTROLLER_MODE: "enforce"` in your values file, and rerun the same Helm upgrade command. **Existing eligible object versions may be permanently deleted by MinIO after enforcement.** Disabling a controller policy or uninstalling the chart does not remove lifecycle rules already installed in MinIO.

The deployment uses a single replica with the Recreate strategy. Do not run overlapping enforcing releases or other lifecycle writers against the same buckets.

### Additional Helm options

| Helm value | Purpose |
| --- | --- |
| `env` | Configuration variables from the [Configuration](#configuration) table |
| `envs.secretMappings` | Map each environment variable to a specific key in an existing same-namespace Secret (`name`, `keyName`, optional `optional: true`) |
| `env.CONTROLLER_CONFIG_YAML` | Multiline configuration, including multiple MinIO targets (see [example](#multiline-yaml-through-env)) |
| `caBundle` | Optional PEM trust bundle mounted at `/etc/minio/ca/ca.crt` (supports Helm `--set-file`) |
| `extraVolumes`, `extraVolumeMounts` | Read-only config or [custom CA certificate mounts](#custom-ca-certificate-tls) |
| `metrics.enabled` | Enable metrics and health/readiness probes (default: true) |
| `metrics.service.enabled` | Enable the internal ClusterIP metrics Service (default: true) |
| `resources`, `nodeSelector`, `tolerations`, `affinity` | Resource and scheduling configuration |

### Multiple MinIO clusters (prod and dev)

A single controller can reach several independent MinIO S3 endpoints. Use the ready-to-edit [values-multicluster.yaml](examples/values-multicluster.yaml) with one credential Secret per target. The `envs.secretMappings` syntax follows [Kafbat UI](https://github.com/kafbat/helm-charts/blob/main/charts/kafka-ui/values.yaml): each environment variable maps to a Secret `name` and `keyName`. The Secret key names may differ from the environment variable names. Only the referenced keys are injected.

Create the Secrets in the controller's namespace from two separate private credential files (or provision them with your secret-management tooling):

```bash
kubectl -n storage create secret generic minio-prod-credentials \
  --from-env-file=/secure/path/minio-prod.env
kubectl -n storage create secret generic minio-dev-credentials \
  --from-env-file=/secure/path/minio-dev.env
```

The complete Helm values are:

```yaml
# Map each environment variable to a key in an existing Secret.
envs:
  secretMappings:
    PROD_MINIO_ACCESS_KEY:
      name: minio-prod-credentials
      keyName: MINIO_ACCESS_KEY
    PROD_MINIO_SECRET_KEY:
      name: minio-prod-credentials
      keyName: MINIO_SECRET_KEY
    DEV_MINIO_ACCESS_KEY:
      name: minio-dev-credentials
      keyName: MINIO_ACCESS_KEY
    DEV_MINIO_SECRET_KEY:
      name: minio-dev-credentials
      keyName: MINIO_SECRET_KEY

env:
  CONTROLLER_CONFIG_YAML: |
    mode: audit
    interval_seconds: 300
    timeout_seconds: 30
    policy:
      noncurrent_days: "off"
      noncurrent_versions: 1
      expiration_days: "off"
      expiration_scope: versioned
      versioning_statuses: [Enabled, Suspended]
    include_buckets: ["*"]
    exclude_buckets: ["backups-*", "velero-*"]
    targets:
      - name: prod
        endpoint: https://minio-prod.example.com
        access_key_env: PROD_MINIO_ACCESS_KEY
        secret_key_env: PROD_MINIO_SECRET_KEY
        exclude_buckets: ["critical-*"]
      - name: dev
        endpoint: https://minio-dev.example.com
        access_key_env: DEV_MINIO_ACCESS_KEY
        secret_key_env: DEV_MINIO_SECRET_KEY
        include_buckets: ["dev-*", "test-*"]

metrics:
  enabled: true
  port: 9090
  service:
    enabled: true
```

Install or upgrade using the same Helm repository and the multi-cluster values file:

```bash
helm upgrade --install lifecycle minio-lifecycle/minio-lifecycle-controller \
  --version 0.6.1 --namespace storage -f examples/values-multicluster.yaml
```

Replace the example endpoints and bucket patterns first. Use the S3 API origins reachable from the Kubernetes pod. The sample starts in audit mode across both targets. Both use a shared non-current retention policy of one previous version per object, with current-object expiration unmanaged. Global exclusions apply to both targets; production additionally excludes `critical-*`, and development includes only `dev-*` and `test-*`. Exclusions win over inclusions.

The global mode, interval, and lifecycle policy apply to every configured target. To enforce different retention periods or modes on different clusters, use separate, non-overlapping Helm releases. When switching from a single-target configuration, remove `env.MINIO_ENDPOINT` and any conflicting individual controller environment variables. When upgrading from chart 0.1.0, use `--reset-values` with a complete new values file: the old `existingSecret`, `envFrom` and `extraEnv` options have been removed. Chart 0.3.0 accepts Access Key and Secret Key only; when upgrading from earlier releases, pass the refreshed values file with `--reset-values`. After reviewing audit results for **all** targets, set `mode: enforce` inside the YAML and rerun the upgrade only if the resulting lifecycle changes are intended.

For more details, see the [chart README](charts/minio-lifecycle-controller/README.md) and [default values](charts/minio-lifecycle-controller/values.yaml).

### Custom CA certificate (TLS)

If a MinIO endpoint uses a private or internal certificate authority, mount its CA certificate (or PEM bundle) from an existing Kubernetes Secret. The Secret must be in the controller's namespace. `MINIO_CA_FILE` is a filesystem path inside the container, **not** the certificate contents; do not inject the PEM value through `envs.secretMappings`. If no CA file is configured, the controller uses the system trust store. A custom CA file supplies the trust bundle for that target, and TLS hostname and certificate validation remain enabled.

#### CA supplied by CI or Helm `--set-file`

Starting with chart 0.5.0, you can pass the PEM CA bundle directly through the Helm `caBundle` value, without creating a CA Secret. The chart creates a ConfigMap and mounts its `ca.crt` read-only at `/etc/minio/ca/ca.crt`. A changed bundle triggers a controller rollout. Use `env.MINIO_CA_FILE: /etc/minio/ca/ca.crt` for a single ENV-configured endpoint, or `ca_file: /etc/minio/ca/ca.crt` in each relevant YAML target. For example:

```bash
helm upgrade --install lifecycle minio-lifecycle/minio-lifecycle-controller \
  --version 0.6.1 --namespace storage -f values.yaml \
  --set-file caBundle=./ca.crt
```

With the [GitLab CI example](examples/gitlab-ci/README.md), configure `CA_CERT` as a GitLab File variable and set `HELM_CA_VALUE_KEY: caBundle`. Use a PEM bundle that trusts both Nexus and the intended MinIO endpoints, as the shared template also passes the same file to Helm's `--ca-file`. Only put public CA certificates in this value, never private keys or credentials: Helm stores values in its release history and the chart creates a ConfigMap. Separate mounted Secrets are still supported for per-cluster CA bundles.

#### Single MinIO cluster

Create a Secret from the CA certificate in PEM format:

```bash
kubectl -n storage create secret generic minio-ca \
  --from-file=ca.crt=./ca.crt
```

Merge these settings into your existing `values.yaml` (keep the endpoint, credential mappings and policy settings):

```yaml
env:
  MINIO_CA_FILE: /etc/minio/tls/ca.crt

extraVolumes:
  - name: minio-ca
    secret:
      secretName: minio-ca

extraVolumeMounts:
  - name: minio-ca
    mountPath: /etc/minio/tls
    readOnly: true
```

The Secret key `ca.crt` is mounted as `/etc/minio/tls/ca.crt`. The chart references the existing Secret; it does not create it.

#### Multiple MinIO clusters with different CAs

Create one Secret containing both PEM files (if all targets use the same CA, the same mounted file can be reused):

```bash
kubectl -n storage create secret generic minio-multicluster-ca \
  --from-file=prod-ca.crt=./prod-ca.crt \
  --from-file=dev-ca.crt=./dev-ca.crt
```

Add these top-level sections to `values-multicluster.yaml`:

```yaml
extraVolumes:
  - name: minio-ca
    secret:
      secretName: minio-multicluster-ca

extraVolumeMounts:
  - name: minio-ca
    mountPath: /etc/minio/tls
    readOnly: true
```

Inside the existing `env.CONTROLLER_CONFIG_YAML` block, add each target's `ca_file` as shown below. Leave its other settings, including the global lifecycle policy and bucket filters, intact. `MINIO_CA_FILE` is used only for single-target ENV configuration; in multi-target YAML use `ca_file` per target.

```yaml
targets:
  - name: prod
    endpoint: https://minio-prod.example.com
    access_key_env: PROD_MINIO_ACCESS_KEY
    secret_key_env: PROD_MINIO_SECRET_KEY
    ca_file: /etc/minio/tls/prod-ca.crt
  - name: dev
    endpoint: https://minio-dev.example.com
    access_key_env: DEV_MINIO_ACCESS_KEY
    secret_key_env: DEV_MINIO_SECRET_KEY
    ca_file: /etc/minio/tls/dev-ca.crt
```

Run the same Helm upgrade command with the updated values file and check readiness and logs. A missing Secret/key or an invalid/untrusted certificate prevents a successful connection. Use a PEM bundle containing the required CA chain, not a private key, and keep the HTTPS endpoint hostname consistent with the server certificate.

### GitLab CI deployment through Nexus and SOPS

Use the [GitLab CI deployment example](examples/gitlab-ci/README.md) with a shared `.helm-deploy` template. It installs the chart and image through Nexus, applies SOPS-encrypted MinIO credential Secrets before Helm, mounts the CA bundle supplied by CI (or by an existing Secret), and keeps normal Helm values free of credentials. Start with the [CI-provided CA values file](examples/gitlab-ci/values-ci-ca.yaml) for one target and one-day retention across all versioned buckets, or use the Secret-mounted minimal values or full multi-cluster example.

### Uninstall

To uninstall the controller (without undoing existing MinIO lifecycle rules):

```bash
helm uninstall lifecycle --namespace storage
```

## Configuration

All settings can be supplied through environment variables. No config file is necessary. For one target:

| ENV | Default | Description |
|---|---|---|
| MINIO_ENDPOINT | required | S3 API origin, e.g. https://minio.example.com |
| MINIO_ACCESS_KEY | required | Access key |
| MINIO_SECRET_KEY | required | Secret key |
| MINIO_REGION | us-east-1 | Optional S3 signing region; override only if MinIO is configured differently |
| MINIO_TARGET_NAME | minio | Target label |
| MINIO_CA_FILE | unset | Path to custom trusted CA PEM, if needed |
| CONTROLLER_MODE | audit | audit or enforce |
| CONTROLLER_INTERVAL_SECONDS | 300 | Seconds between sweeps |
| CONTROLLER_TIMEOUT_SECONDS | 30 | Timeout per S3 request |
| CONTROLLER_NONCURRENT_DAYS | 1 (off if a count is configured) | Age threshold in days; positive integer or `off` |
| CONTROLLER_NONCURRENT_VERSIONS | off | Number of most recent non-current versions to retain (1–100), or `off` |
| CONTROLLER_EXPIRATION_DAYS | off | Positive integer, or off to disable |
| CONTROLLER_EXPIRE_DELETE_MARKER | false | Ensure an expired-delete-marker cleanup rule on selected versioned buckets |
| CONTROLLER_EXPIRATION_SCOPE | versioned | versioned or all |
| CONTROLLER_VERSIONING_STATUSES | Enabled,Suspended | Managed states for versioned policies |
| CONTROLLER_RULE_ID_PREFIX | minio-lifecycle-controller | ID prefix when creating a rule |
| CONTROLLER_INCLUDE_BUCKETS | * | Comma-separated glob patterns |
| CONTROLLER_EXCLUDE_BUCKETS | empty | Comma-separated glob patterns; excludes win |
| CONTROLLER_ALLOW_INSECURE_HTTP | false | Explicit opt-in for plaintext HTTP |
| CONTROLLER_METRICS_HOST | 0.0.0.0 | Metrics bind address |
| CONTROLLER_METRICS_PORT | 9090 | Set to 0 to disable HTTP endpoints |

## Non-current version retention

Choose age-based retention, a fixed number of previous versions, or both. The count excludes the current version and applies to each object independently. A count-only rule is a MinIO extension; confirm your MinIO server supports it before enabling enforcement. The scanner applies expiration asynchronously.

| Goal | `noncurrent_days` | `noncurrent_versions` |
| --- | --- | --- |
| Age only (original default) | `1` | `"off"` |
| Keep one previous version regardless of its age | `"off"` | `1` |
| Keep three previous versions; expire older ones after seven days | `7` | `3` |

For the count-only policy in a single-cluster Helm values file:

```yaml
env:
  CONTROLLER_NONCURRENT_DAYS: "off"
  CONTROLLER_NONCURRENT_VERSIONS: "1"
  CONTROLLER_EXPIRATION_DAYS: "off"
```

In `CONTROLLER_CONFIG_YAML` (for example, in the multi-cluster Helm values), use:

```yaml
policy:
  noncurrent_days: "off"
  noncurrent_versions: 1
  expiration_days: "off"
```

If only `noncurrent_versions` is supplied and no explicit `noncurrent_days` is present, the controller omits the age condition. If both are explicitly set to positive numbers, it writes both conditions into the same lifecycle rule: a non-current version must be older than the retained count and meet the age threshold to become eligible for expiration. Both `off` disables management of the non-current action (at least one policy must remain enabled); it does not delete existing rules from the bucket.

For `noncurrent_versions: 1` with age disabled, the managed XML action is:

```xml
<NoncurrentVersionExpiration>
  <NewerNoncurrentVersions>1</NewerNoncurrentVersions>
</NoncurrentVersionExpiration>
```

The current version and the most recent non-current version remain outside this action's expiry scope; additional older versions can be permanently deleted. Start in `audit` and verify excluded buckets, backups, and retention requirements before switching to `enforce`.

## Expired delete marker cleanup

Starting with version 0.6.0, set `policy.expire_delete_marker: true` in the YAML configuration, or set
`CONTROLLER_EXPIRE_DELETE_MARKER=true` through the environment. The controller
ensures bucket-wide cleanup for delete markers that are the only remaining
version of an object. Starting with 0.6.1, if a managed non-current expiry rule has no conflicting
`Expiration` action, the controller puts both actions in that rule, preserving
its ID, filter and other actions. On upgrade from 0.6.0, it moves the
controller-owned standalone delete-marker action into the compatible rule,
removing the old rule only if it has no other actions. Existing independently
configured bucket-wide cleanup rules and scoped rules are preserved.

If non-current expiry is unmanaged or the managed rule already has an
incompatible `Expiration` action (such as `Days` or `Date`), a separate
cleanup rule is still necessary: S3 does not permit those fields together with
`ExpiredObjectDeleteMarker`. The controller reports drift in audit mode and
writes changes in enforce mode. Setting the option back to `false` stops
reconciliation of this action without removing existing rules.

```yaml
policy:
  noncurrent_days: 1
  noncurrent_versions: "off"
  expiration_days: "off"
  expire_delete_marker: true
```

MinIO applies these rules asynchronously. The one-day threshold applies to
non-current data versions. The delete marker becomes eligible once it is the
only remaining version. MinIO's all-version expiration is a separate action
that can permanently remove the current version and its history.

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
      noncurrent_versions: "off"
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

The same content may optionally be read from a mounted file using `CONTROLLER_CONFIG_FILE`. File and YAML ENV are mutually exclusive. Individual controller ENV settings override YAML settings. Targets in YAML use explicitly named credential environment variables; a separate `MINIO_ENDPOINT` is mutually exclusive with the targets list. Each target defaults to the S3 signing region `us-east-1`. Set a target-specific `region` only if that MinIO server uses a different region. You can also set `ca_file`, `allow_insecure_http`, and include/exclude glob lists. Global and target inclusion filters must both match; any matching exclusion wins.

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

CI runs unit tests, validates the Helm chart and builds amd64/arm64 container images on main, pull requests and version tags. On a stable version tag such as `v0.6.1`, CI also publishes a versioned multi-platform Docker image and a version-matched OCI Helm chart to GHCR.

```sh
docker pull ghcr.io/eldarsudden/minio-lifecycle-controller:v0.6.1
helm pull oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller --version 0.6.1
```

No live MinIO deployment is needed for unit tests; perform a staging integration test before production.
