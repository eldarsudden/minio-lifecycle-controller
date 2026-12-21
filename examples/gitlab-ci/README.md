# Deploy with a shared GitLab CI Helm template

This example uses a shared `.helm-deploy` job that accepts `NEXUS_HELM_REPO_URL`, `HELM_RELEASE`, `HELM_CHART`, `HELM_CHART_VERSION`, `HELM_NAMESPACE`, `HELM_VALUES`, `SOPS_SECRETS_FILE`, and the File variables `KUBE_CONFIG`, `SOPS_AGE_KEY_FILE`, and `CA_CERT`. It expects that job to decrypt/apply SOPS Secrets **before** running `helm upgrade --install`.

## Deployment repository layout

Copy [`.gitlab-ci.yml`](.gitlab-ci.yml) to the root of your GitLab deployment repository and [`values.yaml`](values.yaml) to `deploy/minio-lifecycle/values.yaml`. Replace the include's project/ref/file with the actual location of your shared CI template. Replace example Nexus URLs, MinIO endpoints, namespace, and bucket filters as needed.

```text
.gitlab-ci.yml
deploy/
  minio-lifecycle/
    values.yaml
    secrets/                         # Only encrypted .yaml/.yml files
      minio-prod.secret.enc.yaml
      minio-dev.secret.enc.yaml
      minio-ca.secret.enc.yaml
```

The job runs manually on protected branches or tags. The target namespace must already exist, and the kubeconfig account must have the permissions needed to apply Secrets and install the Helm release. The sample uses the existing 0.4.0 chart and container image from Nexus and starts in `audit` mode.

## GitLab CI/CD variables

Configure these variables for the deployment repository:

| Variable | Type | Purpose |
| --- | --- | --- |
| `KUBE_CONFIG` | File | Kubeconfig with Kubernetes CA and deployment credentials |
| `SOPS_AGE_KEY_FILE` | File | Private age key for decrypting the Kubernetes Secret manifests |
| `CA_CERT` | File (optional) | PEM trust bundle for the Nexus Helm endpoint; not automatically mounted into the MinIO pod |
| `NEXUS_USERNAME` / `NEXUS_PASSWORD` | Variable (optional) | Credentials for Nexus Helm proxy, if required |
| `SOPS_AGE_RECIPIENTS` | Variable (optional) | Public age recipient(s) for encryption; not needed to decrypt |

Protect sensitive variables and restrict deployments to protected refs and authorized runners. Do not write real credentials or private keys to Git or CI artifacts. The shared template supplies the CI tools image; use an authorized runner with access to that image. If the controller image proxy needs authentication, configure an existing `imagePullSecret` in the same namespace and reference it in `values.yaml` (it can also be provisioned as an additional SOPS Secret before Helm). Kubernetes nodes need to trust the image registry separately.

## Prepare the Secrets before Helm

The example references three existing Secrets. Start from the placeholder files in [`secret-templates`](secret-templates/) and copy them to a protected temporary directory outside the deployment repository, removing the `.example` extension. Fill in the credentials and complete CA PEM bundles. If both clusters use the same CA, the two PEM files may contain the same bundle. If public HTTPS certificates are already trusted by the controller, omit the `minio-ca` Secret, `extraVolumes`, `extraVolumeMounts`, and both `ca_file` entries.

Use your shared template's SOPS workflow to encrypt the filled manifests before committing them. For example, with SOPS installed and `SOPS_AGE_RECIPIENTS` set to the CI public age key(s):

```sh
mkdir -p deploy/minio-lifecycle/secrets
for name in minio-prod minio-dev minio-ca; do
  sops encrypt --age "$SOPS_AGE_RECIPIENTS" \
    --encrypted-regex '^(data|stringData)$' \
    --input-type yaml --output-type yaml \
    "/secure/tmp/${name}.secret.yaml" \
    > "deploy/minio-lifecycle/secrets/${name}.secret.enc.yaml"
done
```

Replace `/secure/tmp` with your protected local working directory and adjust the Secret namespaces and `HELM_NAMESPACE` together. Never put plaintext files or template placeholders in the `secrets/` directory: `SOPS_SECRETS_FILE` attempts to decrypt every top-level YAML file in it. Commit only the encrypted files and non-sensitive configuration.

## How the CA is passed to the controller

There are two independent HTTPS connections:

- The GitLab runner uses `CA_CERT` with Helm's `--ca-file` to access the Nexus Helm repository. Kubernetes API trust comes from `KUBE_CONFIG`.
- The controller uses the `minio-ca` Kubernetes Secret. The chart mounts it as `/etc/minio/tls` using `extraVolumes` and `extraVolumeMounts`; each target's `ca_file` points to its PEM file.

`HELM_CA_VALUE_KEY` is intentionally empty: this chart expects an existing mounted Secret, not a PEM body injected directly into a Helm value. Do not use `KUBE_MANIFESTS` for these required Secrets, since the template applies those manifests only after Helm has succeeded. `HELM_SECRETS_VALUES` is not necessary here; Helm receives public configuration and references to Secret keys, while SOPS handles the actual credentials and CA bundle. TLS verification remains enabled.

After a successful deployment, check the controller logs and audit results. Switch `mode: audit` to `mode: enforce` only when the intended lifecycle changes, exclusions, and retention requirements have been reviewed. Eligible old versions may be permanently deleted after enforcement.
