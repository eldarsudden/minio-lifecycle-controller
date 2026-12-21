# Deploy with a shared GitLab CI Helm template

This example uses a shared `.helm-deploy` job that accepts `NEXUS_HELM_REPO_URL`, `HELM_RELEASE`, `HELM_CHART`, `HELM_CHART_VERSION`, `HELM_NAMESPACE`, `HELM_VALUES`, `SOPS_SECRETS_FILE`, and the File variables `KUBE_CONFIG`, `SOPS_AGE_KEY_FILE`, and `CA_CERT`. It expects that job to decrypt/apply SOPS Secrets **before** running `helm upgrade --install`.

## Deployment repository layout

Copy [`.gitlab-ci.yml`](.gitlab-ci.yml) to the root of your GitLab deployment repository and [`values-ci-ca.yaml`](values-ci-ca.yaml) to `deploy/minio-lifecycle/values.yaml`. Replace the include's project/ref/file with the actual location of your shared CI template. Replace example Nexus URLs, MinIO endpoints, namespace, and bucket filters as needed.

```text
.gitlab-ci.yml
deploy/
  minio-lifecycle/
    values.yaml
    secrets/                         # Only encrypted .yaml/.yml files
      prod-minio.secret.enc.yaml
```

The job runs manually on protected branches or tags. The target namespace must already exist, and the kubeconfig account must have the permissions needed to apply Secrets and install the Helm release. The sample uses the 0.5.0 chart and container image from Nexus and starts in `audit` mode.

## Minimal all-bucket retention policy

The [minimal values file using CI CA_CERT](values-ci-ca.yaml) starts with one `prod` endpoint and does not specify bucket filters. It covers every accessible bucket with versioning enabled or suspended. The shared policy applies to all entries under `targets` as more clusters are added:

```yaml
policy:
  noncurrent_days: 1
  noncurrent_versions: "off"
  expiration_days: "off"
```

This makes all non-current versions eligible for expiration after one day, without a count limit or current-object expiration. The scanner performs removals asynchronously. The default configuration uses the `audit` mode; switch to `mode: enforce` only after reviewing the planned policy changes and confirming the data retention requirements. Previous versions may be irreversibly deleted once the policy is enforced. Add a new target with its own credential mapping (and CA if needed) when adding a cluster; the policy remains shared. For a more detailed, filtered two-cluster setup with count-based retention, see the alternative [`values.yaml`](values.yaml).

## GitLab CI/CD variables

Configure these variables for the deployment repository:

| Variable | Type | Purpose |
| --- | --- | --- |
| `KUBE_CONFIG` | File | Kubeconfig with Kubernetes CA and deployment credentials |
| `SOPS_AGE_KEY_FILE` | File | Private age key for decrypting the Kubernetes Secret manifests |
| `CA_CERT` | File (required with `HELM_CA_VALUE_KEY: caBundle`) | PEM trust bundle for Nexus and MinIO endpoints; passed to Helm and mounted by the chart |
| `NEXUS_USERNAME` / `NEXUS_PASSWORD` | Variable (optional) | Credentials for Nexus Helm proxy, if required |
| `SOPS_AGE_RECIPIENTS` | Variable (optional) | Public age recipient(s) for encryption; not needed to decrypt |

Protect sensitive variables and restrict deployments to protected refs and authorized runners. Do not write real credentials or private keys to Git or CI artifacts. The shared template supplies the CI tools image; use an authorized runner with access to that image. If the controller image proxy needs authentication, configure an existing `imagePullSecret` in the same namespace and reference it in `values.yaml` (it can also be provisioned as an additional SOPS Secret before Helm). Kubernetes nodes need to trust the image registry separately.

## Prepare the Secrets before Helm

The default CI CA example references one Secret per MinIO cluster, containing the credentials only. Use [`prod-minio.credentials.secret.yaml.example`](secret-templates/prod-minio.credentials.secret.yaml.example) to create the PROD Secret:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: prod-minio
  namespace: storage
type: Opaque
stringData:
  access-key: REPLACE_WITH_PROD_ACCESS_KEY
  secret-key: REPLACE_WITH_PROD_SECRET_KEY
```

Kubernetes Secret names must be lowercase DNS-compatible names, so use `prod-minio` rather than `PROD_MINIO`. The Helm `envs.secretMappings` entries point to that same Secret with different `keyName` values. The CA is passed separately from CI and does not need to be stored in this Secret.

Copy the placeholder manifest to a protected temporary directory outside the deployment repository as `prod-minio.secret.yaml`. Replace the placeholders with real credentials. Use your shared template's SOPS workflow to encrypt it before committing. For example, with SOPS installed and `SOPS_AGE_RECIPIENTS` set to the CI public age key(s):

```sh
mkdir -p deploy/minio-lifecycle/secrets
sops encrypt --age "$SOPS_AGE_RECIPIENTS" \
  --encrypted-regex '^(data|stringData)$' \
  --input-type yaml --output-type yaml \
  /secure/tmp/prod-minio.secret.yaml \
  > deploy/minio-lifecycle/secrets/prod-minio.secret.enc.yaml
```

Replace `/secure/tmp` with your protected local working directory and adjust the Secret namespace and `HELM_NAMESPACE` together. Never put plaintext files or template placeholders in the `secrets/` directory: `SOPS_SECRETS_FILE` attempts to decrypt every top-level YAML file in it. Commit only the encrypted files and non-sensitive configuration.

## How the CA is passed to the controller

### Option A — CA_CERT from CI (default, chart 0.5.0+)

Configure `CA_CERT` as a GitLab File variable containing a PEM trust bundle for **both Nexus and MinIO**. Set the shared job variable:

```yaml
HELM_CA_VALUE_KEY: "caBundle"
```

The template passes `--ca-file "$CA_CERT"` to Helm for Nexus and `--set-file "caBundle=$CA_CERT"` to the chart. The chart creates a ConfigMap and mounts the PEM at `/etc/minio/ca/ca.crt`. The target in [`values-ci-ca.yaml`](values-ci-ca.yaml) uses `ca_file: /etc/minio/ca/ca.crt`. The controller rolls out automatically when the CA bundle changes. Add other targets with the same `ca_file` if the bundle trusts their certificates too.

Only include public CA certificates in `CA_CERT`, not private keys: a Helm value is stored in release metadata and the chart creates a ConfigMap. If the MinIO endpoints and Nexus already use trusted public certificates, leave `HELM_CA_VALUE_KEY` empty and omit the target `ca_file` (the CI `CA_CERT` can then be omitted if Nexus needs no extra trust). Kubernetes API trust comes from `KUBE_CONFIG` and node trust for the Docker image registry is configured separately.

### Option B — CA stored together with credentials in a Secret

Use [`values-minimal.yaml`](values-minimal.yaml) instead of `values-ci-ca.yaml` and set `HELM_CA_VALUE_KEY: ""`. Use the combined [`prod-minio.secret.yaml.example`](secret-templates/prod-minio.secret.yaml.example) containing `access-key`, `secret-key`, and `ca.crt`. The volume uses `secret.items` to expose only `/etc/minio/tls/ca.crt`; credentials remain environment variables. `CA_CERT` is then needed only if Nexus requires an additional trusted CA.

For the alternative two-cluster setup [`values.yaml`](values.yaml), use its matching [`minio-prod.secret.yaml.example`](secret-templates/minio-prod.secret.yaml.example), [`minio-dev.secret.yaml.example`](secret-templates/minio-dev.secret.yaml.example) and [`minio-ca.secret.yaml.example`](secret-templates/minio-ca.secret.yaml.example) instead; encrypt each Secret separately. Use the same `HELM_CA_VALUE_KEY: ""`.

Do not use `KUBE_MANIFESTS` for required Secrets: the template applies those manifests only after Helm has succeeded. `HELM_SECRETS_VALUES` is not necessary here; Helm receives public configuration and references to Secret keys, while SOPS handles the actual credentials. TLS verification remains enabled in both options.

After a successful deployment, check the controller logs and audit results. Switch `mode: audit` to `mode: enforce` only when the intended lifecycle changes, exclusions, and retention requirements have been reviewed. Eligible old versions may be permanently deleted after enforcement.
