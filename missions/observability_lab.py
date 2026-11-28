"""Class 9 — the Kubernetes Observability Lab: kube-prometheus-stack + Loki, dev and prod, via Helm.

The class home assignment, step by step: two namespaces, two chart repositories,
one values file per environment, `helm upgrade --install` for the metrics stack
and for logging in each, `kubectl port-forward` into Grafana, Prometheus and
Loki, an alert rule, and the dev/prod parity check.

What is simulated, honestly. A mission-local `helm` keeps releases per
namespace with revisions, the values each revision was given (`-f` files, then
`--set`, over the chart's defaults, in helm's own precedence) and the workloads
it creates in the ENGINE's k8s world, so `kubectl get pods -n monitoring-dev`
shows real pods. `kubectl port-forward` opens a tunnel (a port in
`world.flags`), and `curl localhost:<port>` is answered by whichever service
sits behind it: Grafana, Prometheus or Loki. What each says is derived from the
release's EFFECTIVE values — the Grafana password that logs in, the retention
Prometheus reports, the alert rules it loaded — never from the commands typed.

Several of the handout's own lines are real traps and are modelled as such: a
pasted en dash in `--create-namespace`, `svc/monitoring-grafana` and `svc/loki`
(services are named after the RELEASE), and a Step 8 snippet whose keys the
chart does not read — helm accepts unknown values without a word.

Deliberately NOT simulated: chart rendering (no templates, no `helm template`),
`helm rollback`, hooks, real PromQL (alerts are loaded and listed, never
evaluated — the rule stays `inactive`), Alertmanager routing, the Grafana UI,
and ArgoCD / external-chart bonus steps (those live in the GitOps missions).
Rule detection reads `additionalPrometheusRulesMap` out of the values TEXT,
because the shared YAML reader skips list items.
"""
import re
import shlex

from engine import _table, c, do_kubectl, _reconcile
from missions.gitops_ci import _cat
from missions.helm_release import (_merge, _scalar, _set_path, _split_sets,
                                   _yaml_dump, _yaml_load)
from missions.skywatch_campaign import (CHART_INDEX, REPO_URLS, _helm_common,
                                        _helm_repo, _repos)

DEV, PROD = "monitoring-dev", "monitoring-prod"
STACK, LOKI = "prometheus-community/kube-prometheus-stack", "grafana/loki-stack"

VALUES_DEV = '''grafana:
 adminPassword: devadmin
 service:
   type: ClusterIP
prometheus:
 prometheusSpec:
   retention: 7d
   resources:
     limits:
       cpu: 500m
       memory: 512Mi
'''

VALUES_PROD = '''grafana:
 adminPassword: prodadmin
 service:
   type: ClusterIP
prometheus:
 prometheusSpec:
   retention: 30d
   resources:
     limits:
       cpu: 1000m
       memory: 2Gi
'''

# The handout prints no loki values; these keep what Step 5 asks for (Fluent Bit
# ships the pod logs, Grafana is NOT duplicated) and give prod a real disk.
LOKI_DEV = '''loki:
  persistence:
    enabled: false
promtail:
  enabled: false
fluent-bit:
  enabled: true
grafana:
  enabled: false     # Grafana already lives in kube-prometheus-stack
'''

LOKI_PROD = '''loki:
  persistence:
    enabled: true
    size: 20Gi
promtail:
  enabled: false
fluent-bit:
  enabled: true
grafana:
  enabled: false
'''

# Step 8 exactly as the handout prints it. The chart reads neither key.
STEP8_HANDOUT = '''# Step 8, as printed in the handout
alerting:
  alertmanagers:
    - namespace: monitoring-dev
      name: alertmanager
      port: web
prometheusRule:
  groups:
    - name: node-alerts
      rules:
        - alert: HighCPU
          expr: sum(rate(container_cpu_usage_seconds_total[5m])) > 0.8
          for: 2m
          labels:
            severity: warning
          annotations:
            summary: "High CPU usage detected"
'''

# The same rule in the shape kube-prometheus-stack actually reads.
ALERT_RULES_DEV = '''# the chart's own key — `helm show values prometheus-community/kube-prometheus-stack`
# lists it. One map entry becomes one PrometheusRule object.
additionalPrometheusRulesMap:
  node-alerts:
    groups:
      - name: node-alerts
        rules:
          - alert: HighCPU
            expr: sum(rate(container_cpu_usage_seconds_total[5m])) > 0.8
            for: 2m
            labels:
              severity: warning
            annotations:
              summary: "High CPU usage detected"
'''

# Steps 2-6 pasted from the handout, dash included. Copying out of a docx turns
# `--` into an en dash; this file is that copy.
RUNBOOK = '''# Steps 2-6, pasted from the handout
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo update

helm upgrade --install monitoring-dev prometheus-community/kube-prometheus-stack \\
 -n monitoring-dev –create-namespace -f values-dev.yaml
helm upgrade --install monitoring-prod prometheus-community/kube-prometheus-stack \\
 -n monitoring-prod -f values-prod.yaml

helm upgrade --install loki-dev grafana/loki-stack -n monitoring-dev -f loki-values-dev.yaml
helm upgrade --install loki-prod grafana/loki-stack -n monitoring-prod -f loki-values-prod.yaml

kubectl port-forward svc/monitoring-grafana -n monitoring-dev 3000:80
kubectl port-forward svc/monitoring-kube-prometheus-prometheus -n monitoring-dev 9090:9090
kubectl port-forward svc/loki -n monitoring-dev 3100:3100
'''

# (chart name, chart version, app version, defaults)
CHARTS = {
    STACK: ("kube-prometheus-stack", "61.3.1", "v0.75.1", {
        "grafana": {"adminPassword": "prom-operator", "service": {"type": "ClusterIP"}},
        "prometheus": {"prometheusSpec": {"retention": "10d", "resources": {}}},
    }),
    LOKI: ("loki-stack", "2.10.2", "v2.9.3", {
        "loki": {"persistence": {"enabled": False, "size": "10Gi"}},
        "promtail": {"enabled": True},
        "fluent-bit": {"enabled": False},
        "grafana": {"enabled": False},
    }),
}
# The LOCAL index only carries what `helm repo update` fetched; the sibling's
# index knows kube-prometheus-stack, loki-stack is added here.
INDEX = {**CHART_INDEX, "grafana": CHART_INDEX["grafana"] + [
    ("loki-stack", "2.10.2", "v2.9.3", "Loki: like Prometheus, but for logs.")]}

SHOW_VALUES = '''# kube-prometheus-stack — values.yaml (excerpt: the keys this lab touches)
grafana:
  enabled: true
  adminPassword: prom-operator      # the default; set your own per environment
  service:
    type: ClusterIP
prometheus:
  prometheusSpec:
    retention: 10d                  # how long the TSDB keeps samples
    resources: {}                   # requests/limits for the Prometheus pod
## Provide custom recording or alerting rules to be deployed into the cluster.
additionalPrometheusRulesMap: {}
#  rule-name:
#    groups:
#    - name: my_group
#      rules:
#      - record: my_record
#        expr: 100 * my_record
'''

DASHES = "\u2013\u2014\u2212"        # en dash, em dash, minus sign
_VALUE_FLAGS = {"-n", "--namespace", "-f", "--values", "--set", "--version", "--timeout",
                "--description"}
_BOOL_FLAGS = {"--create-namespace", "--install", "-i", "--wait", "--atomic", "--dry-run",
               "--reuse-values", "--reset-values", "--debug", "-a", "--all", "-A", "--all-namespaces"}


def _state(world):
    """{"rel": {(ns, name): release}, "indexed": {repo, ...}, "fwd": {port: tunnel}}"""
    return world.flags.setdefault("obs", {"rel": {}, "indexed": set(), "fwd": {}})


def _seen(world):
    return world.flags.setdefault("obs_seen", set())


def _rel(w, ns, name):
    return _state(w)["rel"].get((ns, name))


def _dig(d, *keys):
    """values[k1][k2]... or None — a --set can turn any key into a scalar, so never index blind."""
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def _leaves(d, prefix=""):
    """Dotted paths of every leaf in a values dict."""
    if not isinstance(d, dict):
        return {prefix}
    return set().union(*(_leaves(v, f"{prefix}.{k}" if prefix else k) for k, v in d.items())) if d \
        else ({prefix} if prefix else set())


def _fullname(release):
    """kube-prometheus-stack.fullname: <release>-kube-prometheus-stack (just the release when it
    already contains the chart name), cut to 26 characters, one trailing dash trimmed."""
    base = release if "kube-prometheus-stack" in release else f"{release}-kube-prometheus-stack"
    base = base[:26]
    return base[:-1] if base.endswith("-") else base


def _retention(w, ns):
    rel = _rel(w, ns, ns)
    return rel and _dig(rel["values"], "prometheus", "prometheusSpec", "retention")


def _limits(w, ns):
    rel = _rel(w, ns, ns)
    return rel and _dig(rel["values"], "prometheus", "prometheusSpec", "resources", "limits")


def _err(world, io, message, hint=""):
    world.flags["_noop"] = True
    io.print(c(message, "red"))
    if hint:
        io.print(c(hint, "dim"))


def _emit(io, text, tail):
    """Print `text`; a trailing `| grep [-A N] WORD` filters it, the way the player would."""
    m = re.match(r"\s*\|\s*grep\s+((?:-[A-Za-z]+\s*\d*\s+)*)['\"]?([^'\"\s]+)", tail or "")
    lines = text.rstrip("\n").splitlines()
    if not m:
        return io.print("\n".join(lines))
    def _n(flag):
        f = re.search(rf"-{flag}\s*(\d+)", m.group(1))
        return int(f.group(1)) if f else None
    ctx = _n("C") or 0
    after = _n("A") if _n("A") is not None else ctx
    before = _n("B") if _n("B") is not None else ctx
    hits = [i for i, ln in enumerate(lines) if m.group(2) in ln]
    keep = sorted({j for i in hits for j in range(max(0, i - before), min(len(lines), i + 1 + after))})
    out, prev = [], None
    for j in keep:
        if prev is not None and j != prev + 1 and (before or after):
            out.append("--")                # grep separates non-adjacent groups
        out.append(lines[j])
        prev = j
    io.print("\n".join(out))


# ------------------------------------------------------------ helm: parsing --
def _parse(args):
    """Split argv into positionals and the flags helm honours here.

    Only an ASCII `-` starts a flag. An en dash does not, so `–create-namespace`
    lands among the positionals — which is exactly how real cobra sees it."""
    pos, opt, i = [], {"values": [], "sets": [], "ns": "default", "bad": None}, 0
    while i < len(args):
        name, eq, inline = args[i].partition("=")
        if name in _VALUE_FLAGS:
            val = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            i += 1 if eq else 2
            if name in ("-f", "--values"):
                opt["values"].append(val)
            elif name == "--set":
                opt["sets"].append(val)
            elif name in ("-n", "--namespace"):
                opt["ns"] = val
        elif name in _BOOL_FLAGS:
            opt[name.lstrip("-")] = True
            i += 1
        elif args[i].startswith("-") and args[i] != "-":
            opt["bad"] = args[i]
            return pos, opt
        else:
            pos.append(args[i])
            i += 1
    return pos, opt


def _dash_hint(strays):
    if any(s[:1] in DASHES for s in strays):
        return ("(that is not a double hyphen: a word processor turned `--` into a typographic "
                "dash, so helm sees a stray POSITIONAL argument instead of the flag. Pasting "
                "commands out of a docx does this — retype the dashes, or `sed` the file.)")
    return "(a release name and a chart reference are the only positionals — flags start with - or --)"


def _locate(world, ref):
    """repo/chart -> (chart key, error). The repo must have been added (which fetches its index)."""
    if "/" not in ref:
        return None, (f'path "{ref}" not found',
                      "(a chart reference is <repo>/<chart>; a bare name is read as a folder)")
    repo, chart = ref.split("/", 1)
    if repo not in _repos(world):
        return None, (f"repo {repo} not found",
                      f"(`helm repo add {repo} <url>` first — the alias has to exist locally)")
    if repo not in _state(world)["indexed"]:
        return None, (f'looks like "{_repos(world)[repo]}" is not a valid chart repository '
                      "or cannot be reached: no index.yaml there",
                      f"(the URL behind `{repo}` has to be the real one — `helm repo remove {repo}` "
                      "and add it again with the published URL)")
    if ref not in CHARTS:
        return None, (f'chart "{chart}" matching  not found in {repo} index. '
                      "(try 'helm repo update'): no chart name found",
                      "(`helm search repo <word>` lists what this repository really carries)")
    return ref, None


def _user_values(world, opt, previous, reuse):
    """-f files (in order), then --set — over `previous` only when `reuse` (see _deploy)."""
    user = dict(previous) if reuse else {}
    texts = []
    for path in opt["values"]:
        if path not in world.files:
            return None, None, (f"Error: open {path}: no such file or directory",
                                "(`ls` shows what is here — the values files sit next to you)")
        texts.append(world.files[path])
        user = _merge(user, _yaml_load(world.files[path]))
    sets = _user_sets(opt)
    if sets is None:
        return None, None, ("Error: failed parsing --set data: key has no value",
                            "(the form is --set path.to.key=value)")
    return _merge(user, sets), texts, None


def _user_sets(opt):
    """--set pairs as a values dict, or None when one has no `=`."""
    out = {}
    for raw in opt["sets"]:
        for pair in _split_sets(raw):
            key, eq, val = pair.partition("=")
            if not eq:
                return None
            _set_path(out, key.strip(), _scalar(val))
    return out


def _alert_rules(texts):
    """{rule map name: [alert dicts]} read from `additionalPrometheusRulesMap`.

    The one key the chart reads. Text-level on purpose: the shared YAML reader
    skips list items, and rules are all list items."""
    out = {}
    for text in texts:
        body = re.search(r"(?ms)^additionalPrometheusRulesMap:[ \t]*\n(.*?)(?=^\S|\Z)", text)
        head = body and re.match(r"\s+([\w-]+):", body.group(1))
        if not head:
            continue
        for block in re.split(r"-\s*alert:\s*", body.group(1))[1:]:
            def field(key, block=block):
                m = re.search(rf"(?m)^\s*{key}:\s*(.+?)\s*$", block)
                return m.group(1).strip('"\'') if m else ""
            out.setdefault(head.group(1), []).append({
                "name": block.splitlines()[0].strip(), "expr": field("expr"), "for": field("for"),
                "severity": field("severity"), "summary": field("summary")})
    return out


def _workloads(chart, name, values):
    """Deployments and services one release brings, as the engine's k8s tables want them."""
    if chart == STACK:
        full = _fullname(name)
        deploys = {f"{name}-grafana": "grafana/grafana:11.1.0",
                   f"{name}-kube-state-metrics": "registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.12.0",
                   f"{full}-operator": "quay.io/prometheus-operator/prometheus-operator:v0.75.1",
                   f"prometheus-{full}-prometheus": "quay.io/prometheus/prometheus:v2.53.0",
                   f"alertmanager-{full}-alertmanager": "quay.io/prometheus/alertmanager:v0.27.0"}
        svcs = {f"{name}-grafana": ("grafana", 80, 3000),
                f"{full}-prometheus": ("prometheus", 9090, 9090),
                f"{full}-alertmanager": ("alertmanager", 9093, 9093)}
        return deploys, svcs
    deploys = {name: "grafana/loki:2.9.3"}
    if _dig(values, "fluent-bit", "enabled"):
        deploys[f"{name}-fluent-bit"] = "fluent/fluent-bit:2.1.8"
    if _dig(values, "promtail", "enabled"):
        deploys[f"{name}-promtail"] = "grafana/promtail:2.9.3"
    return deploys, {name: ("loki", 3100, 3100)}


def _rollout(world, rel):
    """Make the engine's k8s world match this release's current revision."""
    k = world.k8s
    deploys, svcs = _workloads(rel["chart"], rel["name"], rel["values"])
    for stale in set(rel["deploys"]) - set(deploys):
        k["deployments"].pop(stale, None)
    for dname, image in deploys.items():
        k["deployments"][dname] = {"ns": rel["ns"], "replicas": 1, "image": image, "revision": 1}
    for sname, (role, port, target) in svcs.items():
        k["services"][sname] = {"ns": rel["ns"], "type": "ClusterIP", "port": port,
                                "targetPort": target, "app": sname}
    rel["deploys"], rel["svcs"] = sorted(deploys), {s: v[0] for s, v in svcs.items()}
    if rel["chart"] == STACK:
        full = _fullname(rel["name"])
        rules = k["objects"].setdefault("PrometheusRule", set())
        rules -= {r for r in rules if r[1] == rel["ns"] and r[0].startswith(full)}
        rules.update((f"{full}-{n}", rel["ns"]) for n in
                     ["kubernetes-apps", "node-exporter", *rel["rules"]])
    _reconcile(world)


def _notes(rel):
    if rel["chart"] != STACK:
        return (f"Verify the application is working by running these commands:\n"
                f"  kubectl port-forward --namespace {rel['ns']} svc/{rel['name']} 3100:3100\n"
                "  curl http://127.0.0.1:3100/api/prom/label")
    ns, name = rel["ns"], rel["name"]
    return (f"kube-prometheus-stack has been installed. Check its status by running:\n"
            f"  kubectl --namespace {ns} get pods -l \"release={name}\"\n\n"
            f"Get Grafana 'admin' user password by running:\n"
            f"  kubectl --namespace {ns} get secrets {name}-grafana "
            "-o jsonpath=\"{.data.admin-password}\" | base64 -d")


def _header(rel):
    return (f"NAME: {rel['name']}\nLAST DEPLOYED: Fri Jul 17 10:42:07 2026\n"
            f"NAMESPACE: {rel['ns']}\nSTATUS: {rel['status']}\nREVISION: {rel['rev']}\n"
            f"NOTES:\n{_notes(rel)}")


# ------------------------------------------------------ helm: install/upgrade --
def _deploy(world, io, sub, args):
    pos, opt = _parse(args)
    st = _state(world)
    if opt["bad"]:
        return _err(world, io, f"Error: unknown flag: {opt['bad']}",
                    "(`helm upgrade --help` lists the flags; a flag is spelled with ASCII hyphens)")
    verb = "INSTALLATION FAILED: " if sub == "install" else ""
    if sub == "upgrade" and len(pos) != 2:
        return _err(world, io, 'Error: "helm upgrade" requires 2 arguments\n\n'
                               "Usage:  helm upgrade [RELEASE] [CHART] [flags]", _dash_hint(pos[2:]))
    if sub == "install" and not pos:
        return _err(world, io, 'Error: "helm install" requires at least 1 argument',
                    "(helm install RELEASE CHART)")
    if sub == "install" and len(pos) == 1:
        return _err(world, io, "Error: INSTALLATION FAILED: must either provide a name or specify "
                               "--generate-name", "(helm install RELEASE CHART — one positional is "
                               "read as the chart, and a release needs a name)")
    if sub == "install" and len(pos) > 2:
        return _err(world, io, "Error: INSTALLATION FAILED: expected at most two arguments, "
                               f"unexpected arguments: {', '.join(pos[2:])}", _dash_hint(pos[2:]))
    name, ref = pos
    ns = opt["ns"]
    if not world.k8s["started"]:
        return _err(world, io, 'Error: Kubernetes cluster unreachable: Get '
                               '"http://localhost:8080/version": dial tcp 127.0.0.1:8080: '
                               "connect: connection refused",
                    "(no cluster — `minikube start --driver=docker` first)")
    chart, bad = _locate(world, ref)
    if bad:
        return _err(world, io, f"Error: {verb}{bad[0]}", bad[1])
    old = st["rel"].get((ns, name))
    if old and old["chart"] != chart:
        return _err(world, io, f'Error: {"UPGRADE" if sub == "upgrade" else "INSTALLATION"} FAILED: '
                               f'release "{name}" is {old["chart"]}, not {chart}')
    if sub == "install" and old:
        return _err(world, io, "Error: INSTALLATION FAILED: cannot re-use a name that is still in use",
                    "(`helm install` is create-only. `helm upgrade --install` is the same command "
                    "that works the first time AND every time after.)")
    if sub == "upgrade" and not old and "install" not in opt and "i" not in opt:
        return _err(world, io, f'Error: UPGRADE FAILED: "{name}" has no deployed releases',
                    "(`helm upgrade` alone only changes what exists — add --install to create it "
                    "when it is missing)")
    # helm 3 upgrade: --reuse-values, or implicitly when neither -f nor --set is given and the
    # last revision carried user values (unless --reset-values) — it starts from those values.
    reuse = bool(old) and bool(opt.get("reuse-values") or (
        old["user"] and not opt["values"] and not opt["sets"] and "reset-values" not in opt))
    user, texts, bad = _user_values(world, opt, old["user"] if old else {}, reuse)
    if bad:
        return _err(world, io, bad[0], bad[1])
    if ns not in world.k8s["namespaces"]:
        if "create-namespace" not in opt:
            return _err(world, io, f'Error: {verb}create: failed to create: namespaces "{ns}" not found',
                        "(`kubectl create namespace` first, or let helm do it: --create-namespace)")
        world.k8s["namespaces"].add(ns)
    values = _merge(CHARTS[chart][3], user)
    rev = old["rev"] + 1 if old else 1
    shown = [ln for t in texts for ln in t.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if opt["sets"] or reuse:
        shown = _yaml_dump(user).splitlines()      # merged: a file's text no longer says it all
    rule_defs = {**(old["rule_defs"] if reuse else {}), **_alert_rules(texts)}
    rel = {"name": name, "ns": ns, "chart": chart, "rev": rev, "status": "deployed",
           "user": user, "user_text": "\n".join(shown), "values": values,
           "rule_defs": rule_defs, "rules": list(rule_defs),
           "deploys": old["deploys"] if old else [], "svcs": {}}
    st["rel"][(ns, name)] = rel
    _rollout(world, rel)
    if not old and sub == "upgrade":
        io.print(f'Release "{name}" does not exist. Installing it now.')
    elif old:
        io.print(f'Release "{name}" has been upgraded. Happy Helming!')
    io.print(_header(rel))
    _teach_deploy(world, io, rel, old, opt, texts, reuse,
                  sorted(_leaves(old["user"]) - _leaves(user)) if old and not reuse else [])


def _teach_deploy(world, io, rel, old, opt, texts, reuse, dropped):
    if rel["chart"] == STACK and not old and not opt["values"] and not opt["sets"]:
        io.print(c("(no -f, so this first revision carries the CHART DEFAULTS — retention 10d, "
                   "password prom-operator. Pass -f <file> to set your own.)", "dim"))
    elif old and reuse and not opt.get("reuse-values"):
        io.print(c("(no -f and no --set, so helm reused the last revision's values — add "
                   "--reset-values to go back to the chart defaults.)", "dim"))
    elif dropped:
        cause = "-f/--set" if opt["values"] or opt["sets"] else "--reset-values"
        tip = (" One -f or --set drops every earlier value unless you also pass --reuse-values, "
               "or repeat them all in the file." if cause == "-f/--set" else "")
        io.print(c(f"(this upgrade's {cause} replaced the last revision's values: {', '.join(dropped)} "
                   f"are gone, back to the chart defaults.{tip})", "dim"))
    elif old and "create-namespace" in opt:
        io.print(c("(--create-namespace on an existing namespace is harmless — helm only creates "
                   "what is missing, which is the idempotence you are paying for.)", "dim"))
    ignored = [k for t in texts for k in ("alerting", "prometheusRule")
               if re.search(rf"(?m)^{k}:", t)]
    if ignored and rel["chart"] == STACK and not rel["rules"]:
        io.print(c(f"(helm accepted `{ignored[0]}:` without a word — it never checks values keys "
                   "against the chart. If the chart does not read a key, nothing happens. "
                   "`helm show values <chart>` lists the keys it does read.)", "dim"))


# --------------------------------------------------------- helm: the rest --
def _find(world, io, pos, opt):
    if not pos:
        _err(world, io, 'Error: "helm" requires a release name', "(helm get values RELEASE -n NS)")
        return None
    rel = _state(world)["rel"].get((opt["ns"], pos[0]))
    if not rel:
        others = [n for (n, r) in _state(world)["rel"] if r == pos[0]]
        _err(world, io, "Error: release: not found",
             f"(releases are namespace-scoped — it is in {others[0]}: add -n {others[0]})" if others
             else "(`helm list -A` shows every release in the cluster)")
    return rel


def _list(world, io, opt):
    world.flags["_noop"] = True
    rows = [[r["name"], r["ns"], r["rev"], "2026-07-17 10:42:07 +0000 UTC", r["status"],
             f"{CHARTS[r['chart']][0]}-{CHARTS[r['chart']][1]}", CHARTS[r["chart"]][2]]
            for (ns, _), r in sorted(_state(world)["rel"].items())
            if "A" in opt or "all-namespaces" in opt or ns == opt["ns"]]
    _table(io, ["NAME", "NAMESPACE", "REVISION", "UPDATED", "STATUS", "CHART", "APP VERSION"], rows)
    if not rows:
        io.print(c(f"(nothing in namespace {opt['ns']} — releases belong to a namespace: "
                   "-n <ns> looks elsewhere, -A everywhere)", "dim"))


def _get(world, io, pos, opt):
    world.flags["_noop"] = True
    if pos[:1] != ["values"]:
        return io.print(c("(this lab answers `helm get values RELEASE -n NS`)", "dim"))
    rel = _find(world, io, pos[1:], opt)
    if not rel:
        return
    full = "a" in opt or "all" in opt
    io.print("COMPUTED VALUES:" if full else "USER-SUPPLIED VALUES:")
    io.print(_yaml_dump(rel["values"]) if full else rel["user_text"] or "null")
    _seen(world).add(f"values:{rel['ns']}:{rel['name']}")


def _history(world, io, pos, opt):
    world.flags["_noop"] = True
    rel = _find(world, io, pos, opt)
    if rel:
        rows = [[n, "2026-07-17 10:42", "superseded" if n < rel["rev"] else rel["status"],
                 f"{CHARTS[rel['chart']][0]}-{CHARTS[rel['chart']][1]}", CHARTS[rel["chart"]][2],
                 "Install complete" if n == 1 else "Upgrade complete"]
                for n in range(1, rel["rev"] + 1)]
        _table(io, ["REVISION", "UPDATED", "STATUS", "CHART", "APP VERSION", "DESCRIPTION"], rows)


def _status(world, io, pos, opt):
    world.flags["_noop"] = True
    rel = _find(world, io, pos, opt)
    if rel:
        io.print(_header(rel))


def _uninstall(world, io, pos, opt):
    rel = _find(world, io, pos, opt)
    if not rel:
        return
    for d in rel["deploys"]:
        world.k8s["deployments"].pop(d, None)
    for s in rel["svcs"]:
        world.k8s["services"].pop(s, None)
    del _state(world)["rel"][(rel["ns"], rel["name"])]
    fwd = _state(world)["fwd"]
    for port in [p for p, t in fwd.items() if t["svc"] in rel["svcs"]]:
        del fwd[port]                      # the service is gone, so its tunnels die with it
    _reconcile(world)
    io.print(f'release "{rel["name"]}" uninstalled')


def _search(world, io, args):
    world.flags["_noop"] = True
    term = next((a for a in args[1:] if not a.startswith("-")), "")
    rows = [[f"{repo}/{n}", v, app, d] for repo in _repos(world) if repo in _state(world)["indexed"]
            for n, v, app, d in INDEX.get(repo, []) if term in n]
    if not rows:
        io.print("No results found")
        io.print(c("(search reads the LOCAL index of the repositories you added — "
                   "`helm repo add` first, and `helm repo update` refreshes them)", "dim"))
        return
    _table(io, ["NAME", "CHART VERSION", "APP VERSION", "DESCRIPTION"], rows)


def _show(world, io, args, tail):
    world.flags["_noop"] = True
    if args[:1] != ["values"] or len(args) < 2:
        return io.print(c("(this lab answers `helm show values <repo>/<chart>`)", "dim"))
    chart, bad = _locate(world, args[1])
    if bad:
        return _err(world, io, f"Error: {bad[0]}", bad[1])
    _emit(io, SHOW_VALUES if chart == STACK else LOKI_DEV, tail)


def _helm(world, m, io):
    line, _, tail = m.group(0).partition("|")
    tail = "|" + tail if tail else ""
    args = shlex.split(line)[1:]
    sub, rest = (args[0] if args else ""), args[1:]
    if sub in ("install", "upgrade"):
        return _deploy(world, io, sub, rest)
    if sub in ("list", "ls", "get", "history", "status", "uninstall"):
        pos, opt = _parse(rest)
        return {"list": lambda: _list(world, io, opt), "ls": lambda: _list(world, io, opt),
                "get": lambda: _get(world, io, pos, opt),
                "history": lambda: _history(world, io, pos, opt),
                "status": lambda: _status(world, io, pos, opt),
                "uninstall": lambda: _uninstall(world, io, pos, opt)}[sub]()
    if sub == "repo":
        _helm_repo(world, io, rest)
        repos = _repos(world)
        if (rest[:1] == ["add"] and len(rest) >= 3 and repos.get(rest[1]) == rest[2]
                and REPO_URLS.get(rest[1], rest[2]) == rest[2]):
            _state(world)["indexed"].add(rest[1])      # real `repo add` downloads the index
        elif rest[:1] == ["update"] and repos:
            _state(world)["indexed"] = {n for n, u in repos.items() if REPO_URLS.get(n, u) == u}
            world.flags["helm_repo_updated"] = True
        elif rest[:1] in (["remove"], ["rm"]) and len(rest) >= 2 and rest[1] not in repos:
            _state(world)["indexed"].discard(rest[1])  # a removed alias takes its index with it
        return
    if sub == "search":
        return _search(world, io, rest)
    if sub == "show":
        return _show(world, io, rest, tail)
    if sub in ("", "help", "--help", "-h"):
        world.flags["_noop"] = True
        io.print("The Kubernetes package manager\n\nCommands in this lab:")
        for name, blurb in (("repo", "add / update / list chart repositories"),
                            ("search", "search the local index built by repo update"),
                            ("show", "show values <repo>/<chart> — every key a chart reads"),
                            ("install", "create a release (fails if the name is taken)"),
                            ("upgrade", "change a release; --install creates it when missing"),
                            ("list", "releases in a namespace (-A for all of them)"),
                            ("get", "get values RELEASE -n NS — what YOU supplied (-a: all)"),
                            ("history", "a release's numbered revisions"),
                            ("status", "one release's state and NOTES"),
                            ("uninstall", "remove a release and everything it created"),
                            ("version", "the client version")):
            io.print(f"  {name:<11}{blurb}")
    elif not _helm_common(world, io, args):
        _err(world, io, f'Error: unknown command "{sub}" for "helm"', "(`helm help` lists the commands)")


# ------------------------------------------------------------------ kubectl --
def _kargs(m):
    return shlex.split(m.group(0))[1:]


def _ns_flag(args):
    for i, a in enumerate(args):
        if a in ("-n", "--namespace") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(("--namespace=", "-n=")):
            return a.split("=", 1)[1]
    return "default"


def _verb_first(args):
    """`-n X get pods` / `get pods --namespace=X` -> `get pods -n X`, the one shape the engine reads."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith(("--namespace=", "-n=")):
            out += ["-n", a.split("=", 1)[1]]
        elif a in ("-n", "--namespace") and i + 1 < len(args):
            out += ["-n", args[i + 1]]
            i += 1
        else:
            out.append(a)
        i += 1
    return out[2:] + out[:2] if out[:1] == ["-n"] else out


def _get_pods(world, m, io):
    """Plain `kubectl get pods`, plus a note of WHICH namespace was looked at."""
    args = _kargs(m)
    if "-A" not in args and "--all-namespaces" not in args:
        _seen(world).add(f"pods:{_ns_flag(args)}")
    do_kubectl(world, _verb_first(args), io)


def _port_forward(world, m, io):
    args = _kargs(m)
    ns = _ns_flag(args)
    pos, skip = [], False
    for a in args[1:]:
        if skip:
            skip = False
        elif a in ("-n", "--namespace"):
            skip = True
        elif not a.startswith("-"):
            pos.append(a)
    if len(pos) < 2:
        return _err(world, io, "error: TYPE/NAME and list of ports are required for port-forward",
                    "(kubectl port-forward svc/<service> <local>:<remote> -n <namespace>)")
    if not world.k8s["started"]:
        return _err(world, io, "The connection to the server localhost:8080 was refused - did you "
                               "specify the right host or port?", "(no cluster — minikube start)")
    kind, _, target = pos[0].partition("/")
    if kind not in ("svc", "service") or not target:
        world.flags["_noop"] = True
        return io.print(c("(this lab forwards Services: svc/<name> — a pod name changes every "
                          "rollout, a Service name does not)", "dim"))
    svc = world.k8s["services"].get(target)
    if not svc or svc["ns"] != ns:
        _err(world, io, f'Error from server (NotFound): services "{target}" not found')
        here = sorted(n for n, s in world.k8s["services"].items() if s["ns"] == ns)
        io.print(c("(services are named after the RELEASE, not the chart: release monitoring-dev "
                   "gives monitoring-dev-grafana, and loki-dev gives a service called loki-dev. The "
                   "handout's names come from a release called `monitoring`, and the chart cuts its "
                   "Prometheus and Alertmanager names to 26 characters, so a longer release name "
                   f"gets a chopped one. `kubectl get svc -n {ns}` is the only reliable source"
                   + (f": {', '.join(here)}" if here else "") + ".)", "dim"))
        return
    local, _, remote = pos[1].partition(":")
    remote = remote or local
    if not (local.isdigit() and remote.isdigit()):
        return _err(world, io, f"error: invalid port specification {pos[1]!r}",
                    "(LOCAL:REMOTE, both numbers — 3000:80 means this machine's 3000 -> the service's 80)")
    if int(remote) != svc["port"]:
        return _err(world, io, f"error: Service {target} does not have a service port {remote}",
                    f"(the Service listens on {svc['port']} — `kubectl get svc {target} -n {ns}`)")
    fwd = _state(world)["fwd"]
    if int(local) in fwd:
        _err(world, io, f"Unable to listen on port {local}: Listeners failed to create with the "
                        f"following errors: [unable to create listener: Error listen tcp4 "
                        f"127.0.0.1:{local}: bind: address already in use]")
        io.print(c(f"error: unable to listen on any of the requested ports: [{{{local} {svc['targetPort']}}}]",
                   "red"))
        io.print(c(f"(a local port serves ONE tunnel. {local} is already pointing at "
                   f"svc/{fwd[int(local)]['svc']} — pick another local port ({int(local) + 1}:{remote}), "
                   "or free it with `pkill -f port-forward`.)", "dim"))
        return
    role = next((rel["svcs"][target] for rel in _state(world)["rel"].values()
                 if target in rel["svcs"]), None)
    fwd[int(local)] = {"ns": ns, "svc": target, "role": role}
    world.flags.pop("_noop", None)             # a tunnel opened: this is a real move
    io.print(f"Forwarding from 127.0.0.1:{local} -> {svc['targetPort']}")
    io.print(f"Forwarding from [::1]:{local} -> {svc['targetPort']}")
    io.print(c("(the real command now BLOCKS this terminal until Ctrl-C, and you would curl from a "
               "second one. Here it returns so you can curl at once; the tunnel stays open until "
               "`pkill -f port-forward`.)", "dim"))


def _pkill(world, m, io):
    if "port-forward" not in m.group(0):
        world.flags["_noop"] = True
        return io.print(c("(this lab's pkill only knows `pkill -f port-forward`)", "dim"))
    _state(world)["fwd"].clear()


def _append(world, m, io):
    """`cat SRC >> DST` appends, `cat SRC > DST` overwrites — how a snippet lands in a values file."""
    _, src, op, dst = shlex.split(m.group(0))[:4]
    if src not in world.files:
        if op == ">":                       # bash truncates the target before cat even runs
            world.files[dst] = ""
            world.flags.setdefault("edited", set()).add(dst)
        elif dst not in world.files:
            world.files[dst] = ""
        else:
            world.flags["_noop"] = True
        return io.print(f"cat: {src}: No such file or directory")
    keep = op == ">>" and dst in world.files
    world.files[dst] = (world.files[dst].rstrip("\n") + "\n" if keep else "") + world.files[src]
    world.flags.setdefault("edited", set()).add(dst)


# --------------------------------------------------------------------- curl --
def _curl(world, m, io):
    world.flags["_noop"] = True
    args, user, url, i = shlex.split(m.group(0))[1:], None, None, 0
    while i < len(args):
        if args[i] in ("-u", "--user") and i + 1 < len(args):
            user, i = args[i + 1], i + 2
        elif args[i] in ("-H", "--header", "--data-urlencode", "-d", "-o") and i + 1 < len(args):
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            url, i = args[i], i + 1
    hit = re.match(r"(?:https?://)?([^/:\s]+)(?::(\d+))?(/\S*)?$", url or "")
    if not hit:
        return io.print("curl: try 'curl --help' for more information")
    host, port, path = hit.group(1), int(hit.group(2) or 80), hit.group(3) or "/"
    if host not in ("localhost", "127.0.0.1"):
        io.print(f"curl: (6) Could not resolve host: {host}")
        return io.print(c("(cluster-internal names only resolve INSIDE the cluster. From your "
                         "machine the way in is a tunnel: kubectl port-forward, then localhost.)", "dim"))
    tunnel = _state(world)["fwd"].get(port)
    if not tunnel:
        io.print(f"curl: (7) Failed to connect to {host} port {port} after 0 ms: Couldn't connect to server")
        return io.print(c(f"(nothing listens on {port}: a port-forward creates the listener, and "
                          "the tunnel dies with its command.)", "dim"))
    rel = next((r for r in _state(world)["rel"].values() if tunnel["svc"] in r["svcs"]), None)
    serve = {"grafana": _grafana, "prometheus": _prometheus, "alertmanager": _alertmanager,
             "loki": _loki}.get(tunnel["role"])
    if not rel or not serve:
        return io.print(f"curl: (7) Failed to connect to {host} port {port} after 0 ms: Couldn't "
                        "connect to server")
    serve(world, io, tunnel, rel, path, user)


def _grafana(world, io, tunnel, rel, path, user):
    ns, pw = tunnel["ns"], _dig(rel["values"], "grafana", "adminPassword")
    loki = next((r["name"] for r in _state(world)["rel"].values()
                 if r["ns"] == ns and r["chart"] == LOKI), "loki-<env>")
    if path.startswith("/api/health"):
        return io.print('{\n  "commit": "2c3b2d7b3d4e", "database": "ok", "version": "11.1.0"\n}')
    if not user:
        io.print('{"message":"Unauthorized"}')
        return io.print(c("(Grafana wants a login: curl -u admin:<password>. The username is "
                          "admin; the password is whatever this release's values said.)", "dim"))
    if pw is None or user != f"admin:{pw}":
        io.print('{"message":"Invalid username or password"}')
        return io.print(c(f"(the password is not 'whatever you remember' — it came from "
                          f"`grafana.adminPassword` in the values file given to THIS release. "
                          f"`helm get values {ns} -n {ns}` shows it.)", "dim"))
    io.print('[\n  {"name": "Prometheus", "type": "prometheus", "url": '
             f'"http://{_fullname(rel["name"])}-prometheus.{ns}:9090/", "isDefault": true}},\n'
             '  {"name": "Alertmanager", "type": "alertmanager"}\n]')
    io.print(c("(logged in with the password from the values file. Prometheus is wired in as the "
               "default data source by the chart; Loki is NOT — add it by hand with the URL "
               f"http://{loki}.{ns}:3100, the in-cluster service name.)", "dim"))
    _seen(world).add(f"grafana:{ns}")


def _prometheus(world, io, tunnel, rel, path, user):
    ns = tunnel["ns"]
    if path.startswith("/-/ready"):
        return io.print("Prometheus Server is Ready.")
    if path.startswith("/api/v1/status/flags"):
        ret = _dig(rel["values"], "prometheus", "prometheusSpec", "retention")
        return io.print('{"status":"success","data":{"storage.tsdb.retention.time":"'
                        + ("15d" if ret is None else str(ret)) + '"}}')
    if path.startswith("/api/v1/targets"):
        io.print('{"status":"success","data":{"activeTargets":[')
        for job in ("apiserver", "kubelet", "node-exporter", "kube-state-metrics", "alertmanager",
                    "prometheus"):
            io.print(f'  {{"job":"{job}","namespace":"{ns}","health":"up"}},')
        io.print("]}}")
        io.print(c("(every target UP = Prometheus PULLED metrics from each /metrics endpoint. "
                   "Pull, not push: a dead target shows as down on the next scrape.)", "dim"))
        return _seen(world).add(f"targets:{ns}")
    if path.startswith(("/api/v1/rules", "/api/v1/alerts")):
        rules = [(g, a) for g, alerts in rel["rule_defs"].items() for a in alerts]
        if not rules:
            io.print('{"status":"success","data":{"groups":[{"name":"kubernetes-apps"},'
                     '{"name":"node-exporter"}]}}')
            return io.print(c("(only the chart's built-in rule groups. HighCPU is not loaded: "
                              "the rule has to reach a PrometheusRule object via a key the chart "
                              "reads, and a rollout.)", "dim"))
        io.print('{"status":"success","data":{"groups":[')
        for g, a in rules:
            io.print(f'  {{"name":"{g}","rules":[{{"alert":"{a["name"]}","state":"inactive",'
                     f'"duration":"{a["for"]}","query":"{a["expr"]}",'
                     f'"labels":{{"severity":"{a["severity"]}"}}}}]}}')
        io.print("]}}")
        io.print(c("(inactive = loaded and watching, the expression is false right now. It turns "
                   "pending when true, and FIRING only after staying true for the `for:` duration — "
                   "that wait stops one noisy scrape from paging anybody.)", "dim"))
        for _, a in rules:
            _seen(world).add(f"rule:{ns}:{a['name']}")
        return None
    io.print("404 page not found")


def _alertmanager(world, io, tunnel, rel, path, user):
    io.print("[]" if path.startswith("/api/v2/alerts") else "OK")
    io.print(c("(Alertmanager receives alerts that Prometheus is FIRING and routes them — nothing "
               "is firing, so the list is empty.)", "dim"))


def _loki(world, io, tunnel, rel, path, user):
    ns = tunnel["ns"]
    if path.startswith("/ready"):
        io.print("ready")
        return _seen(world).add(f"loki:{ns}")
    shipper = _dig(rel["values"], "fluent-bit", "enabled") or _dig(rel["values"], "promtail", "enabled")
    if "query" in path:
        want = re.search(r'namespace(?:=|%3D)(?:"|%22)?([\w-]+)', path)
        target = want.group(1) if want else ns
        pods = sorted(p for p, pd in world.k8s["pods"].items() if pd["ns"] == target)
        if not shipper:
            io.print('{"status":"success","data":{"result":[]}}')
            return io.print(c("(empty: nothing ships logs to Loki. Loki only STORES — Fluent Bit "
                              "or Promtail collects the pod logs and pushes them.)", "dim"))
        io.print('{"status":"success","data":{"resultType":"streams","result":[')
        for p in pods[:3]:
            io.print(f'  {{"stream":{{"namespace":"{target}","pod":"{p}"}},'
                     '"values":[["1752748927000000000","level=info msg=\\"scrape ok\\""]]},')
        io.print("]}}")
        io.print(c("(log lines per pod, queried by LABEL (`{namespace=...}`) — Loki indexes labels, "
                   "not the log text. Grafana does this for you in Explore.)", "dim"))
        return _seen(world).add(f"logs:{ns}") if pods and target == ns else None
    if path.startswith("/loki/api/v1/label"):
        return io.print('{"status":"success","data":["app","container","namespace","pod"]}')
    io.print("404 page not found")


# ------------------------------------------------------------------- mission --
def _kps(w, ns, name=None):
    rel = _rel(w, ns, name or ns)
    return rel if rel and rel["chart"] == STACK else None


def _loki_up(w, ns, name):
    rel = _rel(w, ns, name)
    return rel and rel["chart"] == LOKI and all(
        d in w.k8s["deployments"] and any(p["deploy"] == d for p in w.k8s["pods"].values())
        for d in rel["deploys"])


def _running(w, ns):
    pods = [p for p in w.k8s["pods"].values() if p["ns"] == ns]
    return len(pods) >= 6 and all(p["status"] == "Running" for p in pods)


PROM_SVC = f"{_fullname(DEV)}-prometheus"      # monitoring-dev-kube-promet-prometheus
UPGRADE_DEV = ("helm upgrade --install monitoring-dev prometheus-community/kube-prometheus-stack "
               "-n monitoring-dev --create-namespace -f values-dev.yaml")
UPGRADE_PROD = ("helm upgrade --install monitoring-prod prometheus-community/kube-prometheus-stack "
                "-n monitoring-prod -f values-prod.yaml")

MISSIONS = [
    {
        "id": "mon-01",
        "topic": "monitoring",
        "title": "Eyes on Everything 📊 — the Kubernetes Observability Lab",
        "vault_note": "Monitoring and Observability",
        "brief": ("The class-9 home assignment, for real: metrics (Prometheus), dashboards\n"
                  "(Grafana) and logs (Loki) on Minikube — once for dev, once for prod, from\n"
                  "the SAME chart and different values files. That is dev/prod parity.\n\n"
                  "The handout's commands are pasted in runbook.md, and a few of them are\n"
                  "wrong the way copied commands are wrong. Read the error: it names the fix.\n"
                  "Files: values-dev.yaml · values-prod.yaml · loki-values-dev.yaml ·\n"
                  "loki-values-prod.yaml · step8-alert.yaml · alert-rules-dev.yaml · runbook.md"),
        "world": {
            "k8s": {"started": False},
            "files": {
                "values-dev.yaml": VALUES_DEV, "values-prod.yaml": VALUES_PROD,
                "loki-values-dev.yaml": LOKI_DEV, "loki-values-prod.yaml": LOKI_PROD,
                "step8-alert.yaml": STEP8_HANDOUT, "alert-rules-dev.yaml": ALERT_RULES_DEV,
                "runbook.md": RUNBOOK,
            },
        },
        "handlers": [
            (r"cat\s+\S+\s+>>?\s+\S+", _append),
            (r"cat\s+.*", _cat),
            (r"helm(\s.*)?", _helm),
            (r"kubectl\s+(?:(?:-n|--namespace)[\s=]\S+\s+)?get\s+(?:pods?|po)(?:\s.*)?", _get_pods),
            (r"kubectl\s+port-forward(?:\s.*)?", _port_forward),
            (r"pkill(?:\s.*)?", _pkill),
            (r"curl(?:\s.*)?", _curl),
        ],
        "objectives": [
            {"desc": "Read BOTH values files — find what dev and prod do differently", "xp": 10,
             "hint": "cat values-dev.yaml  and  cat values-prod.yaml  (password and retention differ).",
             "check": lambda w: {"values-dev.yaml", "values-prod.yaml"} <= w.flags.get("read", set())},
            {"desc": "Start Minikube and create the monitoring-dev and monitoring-prod namespaces",
             "xp": 10,
             "hint": ("minikube start --driver=docker, then kubectl create namespace monitoring-dev "
                      "and the same for monitoring-prod."),
             "check": lambda w: w.k8s["started"]
                                and {DEV, PROD} <= w.k8s["namespaces"]},
            {"desc": "Add BOTH chart repositories (grafana twice, as the handout does) and refresh the index",
             "xp": 15,
             "hint": ("helm repo add prometheus-community https://prometheus-community.github.io/"
                      "helm-charts — then grafana https://grafana.github.io/helm-charts (a second "
                      "time is harmless) — then helm repo update."),
             "check": lambda w: {"prometheus-community", "grafana"} <= _state(w)["indexed"]
                                and w.flags.get("helm_repo_updated", False)},
            {"desc": "Deploy the DEV metrics stack with one idempotent command", "xp": 25,
             "hint": ("runbook.md has the command — but read the error if it fails. By hand: "
                      + UPGRADE_DEV),
             "check": lambda w: _kps(w, DEV) and _retention(w, DEV) == "7d"
                                and _dig(_kps(w, DEV)["values"], "grafana", "adminPassword") == "devadmin"},
            {"desc": "Deploy the PROD metrics stack from the same chart and its own values", "xp": 20,
             "hint": UPGRADE_PROD,
             "check": lambda w: _kps(w, PROD) and _retention(w, PROD) == "30d"
                                and _dig(_kps(w, PROD)["values"], "grafana", "adminPassword") == "prodadmin"},
            {"desc": "Add logging to both environments: loki-dev and loki-prod", "xp": 20,
             "hint": ("helm upgrade --install loki-dev grafana/loki-stack -n monitoring-dev -f "
                      "loki-values-dev.yaml — and loki-prod with the prod namespace and file."),
             "check": lambda w: _loki_up(w, DEV, "loki-dev") and _loki_up(w, PROD, "loki-prod")},
            {"desc": "Verify with kubectl: every pod Running in both namespaces", "xp": 10,
             "hint": "kubectl get pods -n monitoring-dev, then kubectl get pods -n monitoring-prod.",
             "check": lambda w: {f"pods:{DEV}", f"pods:{PROD}"} <= _seen(w)
                                and _running(w, DEV) and _running(w, PROD)},
            {"desc": "Port-forward Grafana to 3000 and log in with the DEV password", "xp": 15,
             "hint": ("the handout's service name is wrong — kubectl get svc -n monitoring-dev, then "
                      "kubectl port-forward svc/monitoring-dev-grafana -n monitoring-dev 3000:80, then "
                      "curl -u admin:devadmin http://localhost:3000/api/datasources"),
             "check": lambda w: f"grafana:{DEV}" in _seen(w)},
            {"desc": "Port-forward Prometheus to 9090 and prove its targets are UP", "xp": 15,
             "hint": (f"kubectl port-forward svc/{PROM_SVC} -n monitoring-dev 9090:9090 — then curl "
                      "http://localhost:9090/api/v1/targets (the name is chopped to 26 characters by "
                      "the chart: kubectl get svc -n monitoring-dev shows it)"),
             "check": lambda w: f"targets:{DEV}" in _seen(w)},
            {"desc": "Port-forward Loki to 3100 and read dev's pod logs through it", "xp": 15,
             "hint": ("the service is named after the release: svc/loki-dev. Forward 3100:3100, "
                      "curl http://localhost:3100/ready, then query: curl "
                      "'http://localhost:3100/loki/api/v1/query?query={namespace=\"monitoring-dev\"}'"),
             "check": lambda w: {f"loki:{DEV}", f"logs:{DEV}"} <= _seen(w)},
            {"desc": "Put the HighCPU alert rule into values-dev.yaml", "xp": 10,
             "hint": ("append the chart-shaped rule: cat alert-rules-dev.yaml >> values-dev.yaml  "
                      "(step8-alert.yaml is the handout's version — try it and see what helm does "
                      "with keys the chart never reads)"),
             "check": lambda w: "additionalPrometheusRulesMap" in w.files.get("values-dev.yaml", "")
                                and "alert: HighCPU" in w.files.get("values-dev.yaml", "")},
            {"desc": "Roll it out: another upgrade --install moves dev past revision 1 with the rule loaded",
             "xp": 20,
             "hint": ("run the dev upgrade again — the SAME command as before, -f values-dev.yaml "
                      "included. helm history monitoring-dev -n monitoring-dev shows the revisions."),
             "check": lambda w: _kps(w, DEV) and _kps(w, DEV)["rev"] >= 2
                                and "node-alerts" in _kps(w, DEV)["rules"]
                                and _retention(w, DEV) == "7d"},
            {"desc": "See HighCPU listed as a rule in Prometheus", "xp": 10,
             "hint": ("kubectl get prometheusrule -n monitoring-dev, and with the 9090 tunnel open: "
                      "curl http://localhost:9090/api/v1/rules"),
             "check": lambda w: f"rule:{DEV}:HighCPU" in _seen(w)},
            {"desc": "Prove dev/prod parity: the two releases differ in retention and resource limits",
             "xp": 15,
             "hint": ("helm get values monitoring-dev -n monitoring-dev  and  helm get values "
                      "monitoring-prod -n monitoring-prod — retention (7d vs 30d) and the Prometheus "
                      "resource limits must differ."),
             "check": lambda w: {f"values:{DEV}:{DEV}", f"values:{PROD}:{PROD}"} <= _seen(w)
                                and _retention(w, DEV) != _retention(w, PROD)
                                and _limits(w, DEV) != _limits(w, PROD)},
        ],
        "teach": [
            "Dev and prod are the same chart with different values files — what you diff is the "
            "environment: retention, passwords, disk. Keep them in Git and the difference is reviewable.",
            "A namespace is the boundary that lets two copies of the same stack live in one cluster "
            "without their services, secrets or release names colliding.",
            "`repo add` records the alias and fetches that repository's index (a second add of the "
            "same alias and URL is a polite no-op); `repo update` refreshes every index to the "
            "newest chart versions.",
            "`helm upgrade --install` is idempotent: it installs when the release is missing and "
            "upgrades when it exists, so one command works in CI forever. And copy-pasted commands "
            "break: a word processor's en dash is not `--`, and helm reports a stray argument.",
            "Same command, other file: prod differs from dev only in its values. Without "
            "--create-namespace the namespace must already exist — you made it in step one.",
            "Metrics and logs are two stacks: Prometheus pulls numbers, Loki stores log lines that "
            "Fluent Bit pushes to it. A release is named per environment (loki-dev, loki-prod) so "
            "both coexist.",
            "Helm says deployed; Kubernetes says Running. `get pods -n` per namespace is the "
            "check that the chart's objects actually came up, and that dev and prod are separate.",
            "Services are named after the RELEASE (monitoring-dev-grafana), so the handout's "
            "`svc/monitoring-grafana` is NotFound — and the chart cuts the Prometheus service name "
            "to 26 characters (monitoring-dev-kube-promet-prometheus), so read `kubectl get svc` "
            "instead of guessing. A port-forward needs the service's own port "
            "(80), and the login is the adminPassword from THIS release's values.",
            "Prometheus works by PULLING /metrics from targets — UP means a scrape succeeded. "
            "That is the metrics half of observability; the pull model also makes a dead target visible.",
            "Metrics say THAT something is wrong; logs say WHY. Loki indexes labels, not log text, "
            "so you query by namespace/pod and read the lines. The Service is named loki-dev, not loki.",
            "Alerts are code: a rule is a PromQL expression plus a `for:` duration plus labels. Put "
            "it in the values file so it is versioned — under the key the chart actually reads.",
            "helm never validates values keys: `prometheusRule:` and `alerting:` were accepted and "
            "ignored. The cluster only changed after the rule sat under additionalPrometheusRulesMap "
            "AND a new revision rolled it out.",
            "A loaded rule sits `inactive` until its expression holds for the `for:` window, then "
            "FIRING hands it to Alertmanager. Loaded and listed is the checkable fact.",
            "Parity is not identical, it is deliberate: same chart, same shape, and every difference "
            "(7d vs 30d, small vs big resource limits, dev password vs prod) is a line you can point at in `helm get values`.",
        ],
        "solution": [
            "cat values-dev.yaml",
            "cat values-prod.yaml",
            "cat runbook.md",
            "minikube start --driver=docker",
            "kubectl create namespace monitoring-dev",
            "kubectl create namespace monitoring-prod",
            "helm version",
            "helm repo add prometheus-community https://prometheus-community.github.io/helm-charts",
            "helm repo add grafana https://grafana.github.io/helm-charts",
            "helm repo add grafana https://grafana.github.io/helm-charts",
            "helm repo update",
            "helm search repo loki-stack",
            UPGRADE_DEV,
            UPGRADE_PROD,
            "helm upgrade --install loki-dev grafana/loki-stack -n monitoring-dev -f loki-values-dev.yaml",
            "helm upgrade --install loki-prod grafana/loki-stack -n monitoring-prod -f loki-values-prod.yaml",
            "helm list -A",
            "kubectl get pods -n monitoring-dev",
            "kubectl get pods -n monitoring-prod",
            "kubectl get svc -n monitoring-dev",
            "kubectl port-forward svc/monitoring-dev-grafana -n monitoring-dev 3000:80",
            "curl -u admin:devadmin http://localhost:3000/api/datasources",
            f"kubectl port-forward svc/{PROM_SVC} -n monitoring-dev 9090:9090",
            "curl http://localhost:9090/api/v1/targets",
            "kubectl port-forward svc/loki-dev -n monitoring-dev 3100:3100",
            "curl http://localhost:3100/ready",
            "curl 'http://localhost:3100/loki/api/v1/query?query={namespace=\"monitoring-dev\"}'",
            "cat alert-rules-dev.yaml >> values-dev.yaml",
            UPGRADE_DEV,
            "helm history monitoring-dev -n monitoring-dev",
            "kubectl get prometheusrule -n monitoring-dev",
            "curl http://localhost:9090/api/v1/rules",
            "helm get values monitoring-dev -n monitoring-dev",
            "helm get values monitoring-prod -n monitoring-prod",
        ],
    },
]
