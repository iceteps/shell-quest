"""The simulated tools' flags, checked line by line.

The selftest only replays each mission's winning solution, so it never types the
OTHER ways a student writes the same thing: two -f flags, a folder, `{1..100}`
instead of `$(seq 1 100)`, `curl -w '%{http_code}'`. Each case here replays the
first N solution lines of a mission silently, types one more line, and checks
what the tool printed and whether it counted as a move. EXTRA adds three checks
the table can't express: a first hint still costs 5 XP, every spelling of quit
leaves, and the quiz takes a flag's last value.

    python tests/test_tool_flags.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import engine                             # noqa: E402
from missions import ALL_MISSIONS         # noqa: E402

ANSI = re.compile(r"\033\[[0-9;?]*[A-Za-z]")
NODE = 'curl -s -H "Host: web.local" http://$(minikube ip)'

# (mission, solution lines to replay first, the line typed, regexes the output
#  must match, regexes it must NOT match, True if the line must be a no-op)
CASES = [
    # kubectl apply|delete -f: repeatable, a folder, -R, and kubectl's errors
    ("strat-04", 2, "kubectl apply -f bonus/",
     [r"service/web-stable created", r"ingress.networking.k8s.io/web created"], [], False),
    ("strat-04", 2, "kubectl apply -f bonus/services.yaml -f bonus/ingress.yaml",
     [r"service/web-stable created", r"ingress.networking.k8s.io/web created"],
     [r"ingress.networking.k8s.io/web-canary"], False),
    ("strat-04", 2, "kubectl apply --filename=bonus/services.yaml",
     [r"service/web-stable created"], [], False),
    ("strat-04", 2, "kubectl apply -f nope/", [r'error: the path "nope/" does not exist'], [], True),
    ("strat-04", 2, "kubectl apply -f", [r"error: flag needs an argument: 'f' in -f"], [], True),
    ("strat-04", 2, "kubectl apply", [r"error: must specify one of -f or -k"], [], True),
    ("strat-04", 7, "kubectl delete -f bonus/ingress.yaml -f bonus/services.yaml",
     [r'ingress.networking.k8s.io "web" deleted', r'service "web-stable" deleted'], [], False),
    ("strat-04", 7, "kubectl delete -f gone.yaml", [r'the path "gone.yaml" does not exist'], [], True),
    ("strat-01", 7, "kubectl apply -f .", [r"service/web unchanged"], [r"deployment"], False),
    ("strat-01", 7, "kubectl apply -R -f .", [r"service/web unchanged", r"deployment.apps/web"], [], False),
    ("k8s-02", 0, "kubectl create -f pod.yaml", [r"pod/demo-pod created"], [], False),
    ("strat-04", 4, "kubectl create -f bonus/services.yaml",
     [r'AlreadyExists\): error when creating "bonus/services.yaml": services "web-stable" '
      r'already exists'], [], True),
    ("k8s-01", 9, "kubectl delete pods -l app=backend", [r'^pod "backend-\S+" deleted$'], [r"frontend"], False),
    ("k8s-01", 9, "kubectl delete pods -l app=nosuch", [r"^No resources found$"], [], True),
    ("k8s-01", 9, "kubectl delete pods --all", [r'pod "backend-', r'pod "frontend-'], [], False),
    # lines that change nothing are not moves (so `demo` stays on offer)
    ("linux-01", 0, "", [], [], True),
    ("linux-01", 0, "> ", [r"syntax error near unexpected token `newline'"], [], True),
    ("linux-01", 0, "sudo", [r"usage: sudo"], [], True),
    ("k8s-01", 0, "ls", [r"\S"], [], False),
    ("docker-01", 0, "kubectl sacle", [r"no Kubernetes world"], [], True),
    ("docker-01", 0, "minikube strat", [r"no Kubernetes world"], [], True),
    ("k8s-01", 9, "kubectl delete pod -l tier", [r"^No resources found$"], [r"deleted"], True),
    ("k8s-01", 9, "kubectl delete pod -l app!=frontend", [r'^pod "backend-'], [r"frontend"], False),
    ("k8s-01", 9, "kubectl delete pod -l 'app in (web)'", [r"aren't simulated"], [r"deleted"], True),
    ("gitops-01", 0, "ls", [], [r"\.github"], False),
    ("gitops-01", 0, "ls -a", [r"\.github"], [], False),
    # a distro image's default command is a shell; ls shows one folder level
    ("docker-01", 0, "docker run -it --name devops1 ubuntu", [r"INSIDE 'devops1'"], [r"exited"], False),
    ("strat-04", 0, "ls", [r"^bonus$"], [r"bonus/"], False),
    ("strat-04", 0, "ls bonus/", [r"^canary-ingress.yaml  ingress.yaml  services.yaml$"], [], False),
    # the counter loop, however the hundred is written
    ("strat-01", 7, "for i in {1..100}; do curl -s http://web; done | sort | uniq -c",
     [r"^\s+100 v1$"], [], True),
    ("strat-01", 7, "for i in $(seq 100); do curl -s http://web; done | sort | uniq -c",
     [r"^\s+100 v1$"], [], True),
    ("strat-01", 7, "for i in {0..9}; do curl -s http://web; done | sort | uniq -c",
     [r"^\s+10 v1$"], [], True),
    # curl's output flags, inside the pod and from the player's machine
    ("strat-01", 7, "curl -i http://web",
     [r"^HTTP/1.1 200 OK$", r"^Content-Length: 3$", r"^\nv1$|\n\nv1"], [], True),
    ("strat-01", 7, 'curl -s -o /dev/null -w "%{http_code}\\n" http://web', [r"^200$"], [r"v1"], True),
    ("strat-01", 7, 'curl -s -w "%{http_code}\\n" http://nosuch',
     [r"^000$"], [r"Could not resolve host"], True),          # -s keeps curl's errors quiet
    ("strat-01", 7, 'curl -sS http://nosuch', [r"curl: \(6\) Could not resolve host: nosuch"], [], True),
    ("strat-01", 7, 'curl -s -o /dev/null -w "100%%\\n" http://web', [r"^100%$"], [], True),
    ("strat-01", 7, "for i in {1..3}; do curl -s http://web; echo x; done | sort | uniq -c",
     [], [r"^\s+3 v1$"], True),                                # not the counter: two commands
    ("strat-04", 2, "kubectl apply -fbonus/services.yaml", [r"service/web-stable created"], [], False),
    ("strat-04", 2, "kubectl apply -f ./bonus/services.yaml", [r"service/web-stable created"], [], False),
    ("strat-01", 7, "kubectl apply -Rf .", [r"deployment.apps/web"], [], False),
    ("strat-01", 7, 'for i in $(seq 1 100); do curl -s -w "%{nope}" http://web; done | sort | uniq -c',
     [r"unknown --write-out variable: 'nope'", r"^\s+100 v1$"], [], True),
    ("strat-04", 12, NODE.replace("-s", "-sv"),
     [r"^> GET / HTTP/1.1$", r"^> Host: web.local$", r"^< HTTP/1.1 200 OK$",
      r"^<\nv[12]\n\* Connection #0 to host \S+ left intact$"], [], True),
    ("strat-04", 12, 'curl -sv -H "Host: WEB.Local:80" -H "canary: always" http://$(minikube ip)',
     [r"^> Host: WEB.Local:80$", r"^> canary: always$"], [], True),
    ("strat-04", 12, 'curl -s -i -o page.html -H "Host: web.local" http://$(minikube ip)',
     [], [r"HTTP/1.1"], True),
    ("strat-04", 12, "curl -I http://$(minikube ip)", [r"^HTTP/1.1 404 Not Found$"], [r"<html>"], True),
    ("strat-04", 12, 'for i in {1..100}; do ' + NODE.replace("-s", "-s -o /dev/null -w '%{http_code}\\n'")
     + "; done | sort | uniq -c", [r"^\s+100 200$"], [r"v1"], True),
    # Host is case-blind, and the rule matches without the :port
    ("strat-04", 12, 'curl -H "Host: WEB.Local:80" http://$(minikube ip)', [r"^v[12]$"], [r"404"], True),
]


class Capture(engine.IO):
    def __init__(self):
        super().__init__(script=[])
        self.lines, self.loud = [], False

    def print(self, *args):
        if self.loud:
            self.lines.append(ANSI.sub("", " ".join(str(a) for a in args)))


def run(mid, upto, line):
    m = next(x for x in ALL_MISSIONS if x["id"] == mid)
    world, io = engine.World(m.get("world")), Capture()
    for step in m["solution"][:upto]:
        engine.dispatch(world, step, io, m)
    io.loud = True
    world.flags.pop("_noop", None)
    engine.dispatch(world, line, io, m)
    return "\n".join(io.lines), bool(world.flags.get("_noop"))


def hint_first_costs():
    """`hint` before any XP is earned is still charged at the end."""
    m = next(x for x in ALL_MISSIONS if x["id"] == "docker-01")
    io = Capture()
    io.script = ["hint"] + list(m["solution"]) + ["quit"]
    done, xp, hints = engine.run_mission(m, {"completed": {}}, io=io)
    want = sum(o["xp"] for o in m["objectives"]) - 5
    return done and hints == 1 and xp == want, f"xp {xp}, expected {want}"


def leaving_spellings():
    """`QUIT`, `Exit`, `exit 3` leave a mission like `quit` does — the Linux shell too."""
    bad = []
    for mid in ("docker-01", "linux-01"):
        m = next(x for x in ALL_MISSIONS if x["id"] == mid)
        for word in ("QUIT", "Exit", "exit 3", "/Quit"):
            io = Capture()
            io.script, io.loud = [word], True
            engine.run_mission(m, {"completed": {}}, io=io)
            if not any("left the mission" in line for line in io.lines):
                bad.append(f"{mid}: {word}")     # it ran out of script instead of leaving
    return not bad, ", ".join(bad)


def quiz_last_value_wins():
    """A trailing word that re-sets an accepted flag fails; a repeatable one passes."""
    sys.path.insert(0, os.path.join(HERE, "quiz"))
    import quiz
    a = "kubectl scale deployment web --replicas=3"
    checks = [(quiz.grade_text(a + " --replicas=4", [a], True), False),
              (quiz.grade_text(a + " -n prod", [a], True), True),
              (quiz.grade_text('git commit -m "a" -m "b"', ['git commit -m "a"'], True), True)]
    return all(got == want for got, want in checks), str(checks)


EXTRA = [("a first hint costs 5 XP", lambda: hint_first_costs()),
         ("QUIT / Exit / exit 3 leave", lambda: leaving_spellings()),
         ("quiz: the last value of a flag wins", lambda: quiz_last_value_wins())]


def main():
    failures = 0
    for name, check in EXTRA:
        ok, why = check()
        if not ok:
            failures += 1
            print(f"FAIL  {name}: {why}")
    for mid, upto, line, must, must_not, noop in CASES:
        out, was_noop = run(mid, upto, line)
        bad = ([f"missing /{p}/" for p in must if not re.search(p, out, re.M)]
               + [f"unexpected /{p}/" for p in must_not if re.search(p, out, re.M)]
               + ([f"noop={was_noop}, expected {noop}"] if was_noop != noop else []))
        if bad:
            failures += 1
            print(f"FAIL  {mid}: {line}\n      " + "; ".join(bad)
                  + "\n      " + out.replace("\n", "\n      "))
    total = len(CASES) + len(EXTRA)
    print(f"{total - failures}/{total} tool-flag cases pass")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
