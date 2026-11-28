"""Class 14 — Kubernetes deployment strategies, as the REAL home assignment.

Three missions rehearse the graded tasks on the engine's Kubernetes world, run in
its *stepwise* mode (`flags["k8s_stepwise"]`): the cluster has a clock, pods take
ticks to be born and become Ready, and a rollout is the Deployment controller's
own arithmetic — maxSurge / maxUnavailable / minReadySeconds / progressDeadline —
one step per command. Nothing is scripted: every mission wins by reading the
world (which ReplicaSets hold pods, what a Service selects, what users got).

  strat-01  Task 1   rolling update — two ReplicaSets mid-roll, history, undo
  strat-02  Tasks 2+3  the broken v3 with and without a readiness probe; Recreate
  strat-03  Tasks 4+5  blue/green by selector flip; canary by pod ratio
  strat-04  Bonus A    NGINX Ingress canary: a weight per request, then a header

What lives HERE rather than in the engine is the assignment's "user": the curl
pod whose loop is how you SEE a strategy. The engine answers every request from
the current world (ready endpoints behind the Service selector, the app's real
listen port), and this module only prints what the assignment's two shell
loops would print and keeps a log of what users experienced for the objectives
to read. strat-04 adds the bonus's router: requests from the player's machine
to the node IP, answered by ingress-nginx's canary rules (`_ingress_pick`).
Deliberately NOT simulated: Argo Rollouts (bonus option B), canary-by-cookie
and canary-by-header-value, and a real shell inside the pod — the loops are
recognised as typed.
"""
import random
import re
import shlex
from collections import Counter
from email.utils import formatdate

from engine import (MINIKUBE_IP, _cluster_http, _endpoints_for, _k8s_tick, _mark_edited,
                    _pod_ready, _resolve_in_cluster, _serve, _service_request, _svc_ip,
                    _svc_selector,
                    _yaml_block, _yaml_scalar, c)
from missions.linux_shell import collate
from missions.gitops_ci import _cat, _sed

# ----------------------------------------------------------------- the files --
SERVICE = """apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  selector:
    app: web
  ports:
  - port: 80
    targetPort: 5678
"""


def _args(text, listen=None):
    return "[" + ", ".join(f'"{a}"' for a in [f"-text={text}"] + ([f"-listen=:{listen}"] if listen else [])) + "]"


def deployment(name="web", replicas=6, text="v1", *, strategy=("RollingUpdate", 2, 2),
               labels=None, cause=None, listen=None, probe=None, min_ready=None,
               deadline=None):
    """One Deployment manifest in the shape the assignment prints (hashicorp/http-echo
    behind a Service on 5678). `labels` is the selector AND the pod labels."""
    labels = labels or {"app": "web"}
    lines = ["apiVersion: apps/v1", "kind: Deployment", "metadata:", f"  name: {name}"]
    if cause:
        lines += ["  annotations:", f'    kubernetes.io/change-cause: "{cause}"']
    lines += ["spec:", f"  replicas: {replicas}"]
    if min_ready is not None:
        lines.append(f"  minReadySeconds: {min_ready}")
    if deadline is not None:
        lines.append(f"  progressDeadlineSeconds: {deadline}")
    kind, surge, unavail = strategy
    lines += ["  strategy:", f"    type: {kind}"]
    if kind == "RollingUpdate" or surge is not None:
        lines += ["    rollingUpdate:", f"      maxSurge: {surge}", f"      maxUnavailable: {unavail}"]
    lines += ["  selector:", "    matchLabels:"]
    lines += [f"      {key}: {val}" for key, val in labels.items()]
    lines += ["  template:", "    metadata:", "      labels:"]
    lines += [f"        {key}: {val}" for key, val in labels.items()]
    lines += ["    spec:", "      containers:", "      - name: web", "        image: hashicorp/http-echo",
              f"        args: {_args(text, listen)}", "        ports:", "        - containerPort: 5678"]
    if probe is not None:
        lines += ["        readinessProbe:", "          tcpSocket:", "            port: 5678"]
        if probe:
            lines.append(f"          initialDelaySeconds: {probe}")
        lines.append("          periodSeconds: 3")
    return "\n".join(lines) + "\n"


def _preview_service(color="green"):
    return SERVICE.replace("name: web", "name: web-preview").replace(
        "    app: web", f"    app: web\n    color: {color}")


BLUE = deployment("web-blue", 3, "v1", strategy=("RollingUpdate", 1, 1), labels={"app": "web", "color": "blue"})
GREEN = deployment("web-green", 3, "v2", strategy=("RollingUpdate", 1, 1), labels={"app": "web", "color": "green"})
STABLE = deployment("web-stable", 9, "v1", strategy=("RollingUpdate", 1, 1), labels={"app": "web", "track": "stable"})
CANARY = deployment("web-canary", 1, "v2", strategy=("RollingUpdate", 1, 1), labels={"app": "web", "track": "canary"})
CANARY_BROKEN = deployment("web-canary", 1, "v3", strategy=("RollingUpdate", 1, 1),
                           labels={"app": "web", "track": "canary"}, listen=9999)

USER_POD = {"ns": "strategies", "deploy": None, "image": "curlimages/curl", "restarts": 0,
            "status": "Running", "ready": True, "labels": {"run": "user"}, "ip": "10.244.0.40",
            "port": None, "listen": None, "born": 0}


def _cluster(*manifests):
    """A cluster already past the setup steps: the namespace and context, the
    shared Service, the user pod, and whatever Deployments the task starts from."""
    return {"started": True, "namespaces": ["strategies"], "ctx_ns": "strategies",
            "manifests": [SERVICE, *manifests], "pods": {"user": dict(USER_POD)}}


def _has_probe(d):
    return bool((d.get("probes") or {}).get("readiness"))


# ------------------------------------------------------------- the user loop --
# The assignment's "user" is a curl pod running two shell loops. A scripted world
# has no shell inside a pod, so the two loops are recognised as typed — and both
# ask the engine's own Service machinery what a request would get right now.
MAX_LOOP = 10000       # a `seq 1 100000000` counter is answered with a sample, not a hang
WINDOW = 34            # requests per loop window: 34 x 0.3s ≈ two cluster ticks
PER_TICK = 17
ROW = 12


def _user_ns(world):
    pod = world.k8s["pods"].get("user")
    return pod["ns"] if pod and pod["status"] == "Running" else None


def _no_user(world, io, host="web"):
    io.print(f"curl: (6) Could not resolve host: {host}")
    io.print(c("(`web` is a cluster-DNS name, and cluster DNS only exists INSIDE a pod. Start the "
               "assignment's user pod first — kubectl run user --image=curlimages/curl -it --rm "
               "-- sh — then run the loop from there.)", "dim"))
    world.flags["_noop"] = True


_CURL_VALUE_FLAGS = {"-m", "--max-time", "-H", "--header", "-o", "--output", "-w", "--write-out",
                     "-X", "--request", "-d", "--data", "--data-raw", "-A", "--user-agent",
                     "--connect-timeout", "-u", "--user", "--retry", "-e", "--referer",
                     "-b", "--cookie", "-c", "--cookie-jar", "-x", "--proxy", "-F", "--form",
                     "-T", "--upload-file"}


_CURL_VALUE_SHORT = "mHowXdAubcexFT"  # short flags that take a value, also when bundled: `-sm 1`


def _url_host(text):
    """The host a `curl` line asks for: its first non-flag argument, scheme optional
    (real curl defaults to http), path and :port dropped."""
    after = re.split(r"\bcurl\s+", text, maxsplit=1)
    cmd = re.split(r"\|\||&&|[;|]", after[-1], maxsplit=1)[0]
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    for t in toks:                              # a URL with a scheme is unambiguous
        if re.match(r"^\w+://", t.strip("'\"")):
            host = re.sub(r"^\w+://", "", t.strip("'\""))
            return re.split(r"[/:?]", host, maxsplit=1)[0] or "web"
    skip = False
    for t in toks:
        if skip:
            skip = False
        elif t in _CURL_VALUE_FLAGS or re.fullmatch(rf"-[A-Za-z]*[{_CURL_VALUE_SHORT}]", t):
            skip = True
        elif not t.startswith("-"):
            host = re.sub(r"^\w+://", "", t.strip("'\""))
            return re.split(r"[/:?]", host, maxsplit=1)[0] or "web"
    return "web"


def _curl_args(text):
    """The tokens of the one `curl` in a line, cut at the first shell operator."""
    text = re.sub(r"\$\(\s*minikube\s+ip\s*\)|`\s*minikube\s+ip\s*`", MINIKUBE_IP, text)
    after = re.split(r"\bcurl\s+", text, maxsplit=1)[-1]
    try:
        toks = shlex.split(after)
    except ValueError:
        toks = after.split()
    for i, t in enumerate(toks):
        if t in ("||", "&&", ";", "|") or t.endswith(";"):
            return toks[:i] + ([t[:-1]] if t.endswith(";") and len(t) > 1 else [])
    return toks


def _curl_shape(text):
    """The flags that decide what curl PRINTS: -i (headers too), -I (headers
    only), -v (the conversation, on stderr), -w FORMAT, -o PATH. Bundled
    (`-sv`, `-so /dev/null`) and attached (`-w%{http_code}`) forms count."""
    toks = _curl_args(text)
    shape = {"i": False, "I": False, "v": False, "w": None, "o": None}
    longs = {"--include": "i", "--head": "I", "--verbose": "v"}
    i = 0
    while i < len(toks):
        t, nxt = toks[i], (toks[i + 1] if i + 1 < len(toks) else "")
        if t in longs:
            shape[longs[t]] = True
        elif t in ("--write-out", "--output"):
            shape[t[2]], i = nxt, i + 1
        elif t.startswith(("--write-out=", "--output=")):
            shape[t[2]] = t.split("=", 1)[1]
        elif re.fullmatch(r"-[A-Za-z].*", t) and not t.startswith("--"):
            for j, ch in enumerate(t[1:], 1):
                if ch in "iIv":
                    shape[ch] = True
                elif ch in _CURL_VALUE_SHORT:
                    val = t[j + 1:] or nxt
                    if ch in "wo":
                        shape[ch] = val
                    if not t[j + 1:]:
                        i += 1
                    break
        i += 1
    return shape


REASON = {200: "OK", 404: "Not Found", 503: "Service Temporarily Unavailable"}
WRITE_OUT = ("http_code", "response_code", "remote_ip", "remote_port", "size_download",
             "content_type", "url_effective", "time_total", "num_connects")


def _write_out(fmt, vals):
    """curl's -w: %{variable} filled in, \\n and \\t turned into the characters.
    (stdout text, warnings for stderr) — an unknown variable prints empty."""
    bad = []

    def var(m):
        if m.group(1) in vals:
            return str(vals[m.group(1)])
        bad.append(f"curl: unknown --write-out variable: '{m.group(1)}'")
        return ""
    out = re.sub(r"%%|%\{(\w+)\}", lambda m: "%" if m.group(0) == "%%" else var(m), fmt)
    return out.replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\r"), bad


def _sent_headers(text):
    """The -H headers exactly as typed — `-v` echoes them verbatim; only rule
    matching (`_curl_parts`) lower-cases them."""
    toks, out = _curl_args(text), []
    for i, t in enumerate(toks):
        if t in ("-H", "--header") and i + 1 < len(toks):
            out.append(toks[i + 1])
        elif t.startswith("-H") and len(t) > 2:
            out.append(t[2:])
    return [h for h in out if ":" in h]


def _curl_render(text, status, body, host, ip, ctype):
    """One response as curl prints it: (stdout, stderr before it, stderr after
    it). `status` 0 means no response at all — only -w has anything to say then
    (http_code 000)."""
    shape = _curl_shape(text)
    out, err, after = "", [], []
    head = [] if not status else [
        f"HTTP/1.1 {status} {REASON.get(status, '')}".rstrip(),
        f"Date: {formatdate(usegmt=True)}", f"Content-Type: {ctype}",
        f"Content-Length: {len(body.encode())}", "Connection: keep-alive"]
    if status and shape["v"]:
        typed = _sent_headers(text)
        own = next((h for h in typed if h.split(":", 1)[0].strip().lower() == "host"), None)
        host_line = "> " + (own.strip() if own else f"Host: {host}")
        extra = ["> " + h.strip() for h in typed if h is not own]
        err += ([f"*   Trying {ip}:80...", f"* Connected to {host} ({ip}) port 80",
                 f"> {'HEAD' if shape['I'] else 'GET'} / HTTP/1.1", host_line,
                 "> User-Agent: curl/8.11.1", "> Accept: */*"] + extra + [">"]
                + [f"< {h}" for h in head] + ["<"])
    if shape["o"] is None:              # -o takes everything curl would print, headers too
        if status and (shape["i"] or shape["I"]):
            out += "\n".join(head) + "\n\n"
        if status and not shape["I"]:
            out += body
    if status and shape["v"]:
        after.append(f"* Connection #0 to host {host} left intact")
    if shape["w"] is not None:
        vals = {"http_code": f"{status:03d}", "response_code": f"{status:03d}",
                "remote_ip": ip if status else "", "remote_port": 80 if status else 0,
                "size_download": 0 if shape["I"] or not status else len(body.encode()),
                "content_type": ctype if status else "", "url_effective": f"http://{host}/",
                "time_total": "0.003121" if status else "1.001523", "num_connects": int(bool(status))}
        written, bad = _write_out(shape["w"], vals)
        out += written
        after += bad
    return out, err, after


def _curl_show(io, text, status, body, host, ip, ctype):
    """Print one curl at the prompt: stderr's opening, the stream, stderr's close."""
    out, before, after = _curl_render(text, status, body, host, ip, ctype)
    for line in before:
        io.print(line)
    _print_stream(io, out)
    for line in after:
        io.print(line)


def _print_warnings(io, warned):
    """A loop's stderr warnings skip the pipe: the real terminal shows one per
    request; here each distinct one is shown once."""
    for line in sorted(warned):
        io.print(line)


def _print_stream(io, out):
    """stdout the way a terminal shows it: one trailing newline is the line end."""
    if out:
        for line in (out[:-1] if out.endswith("\n") else out).split("\n"):
            io.print(line)


def _stream_lines(stream):
    """The lines `sort | uniq -c` sees in a stream — the last one even without a newline."""
    return (stream[:-1] if stream.endswith("\n") else stream).split("\n") if stream else []


def _one(world, host, ns):
    """One request from the user pod: the page text, or None for a FAIL."""
    hit = _resolve_in_cluster(world, host, ns)
    if hit is None or hit[0] != "service":
        return None
    page, _why, _pod = _service_request(world, hit[1])
    return page.strip() if page is not None else None


def _ready_by_version(world, host, ns):
    """How many Ready pods stand behind the Service, by the version they answer."""
    hit = _resolve_in_cluster(world, host, ns)
    if hit is None or hit[0] != "service":
        return {}
    svc = world.k8s["services"][hit[1]]
    ips = {ep.rsplit(":", 1)[0] for ep in _endpoints_for(world, svc)}
    return dict(Counter((_serve(p, pd) or "?").strip()
                        for p, pd in world.k8s["pods"].items() if pd.get("ip") in ips))


def _rolling(world):
    return any(d.get("roll") for d in world.k8s["deployments"].values())


def _record(world, kind, host, ns, got, fail, mid_roll):
    """What users experienced — the one thing a strategy is judged on."""
    hit = _resolve_in_cluster(world, host, ns)
    sel = dict(_svc_selector(world.k8s["services"][hit[1]])) if hit and hit[0] == "service" else {}
    host = hit[1] if hit else host      # one canonical name per Service, however it was typed
    web = world.k8s["deployments"].get("web")
    world.flags.setdefault("strat_log", []).append({
        "kind": kind, "host": host, "n": sum(got.values()) + fail, "versions": dict(got),
        "fail": fail, "mid_roll": mid_roll, "sel": sel, "rev": web["revision"] if web else None,
        "probe": bool(web and _has_probe(web)),
        "strategy": ((web or {}).get("strategy") or {}).get("type") or "RollingUpdate",
        "pods": _ready_by_version(world, host, ns)})


def _loop(world, m, io):
    """`while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done` — one
    window of it. Time passes while it runs, so a rollout moves under the user."""
    host = _url_host(m.group(0))
    ns = _user_ns(world)
    if ns is None:
        return _no_user(world, io, host)
    out, got, fail, mid = [], Counter(), 0, False
    for i in range(WINDOW):
        mid = mid or _rolling(world)
        page = _one(world, host, ns)
        out.append(page if page is not None else "FAIL")
        if page is None:
            fail += 1
        else:
            got[page] += 1
        if (i + 1) % PER_TICK == 0:
            _k8s_tick(world)
    for i in range(0, len(out), ROW):
        io.print(" ".join(f"{s:<4}" for s in out[i:i + ROW]).rstrip())
    io.print("^C")
    mix = " · ".join(f"{v} x{n}" for v, n in sorted(got.items())) or "nothing"
    io.print(c(f"({WINDOW} requests, one per 0.3s: {mix} · FAIL x{fail}"
               + (f" ≈ {fail * 0.3:.1f}s without an answer" if fail else "")
               + "  — the real loop never stops; Ctrl-C ends this window)", "dim"))
    _record(world, "loop", host, ns, got, fail, mid)


# `$(seq 1 100)`, `$(seq 100)` and `{1..100}` are the same hundred iterations.
_FOR = (r"for\s+\w+\s+in\s+(?:\$\(\s*seq\s+(?:(?P<a>\d+)\s+)?(?P<z>\d+)\s*\)"
        r"|\{(?P<ba>\d+)\.\.(?P<bz>\d+)\})\s*;\s*do\s+")
_COUNT = (_FOR + r"""(?P<cmd>curl\s+(?:'[^']*'|"[^"]*"|[^;|&'"])+?);\s*done"""
          r"\s*\|\s*sort\s*\|\s*uniq\s+-c")


def _iterations(m):
    """How many times the loop body runs: seq counts up only, a brace either way."""
    if m.group("z") is not None:
        return max(0, int(m.group("z")) - int(m.group("a") or 1) + 1)
    return abs(int(m.group("bz")) - int(m.group("ba"))) + 1


def _sample(io, m):
    """The loop's request count, capped — with a note when the cap bites."""
    asked = _iterations(m)
    total = min(asked, MAX_LOOP)
    if total < asked:
        io.print(c(f"(a sample of {MAX_LOOP} requests stands in for {asked} — the real loop "
                   "would just take longer)", "dim"))
    return total


def _count(world, m, io):
    """`for i in $(seq 1 100); do curl -s http://web; done | sort | uniq -c` — the
    assignment's split counter. Instant: no cluster time passes in a hundred
    sub-second requests."""
    text = m.group("cmd")
    host = _url_host(text)
    ns = _user_ns(world)
    if ns is None:
        return _no_user(world, io, host)
    total = _sample(io, m)
    got, fail, stream, warned = Counter(), 0, "", set()
    mid = _rolling(world)
    for _ in range(total):
        page = _one(world, host, ns)
        if page is None:
            fail += 1
        else:
            got[page] += 1
        out, _before, after = _curl_render(text, 200 if page is not None else 0,
                                           (page or "") + "\n", host,
                                           _pod_side_ip(world, host, ns), "text/plain; charset=utf-8")
        stream += out
        warned.update(e for e in after if e.startswith("curl:"))
    _print_warnings(io, warned)
    lines = Counter(_stream_lines(stream))
    for line in sorted(lines, key=collate):
        io.print(f"{lines[line]:>7} {line}")
    if _curl_shape(text)["v"]:
        io.print(c("(-v writes to stderr, and a pipe only carries stdout — on a real terminal that "
                   "conversation would scroll past once per request, outside the count.)", "dim"))
    if fail and _curl_shape(text)["w"] is None:
        io.print(c(f"(the counts add up to {total - fail}, not {total}: `curl -s` prints NOTHING "
                   f"for a failed request, so the {fail} missing lines ARE the failures.)", "dim"))
    _record(world, "count", host, ns, got, fail, mid)
    world.flags["_noop"] = True


def _curl(world, m, io):
    """A single `curl` typed inside the user pod."""
    host = _url_host(m.group(0))
    ns = _user_ns(world)
    if ns is None:
        return _no_user(world, io, host)
    page = _one(world, host, ns)
    if page is None:
        _cluster_http(world, _Silenced(io) if _silent(m.group(0)) else io, f"http://{host}", ns)
    _curl_show(io, m.group(0), 200 if page is not None else 0, (page or "") + "\n",
               host, _pod_side_ip(world, host, ns), "text/plain; charset=utf-8")
    _saved_note(io, m.group(0), page is not None, "the user pod's own filesystem")
    _record(world, "curl", host, ns, Counter({page: 1}) if page is not None else Counter(),
            int(page is None), _rolling(world))
    world.flags["_noop"] = True


def _silent(text):
    """-s without -S: curl keeps its own error messages to itself."""
    flags = "".join(t[1:] for t in _curl_args(text) if re.fullmatch(r"-[A-Za-z]+", t))
    return "s" in flags and "S" not in flags


class _Silenced:
    """An io that swallows curl's own `curl: (N) …` lines and keeps the rest."""

    def __init__(self, io):
        self._io = io

    def print(self, *args):
        if not str(args[0] if args else "").startswith("curl: ("):
            self._io.print(*args)


def _pod_side_ip(world, host, ns):
    """The address a cluster-DNS name resolved to, for -v and %{remote_ip}."""
    hit = _resolve_in_cluster(world, host, ns)
    if hit and hit[0] == "service":
        return world.k8s["services"][hit[1]].get("clusterIP") or _svc_ip(hit[1])
    return host


def _saved_note(io, text, answered, where):
    """-o FILE: the body went to a file, not the screen — say where it lives."""
    path = _curl_shape(text)["o"]
    if answered and path and path != "/dev/null":
        io.print(c(f"(the page went into {path} in {where}, not onto the screen — this world "
                   "keeps no copy; -o /dev/null is the usual way to throw a body away)", "dim"))


def _sed_range(world, m, io):
    """`sed -i '/start/,/end/d' FILE` — drop a block of lines, the way the
    assignment's "remove the rollingUpdate block" is done from a terminal."""
    start, end, extra, name = m.group(1), m.group(2), m.group(3), m.group(4)
    if name not in world.files:
        io.print(f"sed: can't read {name}: No such file or directory")
        world.flags["_noop"] = True
        return
    try:
        start_re = re.compile(start)
        end_re = re.compile(end) if end else None
    except re.error:
        io.print("sed: -e expression #1, char 0: unterminated address regex")
        world.flags["_noop"] = True
        return
    count = int(extra) if extra else None       # `/start/,+N` — N more lines after the match
    lines, out, skipping, hit, left = world.files[name].split("\n"), [], False, False, 0
    for ln in lines:
        if not skipping and start_re.search(ln):
            skipping = hit = True
            left = count or 0
            if end_re is None and count is None:
                skipping = False                # a lone `/re/d` drops just this line
                continue
            if count is None:
                continue                        # GNU sed looks for the end address on the NEXT line
            if left == 0:
                skipping = False
            continue
        if not skipping:
            out.append(ln)
        elif count is not None:
            left -= 1
            if left <= 0:
                skipping = False
        elif end_re.search(ln):
            skipping = False
    if hit:
        world.files[name] = "\n".join(out)
        _mark_edited(world, name)
    else:
        io.print(c(f"(0 lines matched /{start}/ in {name} — the file is untouched.)", "dim"))
        world.flags["_noop"] = True


HANDLERS = [
    (r"cat\s+.*", _cat),
    (r"kubectl\s+(?:(?:-n|--namespace)[=\s]\S+\s+)?exec\s+(?:(?:-n|--namespace)[=\s]\S+\s+|-\S+\s+)*"
     r"(?:pods?/)?user\s+(?:(?:-n|--namespace)[=\s]\S+\s+)?--\s+curl\s+.*", _curl),
    (r"sed\s+-i\s+'/(.+?)/(?:,\s*(?:/(.+?)/|\+(\d+)))?\s*d'\s+(\S+)", _sed_range),
    (r"sed\s+.*", _sed),
    (r"while\s+true;\s*do\s+curl\s+.*done", _loop),
    (_COUNT, _count),
    (r"curl\s+.*", _curl),
]

HELP_LINES = [
    "   tools: kubectl · cat · sed -i 's/old/new/' file · ls — YAML lives in the task folders",
    "   the user pod runs the assignment's loops, typed exactly as the assignment prints them:",
    "     while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
    "     for i in $(seq 1 100); do curl -s http://web; done | sort | uniq -c",
    "   the cluster has a clock: every kubectl command is a few seconds; `kubectl rollout status` waits",
]


# ------------------------------------------------------------ world readers --
def _dep(w, name="web"):
    return w.k8s["deployments"].get(name) if w.k8s else None


def _text(tkey):
    return next((a[6:] for a in tkey.split()[1:] if a.startswith("-text=")), None)


def _pods_of(w, name):
    return [pd for pd in w.k8s["pods"].values() if pd.get("deploy") == name]


def _ready(w, name):
    return sum(1 for pd in _pods_of(w, name) if _pod_ready(pd))


def _at_rest(w, name, text, replicas):
    """The Deployment runs `text` on every one of `replicas` Ready pods, nothing else."""
    d = _dep(w, name)
    pods = _pods_of(w, name)
    return bool(d and _text(d["image"]) == text and not d.get("roll") and len(pods) == replicas
                and all(pd["image"] == d["image"] and _pod_ready(pd) for pd in pods))


def _log(w):
    return w.flags.get("strat_log", [])


def _saw(w, *tests):
    """True if the user log contains entries satisfying `tests` IN THIS ORDER —
    which is how an objective asks "after the flip, users saw only v2"."""
    it = iter(_log(w))
    return all(any(t(e) for e in it) for t in tests)


def _only(version, host="web", min_n=10):
    return lambda e: (e["host"] == host and e["n"] >= min_n and e["fail"] == 0
                      and set(e["versions"]) == {version})


def _rolls(w):
    # COUPLED with engine._roll_react, which writes one record per finished rollout
    # (surge, unavail, recreate, peak, low, down) — change both together.
    return w.flags.get("rolls_done", [])


def _selector(w, name="web"):
    svc = w.k8s["services"].get(name)
    return _svc_selector(svc) if svc else {}


def _sees(version, color, host="web"):
    """A log entry where the Service pointed at `color` and users saw only `version`."""
    only = _only(version, host)
    return lambda e: only(e) and e["sel"].get("color") == color


def _ratio(**by_version):
    """A 100-request count taken while exactly these pods stood Ready."""
    return lambda e: (e["kind"] == "count" and e["host"] == "web" and e["n"] >= 100
                      and e["pods"] == by_version)


# ------------------------------------------------------------------ missions --
V1_ROLLING = deployment(cause="v1")

MISSIONS = [
    {
        "id": "strat-01",
        "topic": "strategies",
        "title": "Rolling Update 🔄 — six pods, zero dropped requests",
        "vault_note": "Kubernetes Deployment Strategies",
        "brief": ("Home assignment, Setup + Task 1. A tiny web server (hashicorp/http-echo) replies\n"
                  "with whatever text you give it, so `-text=v1` vs `-text=v2` lets you SEE which\n"
                  "version answered. A curl pod called `user` hits the Service in a loop: that loop\n"
                  "is how you watch a strategy from the customer's side.\n\n"
                  "Create the namespace, ship six pods of v1, roll them to v2 while the user keeps\n"
                  "asking, catch the two ReplicaSets mid-flight, roll back — then repeat the update\n"
                  "with two other maxSurge / maxUnavailable settings and compare. The cluster has a\n"
                  "clock: each command is a few seconds, so a rollout takes several of them.\n"
                  "Files: service.yaml and task1/deployment.yaml (it already carries a change-cause\n"
                  "annotation — `sed -i` edits it from the terminal)."),
        "world": {
            "k8s": {"started": True},
            "files": {"service.yaml": SERVICE, "task1/deployment.yaml": V1_ROLLING},
            "flags": {"k8s_stepwise": True},
        },
        "handlers": HANDLERS,
        "help_lines": HELP_LINES,
        "objectives": [
            {"desc": "Make a namespace for the assignment and set your context to it", "xp": 10,
             "hint": "kubectl create namespace strategies, then "
                     "kubectl config set-context --current --namespace=strategies",
             "check": lambda w: (w.k8s and "strategies" in w.k8s["namespaces"]
                                 and w.k8s.get("ctx_ns") == "strategies")},
            {"desc": "Start the user: a curl pod that will call the Service", "xp": 10,
             "hint": "kubectl run user --image=curlimages/curl -it --rm -- sh",
             "check": lambda w: (w.k8s and w.k8s["pods"].get("user", {}).get("ns") == "strategies")},
            {"desc": "Apply the Service and the v1 Deployment, and wait until all six pods are Ready",
             "xp": 15,
             "hint": "kubectl apply -f service.yaml, kubectl apply -f task1/deployment.yaml, then "
                     "kubectl rollout status deployment/web — it waits for you.",
             "check": lambda w: (_at_rest(w, "web", "v1", 6) and w.k8s["services"].get("web")
                                 and len(_endpoints_for(w, w.k8s["services"]["web"])) == 6)},
            {"desc": "Run the user loop and watch it print v1 and nothing else", "xp": 10,
             "hint": "From the user pod: while true; do curl -s -m 1 http://web || echo FAIL; "
                     "sleep 0.3; done",
             "check": lambda w: _saw(w, _only("v1"))},
            {"desc": "Roll out v2: change the text AND the change-cause, then apply", "xp": 20,
             "hint": "sed -i 's/-text=v1/-text=v2/' task1/deployment.yaml and "
                     "sed -i 's/change-cause: \"v1\"/change-cause: \"v2\"/' task1/deployment.yaml, "
                     "then kubectl apply -f task1/deployment.yaml",
             "check": lambda w: (_dep(w) and _text(_dep(w)["image"]) == "v2"
                                 and _dep(w)["revlog"][-1]["cause"] == "v2")},
            {"desc": "Catch it mid-rollout: kubectl get rs while two ReplicaSets both hold pods",
             "xp": 15,
             "hint": "Right after the apply, run kubectl get pods, then kubectl get rs — twice if "
                     "you can. Old ReplicaSet shrinks while the new one grows.",
             "check": lambda w: w.flags.get("get_rs_mid_roll")},
            {"desc": "See v1 and v2 answer the SAME loop, with zero FAIL", "xp": 15,
             "hint": "Apply again later and run the loop DURING the roll: after the apply, "
                     "kubectl get pods once, then the while-loop. (Or do it on the next update.)",
             "check": lambda w: _saw(w, lambda e: (e["mid_roll"] and e["fail"] == 0
                                                   and set(e["versions"]) == {"v1", "v2"}))},
            {"desc": "Let it finish, then read the rollout history", "xp": 15,
             "hint": "kubectl rollout status deployment/web, then kubectl rollout history "
                     "deployment/web — the CHANGE-CAUSE column is the annotation you set.",
             "check": lambda w: (w.flags.get("rollout_history_web") and _dep(w)
                                 and [r["cause"] for r in _dep(w)["revlog"]][-2:] == ["v1", "v2"]
                                 and w.flags.get("rollout_status_web") == "ok")},
            {"desc": "Roll back with one command and confirm the loop prints v1 again", "xp": 20,
             "hint": "kubectl rollout undo deployment/web, kubectl rollout status deployment/web, "
                     "then run the loop again.",
             "check": lambda w: (_at_rest(w, "web", "v1", 6) and w.flags.get("rolled_back_web")
                                 and _dep(w)["revision"] >= 3
                                 and _saw(w, lambda e: e["rev"] == _dep(w)["revision"]
                                          and _only("v1")(e)))},
            {"desc": "Repeat the update with surge 0 / unavailable 3, then surge 3 / unavailable 0",
             "xp": 25,
             "hint": "sed -i 's/maxSurge: 2/maxSurge: 0/' and 's/maxUnavailable: 2/"
                     "maxUnavailable: 3/' on the file, apply, rollout status. Undo, then "
                     "surge 3 / unavailable 0 and apply again. The status line says the peak.",
             "check": lambda w: (any(r["surge"] == 0 and r["unavail"] == 3 and not r["recreate"]
                                     for r in _rolls(w))
                                 and any(r["surge"] == 3 and r["unavail"] == 0
                                         and not r["recreate"] for r in _rolls(w)))},
        ],
        "teach": [
            "A namespace is a folder for the assignment, and the CONTEXT is which folder kubectl "
            "stands in — forget it and objects scatter across `default`.",
            "The user pod is the point of view that matters: a rollout is judged by what a "
            "customer's request got, not by what `kubectl get pods` says.",
            "READY 6/6 is the Deployment's own claim; the Service's endpoints are the proof. Wait "
            "for `rollout status`, not for a guess.",
            "A steady loop with zero FAIL and one version is the baseline every later strategy is "
            "compared against.",
            "A new pod template means a NEW ReplicaSet — the annotation is only a label for the "
            "revision, which is why `change-cause` is how you write release notes into history.",
            "During a rolling update two ReplicaSets own pods at once: the new one climbs "
            "within maxSurge while the old one falls within maxUnavailable.",
            "Mixed v1/v2 answers with no FAIL IS the guarantee — and also the catch: both "
            "versions must be able to run side by side (same database, same API).",
            "`rollout history` is one row per ReplicaSet; a Deployment is a pointer at one of them.",
            "Rollback is instant because the old ReplicaSet was never deleted — and the revision "
            "you return to is renumbered as the newest.",
            "maxSurge costs spare capacity (peak pods); maxUnavailable costs serving capacity "
            "(lowest ready). On a cluster nearly out of CPU surge 0 is the setting that fits — "
            "at the price of running thin during the roll.",
        ],
        "solution": [
            "kubectl create namespace strategies",
            "kubectl config set-context --current --namespace=strategies",
            "kubectl run user --image=curlimages/curl -it --rm -- sh",
            "cat task1/deployment.yaml",
            "kubectl apply -f service.yaml",
            "kubectl apply -f task1/deployment.yaml",
            "kubectl rollout status deployment/web",
            "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
            "sed -i 's/-text=v1/-text=v2/' task1/deployment.yaml",
            "sed -i 's/change-cause: \"v1\"/change-cause: \"v2\"/' task1/deployment.yaml",
            "kubectl apply -f task1/deployment.yaml",
            "kubectl get pods",
            "kubectl get rs",
            "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
            "kubectl rollout status deployment/web",
            "kubectl rollout history deployment/web",
            "kubectl rollout undo deployment/web",
            "kubectl rollout status deployment/web",
            "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
            "sed -i 's/maxSurge: 2/maxSurge: 0/' task1/deployment.yaml",
            "sed -i 's/maxUnavailable: 2/maxUnavailable: 3/' task1/deployment.yaml",
            "kubectl apply -f task1/deployment.yaml",
            "kubectl rollout status deployment/web",
            "kubectl rollout undo deployment/web",
            "kubectl rollout status deployment/web",
            "sed -i 's/maxSurge: 0/maxSurge: 3/' task1/deployment.yaml",
            "sed -i 's/maxUnavailable: 3/maxUnavailable: 0/' task1/deployment.yaml",
            "kubectl apply -f task1/deployment.yaml",
            "kubectl rollout status deployment/web",
        ],
    },
]

PART_A = deployment(replicas=4, text="v3", strategy=("RollingUpdate", 1, 1), listen=9999)
PART_B = deployment(replicas=4, text="v3", strategy=("RollingUpdate", 1, 1), listen=9999,
                    probe=0, min_ready=10, deadline=60)
RECREATE_BASE = deployment(strategy=("RollingUpdate", 2, 2))
SLOW_START = deployment(text="v3", strategy=("Recreate", None, None), probe=10)

MISSIONS.append({
    "id": "strat-02",
    "topic": "strategies",
    "title": "Broken Release 🧯 — probes, rollback and Recreate",
    "vault_note": "Kubernetes Deployment Strategies",
    "brief": ("Home assignment, Tasks 2 and 3. Version v3 is broken in the most ordinary way there is:\n"
              "the app STARTS — it just listens on :9999 while the Service sends traffic to :5678.\n"
              "Ship it twice. First with no readiness probe: watch the pods say READY while every\n"
              "user request FAILs. Undo it. Then with a tcpSocket probe, minReadySeconds and a\n"
              "progressDeadline: the rollout stalls, the users never notice, and Kubernetes still\n"
              "does NOT roll back for you.\n\n"
              "Then Recreate: stop everything, start everything, and measure the gap — twice, the\n"
              "second time with a slow-starting app. The cluster, the web Service, the user pod and\n"
              "four pods of v1 are already running. Files: task2/ (part-a.yaml and part-b.yaml are\n"
              "the two ships of v3) and task3/."),
    "world": {
        "k8s": _cluster(deployment(replicas=4, strategy=("RollingUpdate", 1, 1))),
        "files": {"service.yaml": SERVICE, "task2/deployment.yaml": deployment(
                      replicas=4, strategy=("RollingUpdate", 1, 1)),
                  "task2/part-a.yaml": PART_A, "task2/part-b.yaml": PART_B,
                  "task3/deployment.yaml": RECREATE_BASE, "task3/slow-start.yaml": SLOW_START},
        "flags": {"k8s_stepwise": True},
    },
    "handlers": HANDLERS,
    "help_lines": HELP_LINES,
    "objectives": [
        {"desc": "Part A: ship the broken v3 with NO readiness probe", "xp": 15,
         "hint": "cat task2/part-a.yaml (look at args: -listen=:9999), then "
                 "kubectl apply -f task2/part-a.yaml",
         "check": lambda w: (_dep(w) and "-listen=:9999" in _dep(w)["image"]
                             and not _has_probe(_dep(w)))},
        {"desc": "Let it roll out, then run the user loop: every request FAILs while every pod is READY",
         "xp": 20,
         "hint": "kubectl rollout status deployment/web, kubectl get pods (1/1 on all four!), then "
                 "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
         "check": lambda w: _saw(w, lambda e: (e["n"] >= 10 and e["fail"] == e["n"]
                                               and sum(e["pods"].values()) == 4))},
        {"desc": "Undo it — and watch the users recover", "xp": 15,
         "hint": "kubectl rollout undo deployment/web, kubectl rollout status deployment/web, "
                 "then the user loop again.",
         "check": lambda w: (_at_rest(w, "web", "v1", 4) and w.flags.get("rolled_back_web")
                             and _saw(w, lambda e: e["rev"] == _dep(w)["revision"]
                                      and _only("v1")(e)))},
        {"desc": "Part B: ship the broken v3 again — with a probe, minReadySeconds and a deadline",
         "xp": 15,
         "hint": "cat task2/part-b.yaml first: a tcpSocket readinessProbe on 5678, minReadySeconds "
                 "10, progressDeadlineSeconds 60. Then kubectl apply -f task2/part-b.yaml",
         "check": lambda w: (_dep(w) and "-listen=:9999" in _dep(w)["image"]
                             and _has_probe(_dep(w)) and _dep(w)["minReady"] == 10
                             and _dep(w)["deadline"] == 60)},
        {"desc": "Run the loop DURING the stalled rollout: the users see only v1, no FAIL", "xp": 15,
         "hint": "kubectl get pods once (new pods sit at 0/1), then the while-loop.",
         "check": lambda w: _saw(w, lambda e: (e["probe"] and e["mid_roll"] and e["fail"] == 0
                                               and e["n"] >= 10 and set(e["versions"]) == {"v1"}))},
        {"desc": "Read the verdict: rollout status gives up, describe shows the Conditions", "xp": 20,
         "hint": "kubectl rollout status deployment/web (it waits out the 60s deadline), then "
                 "kubectl describe deployment web — Progressing=False, ProgressDeadlineExceeded.",
         "check": lambda w: (w.flags.get("rollout_status_web") == "stuck"
                             and w.flags.get("describe_stuck_web"))},
        {"desc": "Kubernetes did not roll back by itself — you do, and everything is v1 again",
         "xp": 15,
         "hint": "kubectl get pods (3 v1 stayed, 2 v3 sit unready), then kubectl rollout undo "
                 "deployment/web and wait for it.",
         "check": lambda w: (_at_rest(w, "web", "v1", 4) and not _dep(w).get("stuck")
                             and _dep(w)["revision"] >= 5)},
        {"desc": "Task 3: switch to Recreate but leave the rollingUpdate block — the API refuses",
         "xp": 15,
         "hint": "sed -i 's/type: RollingUpdate/type: Recreate/' task3/deployment.yaml, then "
                 "kubectl apply -f task3/deployment.yaml and read the error.",
         "check": lambda w: w.flags.get("api_rejected_recreate")},
        {"desc": "Remove the whole rollingUpdate block and deploy v1 with Recreate", "xp": 15,
         "hint": "sed -i '/rollingUpdate:/,/maxUnavailable/d' task3/deployment.yaml, apply it, "
                 "and kubectl rollout status deployment/web.",
         "check": lambda w: (_dep(w) and (_dep(w)["strategy"] or {}).get("type") == "Recreate"
                             and not _dep(w)["strategy"].get("hasRolling")
                             and _at_rest(w, "web", "v1", 6))},
        {"desc": "Update to v2 while the loop runs: count the FAIL lines, read the downtime", "xp": 20,
         "hint": "sed -i 's/-text=v1/-text=v2/' task3/deployment.yaml, apply, then the loop right "
                 "away, then kubectl rollout status deployment/web for the number.",
         "check": lambda w: (any(r["recreate"] and r["down"] > 0 for r in _rolls(w))
                             and _saw(w, lambda e: (e["strategy"] == "Recreate" and e["mid_roll"]
                                                    and e["fail"] >= 3))
                             and _at_rest(w, "web", "v2", 6))},
        {"desc": "Simulate a slow-starting app (initialDelaySeconds 10), update to v3, measure again",
         "xp": 20,
         "hint": "kubectl apply -f task3/slow-start.yaml, the loop, then kubectl rollout status "
                 "deployment/web — the downtime line should be longer than last time.",
         "check": lambda w: (len([r for r in _rolls(w) if r["recreate"]]) >= 2
                             and [r for r in _rolls(w) if r["recreate"]][-1]["down"]
                             > [r for r in _rolls(w) if r["recreate"]][0]["down"]
                             and _at_rest(w, "web", "v3", 6))},
    ],
    "teach": [
        "A pod can RUN and still be broken: the process started, it just is not where the Service "
        "is knocking. Nothing in Kubernetes looks inside the app on its own.",
        "READY is the probe's verdict, and with no probe the verdict is automatically yes. The "
        "rolling update then did its job perfectly — it replaced every healthy pod with a broken "
        "one, at a controlled pace.",
        "Rollback is the cure for a bad release, and it is just the previous ReplicaSet scaling "
        "back up — which is why it is fast.",
        "A readiness probe is the gate between 'started' and 'receives traffic'; minReadySeconds "
        "makes a new pod prove itself for a while before it counts, and progressDeadlineSeconds "
        "puts a clock on the whole rollout.",
        "With a probe the broken pods never join the Service: five pods may exist (four plus "
        "maxSurge 1) and three must stay available (four minus maxUnavailable 1), so only two "
        "new ones are created, they never turn Ready, and the users saw nothing.",
        "`rollout status` exits non-zero when the deadline passes — that is the hook for a CI "
        "pipeline to fail the release. The cluster is stalled, not repaired.",
        "Kubernetes never rolls back by itself: a stalled rollout just sits there, safe but "
        "unfinished, until a human or a pipeline runs `rollout undo`. Alerting on "
        "ProgressDeadlineExceeded is the on-call job.",
        "Recreate and rollingUpdate are different strategy shapes: a Recreate Deployment cannot "
        "carry rollingUpdate settings, and the API server says so.",
        "Recreate means every old pod stops before any new one starts — simple, no mixed "
        "versions, and a hole in service you can count in seconds.",
        "The Recreate gap is stop time plus start time: roughly the whole pod lifecycle in a row "
        "with nobody serving. Use it when two versions must never overlap (an incompatible "
        "schema, a single-writer job) or an outage window is free.",
        "A slow-starting app stretches the hole: with a readiness probe the new pods only join "
        "when ready, so initialDelaySeconds is added to the downtime — the cost of a start-up "
        "you cannot overlap.",
    ],
    "solution": [
        "kubectl get pods",
        "cat task2/part-a.yaml",
        "kubectl apply -f task2/part-a.yaml",
        "kubectl rollout status deployment/web",
        "kubectl get pods",
        "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
        "kubectl rollout undo deployment/web",
        "kubectl rollout status deployment/web",
        "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
        "cat task2/part-b.yaml",
        "kubectl apply -f task2/part-b.yaml",
        "kubectl get pods",
        "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
        "kubectl rollout status deployment/web",
        "kubectl describe deployment web",
        "kubectl get pods",
        "kubectl rollout undo deployment/web",
        "kubectl rollout status deployment/web",
        "sed -i 's/type: RollingUpdate/type: Recreate/' task3/deployment.yaml",
        "kubectl apply -f task3/deployment.yaml",
        "sed -i '/rollingUpdate:/,/maxUnavailable/d' task3/deployment.yaml",
        "kubectl apply -f task3/deployment.yaml",
        "kubectl rollout status deployment/web",
        "sed -i 's/-text=v1/-text=v2/' task3/deployment.yaml",
        "kubectl apply -f task3/deployment.yaml",
        "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
        "kubectl rollout status deployment/web",
        "kubectl apply -f task3/slow-start.yaml",
        "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done",
        "kubectl rollout status deployment/web",
    ],
})


BG_SERVICE = SERVICE.replace("    app: web", "    app: web\n    color: blue")
LOOP = "while true; do curl -s -m 1 http://web || echo FAIL; sleep 0.3; done"
COUNT = "for i in $(seq 1 100); do curl -s http://web; done | sort | uniq -c"


def _mixed(e):
    """The Service pointing at BOTH colours: users get v1 and v2 from one name."""
    return (e["host"] == "web" and e["fail"] == 0 and set(e["versions"]) == {"v1", "v2"}
            and e["sel"] == {"app": "web"})


def _selector_is(w, **want):
    return _selector(w) == want


MISSIONS.append({
    "id": "strat-03",
    "topic": "strategies",
    "title": "Blue/Green & Canary 🔵🟢 — two Deployments, one Service",
    "vault_note": "Kubernetes Deployment Strategies",
    "brief": ("Home assignment, Tasks 4 and 5. Neither strategy is a Kubernetes feature — both are\n"
              "built by hand from two Deployments and ONE Service, because a Service decides where\n"
              "traffic goes by LABELS and nothing else.\n\n"
              "Blue/green: web-blue (v1) and web-green (v2), three pods each, the Service flipped\n"
              "from one colour to the other with a single patch — test the new colour privately\n"
              "first, then flip back in seconds. Canary: nine stable pods and one canary behind a\n"
              "Service that selects only `app: web`; the pod RATIO is the traffic split. Measure it,\n"
              "promote it step by step, then ship a broken canary and abort it.\n"
              "The cluster, the user pod, the web Service and six pods of v1 are already running.\n"
              "Files: task4/ and task5/."),
    "world": {
        "k8s": _cluster(deployment("web", 6, "v1")),
        "files": {"task4/blue.yaml": BLUE, "task4/green.yaml": GREEN,
                  "task4/service.yaml": BG_SERVICE, "task4/web-preview.yaml": _preview_service(),
                  "task5/service.yaml": SERVICE, "task5/stable.yaml": STABLE,
                  "task5/canary.yaml": CANARY, "task5/canary-broken.yaml": CANARY_BROKEN},
        "flags": {"k8s_stepwise": True},
    },
    "handlers": HANDLERS,
    "help_lines": HELP_LINES,
    "objectives": [
        {"desc": "Replace web with web-blue (v1) and web-green (v2), three pods each, ready", "xp": 20,
         "hint": "kubectl delete deployment web, then apply task4/blue.yaml and task4/green.yaml "
                 "(cat them: each selector carries its color) and kubectl rollout status each.",
         "check": lambda w: (not _dep(w) and _ready(w, "web-blue") == 3 and _ready(w, "web-green") == 3
                             and (_dep(w, "web-blue") or {}).get("selector", {}).get("color") == "blue"
                             and (_dep(w, "web-green") or {}).get("selector", {}).get("color") == "green")},
        {"desc": "See the trap, then fix it: the Service still selects app: web — point it at blue",
         "xp": 15,
         "hint": "Run the loop first (v1 AND v2 answer: both colours carry app: web), then "
                 "kubectl apply -f task4/service.yaml (selector app: web + color: blue), then the "
                 "loop again.",
         "check": lambda w: _saw(w, _mixed, _sees("v1", "blue"))},
        {"desc": "Test green privately through a second Service: web-preview", "xp": 15,
         "hint": "kubectl apply -f task4/web-preview.yaml, then from the user pod: "
                 "curl http://web-preview — v2, while http://web still says v1.",
         "check": lambda w: (_selector_is(w, app="web", color="blue")
                             and _saw(w, _only("v2", "web-preview", 1)))},
        {"desc": "Flip production to green with ONE patch — users switch at once", "xp": 20,
         "hint": "kubectl patch service web -p '{\"spec\":{\"selector\":{\"app\":\"web\","
                 "\"color\":\"green\"}}}', then the loop.",
         "check": lambda w: _saw(w, _sees("v1", "blue"), _sees("v2", "green"))},
        {"desc": "Roll back by flipping the selector back to blue — and watch v1 return", "xp": 15,
         "hint": "The same patch with \"color\":\"blue\", then the loop. No pod moved: only a label "
                 "selector did.",
         "check": lambda w: (_selector_is(w, app="web", color="blue")
                             and _saw(w, _sees("v1", "blue"), _sees("v2", "green"),
                                      _sees("v1", "blue")))},
        {"desc": "Canary setup: delete both colours and put the web selector back to app: web only",
         "xp": 15,
         "hint": "kubectl delete deployment web-blue, then web-green, then "
                 "kubectl apply -f task5/service.yaml (it has no color line).",
         "check": lambda w: (_saw(w, _sees("v2", "green")) and not _dep(w, "web-blue")
                             and not _dep(w, "web-green") and _selector_is(w, app="web"))},
        {"desc": "Run nine stable pods (v1) and ONE canary pod (v2) under that one Service", "xp": 15,
         "hint": "kubectl apply -f task5/stable.yaml, kubectl apply -f task5/canary.yaml, and "
                 "kubectl rollout status each — until 9 + 1 are Ready.",
         "check": lambda w: _ready(w, "web-stable") == 9 and _ready(w, "web-canary") == 1},
        {"desc": "Measure the split with the 100-request counter, three times", "xp": 15,
         "hint": "for i in $(seq 1 100); do curl -s http://web; done | sort | uniq -c — run it "
                 "three times; the numbers wobble around 90/10.",
         "check": lambda w: len([e for e in _log(w) if _ratio(v1=9, v2=1)(e)]) >= 3},
        {"desc": "Promote step by step — canary 3/stable 7, then 5/5, then 10/0 — measuring each",
         "xp": 20,
         "hint": "kubectl scale deployment web-canary --replicas=3 and web-stable --replicas=7, "
                 "kubectl rollout status each (wait for Ready), then the counter. Repeat 5/5, 10/0.",
         "check": lambda w: _saw(w, _ratio(v1=7, v2=3), _ratio(v1=5, v2=5), _ratio(v2=10))},
        {"desc": "Ship a BROKEN canary (v3, no probe) next to nine stable pods — see who it hurts",
         "xp": 15,
         "hint": "kubectl scale deployment web-stable --replicas=9, web-canary --replicas=1, wait; "
                 "kubectl apply -f task5/canary-broken.yaml; wait; then the counter.",
         "check": lambda w: _saw(w, lambda e: (e["kind"] == "count" and e["n"] >= 100 and e["fail"] > 0
                                               and e["pods"] == {"v1": 9, "v3": 1}))},
        {"desc": "Abort the bad canary with ONE command and prove the users are clean", "xp": 15,
         "hint": "kubectl delete deployment web-canary (or scale it to 0), then the counter again.",
         "check": lambda w: (not _dep(w, "web-canary") or _dep(w, "web-canary")["replicas"] == 0)
                            and _saw(w, lambda e: (e["kind"] == "count" and e["fail"] > 0
                                                   and e["pods"] == {"v1": 9, "v3": 1}),
                                     lambda e: (e["kind"] == "count" and e["n"] >= 100
                                                and e["fail"] == 0 and set(e["versions"]) == {"v1"}))},
    ],
    "teach": [
        "Blue and green are two complete copies of the app, told apart by one label. Each "
        "Deployment's selector must include that label, or the two fight over each other's pods.",
        "A Service picks pods by label and nothing else: with `app: web` alone it spreads "
        "traffic over BOTH colours. Adding `color: blue` is what makes it a switch.",
        "A second Service on the other colour is a private door: you test the new version with "
        "real wiring and real pods while no customer can reach it.",
        "The flip is one field on one object — every request after it goes to the other colour. "
        "No pod starts, so there is no start-up gap and no mixed versions.",
        "Rollback is the same flip backwards, in seconds, because the old colour never stopped "
        "running. The price is paying for double capacity — and a database change v1 cannot "
        "read makes the flip back unsafe, so schema changes must be backward-compatible.",
        "Deleting a colour is the cleanup that makes the old cost go away; the Service survives "
        "because it only ever pointed at labels.",
        "With one Service over both Deployments, the share of traffic IS the share of Ready "
        "pods: 9 + 1 is about 10% to the canary — the cheapest canary Kubernetes gives you.",
        "The measured split wobbles around the pod ratio, because each connection picks a pod "
        "at random: 100 requests are a small sample. Precise percentages need a router "
        "(ingress weights, a service mesh, Argo Rollouts), not pod counts.",
        "Promotion is just scaling the ratio — and traffic follows only the pods that are "
        "Ready, so measure after `rollout status`, not straight after `scale`.",
        "A canary with no readiness probe is Ready the moment it starts, so its share of "
        "traffic fails in proportion to its share of pods: one pod in ten, one request in ten.",
        "Aborting a canary is one command and it takes effect as fast as a pod can leave the "
        "Service. The blast radius was the canary's share of traffic, which is the whole "
        "reason to canary.",
    ],
    "solution": [
        "kubectl get pods",
        "kubectl delete deployment web",
        "cat task4/blue.yaml",
        "kubectl apply -f task4/blue.yaml",
        "kubectl apply -f task4/green.yaml",
        "kubectl rollout status deployment/web-blue",
        "kubectl rollout status deployment/web-green",
        "kubectl get pods --show-labels",
        LOOP,
        "kubectl apply -f task4/service.yaml",
        LOOP,
        "kubectl apply -f task4/web-preview.yaml",
        "curl http://web-preview",
        "kubectl patch service web -p '{\"spec\":{\"selector\":{\"app\":\"web\",\"color\":\"green\"}}}'",
        LOOP,
        "kubectl patch service web -p '{\"spec\":{\"selector\":{\"app\":\"web\",\"color\":\"blue\"}}}'",
        LOOP,
        "kubectl delete deployment web-blue",
        "kubectl delete deployment web-green",
        "kubectl apply -f task5/service.yaml",
        "kubectl apply -f task5/stable.yaml",
        "kubectl apply -f task5/canary.yaml",
        "kubectl rollout status deployment/web-stable",
        "kubectl rollout status deployment/web-canary",
        COUNT, COUNT, COUNT,
        "kubectl scale deployment web-canary --replicas=3",
        "kubectl scale deployment web-stable --replicas=7",
        "kubectl rollout status deployment/web-canary",
        COUNT,
        "kubectl scale deployment web-canary --replicas=5",
        "kubectl scale deployment web-stable --replicas=5",
        "kubectl rollout status deployment/web-canary",
        COUNT,
        "kubectl scale deployment web-canary --replicas=10",
        "kubectl scale deployment web-stable --replicas=0",
        "kubectl rollout status deployment/web-canary",
        COUNT,
        "kubectl scale deployment web-stable --replicas=9",
        "kubectl scale deployment web-canary --replicas=1",
        "kubectl rollout status deployment/web-stable",
        "kubectl apply -f task5/canary-broken.yaml",
        "kubectl rollout status deployment/web-canary",
        COUNT,
        "kubectl delete deployment web-canary",
        COUNT,
    ],
})


# ------------------------------------------------- bonus A: ingress canary --
# The pod-ratio canary can only say "one pod in N". ingress-nginx sits in front
# of two Services and decides per REQUEST: a weight is a dice roll on every
# request, a header is a rule about who is asking. Requests here come from the
# player's own machine to the node IP, with the site name in the Host header —
# which is how one IP serves many sites.
ING = "nginx.ingress.kubernetes.io/"

NGINX_404 = ("<html>\n<head><title>404 Not Found</title></head>\n<body>\n"
             "<center><h1>404 Not Found</h1></center>\n<hr><center>nginx</center>\n</body>\n</html>")
NGINX_503 = ("<html>\n<head><title>503 Service Temporarily Unavailable</title></head>\n<body>\n"
             "<center><h1>503 Service Temporarily Unavailable</h1></center>\n"
             "<hr><center>nginx</center>\n</body>\n</html>")


def _track_service(name, track):
    return (SERVICE.replace("name: web", f"name: {name}")
            .replace("    app: web", f"    app: web\n    track: {track}"))


def _ingress(name, backend, annotations=()):
    lines = ["apiVersion: networking.k8s.io/v1", "kind: Ingress", "metadata:", f"  name: {name}"]
    if annotations:
        lines.append("  annotations:")
        lines += [f'    {ING}{key}: "{val}"' for key, val in annotations]
    lines += ["spec:", "  ingressClassName: nginx", "  rules:", "  - host: web.local",
              "    http:", "      paths:", "      - path: /", "        pathType: Prefix",
              "        backend:", "          service:", f"            name: {backend}",
              "            port:", "              number: 80"]
    return "\n".join(lines) + "\n"


BONUS_SERVICES = _track_service("web-stable", "stable") + "---\n" + _track_service("web-canary", "canary")
MAIN_INGRESS = _ingress("web", "web-stable")
CANARY_INGRESS = _ingress("web-canary", "web-canary", [("canary", "true"), ("canary-weight", "10")])
STABLE_3 = deployment("web-stable", 3, "v1", strategy=("RollingUpdate", 1, 1),
                      labels={"app": "web", "track": "stable"})


def _ingresses(w):
    """Every Ingress the controller watches: (name, annotations, host, backend Service)."""
    out = []
    for (kind, name, _ns), doc in sorted(w.k8s["spec"].items()):
        if kind == "Ingress":
            backend = _yaml_scalar(_yaml_block(doc.get("raw"), "service"), "name")
            out.append((name, doc.get("annotations", {}), doc.get("host", "*"), backend))
    return out


def _canary_rule(w):
    """The canary Ingress's rule for web.local: (backend, weight, header) or None."""
    for _name, notes, host, backend in _ingresses(w):
        if host == "web.local" and notes.get(ING + "canary") == "true":
            weight = notes.get(ING + "canary-weight")
            return (backend, int(weight) if (weight or "").isdigit() else None,
                    (notes.get(ING + "canary-by-header") or "").lower() or None)
    return None


def _ingress_pick(w, host, headers):
    """ingress-nginx's decision for one request: the Service, or None for a 404.
    A canary only ever rides on a main Ingress for the same host; inside it the
    header wins (`always` / `never`), and anything else falls through to the
    weight — a fresh dice roll per request, whatever the pod counts are."""
    main = next((b for _n, notes, h, b in _ingresses(w)
                 if h in (host, "*") and notes.get(ING + "canary") != "true"), None)
    if main is None:
        return None
    rule = _canary_rule(w) if host == "web.local" else None
    if not rule:
        return main
    backend, weight, header = rule
    if backend not in w.k8s["services"] or not _endpoints_for(w, w.k8s["services"][backend]):
        return main             # ingress-nginx skips a canary with no endpoints
    said = headers.get((header or "").lower())
    if said == "always":
        return backend
    if said == "never" or not weight:
        return main
    w.flags["_ing"] = n = w.flags.get("_ing", 0) + 1
    return backend if random.Random(f"canary|{n}").randrange(100) < weight else main


def _ingress_get(w, host, headers):
    """One request to the node IP on port 80: (body, version or None, status)."""
    svc = _ingress_pick(w, host, headers)
    if svc is None:
        return NGINX_404, None, 404
    if svc not in w.k8s["services"]:
        return NGINX_503, None, 503
    page, _why, _pod = _service_request(w, svc)
    if page is None:
        return NGINX_503, None, 503
    return page.strip(), page.strip(), 200


def _curl_parts(text):
    """(target, headers) for one typed `curl`: the URL's host — `$(minikube ip)`
    expanded the way the shell would — and its -H headers, names lowercased.
    `--resolve web.local:80:IP` points a name at the node the way curl does."""
    text = re.sub(r"\$\(\s*minikube\s+ip\s*\)|`\s*minikube\s+ip\s*`", MINIKUBE_IP, text)
    try:
        toks = shlex.split(text)[1:]
    except ValueError:
        toks = text.split()[1:]
    headers, target, resolve, skip = {}, None, {}, None
    for t in toks:
        if skip in ("-H", "--header"):
            name, _, val = t.partition(":")
            headers[name.strip().lower()] = val.strip()
        elif skip == "--resolve":
            parts = t.split(":")
            if len(parts) == 3:
                resolve[parts[0].lower()] = parts[2]
        if skip:
            skip = None
        elif t.startswith("-H") and len(t) > 2 and ":" in t:     # -H"Host: web.local"
            name, _, val = t[2:].partition(":")
            headers[name.strip().lower()] = val.strip()
        elif t in _CURL_VALUE_FLAGS or t == "--resolve" or re.fullmatch(rf"-[A-Za-z]*[{_CURL_VALUE_SHORT}]", t):
            skip = t if not t.startswith("-") or t.startswith("--") else "-" + t[-1]
        elif not t.startswith("-") and target is None:
            target = t
    url = re.sub(r"^\w+://", "", target or "")
    name = re.split(r"[/:?]", url, maxsplit=1)[0].lower()
    headers.setdefault("host", name)
    # Host names are case-blind, and ingress-nginx matches the rule without the :port.
    headers["host"] = re.sub(r":\d+$", "", headers["host"]).lower()
    return resolve.get(name, name), headers, "-s" in toks or any(
        re.fullmatch(r"-[A-Za-z]*s[A-Za-z]*", t) for t in toks)


def _from_host(w, io, text, silent):
    """A request from the player's machine: (body, version) — or None after
    printing why it never left the laptop. Only the node IP leads anywhere."""
    target, headers, _ = _curl_parts(text)
    if not target:
        io.print("curl: no URL specified!")
        io.print("curl: try 'curl --help' or 'curl --manual' for more information")
        return None
    if target != MINIKUBE_IP:
        if not silent:
            io.print(f"curl: (6) Could not resolve host: {target or 'web.local'}")
        return None
    if "ingress" not in w.k8s["addons"]:
        if not silent:
            io.print(f"curl: (7) Failed to connect to {MINIKUBE_IP} port 80 after 0 ms: "
                     "Couldn't connect to server")
        return None
    return _ingress_get(w, headers["host"], headers)


def _ing_record(w, kind, text, got, fail):
    _target, headers, _ = _curl_parts(text)
    rule = _canary_rule(w)
    w.flags.setdefault("ingress_log", []).append({
        "kind": kind, "host": headers["host"], "n": sum(got.values()) + fail,
        "versions": dict(got), "fail": fail,
        "beta": headers.get((rule[2] or "").lower()) if rule else None,
        "weight": rule[1] if rule else None, "header": rule[2] if rule else None,
        "pods": {"stable": _ready(w, "web-stable"), "canary": _ready(w, "web-canary")}})


def _miss_hint(w, io, text):
    target, _headers, _ = _curl_parts(text)
    if target and target != MINIKUBE_IP:
        what = ("a name inside an Ingress rule, and nothing in DNS knows it" if "." in target
                else "a cluster-DNS name, and your machine is outside the cluster")
        io.print(c(f"(`{target}` is {what}. The way in from here is the node: put the site "
                   "name in the Host header — curl -H \"Host: web.local\" http://$(minikube ip))",
                   "dim"))
    elif target and "ingress" not in w.k8s["addons"]:
        io.print(c("(nothing listens on the node's port 80 until an Ingress CONTROLLER runs: "
                   "minikube addons enable ingress)", "dim"))
    w.flags["_noop"] = True


def _ing_curl(world, m, io):
    """`curl -H "Host: web.local" http://$(minikube ip)` — from the player's machine."""
    text = m.group(0)
    hit = _from_host(world, io, text, _curl_parts(text)[2])
    if hit is None:
        return _miss_hint(world, io, text)
    body, version, status = hit
    _curl_show(io, text, status, body + "\n", MINIKUBE_IP, MINIKUBE_IP,
               "text/html" if version is None else "text/plain; charset=utf-8")
    _saved_note(io, text, True, "your machine")
    if version is None and _curl_parts(text)[1]["host"] != "web.local":
        io.print(c("(ingress-nginx picks a site by the Host header. A bare IP matches no rule, so "
                   "the default backend answers 404 — add -H \"Host: web.local\".)", "dim"))
    _ing_record(world, "curl", text, Counter({version: 1}) if version else Counter(),
                int(version is None))
    world.flags["_noop"] = True


def _ing_count(world, m, io):
    """The 100-request counter, pointed at the node: what `sort | uniq -c` makes
    of every line the responses printed — so a 404 page counts its own lines."""
    text = m.group("cmd")
    total = _sample(io, m)
    got, fail, stream, warned = Counter(), 0, "", set()
    for _ in range(total):
        hit = _from_host(world, io, text, True)
        if hit is None:
            return _miss_hint(world, io, text)
        body, version, status = hit
        out, _before, after = _curl_render(text, status, body + "\n", MINIKUBE_IP, MINIKUBE_IP,
                                           "text/html" if version is None else "text/plain; charset=utf-8")
        stream += out
        warned.update(e for e in after if e.startswith("curl:"))
        if version:
            got[version] += 1
        else:
            fail += 1
    _print_warnings(io, warned)
    lines = Counter(_stream_lines(stream))
    for line in sorted(lines, key=collate):
        io.print(f"{lines[line]:>7} {line}")
    rule = _canary_rule(world)
    if rule and rule[1] and not fail:
        stable, canary = _ready(world, "web-stable"), _ready(world, "web-canary")
        if stable + canary:
            io.print(c(f"(weight {rule[1]} is a dice roll per REQUEST. A plain Service over these "
                       f"{stable} + {canary} pods would have sent about "
                       f"{round(100 * canary / (stable + canary))}% to the canary.)", "dim"))
    _ing_record(world, "count", text, got, fail)
    world.flags["_noop"] = True


def _annotate_ingress(world, m, io):
    """`kubectl annotate ingress NAME key=value… [--overwrite]`, and `key-` to
    remove one — the imperative way to move a canary weight."""
    k = world.k8s
    args = shlex.split(m.group(0))[2:]
    pos, ns, overwrite, skip = [], k.get("ctx_ns") or "default", False, False
    for i, a in enumerate(args):
        if skip:
            skip = False
        elif a in ("-n", "--namespace"):
            ns, skip = (args[i + 1] if i + 1 < len(args) else ns), True
        elif a.startswith("--namespace="):
            ns = a.split("=", 1)[1]
        elif a in ("--overwrite", "--overwrite=true"):
            overwrite = True
        elif not a.startswith("-"):
            pos.append(a)
    kind, slash, name = (pos[0] if pos else "").partition("/")
    pairs = pos[1:] if slash else pos[2:]
    name = name if slash else (pos[1] if len(pos) > 1 else "")
    doc = k["spec"].get(("Ingress", name, ns))
    if doc is None:
        io.print(f'Error from server (NotFound): ingresses.networking.k8s.io "{name}" not found')
        world.flags["_noop"] = True
        return
    if not pairs:
        io.print("error: at least one annotation update is required")
        world.flags["_noop"] = True
        return
    notes = doc.setdefault("annotations", {})
    for pair in pairs:
        if pair.endswith("-") and "=" not in pair:
            notes.pop(pair[:-1], None)
            continue
        key, _, val = pair.partition("=")
        if key in notes and notes[key] != val and not overwrite:
            io.print(f"error: --overwrite is false but found the following declared annotation(s): "
                     f"'{key}' already has a value ({notes[key]})")
            world.flags["_noop"] = True
            return
        notes[key] = val
    io.print(f"ingress.networking.k8s.io/{name} annotated")


INGRESS_HANDLERS = [
    (r"kubectl\s+annotate\s+(?:ingress(?:es)?|ing)(?:/|\s+)\S+.*", _annotate_ingress),
    (_COUNT, _ing_count),
    (r"curl\s+.+", _ing_curl),
] + HANDLERS

INGRESS_HELP = [
    "   tools: kubectl · minikube · cat · sed -i 's/old/new/' file — YAML lives in bonus/",
    "   requests come from YOUR machine to the node, with the site name in a header:",
    "     curl -H \"Host: web.local\" http://$(minikube ip)",
    "     for i in $(seq 1 100); do curl -s -H \"Host: web.local\" http://$(minikube ip); done | sort | uniq -c",
    "   kubectl annotate ingress NAME key=value --overwrite moves an annotation without editing YAML",
]


def _ilog(w):
    return w.flags.get("ingress_log", [])


def _ing_ok(w, name, backend):
    return any(n == name and b == backend and h == "web.local" for n, _a, h, b in _ingresses(w))


def _split(weight, canary, n=100):
    """A count at this weight, with this many canary pods Ready, both versions seen."""
    return lambda e: (e["kind"] == "count" and e["n"] >= n and e["weight"] == weight
                      and e["header"] is None and e["fail"] == 0
                      and e["pods"] == {"stable": 3, "canary": canary}
                      and set(e["versions"]) == {"v1", "v2"})


ING_COUNT = 'for i in $(seq 1 100); do curl -s -H "Host: web.local" http://$(minikube ip); done | sort | uniq -c'
BETA_COUNT = ('for i in $(seq 1 100); do curl -s -H "Host: web.local" -H "x-beta: always" '
              'http://$(minikube ip); done | sort | uniq -c')

MISSIONS.append({
    "id": "strat-04",
    "topic": "strategies",
    "title": "Ingress Canary 🎯 — real percentages, then a header",
    "vault_note": "Kubernetes Deployment Strategies",
    "brief": ("Home assignment, Bonus option A. Task 5's canary could only say \"one pod in N\": a\n"
              "Service spreads requests over pods, so the split IS the pod count. An Ingress\n"
              "controller sits in front of the Services and decides per REQUEST instead.\n\n"
              "Turn on minikube's ingress add-on, give web-stable (three v1 pods) and web-canary\n"
              "(one v2 pod) a Service each, route the site web.local to stable, then add a second\n"
              "Ingress for the same host marked as a canary with a weight of 10. Measure it from\n"
              "your machine, scale the canary and measure again, then swap the weight for a header\n"
              "rule and show that only the requests that ask for the beta get it.\n"
              "Both Deployments are already running in namespace strategies. Files: bonus/."),
    "world": {
        "k8s": {"started": True, "namespaces": ["strategies"], "ctx_ns": "strategies",
                "manifests": [STABLE_3, CANARY]},
        "files": {"bonus/services.yaml": BONUS_SERVICES, "bonus/ingress.yaml": MAIN_INGRESS,
                  "bonus/canary-ingress.yaml": CANARY_INGRESS},
        "flags": {"k8s_stepwise": True},
    },
    "handlers": INGRESS_HANDLERS,
    "help_lines": INGRESS_HELP,
    "objectives": [
        {"desc": "Enable minikube's ingress add-on, so an Ingress has a controller to obey it", "xp": 10,
         "hint": "minikube addons enable ingress, then kubectl get pods -n ingress-nginx",
         "check": lambda w: "ingress" in w.k8s["addons"]},
        {"desc": "Give web-stable and web-canary a Service each, and see their endpoints", "xp": 10,
         "hint": "cat bonus/services.yaml (each selects one track), kubectl apply -f "
                 "bonus/services.yaml, then kubectl get endpoints",
         "check": lambda w: (all(s in w.k8s["services"] for s in ("web-stable", "web-canary"))
                             and len(_endpoints_for(w, w.k8s["services"]["web-stable"])) == 3
                             and len(_endpoints_for(w, w.k8s["services"]["web-canary"])) == 1)},
        {"desc": "Route web.local to web-stable; curl the node bare (404), then with the Host header (v1)",
         "xp": 15,
         "hint": "kubectl apply -f bonus/ingress.yaml, kubectl get ingress (ADDRESS is the node), "
                 "curl http://$(minikube ip), then curl -H \"Host: web.local\" http://$(minikube ip)",
         "check": lambda w: (_ing_ok(w, "web", "web-stable")
                             and any(e["host"] != "web.local" and e["fail"] for e in _ilog(w))
                             and any(e["host"] == "web.local" and e["versions"] == {"v1": e["n"]}
                                     and e["n"] for e in _ilog(w)))},
        {"desc": "Add the canary Ingress for the same host: canary \"true\", canary-weight \"10\"",
         "xp": 15,
         "hint": "cat bonus/canary-ingress.yaml (two annotations, backend web-canary), then "
                 "kubectl apply -f bonus/canary-ingress.yaml",
         "check": lambda w: (_ing_ok(w, "web-canary", "web-canary")
                             and (_canary_rule(w) or ())[:2] == ("web-canary", 10))},
        {"desc": "Measure the split at weight 10 with ONE canary pod — twice", "xp": 20,
         "hint": "for i in $(seq 1 100); do curl -s -H \"Host: web.local\" http://$(minikube ip); "
                 "done | sort | uniq -c — run it twice and compare with Task 5's 1-in-N.",
         "check": lambda w: len([e for e in _ilog(w) if _split(10, 1)(e)]) >= 2},
        {"desc": "Scale the canary to three pods and measure again: the split does not follow", "xp": 15,
         "hint": "kubectl scale deployment web-canary --replicas=3, kubectl rollout status "
                 "deployment/web-canary, then the counter. A plain Service would now say 50%.",
         "check": lambda w: any(_split(10, 3)(e) for e in _ilog(w))},
        {"desc": "Replace the weight with canary-by-header: \"x-beta\" and apply it", "xp": 15,
         "hint": "sed -i 's/canary-weight: \"10\"/canary-by-header: \"x-beta\"/' "
                 "bonus/canary-ingress.yaml, then kubectl apply -f bonus/canary-ingress.yaml",
         "check": lambda w: (_canary_rule(w) or (None, None, None))[1:] == (None, "x-beta")},
        {"desc": "Prove it: x-beta: always gets only v2, everyone else only v1", "xp": 20,
         "hint": "The counter with -H \"x-beta: always\" added, then the counter without it.",
         "check": lambda w: (any(e["kind"] == "count" and e["header"] == "x-beta" and e["beta"] == "always"
                                 and e["n"] >= 20 and e["versions"] == {"v2": e["n"]} for e in _ilog(w))
                             and any(e["kind"] == "count" and e["header"] == "x-beta"
                                     and e["beta"] != "always" and e["n"] >= 20
                                     and e["versions"] == {"v1": e["n"]} for e in _ilog(w)))},
    ],
    "teach": [
        "An Ingress is only a routing rule; the controller is the program that obeys it. Without "
        "one the object exists and nothing routes — which is why ADDRESS stays empty.",
        "The Ingress routes to Services, never to pods. Each track gets its own Service, so the "
        "router can choose between them by name.",
        "One IP, many sites: the controller picks the rule by the Host header. A bare IP matches "
        "no host and gets the default backend's 404 — the same reason a browser needs DNS.",
        "A canary Ingress is a second rule for the SAME host. ingress-nginx merges it into the "
        "main one, so it only ever works next to a normal Ingress.",
        "The weight is a dice roll on every request, so one canary pod gets about 10% — no "
        "replica arithmetic. 100 requests still wobble: it is a sample, not a schedule.",
        "Traffic share and capacity are now separate knobs: more canary pods add capacity, not "
        "traffic. With a pod-ratio canary you cannot change one without the other.",
        "A header rule says WHO gets v2 instead of HOW MANY: `always` forces the canary, `never` "
        "forbids it, and any other value falls through to the weight.",
        "Choosing users by an attribute is the routing behind A/B testing: the same people keep "
        "the same version for as long as the experiment runs, so their behaviour can be "
        "compared — something a random per-request weight can never give you.",
    ],
    "solution": [
        "minikube addons enable ingress",
        "kubectl get pods -n ingress-nginx",
        "cat bonus/services.yaml",
        "kubectl apply -f bonus/services.yaml",
        "kubectl get endpoints",
        "cat bonus/ingress.yaml",
        "kubectl apply -f bonus/ingress.yaml",
        "kubectl get ingress",
        "curl http://$(minikube ip)",
        'curl -H "Host: web.local" http://$(minikube ip)',
        "cat bonus/canary-ingress.yaml",
        "kubectl apply -f bonus/canary-ingress.yaml",
        ING_COUNT, ING_COUNT,
        "kubectl scale deployment web-canary --replicas=3",
        "kubectl rollout status deployment/web-canary",
        ING_COUNT,
        "sed -i 's/canary-weight: \"10\"/canary-by-header: \"x-beta\"/' bonus/canary-ingress.yaml",
        "kubectl apply -f bonus/canary-ingress.yaml",
        BETA_COUNT,
        ING_COUNT,
    ],
})
