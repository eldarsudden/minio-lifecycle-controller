import collections
import dataclasses
import threading
import unittest
import xml.etree.ElementTree as ET

from controller import (
    ConfigError, Conflict, Metrics, Policy, S3Error, children, fingerprint,
    load_config, new_root, parse_lifecycle, plan, reconcile_bucket, sweep, value,
)

P = Policy("noncurrent", 1, "guard-noncurrent")
C = Policy("current", 30, "guard-current")


def xml(*rules):
    return parse_lifecycle(("<LifecycleConfiguration>" + "".join(rules) +
                            "</LifecycleConfiguration>").encode())


def rule(id, action, filter="", status="Enabled"):
    return f"<Rule><ID>{id}</ID><Status>{status}</Status>{filter}{action}</Rule>"


def noncurrent(days, keep=None):
    k = "" if keep is None else f"<NewerNoncurrentVersions>{keep}</NewerNoncurrentVersions>"
    return f"<NoncurrentVersionExpiration><NoncurrentDays>{days}</NoncurrentDays>{k}</NoncurrentVersionExpiration>"


def current(days):
    return f"<Expiration><Days>{days}</Days></Expiration>"


def env(**extra):
    return dict(MINIO_ENDPOINT="https://minio.example.test", MINIO_ACCESS_KEY="fake",
                MINIO_SECRET_KEY="not-real", **extra)


class FakeClient:
    def __init__(self, root=None, version="Enabled"):
        self.root = root if root is not None else new_root()
        self.version = version
        self.writes = 0
        self.gets = 0
    def list_buckets(self):
        return ["example"]
    def versioning(self, _):
        return self.version
    def lifecycle(self, _):
        self.gets += 1
        return ET.fromstring(ET.tostring(self.root))
    def put(self, _, root):
        self.writes += 1
        self.root = root


class PolicyTests(unittest.TestCase):
    def test_create_and_idempotent(self):
        result, changes = plan(new_root(), [P, C])
        self.assertEqual(changes, [P.rule_id, C.rule_id])
        self.assertEqual(plan(result, [P, C])[1], [])
        self.assertEqual(len(children(result, "Rule")), 2)

    def test_update_existing_other_id(self):
        old = xml(rule("old", noncurrent(14)))
        new, changed = plan(old, [P])
        self.assertEqual(changed, ["old"])
        self.assertEqual(value(children(new[0], P.action)[0], P.day_field), "1")
        self.assertEqual(value(new[0], "ID"), "old")

    def test_merge_and_deduplicate_with_other_actions(self):
        marker = "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"
        transition = "<Transition><Days>90</Days><StorageClass>WARM</StorageClass></Transition>"
        old = xml(rule("primary", noncurrent(1) + transition),
                  rule("scoped", noncurrent(90) + current(12), "<Filter><Prefix>logs/</Prefix></Filter>"),
                  rule("duplicate", noncurrent(3)),
                  rule("marker", marker))
        new, changes = plan(old, [P])
        self.assertEqual(set(changes), {"scoped", "duplicate"})
        by_id = {value(r, "ID"): r for r in new}
        self.assertEqual(set(by_id), {"primary", "scoped", "marker"})
        self.assertEqual(fingerprint(by_id["primary"]), fingerprint(old[0]))
        self.assertEqual(fingerprint(by_id["marker"]), fingerprint(old[3]))
        self.assertEqual(value(children(by_id["scoped"], "Expiration")[0], "Days"), "12")
        self.assertEqual(sum(len(children(r, P.action)) for r in new), 1)
        self.assertEqual(plan(new, [P])[1], [])
        self.assertEqual(len(old), 4, "input XML not mutated")

    def test_scoped_only_replaced_without_losing_filter_of_other_action(self):
        old = xml(rule("scoped", noncurrent(2) + current(99),
                       "<Filter><Prefix>logs/</Prefix></Filter>"))
        new, _ = plan(old, [P])
        self.assertEqual(value(children(new[0], "Filter")[0], "Prefix"), "logs/")
        self.assertEqual(value(children(new[0], "Expiration")[0], "Days"), "99")
        self.assertEqual(value(new[1], "ID"), P.rule_id)

    def test_disabled_rule_mixed_not_enabled(self):
        old = xml(rule("disabled", noncurrent(1) + current(5), status="Disabled"))
        new, _ = plan(old, [P])
        self.assertEqual(value(new[0], "Status"), "Disabled")
        self.assertEqual(len(children(new[0], P.action)), 0)
        self.assertEqual(value(new[1], "Status"), "Enabled")

    def test_newer_retention_removed(self):
        new, _ = plan(xml(rule("old", noncurrent(1, 3))), [P])
        self.assertFalse(children(children(new[0], P.action)[0], "NewerNoncurrentVersions"))

    def test_count_only_rule_and_readback(self):
        policy = Policy("noncurrent", None, "guard-noncurrent", 1)
        result, changes = plan(new_root(), [policy])
        action = children(result[0], policy.action)[0]
        self.assertEqual(changes, [policy.rule_id])
        self.assertFalse(children(action, "NoncurrentDays"))
        self.assertEqual(value(action, "NewerNoncurrentVersions"), "1")
        self.assertEqual(plan(result, [policy])[1], [])
        # MinIO can normalize an absent day limit to zero on readback.
        self.assertEqual(plan(xml(rule("old", noncurrent(0, 1))), [policy])[1], [])

    def test_both_limits_in_one_action(self):
        policy = Policy("noncurrent", 7, "guard-noncurrent", 3)
        result, changes = plan(xml(rule("old", noncurrent(1, 5))), [policy])
        action = children(result[0], policy.action)[0]
        self.assertEqual(changes, ["old"])
        self.assertEqual(value(action, "NoncurrentDays"), "7")
        self.assertEqual(value(action, "NewerNoncurrentVersions"), "3")
        self.assertEqual(plan(result, [policy])[1], [])

    def test_count_only_replaces_age_and_deduplicates(self):
        policy = Policy("noncurrent", None, "guard-noncurrent", 1)
        old = xml(rule("old", noncurrent(7)),
                  rule("scoped", noncurrent(2, 3) + current(12), "<Filter><Prefix>logs/</Prefix></Filter>"))
        result, changes = plan(old, [policy])
        self.assertEqual(set(changes), {"old", "scoped"})
        action = children(result[0], policy.action)[0]
        self.assertFalse(children(action, "NoncurrentDays"))
        self.assertEqual(value(action, "NewerNoncurrentVersions"), "1")
        self.assertEqual(value(children(result[1], "Expiration")[0], "Days"), "12")
        self.assertEqual(plan(result, [policy])[1], [])

    def test_duplicate_count_fields_reconciled(self):
        policy = Policy("noncurrent", None, "guard-noncurrent", 1)
        action = "<NoncurrentVersionExpiration><NewerNoncurrentVersions>1</NewerNoncurrentVersions><NewerNoncurrentVersions>2</NewerNoncurrentVersions></NoncurrentVersionExpiration>"
        result, changes = plan(xml(rule("old", action)), [policy])
        self.assertEqual(changes, ["old"])
        self.assertEqual(len(children(children(result[0], policy.action)[0], "NewerNoncurrentVersions")), 1)

    def test_current_preserves_delete_marker_and_scoped(self):
        old = xml(rule("marker", "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"),
                  rule("scoped", current(7), "<Filter><Prefix>tmp/</Prefix></Filter>"))
        new, _ = plan(old, [C])
        self.assertEqual(fingerprint(new[0]), fingerprint(old[0]))
        self.assertEqual(fingerprint(new[1]), fingerprint(old[1]))
        self.assertEqual(len(new), 3)

    def test_expired_delete_marker_policy_is_additive_and_idempotent(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true"))
        marker = "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"
        purge = "<Expiration><Days>90</Days><ExpiredObjectAllVersions>true</ExpiredObjectAllVersions></Expiration>"
        old = xml(rule("scoped", marker, "<Filter><Prefix>logs/</Prefix></Filter>"),
                  rule("disabled", marker, status="Disabled"), rule("purge", purge))
        desired, changes = plan(old, config.policies)
        self.assertEqual(changes, ["minio-lifecycle-controller-noncurrent"])
        self.assertEqual(len(desired), 4)
        self.assertEqual(value(children(desired[-1], "NoncurrentVersionExpiration")[0],
                               "NoncurrentDays"), "1")
        self.assertEqual([fingerprint(r) for r in desired[:3]], [fingerprint(r) for r in old])
        expiration = children(desired[-1], "Expiration")[0]
        self.assertEqual([child.tag for child in expiration], ["ExpiredObjectDeleteMarker"])
        self.assertEqual(value(expiration, "ExpiredObjectDeleteMarker"), "true")
        self.assertEqual(plan(desired, config.policies)[1], [])

    def test_delete_marker_combines_with_new_noncurrent_rule(self):
        for config in (load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true")),
                       load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true",
                                       CONTROLLER_NONCURRENT_VERSIONS="2"))):
            with self.subTest(policies=config.policies):
                desired, changes = plan(new_root(), config.policies)
                self.assertEqual(len(children(desired, "Rule")), 1)
                self.assertEqual(changes, [config.policies[0].rule_id])
                r = desired[0]
                self.assertEqual(value(children(r, "Expiration")[0],
                                       "ExpiredObjectDeleteMarker"), "true")
                self.assertTrue(children(r, "NoncurrentVersionExpiration"))
                self.assertEqual(plan(desired, config.policies)[1], [])

    def test_upgrade_combines_controller_owned_legacy_delete_marker(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true",
                                 CONTROLLER_RULE_ID_PREFIX="custom"))
        marker = "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"
        old = xml(rule("custom-noncurrent", noncurrent(1)),
                  rule("custom-delete-marker", marker))
        desired, changes = plan(old, config.policies)
        self.assertEqual(changes, ["custom-noncurrent", "custom-delete-marker"])
        self.assertEqual(len(desired), 1)
        self.assertEqual(value(desired[0], "ID"), "custom-noncurrent")
        self.assertEqual(value(children(desired[0], "Expiration")[0],
                               "ExpiredObjectDeleteMarker"), "true")
        self.assertEqual(plan(desired, config.policies)[1], [])
        self.assertEqual(len(old), 2)

    def test_upgrade_keeps_other_actions_on_legacy_rule(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true"))
        marker = "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"
        transition = "<Transition><Days>90</Days><StorageClass>WARM</StorageClass></Transition>"
        old = xml(rule("existing", noncurrent(1)),
                  rule(config.policies[-1].rule_id, marker + transition))
        desired, changes = plan(old, config.policies)
        self.assertEqual(set(changes), {"existing", config.policies[-1].rule_id})
        self.assertEqual(len(desired), 2)
        self.assertEqual(fingerprint(children(desired[1], "Transition")[0]),
                         fingerprint(children(old[1], "Transition")[0]))
        self.assertFalse(children(desired[1], "Expiration"))
        self.assertEqual(plan(desired, config.policies)[1], [])

    def test_delete_marker_with_current_days_uses_compatible_noncurrent_rule(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true",
                                 CONTROLLER_EXPIRATION_DAYS="30"))
        desired, changes = plan(new_root(), config.policies)
        self.assertEqual(len(desired), 2)
        self.assertEqual(changes, [config.policies[0].rule_id, config.policies[1].rule_id])
        self.assertEqual(value(children(desired[0], "Expiration")[0], "Days"), "30")
        expiration = children(desired[1], "Expiration")[0]
        self.assertEqual(value(expiration, "ExpiredObjectDeleteMarker"), "true")
        self.assertFalse(children(expiration, "Days"))
        self.assertEqual(plan(desired, config.policies)[1], [])

    def test_delete_marker_falls_back_when_existing_noncurrent_has_expiration(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true"))
        for expiration in (current(30),
                           "<Expiration><Date>2030-01-01T00:00:00Z</Date></Expiration>",
                           "<Expiration><Days>90</Days><ExpiredObjectAllVersions>true</ExpiredObjectAllVersions></Expiration>"):
            with self.subTest(expiration=expiration):
                old = xml(rule("existing", noncurrent(1) + expiration))
                desired, changes = plan(old, config.policies)
                self.assertEqual(len(desired), 2)
                self.assertEqual(changes, [config.policies[-1].rule_id])
                self.assertEqual(fingerprint(desired[0]), fingerprint(old[0]))
                self.assertEqual(plan(desired, config.policies)[1], [])

    def test_existing_user_global_marker_is_preserved_with_noncurrent(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="true"))
        old = xml(rule("custom-user-marker",
                       "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"),
                  rule("custom-user-noncurrent", noncurrent(1)))
        desired, changes = plan(old, config.policies)
        self.assertEqual(changes, [])
        self.assertEqual(fingerprint(desired), fingerprint(old))

    def test_delete_marker_only_does_not_change_unmanaged_noncurrent(self):
        config = load_config(env(CONTROLLER_NONCURRENT_DAYS="off",
                                 CONTROLLER_EXPIRE_DELETE_MARKER="true"))
        old = xml(rule("unmanaged", noncurrent(1)))
        desired, changes = plan(old, config.policies)
        self.assertEqual(len(desired), 2)
        self.assertEqual(fingerprint(desired[0]), fingerprint(old[0]))
        self.assertEqual(changes, [config.policies[0].rule_id])
        self.assertEqual(plan(desired, config.policies)[1], [])

    def test_disabled_delete_marker_management_preserves_combined_action(self):
        config = load_config(env(CONTROLLER_EXPIRE_DELETE_MARKER="false"))
        marker = "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"
        old = xml(rule("existing", noncurrent(2) + marker))
        desired, _ = plan(old, config.policies)
        self.assertEqual(value(children(desired[0], "Expiration")[0],
                               "ExpiredObjectDeleteMarker"), "true")
        self.assertEqual(value(children(desired[0], "NoncurrentVersionExpiration")[0],
                               "NoncurrentDays"), "1")

    def test_existing_global_expired_delete_marker_rule_is_reused(self):
        config = load_config(env(CONTROLLER_CONFIG_YAML="policy:\n  noncurrent_days: 'off'\n  expire_delete_marker: true\n"))
        old = xml(rule("existing", "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"))
        desired, changes = plan(old, config.policies)
        self.assertEqual(changes, [])
        self.assertEqual(fingerprint(desired), fingerprint(old))

    def test_rule_id_collision_fails_closed(self):
        with self.assertRaises(Conflict):
            plan(xml(rule(P.rule_id, current(7))), [P])

    def test_preserve_unknown_minio_extension(self):
        extension = "<AllVersionsExpiration><Days>90</Days><DeleteMarker>true</DeleteMarker></AllVersionsExpiration>"
        old = xml(rule("extension", extension))
        new, _ = plan(old, [P])
        self.assertEqual(fingerprint(new[0]), fingerprint(old[0]))

    def test_tag_filters_not_considered_global(self):
        old = xml(rule("tagged", noncurrent(1), "<Filter><Tag><Key>a</Key><Value>b</Value></Tag></Filter>"))
        new, _ = plan(old, [P])
        self.assertEqual(len(new), 1)
        self.assertEqual(value(new[0], "ID"), P.rule_id)


class ConfigTests(unittest.TestCase):
    def test_default_safe(self):
        c = load_config(env())
        self.assertEqual(c.mode, "audit")
        self.assertEqual(c.policies[0].days, 1)
        self.assertEqual(c.policies[0].kind, "noncurrent")
        self.assertEqual(c.expiration_scope, "versioned")
        self.assertEqual(c.targets[0].region, "us-east-1")

    def test_yaml_env_precedence(self):
        e = env(CONTROLLER_CONFIG_YAML="mode: enforce\npolicy:\n  expiration_days: 30\n  noncurrent_days: 5\n",
                CONTROLLER_MODE="audit", CONTROLLER_NONCURRENT_DAYS="1")
        c = load_config(e)
        self.assertEqual(c.mode, "audit")
        self.assertEqual({p.kind:p.days for p in c.policies}, {"current":30,"noncurrent":1})

    def test_http_requires_explicit_opt_in(self):
        e = env()
        e["MINIO_ENDPOINT"] = "http://minio"
        with self.assertRaises(ConfigError):
            load_config(e)
        e["CONTROLLER_ALLOW_INSECURE_HTTP"] = "true"
        self.assertEqual(load_config(e).targets[0].endpoint, "http://minio")

    def test_multi_target_yaml(self):
        e = {
            "CONTROLLER_CONFIG_YAML": """targets:
  - name: one
    endpoint: https://one.example
    access_key_env: ONE_KEY
    secret_key_env: ONE_SECRET
  - name: two
    endpoint: https://two.example
    access_key_env: TWO_KEY
    secret_key_env: TWO_SECRET
""", "ONE_KEY":"one","ONE_SECRET":"secret1","TWO_KEY":"two","TWO_SECRET":"secret2"}
        c = load_config(e)
        self.assertEqual([x.name for x in c.targets], ["one","two"])
        self.assertNotIn("secret1", repr(c))

    def test_count_only_configuration(self):
        for extra in ({"CONTROLLER_NONCURRENT_VERSIONS": "1"},
                      {"CONTROLLER_CONFIG_YAML": "policy:\n  noncurrent_versions: 1\n"},
                      {"CONTROLLER_NONCURRENT_VERSIONS": "1", "CONTROLLER_NONCURRENT_DAYS": "off"}):
            with self.subTest(extra=extra):
                c = load_config(env(**extra))
                self.assertEqual(len(c.policies), 1)
                self.assertIsNone(c.policies[0].days)
                self.assertEqual(c.policies[0].versions, 1)

    def test_combined_limits_and_env_precedence(self):
        c = load_config(env(CONTROLLER_CONFIG_YAML="policy:\n  noncurrent_days: 7\n  noncurrent_versions: 3\n",
                            CONTROLLER_NONCURRENT_VERSIONS="1"))
        self.assertEqual((c.policies[0].days, c.policies[0].versions), (7, 1))

    def test_disabled_count_preserves_default_and_disabled_policy(self):
        c = load_config(env(CONTROLLER_NONCURRENT_VERSIONS="off"))
        self.assertEqual((c.policies[0].days, c.policies[0].versions), (1, None))
        c = load_config(env(CONTROLLER_NONCURRENT_VERSIONS="off", CONTROLLER_NONCURRENT_DAYS="off",
                            CONTROLLER_EXPIRATION_DAYS="30"))
        self.assertEqual([p.kind for p in c.policies], ["current"])
        with self.assertRaises(ConfigError):
            load_config(env(CONTROLLER_NONCURRENT_DAYS="off", CONTROLLER_NONCURRENT_VERSIONS="off"))

    def test_invalid_version_counts(self):
        for invalid in ("0", "-1", "101", "1.5", "true"):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                load_config(env(CONTROLLER_NONCURRENT_VERSIONS=invalid))

    def test_invalid_days(self):
        with self.assertRaises(ConfigError):
            load_config(env(CONTROLLER_NONCURRENT_DAYS="0"))


class ReconcileTests(unittest.TestCase):
    def test_expired_delete_marker_upgrade_audit_enforce_readback(self):
        settings = env(CONTROLLER_EXPIRE_DELETE_MARKER="true")
        audit = load_config(settings)
        old = xml(rule(audit.policies[0].rule_id, noncurrent(1)),
                  rule(audit.policies[-1].rule_id,
                       "<Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker></Expiration>"))
        client = FakeClient(old)
        self.assertEqual(reconcile_bucket(client, audit, audit.targets[0], "example"), "drift")
        self.assertEqual(client.writes, 0)
        self.assertEqual(fingerprint(client.root), fingerprint(old))
        enforce = load_config(dict(settings, CONTROLLER_MODE="enforce"))
        self.assertEqual(reconcile_bucket(client, enforce, enforce.targets[0], "example"), "remediated")
        self.assertEqual(client.writes, 1)
        self.assertEqual(len(client.root), 1)
        self.assertEqual(value(client.root[0], "ID"), audit.policies[0].rule_id)
        self.assertEqual(value(children(client.root[0], "Expiration")[0],
                               "ExpiredObjectDeleteMarker"), "true")
        self.assertEqual(reconcile_bucket(client, enforce, enforce.targets[0], "example"), "compliant")
        self.assertEqual(client.writes, 1)

    def test_expired_delete_marker_follows_mode_and_versioning(self):
        settings = env(CONTROLLER_NONCURRENT_DAYS="off", CONTROLLER_EXPIRE_DELETE_MARKER="true")
        client = FakeClient(version="Suspended")
        config = load_config(settings)
        self.assertEqual(reconcile_bucket(client, config, config.targets[0], "example"), "drift")
        self.assertEqual(client.writes, 0)
        config = load_config(dict(settings, CONTROLLER_MODE="enforce"))
        self.assertEqual(reconcile_bucket(client, config, config.targets[0], "example"), "remediated")
        self.assertEqual(reconcile_bucket(client, config, config.targets[0], "example"), "compliant")
        self.assertEqual(client.writes, 1)
        unversioned = FakeClient(version="")
        self.assertEqual(reconcile_bucket(unversioned, config, config.targets[0], "example"), "skipped")
        self.assertEqual(unversioned.writes, 0)

    def test_audit_no_change(self):
        c = load_config(env())
        f = FakeClient()
        self.assertEqual(reconcile_bucket(f, c, c.targets[0], "example"), "drift")
        self.assertEqual(f.writes, 0)

    def test_enforce_and_readback(self):
        c = load_config(env(CONTROLLER_MODE="enforce"))
        f = FakeClient()
        self.assertEqual(reconcile_bucket(f,c,c.targets[0],"example"),"remediated")
        self.assertEqual(f.writes, 1)
        self.assertEqual(reconcile_bucket(f,c,c.targets[0],"example"),"compliant")
        self.assertEqual(f.writes, 1)

    def test_count_policy_audit_and_enforce(self):
        e = env(CONTROLLER_NONCURRENT_VERSIONS="1")
        f = FakeClient(xml(rule("old", noncurrent(7))))
        c = load_config(e)
        self.assertEqual(reconcile_bucket(f, c, c.targets[0], "example"), "drift")
        self.assertEqual(f.writes, 0)
        c = load_config(dict(e, CONTROLLER_MODE="enforce"))
        self.assertEqual(reconcile_bucket(f, c, c.targets[0], "example"), "remediated")
        self.assertEqual(reconcile_bucket(f, c, c.targets[0], "example"), "compliant")
        self.assertEqual(f.writes, 1)

    def test_skip_unversioned_and_excluded(self):
        c = load_config(env(CONTROLLER_EXCLUDE_BUCKETS="backup-*"))
        f = FakeClient(version="")
        self.assertEqual(reconcile_bucket(f,c,c.targets[0],"backup-a"),"excluded")
        self.assertEqual(reconcile_bucket(f,c,c.targets[0],"ordinary"),"skipped")
        self.assertEqual(f.gets,0)

    def test_explicit_all_scope(self):
        c = load_config(env(CONTROLLER_EXPIRATION_DAYS="30",CONTROLLER_EXPIRATION_SCOPE="all"))
        f = FakeClient(version="")
        self.assertEqual(reconcile_bucket(f,c,c.targets[0],"ordinary"),"drift")

    def test_concurrent_change_not_overwritten(self):
        class Racing(FakeClient):
            def lifecycle(self, bucket):
                if self.gets:
                    self.root = xml(rule("race", current(30)))
                return super().lifecycle(bucket)
        f = Racing()
        c = load_config(env(CONTROLLER_MODE="enforce"))
        with self.assertRaises(Conflict):
            reconcile_bucket(f,c,c.targets[0],"ordinary")
        self.assertEqual(f.writes,0)

    def test_read_error_no_write(self):
        class Denied(FakeClient):
            def lifecycle(self, _):
                raise S3Error(403, "AccessDenied")
        f = Denied()
        c = load_config(env(CONTROLLER_MODE="enforce"))
        with self.assertRaises(S3Error):
            reconcile_bucket(f,c,c.targets[0],"ordinary")
        self.assertEqual(f.writes,0)

    def test_sweep_metrics_and_audit_exit(self):
        c = load_config(env())
        m = Metrics(c)
        f = FakeClient()
        self.assertEqual(sweep(c,m,threading.Event(),factory=lambda *_: f),2)
        self.assertTrue(m.ready())
        self.assertIn(b'status="drift"} 1', m.body())


if __name__ == "__main__":
    unittest.main()
