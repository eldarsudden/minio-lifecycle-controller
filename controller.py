"""Reconcile bucket lifecycle policy on MinIO-compatible S3 endpoints."""
from __future__ import annotations

import argparse
import base64
import collections
import dataclasses
import fnmatch
import hashlib
import json
import logging
import os
import signal
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

LOG = logging.getLogger("lifecycle-controller")
NS = "http://s3.amazonaws.com/doc/2006-03-01/"
ET.register_namespace("", NS)
MAX_RESPONSE = 8 * 1024 * 1024


class ConfigError(ValueError):
    pass


class Conflict(ValueError):
    pass


class S3Error(RuntimeError):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(f"S3 HTTP {status}: {code}")


def local(tag):
    return tag.rsplit("}", 1)[-1]


def children(node, name):
    return [child for child in node if local(child.tag) == name]


def value(node, name, default=""):
    matches = children(node, name)
    return (matches[0].text or "") if matches else default


def root_namespace(root):
    return root.tag.split("}", 1)[0] + "}" if root.tag.startswith("{") else ""


def new_root():
    return ET.Element(f"{{{NS}}}LifecycleConfiguration")


def parse_lifecycle(raw):
    root = ET.fromstring(raw)
    if local(root.tag) != "LifecycleConfiguration":
        raise ValueError("unexpected lifecycle XML root")
    return root


def fingerprint(node):
    """Preserve child ordering, namespace-qualified tags, attrs and values."""
    return (
        node.tag, tuple(sorted(node.attrib.items())), (node.text or "") if not len(node) else (node.text or "").strip(),
        tuple(fingerprint(child) for child in node),
    )


def unrestricted(rule):
    prefixes, filters = children(rule, "Prefix"), children(rule, "Filter")
    if len(prefixes) > 1 or len(filters) > 1:
        return False
    if prefixes and ((prefixes[0].text or "") != "" or len(prefixes[0])):
        return False
    if not filters:
        return True
    f = filters[0]
    return not f.attrib and not (f.text or "").strip() and (
        len(f) == 0 or (
            len(f) == 1 and local(f[0].tag) == "Prefix"
            and not f[0].attrib and not len(f[0]) and (f[0].text or "") == ""
        )
    )


@dataclasses.dataclass(frozen=True)
class Policy:
    kind: str
    days: int | None
    rule_id: str
    versions: int | None = None

    @property
    def action(self):
        return "NoncurrentVersionExpiration" if self.kind == "noncurrent" else "Expiration"

    @property
    def day_field(self):
        return "Days" if self.kind == "current" else "NoncurrentDays"


def matches(rule, policy):
    if value(rule, "Status") != "Enabled" or not unrestricted(rule):
        return False
    actions = children(rule, policy.action)
    if len(actions) != 1:
        return False
    action = actions[0]
    if policy.kind == "delete-marker":
        return (value(action, "ExpiredObjectDeleteMarker").lower() == "true"
                and value(action, "ExpiredObjectAllVersions").lower() != "true")
    expected = {policy.day_field: policy.days}
    if policy.kind == "noncurrent":
        expected["NewerNoncurrentVersions"] = policy.versions
    for name, desired in expected.items():
        fields = children(action, name)
        if len(fields) > 1:
            return False
        if desired is None:
            # MinIO may return a zero-valued optional field instead of omitting it.
            if fields and (fields[0].text or "").strip() != "0":
                return False
        else:
            if not fields:
                return False
            try:
                if int(fields[0].text or "") != desired:
                    return False
            except ValueError:
                return False
    for field in action:
        name = local(field.tag)
        if name in expected:
            continue
        if policy.kind == "current" and name in {
            "ExpiredObjectDeleteMarker", "ExpiredObjectAllVersions"
        } and (field.text or "").lower() == "false":
            continue
        return False
    return True


def make_action(ns, policy):
    action = ET.Element(ns + policy.action)
    if policy.kind == "delete-marker":
        ET.SubElement(action, ns + "ExpiredObjectDeleteMarker").text = "true"
    if policy.days is not None:
        ET.SubElement(action, ns + policy.day_field).text = str(policy.days)
    if policy.kind == "noncurrent" and policy.versions is not None:
        ET.SubElement(action, ns + "NewerNoncurrentVersions").text = str(policy.versions)
    return action


def make_rule(root, policy):
    ns = root_namespace(root)
    rule = ET.Element(ns + "Rule")
    for tag, text in (("ID", policy.rule_id), ("Status", "Enabled")):
        ET.SubElement(rule, ns + tag).text = text
    ET.SubElement(ET.SubElement(rule, ns + "Filter"), ns + "Prefix")
    rule.append(make_action(ns, policy))
    return rule


def label(rule):
    return value(rule, "ID") or "<unnamed>"


def is_current_expiration(action):
    # ExpiredDeleteMarker and MinIO purge-all policies are different actions.
    # Do not silently convert them into a current-object expiry.
    return (bool(children(action, "Days") or children(action, "Date"))
            and value(action, "ExpiredObjectDeleteMarker").lower() != "true"
            and value(action, "ExpiredObjectAllVersions").lower() != "true")


def policy_actions(rule, policy):
    actions = children(rule, policy.action)
    return actions if policy.kind == "noncurrent" else [
        a for a in actions if is_current_expiration(a)
    ]


def remove_action(root, rule, action):
    rule.remove(action)
    # Retain the rule if it carries ANY other action/extension.
    if not any(local(c.tag) not in {"ID", "Status", "Prefix", "Filter"}
               for c in rule):
        root.remove(rule)


def set_action(rule, policy):
    old = policy_actions(rule, policy)
    if len(old) != 1:
        raise Conflict(f"ambiguous {policy.action} in rule {label(rule)}")
    a = old[0]
    index = list(rule).index(a)
    ns = root_namespace(rule)
    replacement = make_action(ns, policy)
    rule.remove(a)
    rule.insert(index, replacement)


def reconcile_delete_marker(root, policy, noncurrent, changed):
    """Reuse a compatible managed noncurrent rule; migrate only our legacy action."""
    rules = children(root, "Rule")
    covered = [r for r in rules if matches(r, policy)]
    # NoncurrentVersionExpiration and Expiration can share a Rule, but
    # ExpiredObjectDeleteMarker cannot share Expiration with Days or Date.
    host = next((r for r in rules if noncurrent is not None
                 and matches(r, noncurrent)
                 and (not children(r, "Expiration") or r in covered)), None)
    if host is not None:
        # Only the exact controller-owned marker action from 0.6.0 is
        # eligible for migration. Do not lose unknown expiration fields
        # or modify a separately configured user-owned cleanup rule.
        legacy = []
        for r in covered:
            if r is host or value(r, "ID") != policy.rule_id:
                continue
            action = children(r, "Expiration")[0]
            if (not r.attrib and not action.attrib and len(action) == 1
                    and local(action[0].tag) == "ExpiredObjectDeleteMarker"
                    and not action[0].attrib and not len(action[0])):
                legacy.append((r, action))
        independent = [r for r in covered if r is not host
                       and not any(r is old for old, _ in legacy)]
        if host in covered or not independent:
            if host not in covered:
                host.append(make_action(root_namespace(host), policy))
                changed.append(label(host))
            for rule, action in legacy:
                remove_action(root, rule, action)
                changed.append(label(rule))
            return
    # No compatible managed host, or a separately configured cleanup
    # already covers the bucket. Never overwrite another Expiration.
    if covered:
        return
    if any(value(r, "ID") == policy.rule_id for r in rules):
        raise Conflict(f"rule ID {policy.rule_id} collides with an unrelated rule")
    root.append(make_rule(root, policy))
    changed.append(policy.rule_id)


def plan(root, policies):
    """Merge managed actions without discarding unrelated lifecycle clauses.

    Noncurrent policy is authoritative bucket-wide: retain precisely one
    NoncurrentVersionExpiration, including removal of scoped duplicates.
    Current expiry only reconciles unrestricted current-object expiry.
    Delete-marker cleanup shares a compatible managed noncurrent rule.
    """
    result = ET.fromstring(ET.tostring(root))
    changed = []
    policies = tuple(policies)
    noncurrent = next((p for p in policies if p.kind == "noncurrent"), None)
    # Reconcile the noncurrent keeper before selecting a delete-marker host,
    # regardless of the order in which the caller provided its policies.
    for policy in sorted(policies, key=lambda p: p.kind == "delete-marker"):
        if policy.kind == "delete-marker":
            reconcile_delete_marker(result, policy, noncurrent, changed)
            continue
        rules = children(result, "Rule")
        existing = [(r, a) for r in rules for a in policy_actions(r, policy)]
        if policy.kind == "current":
            existing = [(r, a) for r, a in existing if unrestricted(r)]
        # Reuse an enabled global rule, preferably an already-correct one.
        candidates = [r for r, a in existing if unrestricted(r)
                      and value(r, "Status") == "Enabled"
                      and len(policy_actions(r, policy)) == 1]
        keeper = next((r for r in candidates if matches(r, policy)),
                      candidates[0] if candidates else None)
        if keeper is not None and not matches(keeper, policy):
            set_action(keeper, policy)
            changed.append(label(keeper))
        # Remove duplicate target actions, never other lifecycle actions.
        for rule, action in existing:
            if rule is keeper:
                continue
            remove_action(result, rule, action)
            changed.append(label(rule))
        if keeper is None:
            owned = [r for r in children(result, "Rule") if value(r, "ID") == policy.rule_id]
            if owned:
                raise Conflict(f"rule ID {policy.rule_id} collides with an unrelated rule")
            result.append(make_rule(result, policy))
            changed.append(policy.rule_id)
    return result, list(dict.fromkeys(changed))


def int_setting(v, key, low, high):
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        raise ConfigError(f"{key} must be an integer")
    try:
        n = int(v)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc
    if not low <= n <= high:
        raise ConfigError(f"{key} must be in [{low}, {high}]")
    return n


def optional_integer(v, key, high):
    if v is None or v == "" or str(v).lower() in {"off", "disabled", "none", "null"}:
        return None
    return int_setting(v, key, 1, high)


def list_setting(v, key):
    if isinstance(v, str):
        return tuple(x.strip() for x in v.split(",") if x.strip())
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ConfigError(f"{key} must be a list of strings")
    return tuple(v)


def bool_setting(v, key):
    if isinstance(v, bool):
        return v
    if str(v).lower() in {"true", "1", "yes"}:
        return True
    if str(v).lower() in {"false", "0", "no"}:
        return False
    raise ConfigError(f"{key} must be a boolean")


def mapping(v, allowed, key):
    if not isinstance(v, dict):
        raise ConfigError(f"{key} must be a mapping")
    unknown = set(v) - set(allowed)
    if unknown:
        raise ConfigError(f"{key} has unsupported keys: {', '.join(map(str, unknown))}")
    return v


@dataclasses.dataclass(frozen=True)
class Target:
    name: str
    endpoint: str
    access_key: str = dataclasses.field(repr=False)
    secret_key: str = dataclasses.field(repr=False)
    region: str = "us-east-1"
    ca_file: str | None = None
    exclude: tuple = ()
    include: tuple = ("*",)


@dataclasses.dataclass(frozen=True)
class Config:
    mode: str
    interval: int
    timeout: int
    targets: tuple
    policies: tuple
    versioning_statuses: tuple
    expiration_scope: str
    include: tuple
    exclude: tuple
    metrics_host: str
    metrics_port: int


def load_config(env=None):
    e = os.environ if env is None else env
    # File is optional; the same YAML can instead be passed as a multiline ENV.
    src = e.get("CONTROLLER_CONFIG_YAML", "")
    if e.get("CONTROLLER_CONFIG_FILE"):
        if src:
            raise ConfigError("set CONFIG_YAML or CONFIG_FILE, not both")
        with open(e["CONTROLLER_CONFIG_FILE"], encoding="utf-8") as f:
            src = f.read()
    try:
        raw = yaml.safe_load(src) if src else {}
    except yaml.YAMLError as exc:
        # Do not log YAML content: it may contain a secret.
        raise ConfigError("invalid configuration YAML") from exc
    raw = mapping(raw if raw is not None else {}, {
        "mode", "interval_seconds", "timeout_seconds", "policy", "targets",
        "include_buckets", "exclude_buckets", "metrics", "allow_insecure_http",
    }, "config")
    p = mapping(raw.get("policy", {}), {
        "expiration_days", "noncurrent_days", "noncurrent_versions", "rule_id_prefix",
        "versioning_statuses", "expiration_scope", "expire_delete_marker",
    }, "policy")
    m = mapping(raw.get("metrics", {}), {"host", "port"}, "metrics")
    def get(env_key, obj, key, default):
        return e[env_key] if env_key in e else obj.get(key, default)
    mode = get("CONTROLLER_MODE", raw, "mode", "audit")
    if mode not in ("audit", "enforce"):
        raise ConfigError("mode must be audit or enforce")
    prefix = get("CONTROLLER_RULE_ID_PREFIX", p, "rule_id_prefix", "minio-lifecycle-controller")
    if not isinstance(prefix, str) or not prefix or len(prefix.encode()) > 240:
        raise ConfigError("rule_id_prefix must be 1..240 bytes")
    policies = []
    current_days = optional_integer(get("CONTROLLER_EXPIRATION_DAYS", p, "expiration_days", None),
                                    "expiration_days", 365000)
    versions = optional_integer(get("CONTROLLER_NONCURRENT_VERSIONS", p, "noncurrent_versions", None),
                                "noncurrent_versions", 100)
    # Preserve the default one-day policy unless a count-only policy is selected.
    days = optional_integer(get("CONTROLLER_NONCURRENT_DAYS", p, "noncurrent_days",
                                None if versions is not None else 1), "noncurrent_days", 365000)
    if current_days is not None:
        policies.append(Policy("current", current_days, prefix + "-current"))
    if days is not None or versions is not None:
        policies.append(Policy("noncurrent", days, prefix + "-noncurrent", versions))
    if bool_setting(get("CONTROLLER_EXPIRE_DELETE_MARKER", p, "expire_delete_marker", False),
                    "expire_delete_marker"):
        policies.append(Policy("delete-marker", None, prefix + "-delete-marker"))
    if not policies:
        raise ConfigError("at least one lifecycle policy must be enabled")
    statuses = list_setting(get("CONTROLLER_VERSIONING_STATUSES", p, "versioning_statuses",
                                ["Enabled", "Suspended"]), "versioning_statuses")
    if not statuses or not set(statuses) <= {"Enabled", "Suspended"}:
        raise ConfigError("versioning_statuses may contain Enabled and Suspended only")
    scope = get("CONTROLLER_EXPIRATION_SCOPE", p, "expiration_scope", "versioned")
    if scope not in {"versioned", "all"}:
        raise ConfigError("expiration_scope must be versioned or all")
    allow_http = bool_setting(get("CONTROLLER_ALLOW_INSECURE_HTTP", raw, "allow_insecure_http", False),
                              "allow_insecure_http")
    targets_raw = raw.get("targets")
    if targets_raw is not None and e.get("MINIO_ENDPOINT"):
        raise ConfigError("set targets in YAML or MINIO_ENDPOINT, not both")
    if targets_raw is None:
        targets_raw = [{
            "name": e.get("MINIO_TARGET_NAME", "minio"),
            "endpoint": e.get("MINIO_ENDPOINT", ""),
            "region": e.get("MINIO_REGION", "us-east-1"),
            "ca_file": e.get("MINIO_CA_FILE") or None,
        }]
    if not isinstance(targets_raw, list) or not targets_raw:
        raise ConfigError("targets must be a nonempty list")
    targets = []
    names = set()
    for t in targets_raw:
        t = mapping(t, {"name", "endpoint", "access_key_env", "secret_key_env",
                        "region", "ca_file", "include_buckets",
                        "exclude_buckets", "allow_insecure_http"}, "target")
        name, endpoint = t.get("name"), t.get("endpoint")
        if not isinstance(name, str) or not name or name in names:
            raise ConfigError("target names must be nonempty and unique")
        names.add(name)
        if not isinstance(endpoint, str):
            raise ConfigError(f"target {name}: endpoint is required")
        url = urllib.parse.urlsplit(endpoint)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
            raise ConfigError(f"target {name}: endpoint must be an HTTP(S) origin with no path or credentials")
        if url.scheme == "http" and not bool_setting(t.get("allow_insecure_http", allow_http), "allow_insecure_http"):
            raise ConfigError(f"target {name}: HTTP requires explicit allow_insecure_http")
        access_env, secret_env = t.get("access_key_env", "MINIO_ACCESS_KEY"), t.get("secret_key_env", "MINIO_SECRET_KEY")
        if not all(isinstance(x, str) and x for x in (access_env, secret_env)):
            raise ConfigError(f"target {name}: invalid credential ENV names")
        access, secret = e.get(access_env), e.get(secret_env)
        if not access or not secret:
            raise ConfigError(f"target {name}: credentials missing in {access_env}/{secret_env}")
        region = t.get("region", "us-east-1")
        if not isinstance(region, str) or not region:
            raise ConfigError(f"target {name}: invalid region")
        targets.append(Target(name, endpoint.rstrip("/"), access, secret,
                              region, t.get("ca_file"),
                              list_setting(t.get("exclude_buckets", []), "exclude_buckets"),
                              list_setting(t.get("include_buckets", ["*"]), "include_buckets")))
    return Config(
        mode, int_setting(get("CONTROLLER_INTERVAL_SECONDS", raw, "interval_seconds", 300), "interval_seconds", 1, 86400),
        int_setting(get("CONTROLLER_TIMEOUT_SECONDS", raw, "timeout_seconds", 30), "timeout_seconds", 1, 600),
        tuple(targets), tuple(policies), statuses, scope,
        list_setting(get("CONTROLLER_INCLUDE_BUCKETS", raw, "include_buckets", ["*"]), "include_buckets"),
        list_setting(get("CONTROLLER_EXCLUDE_BUCKETS", raw, "exclude_buckets", []), "exclude_buckets"),
        str(get("CONTROLLER_METRICS_HOST", m, "host", "0.0.0.0")),
        int_setting(get("CONTROLLER_METRICS_PORT", m, "port", 9090), "metrics port", 0, 65535),
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class S3:
    """Raw XML for lifecycle, signed by the maintained botocore S3 signer."""
    def __init__(self, target, timeout):
        from botocore.credentials import Credentials
        self.t, self.timeout = target, timeout
        self.credentials = Credentials(target.access_key, target.secret_key)
        self.opener = urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=target.ca_file))
        )

    def request(self, method, bucket="", query=None, data=None):
        from botocore.auth import S3SigV4Auth
        from botocore.awsrequest import AWSRequest
        path = "/" + urllib.parse.quote(bucket, safe="")
        url = self.t.endpoint + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/xml"
            headers["Content-MD5"] = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()
        signed = AWSRequest(method=method, url=url, data=data, headers=headers)
        S3SigV4Auth(self.credentials, "s3", self.t.region).add_auth(signed)
        req = urllib.request.Request(url, data=data, headers=dict(signed.headers), method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise ValueError("S3 response exceeds limit")
                return body
        except urllib.error.HTTPError as error:
            body = error.read(65536)
            try:
                code = value(ET.fromstring(body), "Code", "UnknownError")
            except ET.ParseError:
                code = "UnknownError"
            # Never include arbitrary server bodies in logs.
            code = "".join(c for c in code if c.isalnum() or c in "_-")[:100]
            raise S3Error(error.code, code) from None

    def list_buckets(self):
        token = None
        seen_tokens = set()
        while True:
            args = {"continuation-token": token} if token else None
            root = ET.fromstring(self.request("GET", query=args))
            if local(root.tag) != "ListAllMyBucketsResult":
                raise ValueError("unexpected list-buckets XML")
            for collection in children(root, "Buckets"):
                for bucket in children(collection, "Bucket"):
                    name = value(bucket, "Name")
                    if not name:
                        raise ValueError("empty bucket name in response")
                    yield name
            token = value(root, "ContinuationToken") or value(root, "NextContinuationToken")
            if not token:
                return
            if token in seen_tokens:
                raise ValueError("repeated list-buckets continuation token")
            seen_tokens.add(token)

    def versioning(self, bucket):
        root = ET.fromstring(self.request("GET", bucket, {"versioning": ""}))
        if local(root.tag) != "VersioningConfiguration":
            raise ValueError("unexpected versioning XML")
        status = value(root, "Status")
        if status not in {"", "Enabled", "Suspended"}:
            raise ValueError("unknown versioning status")
        return status

    def lifecycle(self, bucket):
        try:
            return parse_lifecycle(self.request("GET", bucket, {"lifecycle": ""}))
        except S3Error as exc:
            if exc.status == 404 and exc.code == "NoSuchLifecycleConfiguration":
                return new_root()
            raise

    def put(self, bucket, root):
        data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        self.request("PUT", bucket, {"lifecycle": ""}, data)


def selected(name, include, exclude):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in include) and not any(
        fnmatch.fnmatchcase(name, pattern) for pattern in exclude
    )


def applicable(cfg, versioning):
    return tuple(p for p in cfg.policies if
                 versioning in cfg.versioning_statuses or
                 (p.kind == "current" and cfg.expiration_scope == "all"))


def reconcile_bucket(client, cfg, target, bucket):
    if not selected(bucket, cfg.include, cfg.exclude) or not selected(bucket, target.include, target.exclude):
        return "excluded"
    versioning = client.versioning(bucket)
    policies = applicable(cfg, versioning)
    if not policies:
        return "skipped"
    original = client.lifecycle(bucket)
    desired, changed = plan(original, policies)
    if not changed:
        return "compliant"
    LOG.info("drift target=%s bucket=%s rules=%s", target.name, bucket, ",".join(changed))
    if cfg.mode == "audit":
        return "drift"
    # S3 has no conditional lifecycle PUT. Re-read immediately before write
    # and fail closed on concurrent changes; a small race still remains.
    if fingerprint(client.lifecycle(bucket)) != fingerprint(original):
        raise Conflict("lifecycle changed during reconcile; retry next cycle")
    # Also avoid writing an expiration rule if versioning status has changed.
    if client.versioning(bucket) != versioning:
        raise Conflict("versioning changed during reconcile; retry next cycle")
    client.put(bucket, desired)
    actual = client.lifecycle(bucket)
    if plan(actual, policies)[1]:
        raise Conflict("lifecycle read-back did not confirm desired rules")
    LOG.info("applied target=%s bucket=%s rules=%s", target.name, bucket, ",".join(changed))
    return "remediated"


STATUSES = ("compliant", "drift", "remediated", "excluded", "skipped", "conflict", "error")


class Metrics:
    def __init__(self, cfg):
        self.lock = threading.Lock()
        self.counters = collections.Counter()
        self.last = collections.Counter()
        self.finished = 0.0
        self.started = time.monotonic()
        self.last_ok = False
        self.cfg = cfg

    def record(self, snapshot, ok):
        with self.lock:
            self.last = snapshot.copy()
            self.counters.update(snapshot)
            self.finished = time.time()
            self.last_ok = ok

    def ready(self):
        with self.lock:
            return self.finished > 0 and self.last_ok

    @staticmethod
    def escape(v):
        return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

    def body(self):
        with self.lock:
            lines = [
                "# HELP minio_lifecycle_buckets Number of bucket results in the last sweep.",
                "# TYPE minio_lifecycle_buckets gauge",
                "# HELP minio_lifecycle_results_total Cumulative bucket outcomes.",
                "# TYPE minio_lifecycle_results_total counter",
            ]
            for name in (t.name for t in self.cfg.targets):
                for status in STATUSES:
                    labels = f'target="{self.escape(name)}",status="{status}"'
                    k = (name, status)
                    lines.append(f"minio_lifecycle_buckets{{{labels}}} {self.last[k]}")
                    lines.append(f"minio_lifecycle_results_total{{{labels}}} {self.counters[k]}")
            lines += [
                "# TYPE minio_lifecycle_last_sweep_timestamp_seconds gauge",
                f"minio_lifecycle_last_sweep_timestamp_seconds {self.finished}",
                "# TYPE minio_lifecycle_last_sweep_success gauge",
                f"minio_lifecycle_last_sweep_success {int(self.last_ok)}",
            ]
            return ("\n".join(lines)+"\n").encode()


def serve_metrics(cfg, metrics):
    if not cfg.metrics_port:
        return None
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                code, body, content_type = 200, metrics.body(), "text/plain; version=0.0.4"
            elif self.path == "/healthz":
                code, body, content_type = 200, b"ok\n", "text/plain"
            elif self.path == "/readyz":
                code = 200 if metrics.ready() else 503
                body, content_type = (b"ready\n" if code == 200 else b"not ready\n"), "text/plain"
            else:
                code, body, content_type = 404, b"not found\n", "text/plain"
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer((cfg.metrics_host, cfg.metrics_port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def sweep(cfg, metrics, stop, factory=S3):
    results = collections.Counter()
    failed = False
    complete = True
    for target in cfg.targets:
        if stop.is_set():
            complete = False
            break
        try:
            client = factory(target, cfg.timeout)
            # Finish discovering the inventory before writing any bucket.
            buckets = list(dict.fromkeys(client.list_buckets()))
        except Exception as exc:
            results[target.name, "error"] += 1
            failed = True
            LOG.error("inventory target=%s error=%s", target.name, exc)
            continue
        for bucket in buckets:
            if stop.is_set():
                complete = False
                break
            try:
                status = reconcile_bucket(client, cfg, target, bucket)
            except Conflict as exc:
                status = "conflict"
                failed = True
                LOG.warning("conflict target=%s bucket=%s error=%s", target.name, bucket, exc)
            except Exception as exc:
                status = "error"
                failed = True
                LOG.error("bucket target=%s bucket=%s error=%s", target.name, bucket, exc)
            results[target.name, status] += 1
    if complete:
        metrics.record(results, not failed)
    LOG.info("sweep complete=%s success=%s results=%s", complete, not failed,
             {f"{t}/{s}": n for (t,s),n in results.items()})
    return 1 if failed or not complete else (2 if any(s == "drift" and n for (_,s),n in results.items()) else 0)


class JSONFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ"),
                           "level": record.levelname, "message": record.getMessage()},
                          ensure_ascii=False)
    converter = time.gmtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run a single sweep and exit")
    parser.add_argument("--mode", choices=["audit", "enforce"], help="override ENV/YAML mode")
    args = parser.parse_args()
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        cfg = load_config()
        if args.mode:
            cfg = dataclasses.replace(cfg, mode=args.mode)
    except (ConfigError, OSError, ValueError) as exc:
        LOG.error("configuration invalid: %s", exc)
        return 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    metrics = Metrics(cfg)
    try:
        server = None if args.once else serve_metrics(cfg, metrics)
    except OSError as exc:
        LOG.error("metrics startup failed: %s", exc)
        return 1
    LOG.info("started mode=%s targets=%s interval=%s", cfg.mode, len(cfg.targets), cfg.interval)
    try:
        while not stop.is_set():
            code = sweep(cfg, metrics, stop)
            if args.once:
                return code
            stop.wait(cfg.interval)
    finally:
        if server:
            server.shutdown()
            server.server_close()
        LOG.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
