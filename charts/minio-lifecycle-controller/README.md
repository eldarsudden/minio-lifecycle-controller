# Kubernetes / OKD Helm chart

The chart runs one non-root replica using `Recreate`. No cluster API access, special SCC, persistent storage, or RBAC is required. OKD can assign an arbitrary namespace UID via its default restricted SCC. The image is read-only at runtime, all capabilities are dropped, and the metrics service is internal (ClusterIP). Do not start multiple enforcing releases covering the same buckets.

Create a Secret containing your access and secret keys, preferably using your cluster's secret-management tooling. The chart references but does not create credential Secrets. For example, with a pre-existing Secret `minio-lifecycle-credentials` in the target namespace, and a published image (or your own image built from the Dockerfile):

```sh
helm upgrade --install lifecycle oci://ghcr.io/eldarsudden/charts/minio-lifecycle-controller \
  --version 0.1.0 \
  --namespace storage --create-namespace \
  --set existingSecret=minio-lifecycle-credentials \
  --set env.MINIO_ENDPOINT=https://minio.example.com \
  --set image.tag=v0.1.0
```

Version tags publish both the multi-platform Docker image and the matching OCI Helm chart to GHCR. The packaged chart defaults to the release image tag. You can also deploy the local source chart using `./charts/minio-lifecycle-controller` instead of the OCI URL (omit `--version`). Override `image.repository` and `image.tag` for internal registries. The controller defaults to audit if `env.CONTROLLER_MODE` is not set. Enable `enforce` only after observing audit output. For YAML config containing multiple targets, use `env.CONTROLLER_CONFIG_YAML` as a multiline string; do not specify conflicting individual controller ENV overrides or `MINIO_ENDPOINT`. Supply the target credentials via `existingSecret`, `envFrom`, or `extraEnv`.

Use `metrics.enabled=false` to turn off metrics and probes; otherwise the chart configures both probes and port automatically. `metrics.service.enabled=false` disables the metrics Service without disabling probes. If metrics are enabled, check readiness after the first sweep. Custom CA files may be mounted using `extraVolumes` and `extraVolumeMounts`, and `MINIO_CA_FILE` configured in `env`.

```sh
helm lint ./charts/minio-lifecycle-controller
helm template lifecycle ./charts/minio-lifecycle-controller
```
