# Kubernetes / OKD Helm chart

The chart runs one non-root replica using `Recreate`. No cluster API access, special SCC, persistent storage, or RBAC is required. OKD can assign an arbitrary namespace UID via its default restricted SCC. The image is read-only at runtime, all capabilities are dropped, and the metrics service is internal (ClusterIP). Do not start multiple enforcing releases covering the same buckets.

## Credentials

Create a Secret containing your access and secret keys, preferably using your cluster's secret-management tooling. The chart references but does not create credential Secrets. Map environment variables to existing Secret keys with the Kafbat-style `envs.secretMappings` interface. For example, save this as `values.yaml`:

```yaml
envs:
  secretMappings:
    MINIO_ACCESS_KEY:
      name: minio-lifecycle-credentials
      keyName: access-key
    MINIO_SECRET_KEY:
      name: minio-lifecycle-credentials
      keyName: secret-key

env:
  MINIO_ENDPOINT: https://minio.example.com
  CONTROLLER_MODE: audit
```

In this example, the Secret must contain `access-key` and `secret-key`. Every mapping generates an individual Kubernetes `secretKeyRef`. The `name` and `keyName` fields are required for each entry, and `optional: true` allows a missing Secret/key for optional credentials. Do not define the same environment variable under `env` and `envs.secretMappings`.

```sh
helm upgrade --install lifecycle oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller \
  --version 0.5.0 --namespace storage --create-namespace -f values.yaml
```

Version tags publish both the multi-platform Docker image and the matching OCI Helm chart to GHCR. The packaged chart defaults to the release image tag. You can also deploy the local source chart using `./charts/minio-lifecycle-controller` instead of the OCI URL (omit `--version`). Override `image.repository` and `image.tag` for internal registries. The controller defaults to audit if `env.CONTROLLER_MODE` is not set. Enable `enforce` only after observing audit output.

For several MinIO endpoints, use `env.CONTROLLER_CONFIG_YAML` as a multiline string; do not specify conflicting individual controller ENV overrides or `MINIO_ENDPOINT`. See the complete [multi-cluster Helm values](../../examples/values-multicluster.yaml) and [installation instructions](../../README.md#multiple-minio-clusters-prod-and-dev).

For count-only non-current retention, set `env.CONTROLLER_NONCURRENT_DAYS: "off"` and `env.CONTROLLER_NONCURRENT_VERSIONS: "1"` (or `noncurrent_days: "off"` and `noncurrent_versions: 1` in the YAML policy). See [retention modes](../../README.md#non-current-version-retention).

**Upgrading to 0.3.0:** credentials use Access Key and Secret Key only. Use the updated examples and `--reset-values` with a complete values file.

**Upgrading from 0.1.0:** `existingSecret`, `envFrom` and `extraEnv` have been removed. Migrate Secret references to `envs.secretMappings`, plain environment values to `env`, and pass a complete new values file using `--reset-values`.

Use `metrics.enabled=false` to turn off metrics and probes; otherwise the chart configures both probes and port automatically. `metrics.service.enabled=false` disables the metrics Service without disabling probes. If metrics are enabled, check readiness after the first sweep.

## Custom CA certificate

Set `caBundle` to a PEM CA bundle, e.g. `--set-file caBundle=./ca.crt`. The chart creates a ConfigMap, mounts `/etc/minio/ca/ca.crt` read-only, and rolls out the Pod when the bundle changes. Set `env.MINIO_CA_FILE` or target `ca_file` to that path. With the shared GitLab CI template, use `CA_CERT` (File variable) and `HELM_CA_VALUE_KEY: caBundle`. Pass public CA certificates only, never private keys.

Alternatively, use an existing Secret:

Create a Kubernetes Secret with the PEM CA certificate in the release namespace:

```sh
kubectl -n storage create secret generic minio-ca --from-file=ca.crt=./ca.crt
```

Merge the following into the existing Helm values:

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

`MINIO_CA_FILE` is the path to the mounted file, not its contents. For multi-cluster YAML, set `ca_file` per target instead of `MINIO_CA_FILE`. See the [complete single- and multi-cluster CA examples](https://github.com/eldarsudden/minio-lifecycle-controller#custom-ca-certificate-tls). TLS verification remains enabled.

```sh
helm lint ./charts/minio-lifecycle-controller
helm template lifecycle ./charts/minio-lifecycle-controller
```
