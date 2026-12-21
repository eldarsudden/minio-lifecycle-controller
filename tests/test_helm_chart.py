import hashlib
import shutil
import tempfile
import subprocess
import unittest
from pathlib import Path

import yaml

from controller import load_config

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts/minio-lifecycle-controller"
HELM = shutil.which("helm")


@unittest.skipUnless(HELM, "Helm is not installed")
class HelmSecretMappingTests(unittest.TestCase):
    def render(self, *args, check=True):
        return subprocess.run(
            [HELM, "template", "lifecycle", str(CHART), *args],
            capture_output=True, text=True, check=check,
        )

    def check_example(self, example, expected_targets):
        values_path = ROOT / "examples" / example
        values = yaml.safe_load(values_path.read_text())
        documents = yaml.safe_load_all(self.render("-f", str(values_path)).stdout)
        deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        entries = {entry["name"]: entry for entry in container["env"]}
        self.assertEqual(len(entries), len(container["env"]))
        self.assertNotIn("envFrom", container)
        env = {name: entry["value"] for name, entry in entries.items() if "value" in entry}
        for name, mapping in values["envs"]["secretMappings"].items():
            expected = {"name": mapping["name"], "key": mapping["keyName"]}
            if "optional" in mapping:
                expected["optional"] = mapping["optional"]
            self.assertEqual(entries[name]["valueFrom"]["secretKeyRef"], expected)
            self.assertNotIn("value", entries[name])
            if not mapping.get("optional"):
                env[name] = "test-only-" + name
        config = load_config(env)
        self.assertEqual(config.mode, "audit")
        self.assertEqual(len(config.policies), 1)
        self.assertIsNone(config.policies[0].days)
        self.assertEqual(config.policies[0].versions, 1)
        self.assertEqual([target.name for target in config.targets], expected_targets)
        self.assertTrue(all(target.region == "us-east-1" for target in config.targets))
        self.assertEqual(len(values["envs"]["secretMappings"]), 2 * len(expected_targets))
        self.assertTrue(all(target.access_key and target.secret_key for target in config.targets))

    def test_single_cluster(self):
        self.check_example("values-singlecluster.yaml", ["minio"])

    def test_multi_cluster(self):
        self.check_example("values-multicluster.yaml", ["prod", "dev"])

    def test_ci_ca_bundle_mount_and_rollout(self):
        bundle = "-----BEGIN CERTIFICATE-----\nTEST-PEM\n-----END CERTIFICATE-----\n"
        with tempfile.TemporaryDirectory() as tmp:
            ca = Path(tmp) / "ca.crt"
            ca.write_text(bundle)
            result = self.render("-f", str(ROOT / "examples/gitlab-ci/values-ci-ca.yaml"),
                                 "--set-file", f"caBundle={ca}")
        docs = list(yaml.safe_load_all(result.stdout))
        cm = next(doc for doc in docs if doc["kind"] == "ConfigMap")
        deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
        pod = deployment["spec"]["template"]
        self.assertEqual(cm["data"]["ca.crt"], bundle)
        self.assertEqual(pod["metadata"]["annotations"]["checksum/ca-bundle"],
                         hashlib.sha256(bundle.encode()).hexdigest())
        self.assertEqual(pod["spec"]["volumes"], [{"name": "controller-ca-bundle",
                         "configMap": {"name": cm["metadata"]["name"]}}])
        container = pod["spec"]["containers"][0]
        self.assertEqual(container["volumeMounts"], [{"name": "controller-ca-bundle",
                         "mountPath": "/etc/minio/ca", "readOnly": True}])
        env = {e["name"]: e.get("value", "test-only") for e in container["env"]}
        cfg = load_config(env)
        self.assertEqual(cfg.targets[0].ca_file, "/etc/minio/ca/ca.crt")
        self.assertEqual(cfg.policies[0].days, 1)

    def test_no_ca_bundle_preserves_secret_mount(self):
        docs = list(yaml.safe_load_all(self.render("-f", str(ROOT / "examples/gitlab-ci/values-minimal.yaml")).stdout))
        self.assertFalse(any(doc["kind"] == "ConfigMap" for doc in docs))
        pod = next(doc for doc in docs if doc["kind"] == "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(pod["volumes"][0]["secret"]["secretName"], "prod-minio")
        self.assertEqual(pod["volumes"][0]["secret"]["items"], [{"key": "ca.crt", "path": "ca.crt"}])

    def test_ca_bundle_coexists_with_existing_secret_mount(self):
        bundle = "-----BEGIN CERTIFICATE-----\nTEST-PEM\n-----END CERTIFICATE-----"
        docs = list(yaml.safe_load_all(self.render("-f", str(ROOT / "examples/gitlab-ci/values-minimal.yaml"),
                            "--set-string", f"caBundle={bundle}",
                            "--set-string", "podAnnotations.example=kept").stdout))
        pod = next(doc for doc in docs if doc["kind"] == "Deployment")["spec"]["template"]
        self.assertEqual(pod["metadata"]["annotations"]["example"], "kept")
        self.assertEqual({v["name"] for v in pod["spec"]["volumes"]}, {"controller-ca-bundle", "minio-ca"})
        self.assertEqual({v["mountPath"] for v in pod["spec"]["containers"][0]["volumeMounts"]},
                         {"/etc/minio/ca", "/etc/minio/tls"})

    def test_ca_bundle_rejects_private_key(self):
        result = self.render("--set-string", "caBundle=-----BEGIN PRIVATE KEY-----", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a private key", result.stderr)

    def test_missing_required_key(self):
        result = self.render("--set", "envs.secretMappings.MINIO_ACCESS_KEY.name=creds", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("keyName", result.stderr)

    def test_conflicting_env(self):
        result = self.render(
            "--set", "env.MINIO_ACCESS_KEY=conflict",
            "--set", "envs.secretMappings.MINIO_ACCESS_KEY.name=creds",
            "--set", "envs.secretMappings.MINIO_ACCESS_KEY.keyName=access",
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts", result.stderr)

    def test_legacy_value_rejected(self):
        result = self.render("--set", "existingSecret=creds", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no longer supported", result.stderr)
