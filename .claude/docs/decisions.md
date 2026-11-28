# Decision ledger

Append-only. Each entry: what was chosen, the one-line why, and what it binds.
Reversals are struck through with the reason, never deleted.

## 2026-11-28 — Course completion from the "DevOps Course 17.06.2026" drive

- **The cohort's drive is the course of record for content; the study-vault numbering
  stays as it is.** The drive numbers classes 1–14 (Docker = 2, Monitoring = 9, AWS = 10,
  Strategies = 14), and the vault notes use the older upstream numbering ("Class 14 -
  Ansible Lab"). New notes are named without numbers (`Monitoring and Observability`,
  `AWS Cloud`, `Kubernetes Deployment Strategies`) so they cannot collide with either.
  Binds: `vault_note` of mon-01, aws-01/02, strat-01..03; `CATCHUP_ROUTE` in quest.py.
- **Three new topics in course order: monitoring and aws after gitops, strategies after
  rabbitmq, the capstone last.** Why: TOPICS order drives the map numbers and "next up",
  and the capstone must stay the final exam. Existing ansible-before-terraform order is
  kept (not re-litigated). Binds: `missions/__init__.py`, the README table.
- **Topic glyphs avoid VS16 symbols where a choice exists (`🔶 AWS`, `📊`, `🚦`).** Why:
  a 1-column symbol + VS16 is drawn at different widths by different terminals and
  ragged-edges the map (see EMOJI_WIDE). Binds: `TOPICS`.
- **Deployment strategies get a stepwise k8s clock, gated on `flags["k8s_stepwise"]`.**
  Why: those missions are about what users see DURING a rollout, which the instant
  settle hides; gating keeps every older mission's behaviour and XP unchanged.
  Binds: engine.py k8s controller, `deploy_strategies.py` (`rolls_done` record format is
  coupled at both sites, commented there).
- **AWS gets its own mission-local `aws` handler (`aws_cloud.py`), separate state from
  tf-02.** Why: the class-10 lab needs IAM/EC2/VPC/Lambda/CloudWatch, tf-02 only needs
  sts + an S3 bucket; sharing state would couple two unrelated worlds. It imports
  `terraform_infra._IDENTITY`/`_flag` so the account identity is single-sourced
  (coupling commented at both sites). Binds: both modules, `MISSION_TOOLS["aws"]`.
- **Quiz command answers are graded by shape (positional words ordered, flag/value pairs
  unordered), and lint proves both directions.** Why: grading by string failed correct
  answers with reordered flags; a plain token multiset then passed `--min 10 --max 2`.
  Binds: `quiz.grade_text`, `quest.lint_quiz`.
- **Lesson 15 (video only) adds no mission.** Sampled frames show the SkyWatch capstone
  review, already covered by skywatch-01/02. Its local K3d variant is noted as a possible
  future mission, not built.
- **CI runs on `ubuntu-24.04`, not `ubuntu-latest`.** Why: `ubuntu-latest` became
  26.04 (2026-11), which replaces GNU coreutils with uutils; 10 shell-vs-bash cases then
  diverge on error wording only (`chmod 999`, `cut -d:` with no list, …) although the
  shell code is unchanged since the last green run. The simulation stays held to GNU.
  Open question for later: students on Ubuntu 26.04 will see uutils wording on their own
  machines — whether to teach both is undecided. Binds: `.github/workflows/selftest.yml`.

## 2026-11-28 — Class 14 bonus and written questions

- **The written questions become a scenario quiz, not a mission.** Seven `scenario: True`
  questions in `quiz/quiz.py`, each a DIFFERENT situation needing the same reasoning as one
  graded question (strategy + two reasons), with a `why` line printed after the answer.
  Why: the repo is public and must not carry the graded answers; the existing MC format is
  enough; distractors name the right strategy for the wrong reason, so the reasons are what
  is tested; the correct option is never the longest, enforced by `quest.lint_quiz`
  (proven: it caught 4 offenders on its first run). After review, every scenario was
  rewritten to change the CONSTRAINT, not just the nouns (a first draft mapped 1:1 onto
  the graded questions and listed exactly what they ask for, e.g. "three metrics").
  Binds: `quiz.ask`/`main` (`why`, `--scenarios`), `quest.lint_quiz`, CLAUDE.md quiz section.
- **Bonus option A (NGINX Ingress canary) is strat-04; option B (Argo Rollouts) is not
  built.** Why: the engine already knew Ingress objects, and per-request weights / header
  routing teach what the pod-ratio canary cannot. Argo would need a new CRD controller.
- **`minikube addons` and `minikube ip` are engine-native; Ingress routing is
  mission-local.** Why: `kubectl get ingress` in every k8s mission already told players to
  run `minikube addons enable ingress`, so that command must answer truthfully everywhere;
  only strat-04 routes requests (promote-only-when-2+-missions rule). The addon's
  controller pods get allocated IPs: a fallback `_pod_ip` collided with an app pod's and
  joined its Service. Binds: engine `do_minikube`/`_minikube_addons`/`_ingress_controller`,
  `_t_objects` ingress row, `deploy_strategies._ingress_pick`.
- **strat-04 starts with 3 stable pods and 1 canary pod, not 9 + 1.** Why: at weight 10 a
  pod-ratio canary over these pods would be 25%, so the measured ~10% visibly ignores pod
  counts; scaling the canary to 3 (a plain Service would say 50%) proves it again.
- **Add-on pods carry an `addon` marker, and mission checks that count the player's pods
  skip them.** Why: enabling ingress in k8s-01 left 3 pods that survive `delete -f .`, so
  "tear it all down" could never tick and "both apps landed" ticked for nothing. Binds:
  engine `_ingress_controller`, `k8s_basics._own_pods` (coupling commented at both).
- **A canary Service with no endpoints falls back to the main backend, not 503.** Why:
  that is ingress-nginx's balancer behaviour; scaling a canary to 0 must abort it, not
  break the site. Not verified against a live cluster in this session.

## 2026-11-28 — tool flags the solutions never use
- **`kubectl apply|delete -f .` reads only the current folder; `-R` descends.** Why:
  that is kubectl's rule, and the old "every YAML anywhere" made `-f .` in strat missions
  silently apply task folders the student never pointed at. No mission solution relied on
  the recursive behaviour (selftest unchanged). Binds: engine `_manifest_files`.
- **`delete -f missing.yaml` errors instead of skipping.** Why: kubectl does; a silent
  no-op teaches that the file was deleted from the cluster. Binds: `_manifest_files`.
- **curl's output flags (-i -I -v -w -o) are rendered in ONE place, `_curl_render`, for
  both the in-pod and the from-host curl, and counter loops count the RENDERED stream.**
  Why: `-o /dev/null -w '%{http_code}\n'` is how people actually count status codes, and
  `sort | uniq -c` must see exactly the bytes curl would print. In a loop, `-v` chatter
  and write-out warnings go to stderr, which the pipe does not carry: -v is noted, each
  distinct warning is printed once. Binds: `deploy_strategies._curl_render`, `_count`,
  `_ing_count`.
- **A fourth CI suite, `tests/test_tool_flags.py`.** Why: the selftest replays one route;
  alternative spellings of the same command had no test at all. Proven by re-injecting
  three regressions (brace loop, Host normalising, -w), each caught.

## 2026-11-28 — play-test fixes
- **Hint and Tab-assist costs are charged in full and floored at 0 only at mission end.**
  Why: clamping per charge made every hint free until XP was earned (a play-test bought
  three hints for 0). Binds: engine `run_mission` (hint, `charge_assist`, end and quit
  returns); `tests/test_tool_flags.py hint_first_costs`.
- **Host `ls` shows one level of the flat `world.files` keys (`bonus`, then `ls bonus`).**
  Why: it is what a terminal shows, and `ls dir` failing on a folder `cat` could read
  was a dead end. Binds: engine host `ls`.
- **A distro image with no command runs its default shell (`SHELL_CMD_IMAGES`).** Why:
  `docker run -it ubuntu` is the commonest real form and exited at once. Binds: engine
  `_docker_run`.
- **`kubectl delete --all / -l` is simulated for pods only; other kinds say so (no-op).**
  Why: pods are where the course uses it; faking it for every kind would be guesswork.
- **Quiz: a trailing word that sets an accepted flag again fails the answer.** Why: the
  tool takes the last value, so `--replicas=3 --replicas=4` asked for 4. Other trailing
  words still pass ("extra flags welcome"). Binds: `quiz.same_command`.
