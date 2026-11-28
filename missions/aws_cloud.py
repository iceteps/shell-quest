"""Class 10 — the AWS Free Tier lab (IAM, S3, EC2, VPC, Lambda, CloudWatch) over a
simulated aws CLI v2.

The engine's world has no idea what a cloud account is, so this module IS the
account: everything lives in `world.flags["aws"]` (users, roles, buckets with
objects, instances with a real state machine, VPCs and subnets, Lambda functions,
log groups with events) and `aws …` is one mission-local handler that moves it
the way AWS would — the same JSON shapes, the same error codes and sentences.
Account id and caller identity are shared with the Terraform missions
(`terraform_infra._IDENTITY`), so `sts get-caller-identity` never contradicts
itself between classes.

What it models on purpose, because the lab trips over it:

  * credentials — nothing works before `aws configure`; keys that LOOK real are
    refused (only the docs' EXAMPLE keys are accepted) and never stored;
  * eventual consistency — `run-instances` answers `pending`, `stop-instances`
    answers `stopping`; the next call sees `running` / `stopped`;
  * the lab's own typos — the Lambda basic-execution policy ARN lives under
    `service-role/`, the bucket name `…-yourname` is taken by everyone who
    copy-pasted it, `public-read` is refused on a modern bucket, a `date +%s`
    timestamp is seconds where CloudWatch wants milliseconds;
  * ordering — a bucket must be emptied before `rb`, a policy detached before
    `delete-user` / `delete-role`, a subnet deleted before its VPC, an instance
    terminated (stopped still bills for its disk) — each with AWS's own error.

What it deliberately does not do: the console steps (MFA, console login, EC2
Instance Connect, the web server), `ssh`, real IAM policy evaluation, and
running Python — `invoke` reads the handler's `return {...}` from the zipped
source instead of executing it. `--query` understands the JMESPath subset the
class uses (`a.b`, `[]`, `[*]`, `[0]`); `--output text` flattens scalars.
Also supported: `aws … | grep`, `aws … > file`, `zip`.
"""
import hashlib
import json
import re
import shlex
import time
from datetime import datetime, timezone

from engine import TOOL_VERSION_LINES, _host_pipe, c
# Coupling: these two private names are defined in missions/terraform_infra.py (the `# aws cli`
# section); renaming or removing either breaks this module. Binding comment sits there too.
from missions.terraform_infra import _IDENTITY, _flag

ACCOUNT = "123456789012"
REGION = "us-east-1"
ARN = f"arn:aws:iam::{ACCOUNT}"
ADMIN = "arn:aws:iam::aws:policy/AdministratorAccess"
LAMBDA_LOGS = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
MANAGED = {ADMIN, LAMBDA_LOGS} | {f"arn:aws:iam::aws:policy/{n}" for n in (
    "ReadOnlyAccess", "PowerUserAccess", "AmazonS3ReadOnlyAccess", "AmazonS3FullAccess",
    "AmazonEC2ReadOnlyAccess")}

AMI = "ami-0c02fb55956c7d316"          # the lab's Amazon Linux image
KEYPAIR = "MyKeyPair"                  # the console step creates it
FREE_TYPES = {"t2.micro", "t3.micro"}
TYPE_RE = re.compile(r"(t2|t3|t3a|t4g|m5|m6i|c5|c6i|r5)\.(nano|micro|small|medium|large|xlarge|2xlarge)")
RUNTIMES = ("python3.9", "python3.10", "python3.11", "python3.12", "nodejs18.x", "nodejs20.x",
            "java17", "dotnet8", "ruby3.3")
CODES = {"pending": 0, "running": 16, "shutting-down": 32, "terminated": 48,
         "stopping": 64, "stopped": 80}
NEXT_STATE = {"pending": "running", "stopping": "stopped", "shutting-down": "terminated"}

DEFAULT_VPC = "vpc-0d1f4a7c9e2b83650"
DEFAULT_SUBNET = "subnet-0b8e3c5a1d7f94620"
DEFAULT_SG = "sg-0a6c2e8f4b1d93075"

# Names every student who copy-pasted the lab text already took.
TAKEN_BUCKETS = {"test", "my-bucket", "mybucket", "demo", "lab", "aws-lab", "backup", "data", "logs"}

TRUST_POLICY = '''{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": { "Service": "lambda.amazonaws.com" },
      "Action": "sts:AssumeRole"
    }
  ]
}
'''

LAMBDA_PY = '''def lambda_handler(event, context):
    return {'statusCode': 200, 'body': 'Hello from AWS Lambda!'}
'''


# ----------------------------------------------------------------- state --
def _h(*parts):
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()


def _rid(kind, n):
    """vpc-0…, subnet-0…, i-0… — deterministic per (kind, nth one made), so a
    solution script can name the id the lab would have printed."""
    return f"{kind}-0{_h(kind, n)[:16]}"


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _obj(text):
    return {"body": text, "size": len(text.encode()) + (0 if text.endswith("\n") else 1),
            "when": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}


def _new_instance(st, ami, itype, key, subnet, state="pending"):
    n = st["n"]["i"] = st["n"].get("i", 0) + 1
    sub = st["subnets"][subnet]
    host = 10 + n
    base = ".".join(sub["cidr"].split("/")[0].split(".")[:3])
    inst = {"id": _rid("i", n), "ami": ami, "type": itype, "key": key, "state": state,
            "subnet": subnet, "vpc": sub["vpc"], "private_ip": f"{base}.{host}",
            "public_ip": None, "launch": _stamp(), "stopped_once": False}
    st["instances"][inst["id"]] = inst
    return inst


def _fresh(seed):
    st = {"n": {}, "configured": False, "region": None, "users": {}, "roles": {}, "buckets": {},
          "instances": {}, "functions": {}, "logs": {}, "zips": {}, "made": [], "audits": [],
          "vpcs": {DEFAULT_VPC: {"cidr": "172.31.0.0/16", "default": True}},
          "subnets": {DEFAULT_SUBNET: {"vpc": DEFAULT_VPC, "cidr": "172.31.16.0/20", "az": "us-east-1a"}}}
    if seed == "leftovers":
        # The account a previous lab run left behind: a bucket with a file in it
        # and an instance somebody stopped but never terminated.
        st.update(configured=True, region=REGION)
        st["buckets"]["aws-cli-lab-student"] = {"keys": {"hello.txt": _obj("Hello AWS CLI")}}
        old = _new_instance(st, AMI, "t2.micro", KEYPAIR, DEFAULT_SUBNET, state="stopped")
        old["stopped_once"] = True
    return st


def _st(world):
    if "aws" not in world.flags:
        world.flags["aws"] = _fresh(world.flags.get("aws_seed"))
    return world.flags["aws"]


def _settle(st):
    """One API round-trip later: pending is running, stopping is stopped."""
    for i in st["instances"].values():
        nxt = NEXT_STATE.get(i["state"])
        if not nxt:
            continue
        i["state"] = nxt
        i["public_ip"] = (f"54.{int(_h(i['id'])[:2], 16)}.{int(_h(i['id'])[2:4], 16)}."
                          f"{int(_h(i['id'])[4:6], 16)}" if nxt == "running" else None)
        i["stopped_once"] = i["stopped_once"] or nxt == "stopped"


def _clean(st):
    return (not st["buckets"] and not st["functions"] and not st["roles"] and not st["logs"]
            and not st["users"] and all(i["state"] == "terminated" for i in st["instances"].values())
            and set(st["vpcs"]) == {DEFAULT_VPC} and set(st["subnets"]) == {DEFAULT_SUBNET})


def _record(st, kind):
    """Something was built: any earlier 'account is empty' proof is now stale."""
    st["made"].append(kind)
    st["audits"].clear()


def _audit(st, kind):
    """A list call made while the account is empty is the proof the lab asks for."""
    if _clean(st) and kind not in st["audits"]:
        st["audits"].append(kind)


# --------------------------------------------------------------- plumbing --
class _Split:
    """Stdout to a capture (for `| grep` / `> file`), everything else to the screen."""

    def __init__(self, io):
        self.io, self.lines = io, []

    def print(self, *a):
        self.io.print(*a)

    def out(self, text):
        self.lines.extend(text.split("\n"))

    def input(self, prompt=""):
        return self.io.input(prompt)


def _looks_real(text):
    """A pasted real credential: key-id shape (quotes tolerated) or a 40-char secret."""
    text = text.strip("\"' ")
    if "EXAMPLE" in text:
        return False
    return bool(re.search(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])", text)
                or re.search(r"(?<![A-Za-z0-9/+])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])", text))


def _say(io, text):
    getattr(io, "out", io.print)(text)


def _json(obj):
    return json.dumps(obj, indent=4)


def _fail(world, io, code, op, msg, tip=None, pre=""):
    world.flags["_noop"] = True
    io.print(f"{pre}An error occurred ({code}) when calling the {op} operation: {msg}")
    if tip:
        io.print(c(f"({tip})", "dim"))


def _usage(world, io, missing):
    world.flags["_noop"] = True
    io.print("usage: aws [options] <command> <subcommand> [<subcommand> ...] [parameters]")
    io.print("To see help text, you can run:\n\n  aws help\n  aws <command> help\n"
             "  aws <command> <subcommand> help")
    io.print("\naws: error: the following arguments are required: " + ", ".join(missing))


def _req(world, io, args, *names):
    vals = [_flag(args, n) for n in names]
    absent = [n for n, v in zip(names, vals) if v is None]
    if absent:
        _usage(world, io, absent)
        return None
    return vals


def _values(args, name):
    """`--instance-ids i-1 i-2` — everything up to the next option."""
    if name not in args:
        return []
    out = []
    for a in args[args.index(name) + 1:]:
        if a.startswith("--"):
            break
        out.append(a)
    return out


def _positional(args, valued=()):
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in valued:
            skip = True
        elif not a.startswith("--"):
            out.append(a)
    return out


def _paramfile(world, io, value, flag):
    """file:// and fileb:// — the CLI reads the file BEFORE it calls AWS."""
    path = re.sub(r"^file(?:b)?://", "", value)
    if path in world.files:
        return world.files[path]
    world.flags["_noop"] = True
    io.print(f"\nError parsing parameter '{flag}': Unable to load paramfile {value}: "
             f"[Errno 2] No such file or directory: '{path}'")
    io.print(c("(the CLI resolves file:// against the directory you are in — `ls` shows what "
               "is here)", "dim"))
    return None


def _jmes(data, expr):
    """The JMESPath subset class 10 uses: a.b  a[]  a[*]  a[0]  chained."""
    cur, projecting = data, False
    for seg in expr.split("."):
        m = re.fullmatch(r"([A-Za-z_]\w*)?((?:\[(?:\d+|\*)?\])*)", seg)
        if not m:
            raise ValueError(expr)
        name, brackets = m.groups()
        if name:
            cur = ([x.get(name) for x in cur if isinstance(x, dict)] if projecting
                   else cur.get(name))
        for b in re.findall(r"\[(\d*|\*)\]", brackets):
            if b.isdigit():
                cur = [x[int(b)] for x in cur] if projecting else cur[int(b)]
            else:
                if b == "*" and projecting:
                    raise ValueError(expr)
                if projecting:
                    cur = [y for x in cur for y in (x if isinstance(x, list) else [x])]
                projecting = True
        if projecting:
            cur = [x for x in cur if x is not None]
    return cur


def _emit(io, g, data):
    """Print a result the way `--query` / `--output` ask for it."""
    if g.get("query"):
        try:
            data = _jmes(data, g["query"])
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            io.print(c("(this simulation understands --query a.b, a[], a[*], a[0]; "
                       "printing the whole document)", "dim"))
    if g.get("output") == "text":
        flat = data if isinstance(data, list) else [data]
        if all(not isinstance(x, (dict, list)) for x in flat):
            _say(io, "\t".join("None" if x is None else str(x) for x in flat))
            return
    _say(io, _json(data))


def _globals(args):
    g, rest, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a in ("--query", "--output", "--region", "--profile") and i + 1 < len(args):
            g[a[2:]] = args[i + 1]
            i += 2
        elif a in ("--no-cli-pager", "--no-paginate", "--debug"):
            i += 1
        else:
            rest.append(a)
            i += 1
    return rest, g


# -------------------------------------------------------------------- iam --
def _user_doc(name, u):
    return {"Path": "/", "UserName": name, "UserId": u["id"], "Arn": f"{ARN}:user/{name}",
            "CreateDate": u["created"]}


def _role_doc(name, r):
    return {"Path": "/", "RoleName": name, "RoleId": r["id"], "Arn": f"{ARN}:role/{name}",
            "CreateDate": r["created"], "AssumeRolePolicyDocument": r["trust"]}


def iam_create_user(world, st, args, io, g):
    r = _req(world, io, args, "--user-name")
    if not r:
        return
    name = r[0]
    if name in st["users"] or name == "student":
        return _fail(world, io, "EntityAlreadyExists", "CreateUser",
                     f"User with name {name} already exists.",
                     "IAM names are unique per account — `aws iam list-users` shows who exists")
    st["users"][name] = {"id": "AIDA" + _h(name).upper()[:17], "created": _stamp(), "policies": []}
    _record(st, "user")
    _say(io, _json({"User": _user_doc(name, st["users"][name])}))
    io.print(c("(a brand-new user can do NOTHING — no console password, no keys, no permissions. "
               "Policies are what grant anything)", "dim"))


def iam_create_role(world, st, args, io, g):
    r = _req(world, io, args, "--role-name", "--assume-role-policy-document")
    if not r:
        return
    name, doc = r
    text = _paramfile(world, io, doc, "--assume-role-policy-document") if doc.startswith("file") else doc
    if text is None:
        return
    try:
        trust = json.loads(text)
        principal = trust["Statement"][0]["Principal"]["Service"]
    except (ValueError, KeyError, IndexError, TypeError):
        return _fail(world, io, "MalformedPolicyDocument", "CreateRole", "Syntax errors in policy.",
                     "a trust policy is JSON with Statement[].Principal.Service — `cat` the file")
    if name in st["roles"]:
        return _fail(world, io, "EntityAlreadyExists", "CreateRole",
                     f"Role with name {name} already exists.")
    services = principal if isinstance(principal, list) else [principal]
    st["roles"][name] = {"id": "AROA" + _h(name).upper()[:17], "created": _stamp(),
                         "policies": [], "trust": trust, "services": services}
    _record(st, "role")
    _say(io, _json({"Role": _role_doc(name, st["roles"][name])}))
    io.print(c("(the TRUST policy answers 'who may become this role' — here the Lambda service. "
               "What the role may DO is a separate, second thing: policies)", "dim"))


def _principal(kind):
    return {"user": "users", "role": "roles"}[kind]


def _entity(world, st, io, kind, name, op):
    ent = st[_principal(kind)].get(name)
    if ent is None:
        _fail(world, io, "NoSuchEntity", op, f"The {kind} with name {name} cannot be found.")
    return ent


def _attach(kind):
    op = f"Attach{kind.title()}Policy"

    def fn(world, st, args, io, g):
        r = _req(world, io, args, f"--{kind}-name", "--policy-arn")
        if not r:
            return
        name, arn = r
        ent = _entity(world, st, io, kind, name, op)
        if ent is None:
            return
        if not arn.startswith("arn:"):
            return _fail(world, io, "ValidationError", op, f"ARN {arn} is not valid.",
                         "policies are addressed by ARN: arn:aws:iam::aws:policy/<Name>")
        if arn not in MANAGED:
            tip = ("the Lambda logging policy lives under service-role/ — "
                   f"arn:aws:iam::aws:policy/service-role/{arn.rsplit('/', 1)[-1]}"
                   if arn.rsplit("/", 1)[-1] == "AWSLambdaBasicExecutionRole" else
                   "managed policy ARNs are exact — a missing path segment is a different name")
            return _fail(world, io, "NoSuchEntity", op,
                         f"Policy {arn} does not exist or is not attachable.", tip)
        if arn not in ent["policies"]:
            ent["policies"].append(arn)
        if arn == ADMIN:
            io.print(c("(AdministratorAccess = every action on every resource. The lab uses it "
                       "because it touches seven services; real work attaches the ONE policy the "
                       "job needs — least privilege)", "dim"))
        elif arn == LAMBDA_LOGS:
            io.print(c("(this is the permission to write logs — without it the function runs "
                       "but leaves no trace in CloudWatch)", "dim"))
    return fn


def _detach(kind):
    op = f"Detach{kind.title()}Policy"

    def fn(world, st, args, io, g):
        r = _req(world, io, args, f"--{kind}-name", "--policy-arn")
        if not r:
            return
        name, arn = r
        ent = _entity(world, st, io, kind, name, op)
        if ent is None:
            return
        if arn not in ent["policies"]:
            return _fail(world, io, "NoSuchEntity", op, f"Policy {arn} was not found.",
                         f"`aws iam list-attached-{kind}-policies --{kind}-name {name}` shows "
                         "what IS attached")
        ent["policies"].remove(arn)
    return fn


def _list_attached(kind):
    def fn(world, st, args, io, g):
        r = _req(world, io, args, f"--{kind}-name")
        if not r:
            return
        ent = _entity(world, st, io, kind, r[0], f"ListAttached{kind.title()}Policies")
        if ent is None:
            return
        world.flags["_noop"] = True
        _emit(io, g, {"AttachedPolicies": [{"PolicyName": a.rsplit("/", 1)[-1], "PolicyArn": a}
                                           for a in ent["policies"]]})
    return fn


def _delete(kind):
    op = f"Delete{kind.title()}"

    def fn(world, st, args, io, g):
        r = _req(world, io, args, f"--{kind}-name")
        if not r:
            return
        ent = _entity(world, st, io, kind, r[0], op)
        if ent is None:
            return
        if ent["policies"]:
            return _fail(world, io, "DeleteConflict", op,
                         "Cannot delete entity, must detach all policies first.",
                         "the order is the lesson: detach every policy, THEN delete — "
                         f"`aws iam list-attached-{kind}-policies --{kind}-name {r[0]}`")
        del st[_principal(kind)][r[0]]
    return fn


def iam_list_users(world, st, args, io, g):
    world.flags["_noop"] = True
    ident = json.loads(_IDENTITY)  # one source of truth with `sts get-caller-identity`
    me = {"Path": "/", "UserName": ident["Arn"].rsplit("/", 1)[1], "UserId": ident["UserId"],
          "Arn": ident["Arn"], "CreateDate": "2026-08-17T09:41:02+00:00"}
    st["listed_users"] = st.get("listed_users") or bool(st["users"])
    _audit(st, "users")
    _emit(io, g, {"Users": [me] + [_user_doc(n, u) for n, u in st["users"].items()]})


def iam_list_roles(world, st, args, io, g):
    world.flags["_noop"] = True
    _audit(st, "roles")
    _emit(io, g, {"Roles": [_role_doc(n, r) for n, r in st["roles"].items()]})


# --------------------------------------------------------------------- s3 --
def _s3uri(text):
    m = re.fullmatch(r"s3://([^/]+)(?:/(.*))?", text or "")
    return (m.group(1), m.group(2) or "") if m else None


def s3_mb(world, st, args, io, g):
    pos = _positional(args)
    uri = _s3uri(pos[0]) if pos else None
    if not uri:
        return _usage(world, io, ["path"])
    name, pre = uri[0], f"make_bucket failed: s3://{uri[0]} "
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name):
        return _fail(world, io, "InvalidBucketName", "CreateBucket",
                     "The specified bucket is not valid.",
                     "3-63 chars, lowercase letters, digits, dots and hyphens — no underscores, "
                     "no <placeholders>", pre)
    if name in st["buckets"]:
        return _fail(world, io, "BucketAlreadyOwnedByYou", "CreateBucket",
                     "Your previous request to create the named bucket succeeded and you "
                     "already own it.", "already yours — a no-op, not a disaster", pre)
    if name in TAKEN_BUCKETS or "yourname" in name:
        return _fail(world, io, "BucketAlreadyExists", "CreateBucket",
                     "The requested bucket name is not available. The bucket namespace is shared "
                     "by all users of the system. Please select a different name and try again.",
                     "bucket names are unique across ALL of AWS, and everyone who pasted the "
                     "lab text literally already took `…-yourname` — put your own name in it", pre)
    st["buckets"][name] = {"keys": {}}
    _record(st, "bucket")
    _say(io, f"make_bucket: {name}")
    io.print(c("(new buckets are PRIVATE: Block Public Access is on and ACLs are off by default)",
               "dim"))


def _s3_local(world, io, path):
    local = path[2:] if path.startswith("./") else path
    if local not in world.files:
        world.flags["_noop"] = True
        io.print(f"The user-provided path {local} does not exist.")
        io.print(c("(the file has to exist locally first — `ls`, or `echo \"Hello AWS CLI\" > "
                   "hello.txt`)", "dim"))
        return None
    return local


def s3_cp(world, st, args, io, g):
    pos = _positional(args, ("--acl", "--storage-class"))
    if len(pos) < 2:
        return _usage(world, io, ["paths"])
    src, dst = pos[0], pos[1]
    s, d = _s3uri(src), _s3uri(dst)
    if not s and not d:
        world.flags["_noop"] = True
        io.print("Error: Invalid argument type")
        return io.print(c("(cp needs one side to be an s3:// URI)", "dim"))
    if d and not s:
        local = _s3_local(world, io, src)
        if local is None:
            return
        key = d[1] + local if (not d[1] or d[1].endswith("/")) else d[1]
        pre = f"upload failed: ./{local} to s3://{d[0]}/{key} "
        if d[0] not in st["buckets"]:
            return _fail(world, io, "NoSuchBucket", "PutObject",
                         "The specified bucket does not exist", pre=pre)
        acl = _flag(args, "--acl")
        if acl not in (None, "private"):
            st["acl_refused"] = st.get("acl_refused") or acl.startswith("public")
            return _fail(world, io, "AccessControlListNotSupported", "PutObject",
                         "The bucket does not allow ACLs", pre=pre)
        st["buckets"][d[0]]["keys"][key] = _obj(world.files[local])
        return _say(io, f"upload: ./{local} to s3://{d[0]}/{key}")
    if s and not d:
        bucket, key = s
        if bucket not in st["buckets"]:
            return _fail(world, io, "NoSuchBucket", "GetObject",
                         "The specified bucket does not exist")
        if key not in st["buckets"][bucket]["keys"]:
            return _fail(world, io, "NoSuchKey", "HeadObject", "Not Found",
                         pre=f"download failed: {src} to {dst} ")
        name = key.rsplit("/", 1)[-1] if dst in (".", "./") else dst
        world.files[name] = st["buckets"][bucket]["keys"][key]["body"]
        return _say(io, f"download: {src} to ./{name}")
    key = d[1] + s[1].rsplit("/", 1)[-1] if (not d[1] or d[1].endswith("/")) else d[1]
    src_b, dst_b = st["buckets"].get(s[0]), st["buckets"].get(d[0])
    if not src_b or not dst_b or s[1] not in src_b["keys"]:
        return _fail(world, io, "NoSuchBucket" if not (src_b and dst_b) else "NoSuchKey",
                     "CopyObject", "The specified bucket does not exist" if not (src_b and dst_b)
                     else "The specified key does not exist.")
    dst_b["keys"][key] = dict(src_b["keys"][s[1]])
    _say(io, f"copy: {src} to s3://{d[0]}/{key}")


def s3_ls(world, st, args, io, g):
    world.flags["_noop"] = True
    pos = _positional(args)
    if not pos:
        _audit(st, "s3")
        for name in sorted(st["buckets"]):
            _say(io, f"2026-11-28 10:04:11 {name}")
        if not st["buckets"]:
            io.print(c("(no buckets — `aws s3 mb s3://<name>` makes one)", "dim"))
        return
    bucket, prefix = _s3uri(pos[0]) or (pos[0], "")
    if bucket not in st["buckets"]:
        return _fail(world, io, "NoSuchBucket", "ListObjectsV2",
                     "The specified bucket does not exist")
    keys = {k: o for k, o in st["buckets"][bucket]["keys"].items() if k.startswith(prefix)}
    st["listed_bucket"] = st.get("listed_bucket") or bool(keys)
    for k, o in sorted(keys.items()):
        _say(io, f"{o['when']} {o['size']:>10} {k}")
    if not keys:
        io.print(c("(nothing here — an empty bucket lists nothing, which is also why it can "
                   "finally be removed)", "dim"))


def s3_rm(world, st, args, io, g):
    pos = _positional(args)
    uri = _s3uri(pos[0]) if pos else None
    if not uri:
        return _usage(world, io, ["paths"])
    bucket, key = uri
    if bucket not in st["buckets"]:
        return _fail(world, io, "NoSuchBucket", "ListObjectsV2" if "--recursive" in args
                     else "DeleteObject", "The specified bucket does not exist",
                     pre="" if "--recursive" in args else f"delete failed: {pos[0]} ")
    keys = st["buckets"][bucket]["keys"]
    if "--recursive" in args:
        for k in sorted(k for k in keys if k.startswith(key)):
            del keys[k]
            _say(io, f"delete: s3://{bucket}/{k}")
        return
    if not key:
        world.flags["_noop"] = True
        return io.print(c("(rm on a bare bucket removes nothing — add --recursive to empty it; "
                          "the bucket itself goes with `aws s3 rb`)", "dim"))
    keys.pop(key, None)                        # S3 deletes are idempotent: no error if absent
    _say(io, f"delete: s3://{bucket}/{key}")


def s3_rb(world, st, args, io, g):
    pos = _positional(args)
    uri = _s3uri(pos[0]) if pos else None
    if not uri:
        return _usage(world, io, ["path"])
    bucket = uri[0]
    pre = f"remove_bucket failed: s3://{bucket} "
    if bucket not in st["buckets"]:
        return _fail(world, io, "NoSuchBucket", "DeleteBucket",
                     "The specified bucket does not exist", pre=pre)
    if st["buckets"][bucket]["keys"] and "--force" not in args:
        return _fail(world, io, "BucketNotEmpty", "DeleteBucket",
                     "The bucket you tried to delete is not empty",
                     "empty it first: aws s3 rm s3://%s --recursive (or rb --force)" % bucket, pre)
    for k in sorted(st["buckets"][bucket]["keys"]):
        _say(io, f"delete: s3://{bucket}/{k}")
    del st["buckets"][bucket]
    _say(io, f"remove_bucket: {bucket}")


def s3api_put_object_acl(world, st, args, io, g):
    r = _req(world, io, args, "--bucket", "--key", "--acl")
    if not r:
        return
    bucket, key, acl = r
    if bucket not in st["buckets"]:
        return _fail(world, io, "NoSuchBucket", "PutObjectAcl",
                     "The specified bucket does not exist")
    if key not in st["buckets"][bucket]["keys"]:
        return _fail(world, io, "NoSuchKey", "PutObjectAcl", "The specified key does not exist.")
    st["acl_refused"] = st.get("acl_refused") or acl.startswith("public")
    _fail(world, io, "AccessControlListNotSupported", "PutObjectAcl",
          "The bucket does not allow ACLs",
          "since April 2023 every new bucket has Block Public Access ON and ACLs disabled "
          "(BucketOwnerEnforced) — the lab's public-read step is refused on purpose. "
          "Sharing a file today means a presigned URL or a bucket policy, never a public ACL")


def s3api_get_public_access_block(world, st, args, io, g):
    world.flags["_noop"] = True
    r = _req(world, io, args, "--bucket")
    if not r:
        return
    if r[0] not in st["buckets"]:
        return _fail(world, io, "NoSuchBucket", "GetPublicAccessBlock",
                     "The specified bucket does not exist")
    _emit(io, g, {"PublicAccessBlockConfiguration": {
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True}})


# -------------------------------------------------------------------- ec2 --
def _inst_doc(i):
    d = {"InstanceId": i["id"], "ImageId": i["ami"], "InstanceType": i["type"]}
    if i["key"]:
        d["KeyName"] = i["key"]
    d.update(LaunchTime=i["launch"], Placement={"AvailabilityZone": "us-east-1a"},
             PrivateIpAddress=i["private_ip"], State={"Code": CODES[i["state"]], "Name": i["state"]},
             SubnetId=i["subnet"], VpcId=i["vpc"])
    if i["public_ip"]:
        d["PublicIpAddress"] = i["public_ip"]
    return d


def _well_formed(world, io, op, value, prefix, code="InvalidParameterValue", extra=""):
    if re.fullmatch(prefix + r"-[0-9a-f]{8,17}", value):
        return True
    _fail(world, io, code, op, f'Invalid id: "{value}" (expecting "{prefix}-...")',
          "that is the docs' placeholder — replace it with a real id an earlier command "
          "printed" + extra)
    return False


def ec2_run_instances(world, st, args, io, g):
    r = _req(world, io, args, "--image-id", "--instance-type")
    if not r:
        return
    ami, itype = r
    if not re.fullmatch(r"ami-[0-9a-f]{8,17}", ami):
        return _fail(world, io, "InvalidAMIID.Malformed", "RunInstances", f'Invalid id: "{ami}"')
    if ami != AMI or st["region"] != REGION:
        return _fail(world, io, "InvalidAMIID.NotFound", "RunInstances",
                     f"The image id '[{ami}]' does not exist",
                     f"AMI ids are per REGION — the lab's Amazon Linux image in {REGION} is {AMI}")
    if not TYPE_RE.fullmatch(itype):
        return _fail(world, io, "InvalidParameterValue", "RunInstances",
                     f"The following supplied instance types do not exist: [{itype}]")
    key = _flag(args, "--key-name")
    if key and key != KEYPAIR:
        return _fail(world, io, "InvalidKeyPair.NotFound", "RunInstances",
                     f"The key pair '{key}' does not exist",
                     f"the console step creates a key pair; the lab calls it {KEYPAIR}")
    subnet = _flag(args, "--subnet-id") or DEFAULT_SUBNET
    leave_out = " — or leave the option out and the default VPC supplies one"
    if not _well_formed(world, io, "RunInstances", subnet, "subnet", extra=leave_out):
        return
    if subnet not in st["subnets"]:
        return _fail(world, io, "InvalidSubnetID.NotFound", "RunInstances",
                     f"The subnet ID '{subnet}' does not exist")
    for sg in _values(args, "--security-group-ids"):
        if not _well_formed(world, io, "RunInstances", sg, "sg", extra=leave_out):
            return
        if sg != DEFAULT_SG:
            return _fail(world, io, "InvalidGroup.NotFound", "RunInstances",
                         f"The security group '{sg}' does not exist")
        if st["subnets"][subnet]["vpc"] != DEFAULT_VPC:
            return _fail(world, io, "InvalidParameter", "RunInstances",
                         f"Security group {sg} and subnet {subnet} belong to different networks.")
    count = _flag(args, "--count") or "1"
    n = int(count) if count.isdigit() and int(count) > 0 else 1
    if n > 32:
        return _fail(world, io, "VcpuLimitExceeded", "RunInstances",
                     "You have requested more vCPU capacity than your current vCPU limit "
                     "allows. Please contact AWS Support to request a quota increase.",
                     "a new account's quota is small on purpose — it caps a typo's bill")
    made = [_new_instance(st, ami, itype, key, subnet) for _ in range(n)]
    _record(st, "instance")
    _say(io, _json({"ReservationId": "r-0" + _h(made[0]["id"])[:16], "OwnerId": ACCOUNT,
                    "Instances": [_inst_doc(i) for i in made]}))
    io.print(c("(state: pending — AWS answers before the server exists; the next describe "
               "shows running)", "dim"))
    if itype not in FREE_TYPES:
        io.print(c(f"(⚠ {itype} is NOT free tier — the 750 free hours/month are for t2.micro / "
                   "t3.micro only)", "yellow"))


def _pick_instances(world, st, io, args, op):
    ids = _values(args, "--instance-ids")
    for i in ids:
        if not _well_formed(world, io, op, i, "i", "InvalidInstanceID.Malformed"):
            return None
        if i not in st["instances"]:
            _fail(world, io, "InvalidInstanceID.NotFound", op, f"The instance ID '{i}' does not exist")
            return None
    return ids


def ec2_describe_instances(world, st, args, io, g):
    world.flags["_noop"] = True
    ids = _pick_instances(world, st, io, args, "DescribeInstances")
    if ids is None:
        return
    chosen = [st["instances"][i] for i in ids] or list(st["instances"].values())
    st["saw_running"] = st.get("saw_running") or any(i["state"] == "running" for i in chosen)
    _audit(st, "instances")
    _emit(io, g, {"Reservations": [{"ReservationId": "r-0" + _h(i["id"])[:16], "OwnerId": ACCOUNT,
                                    "Instances": [_inst_doc(i)]} for i in chosen]})
    if any(i["state"] == "stopped" for i in chosen):
        io.print(c("(stopped = no compute bill, but the 8 GB disk still bills. Only TERMINATE "
                   "ends the charges)", "dim"))


def _transition(verb, new_state, unchanged, refused):
    """stop / start / terminate share one shape: the reply carries the state the
    instance was in and the one it is moving to."""
    op = f"{verb.title()}Instances"
    key = {"stop": "Stopping", "start": "Starting", "terminate": "Terminating"}[verb] + "Instances"

    def fn(world, st, args, io, g):
        if not _values(args, "--instance-ids"):
            return _usage(world, io, ["--instance-ids"])
        ids = _pick_instances(world, st, io, args, op)
        if ids is None:
            return
        rows = []
        for i in ids:
            inst = st["instances"][i]
            prev = inst["state"]
            if prev in refused:
                return _fail(world, io, "IncorrectInstanceState", op,
                             f"The instance '{i}' is not in a state from which it can be "
                             f"{verb}{'p' if verb == 'stop' else ''}ed.")
            if prev not in unchanged:
                inst["state"] = new_state
            rows.append({"InstanceId": i,
                         "CurrentState": {"Code": CODES[inst["state"]], "Name": inst["state"]},
                         "PreviousState": {"Code": CODES[prev], "Name": prev}})
        _say(io, _json({key: rows}))
    return fn


# -------------------------------------------------------------------- vpc --
def _vpc_doc(vid, v):
    return {"CidrBlock": v["cidr"], "DhcpOptionsId": "dopt-0" + _h(vid)[:16],
            "State": "available", "VpcId": vid, "OwnerId": ACCOUNT, "InstanceTenancy": "default",
            "CidrBlockAssociationSet": [{"AssociationId": "vpc-cidr-assoc-0" + _h(vid)[:16],
                                         "CidrBlock": v["cidr"],
                                         "CidrBlockState": {"State": "associated"}}],
            "IsDefault": bool(v.get("default"))}


def _cidr(world, io, op, cidr, lo, hi):
    m = re.fullmatch(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})/(\d{1,2})", cidr)
    if not m or any(int(x) > 255 for x in m.groups()[:4]) or int(m.group(5)) > 32:
        _fail(world, io, "InvalidParameterValue", op,
              f"Value ({cidr}) for parameter cidrBlock is invalid. This is not a valid CIDR block.")
        return None
    if not lo <= int(m.group(5)) <= hi:
        _fail(world, io, "InvalidVpcRange" if op == "CreateVpc" else "InvalidSubnet.Range", op,
              f"The CIDR '{cidr}' is invalid.",
              f"AWS allows /{lo} to /{hi} here — 10.0.0.0/16 for the VPC, 10.0.1.0/24 for a subnet")
        return None
    return tuple(int(x) for x in m.groups()[:4]), int(m.group(5))


def _contains(outer, inner):
    (a, ap), (b, bp) = outer, inner
    mask = (0xFFFFFFFF << (32 - ap)) & 0xFFFFFFFF
    to_int = lambda o: (o[0] << 24) | (o[1] << 16) | (o[2] << 8) | o[3]
    return bp >= ap and (to_int(a) & mask) == (to_int(b) & mask)


def ec2_create_vpc(world, st, args, io, g):
    r = _req(world, io, args, "--cidr-block")
    if not r or not _cidr(world, io, "CreateVpc", r[0], 16, 28):
        return
    mine = [v for v in st["vpcs"].values() if not v.get("default")]
    n = st["n"]["vpc"] = st["n"].get("vpc", 0) + 1
    vid = _rid("vpc", n)
    st["vpcs"][vid] = {"cidr": r[0]}
    _record(st, "vpc")
    doc = _vpc_doc(vid, st["vpcs"][vid])
    doc["State"] = "pending"
    _say(io, _json({"Vpc": doc}))
    if any(v["cidr"] == r[0] for v in mine):
        io.print(c("(AWS does NOT refuse an overlapping CIDR — that was a SECOND VPC. The first "
                   "is now a leak you will have to delete)", "yellow"))
    else:
        io.print(c("(a VPC is your private network; the account already has a DEFAULT one in "
                   "every region — `aws ec2 describe-vpcs` shows both)", "dim"))


def ec2_create_subnet(world, st, args, io, g):
    r = _req(world, io, args, "--vpc-id", "--cidr-block")
    if not r:
        return
    vid, cidr = r
    if not _well_formed(world, io, "CreateSubnet", vid, "vpc"):
        return
    if vid not in st["vpcs"]:
        return _fail(world, io, "InvalidVpcID.NotFound", "CreateSubnet",
                     f"The vpc ID '{vid}' does not exist")
    block = _cidr(world, io, "CreateSubnet", cidr, 16, 28)
    if not block:
        return
    vblock = _cidr(world, io, "CreateSubnet", st["vpcs"][vid]["cidr"], 16, 28)
    if not _contains(vblock, block):
        return _fail(world, io, "InvalidSubnet.Range", "CreateSubnet", f"The CIDR '{cidr}' is invalid.",
                     f"a subnet must sit INSIDE its VPC's range ({st['vpcs'][vid]['cidr']})")
    for sub in st["subnets"].values():
        other = _cidr(world, io, "CreateSubnet", sub["cidr"], 16, 28)
        if sub["vpc"] == vid and (_contains(other, block) or _contains(block, other)):
            return _fail(world, io, "InvalidSubnet.Conflict", "CreateSubnet",
                         f"The CIDR '{cidr}' conflicts with another subnet",
                         "a subnet already covers that range — `aws ec2 describe-subnets`")
    n = st["n"]["subnet"] = st["n"].get("subnet", 0) + 1
    sid = _rid("subnet", n)
    st["subnets"][sid] = {"vpc": vid, "cidr": cidr, "az": "us-east-1a"}
    _record(st, "subnet")
    _say(io, _json({"Subnet": _subnet_doc(sid, st["subnets"][sid])}))
    io.print(c("(a subnet lives in ONE availability zone — a second subnet in another AZ is how "
               "you survive an AZ outage)", "dim"))


def _subnet_doc(sid, s):
    return {"AvailabilityZone": s["az"], "AvailableIpAddressCount": 251, "CidrBlock": s["cidr"],
            "State": "available", "SubnetId": sid, "VpcId": s["vpc"], "OwnerId": ACCOUNT,
            "MapPublicIpOnLaunch": s["vpc"] == DEFAULT_VPC,
            "SubnetArn": f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/{sid}"}


def ec2_describe_vpcs(world, st, args, io, g):
    world.flags["_noop"] = True
    st["verified_net"] = st.get("verified_net") or len(st["vpcs"]) > 1
    _audit(st, "vpcs")
    _emit(io, g, {"Vpcs": [_vpc_doc(v, d) for v, d in st["vpcs"].items()]})


def ec2_describe_sgs(world, st, args, io, g):
    world.flags["_noop"] = True
    _emit(io, g, {"SecurityGroups": [{"GroupId": DEFAULT_SG, "GroupName": "default",
                                      "VpcId": DEFAULT_VPC,
                                      "Description": "default VPC security group"}]})


def ec2_describe_subnets(world, st, args, io, g):
    world.flags["_noop"] = True
    _emit(io, g, {"Subnets": [_subnet_doc(s, d) for s, d in st["subnets"].items()]})


def ec2_delete_subnet(world, st, args, io, g):
    r = _req(world, io, args, "--subnet-id")
    if not r or not _well_formed(world, io, "DeleteSubnet", r[0], "subnet"):
        return
    if r[0] not in st["subnets"]:
        return _fail(world, io, "InvalidSubnetID.NotFound", "DeleteSubnet",
                     f"The subnet ID '{r[0]}' does not exist")
    if any(i["subnet"] == r[0] and i["state"] != "terminated" for i in st["instances"].values()):
        return _fail(world, io, "DependencyViolation", "DeleteSubnet",
                     f"The subnet '{r[0]}' has dependencies and cannot be deleted.",
                     "an instance still lives in it — terminate it first")
    del st["subnets"][r[0]]


def ec2_delete_vpc(world, st, args, io, g):
    r = _req(world, io, args, "--vpc-id")
    if not r or not _well_formed(world, io, "DeleteVpc", r[0], "vpc"):
        return
    if r[0] not in st["vpcs"]:
        return _fail(world, io, "InvalidVpcID.NotFound", "DeleteVpc",
                     f"The vpc ID '{r[0]}' does not exist")
    if any(s["vpc"] == r[0] for s in st["subnets"].values()):
        return _fail(world, io, "DependencyViolation", "DeleteVpc",
                     f"The vpc '{r[0]}' has dependencies and cannot be deleted.",
                     "build order reversed: the subnet goes first, then the VPC that held it")
    del st["vpcs"][r[0]]


# ----------------------------------------------------------------- lambda --
def _fn_arn(name):
    return f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{name}"


def _fn_doc(name, f):
    return {"FunctionName": name, "FunctionArn": _fn_arn(name), "Runtime": f["runtime"],
            "Role": f["role"], "Handler": f["handler"], "CodeSize": f["size"], "Description": "",
            "Timeout": 3, "MemorySize": 128, "LastModified": f["created"],
            "CodeSha256": f["sha"], "Version": "$LATEST", "State": "Active",
            "PackageType": "Zip", "Architectures": ["x86_64"]}


def lambda_create_function(world, st, args, io, g):
    r = _req(world, io, args, "--function-name", "--runtime", "--role", "--handler", "--zip-file")
    if not r:
        return
    name, runtime, role, handler, zipf = r
    op = "CreateFunction"
    if not zipf.startswith(("fileb://", "file://")):
        return _fail(world, io, "ParamValidation", op, "--zip-file takes fileb://<path>",
                     "zip bytes are read with fileb:// (b = binary)")
    path = zipf.split("://", 1)[1]
    if _paramfile(world, io, zipf, "--zip-file") is None:
        return
    if not re.fullmatch(r"arn:(aws[a-zA-Z-]*)?:iam::\d{12}:role/?[a-zA-Z_0-9+=,.@\-_/]+", role):
        return _fail(world, io, "ValidationException", op,
                     f"1 validation error detected: Value '{role}' at 'role' failed to satisfy "
                     "constraint: Member must satisfy regular expression pattern: "
                     "arn:(aws[a-zA-Z-]*)?:iam::\\d{12}:role/?[a-zA-Z_0-9+=,.@\\-_/]+",
                     f"replace <account-id> with the real one: {ARN}:role/<role-name> "
                     "(`aws sts get-caller-identity` prints it)")
    if runtime not in RUNTIMES:
        return _fail(world, io, "InvalidParameterValueException", op,
                     f"Value {runtime} at 'runtime' failed to satisfy constraint: Member must "
                     f"satisfy enum value set: [{', '.join(RUNTIMES[:4])}, …]")
    if path not in st["zips"]:
        return _fail(world, io, "InvalidParameterValueException", op,
                     "Could not unzip uploaded file. Please check your file, then try to upload "
                     "again.", "--zip-file wants a ZIP archive, not the .py itself — "
                     "`zip function.zip lambda_function.py`")
    role_name = role.rsplit("/", 1)[-1]
    if (role_name not in st["roles"] or f"{ARN}:role/{role_name}" != role
            or "lambda.amazonaws.com" not in st["roles"][role_name]["services"]):
        return _fail(world, io, "InvalidParameterValueException", op,
                     "The role defined for the function cannot be assumed by Lambda.",
                     "the role must exist AND its trust policy must name lambda.amazonaws.com")
    if name in st["functions"]:
        return _fail(world, io, "ResourceConflictException", op, f"Function already exist: {name}",
                     "function names are unique per region — delete-function it, or pick another")
    sha = _h(name, path)
    st["functions"][name] = {"runtime": runtime, "role": role, "handler": handler,
                             "zip": path, "size": 300 + len(world.files.get(path, "")),
                             "created": _stamp(), "sha": sha[:32]}
    _record(st, "function")
    _say(io, _json(_fn_doc(name, st["functions"][name])))


def _run_handler(st, f):
    """Not Python — it reads the zipped handler's `return {...}`, and fails the
    two ways a real handler string fails."""
    module, _, func = f["handler"].rpartition(".")
    source = st["zips"][f["zip"]].get(f"{module}.py")
    if source is None:
        return False, {"errorMessage": f"Unable to import module '{module}': No module named "
                       f"'{module}'", "errorType": "Runtime.ImportModuleError", "requestId": "",
                       "stackTrace": []}
    if not re.search(rf"^def {re.escape(func)}\(", source, re.M):
        return False, {"errorMessage": f"Handler '{func}' missing on module '{module}'",
                       "errorType": "Runtime.HandlerNotFound", "requestId": "", "stackTrace": []}
    code = re.search(r"['\"]statusCode['\"]\s*:\s*(\d+)", source)
    body = re.search(r"['\"]body['\"]\s*:\s*(['\"])(.*?)\1", source)
    if code:
        out = {"statusCode": int(code.group(1))}
        if body:
            out["body"] = body.group(2)
        return True, out
    text = re.search(r"return\s+(['\"])(.*?)\1", source)
    return True, (text.group(2) if text else None)


def _lambda_logs(st, name, request_id):
    group = f"/aws/lambda/{name}"
    if group not in st["logs"]:
        _record(st, "logs")
    grp = st["logs"].setdefault(group, {"created": int(time.time() * 1000), "streams": {}})
    stream = grp["streams"].setdefault(f"{datetime.now(timezone.utc):%Y/%m/%d}/[$LATEST]{_h(name)[:32]}", [])
    now = int(time.time() * 1000)
    for msg in (f"START RequestId: {request_id} Version: $LATEST\n",
                f"END RequestId: {request_id}\n",
                f"REPORT RequestId: {request_id}\tDuration: 1.52 ms\tBilled Duration: 2 ms\t"
                "Memory Size: 128 MB\tMax Memory Used: 31 MB\n"):
        stream.append({"timestamp": now, "message": msg, "ingestionTime": now})


def lambda_invoke(world, st, args, io, g):
    r = _req(world, io, args, "--function-name")
    if not r:
        return
    pos = _positional(args, ("--function-name", "--payload", "--cli-binary-format",
                             "--invocation-type", "--log-type", "--qualifier"))
    if not pos:
        return _usage(world, io, ["outfile"])
    f = st["functions"].get(r[0])
    if f is None:
        return _fail(world, io, "ResourceNotFoundException", "Invoke",
                     f"Function not found: {_fn_arn(r[0])}",
                     "`aws lambda list-functions` shows what exists in this region")
    ok, result = _run_handler(st, f)
    d = _h(r[0], len(st["made"]))
    request_id = f"{d[:8]}-{d[8:12]}-4{d[12:15]}-{d[15:19]}-{d[19:31]}"
    if not ok:
        result["requestId"] = request_id
    world.files[pos[0]] = json.dumps(result)
    st["invoke_ok"] = ok
    status = {"StatusCode": 200} if ok else {"StatusCode": 200, "FunctionError": "Unhandled"}
    status["ExecutedVersion"] = "$LATEST"
    if LAMBDA_LOGS in st["roles"].get(f["role"].rsplit("/", 1)[-1], {}).get("policies", []):
        _lambda_logs(st, r[0], request_id)
    _say(io, _json(status))
    io.print(c(f"(the function's answer went to {pos[0]} — `cat {pos[0]}`. StatusCode 200 only "
               "means the INVOKE worked; a crash inside is FunctionError)", "dim"))


def lambda_list_functions(world, st, args, io, g):
    world.flags["_noop"] = True
    _audit(st, "lambda")
    _emit(io, g, {"Functions": [_fn_doc(n, f) for n, f in st["functions"].items()]})


def lambda_delete_function(world, st, args, io, g):
    r = _req(world, io, args, "--function-name")
    if not r:
        return
    if r[0] not in st["functions"]:
        return _fail(world, io, "ResourceNotFoundException", "DeleteFunction",
                     f"Function not found: {_fn_arn(r[0])}")
    del st["functions"][r[0]]
    if f"/aws/lambda/{r[0]}" in st["logs"]:
        io.print(c("(the function is gone — its log group is NOT: Lambda's logs outlive it and "
                   "keep billing for storage)", "dim"))


# ------------------------------------------------------------- cloudwatch --
def _log_target(world, st, io, args, op, need_stream=True):
    r = _req(world, io, args, "--log-group-name", *(["--log-stream-name"] if need_stream else []))
    if not r:
        return None
    grp = st["logs"].get(r[0])
    if grp is None:
        _fail(world, io, "ResourceNotFoundException", op, "The specified log group does not exist.",
              "create-log-group first — a stream lives inside a group")
        return None
    if need_stream and r[1] not in grp["streams"]:
        _fail(world, io, "ResourceNotFoundException", op, "The specified log stream does not exist.",
              "create-log-stream first")
        return None
    return r


def logs_create_log_group(world, st, args, io, g):
    r = _req(world, io, args, "--log-group-name")
    if not r:
        return
    if r[0] in st["logs"]:
        return _fail(world, io, "ResourceAlreadyExistsException", "CreateLogGroup",
                     "The specified log group already exists")
    st["logs"][r[0]] = {"created": int(time.time() * 1000), "streams": {}}
    _record(st, "logs")
    io.print(c("(no retention set = the logs are kept FOREVER and billed forever. "
               "`put-retention-policy` is the habit that stops it)", "dim"))


def logs_create_log_stream(world, st, args, io, g):
    r = _log_target(world, st, io, args, "CreateLogStream", need_stream=False)
    name = _flag(args, "--log-stream-name")
    if not r:
        return
    if name is None:
        return _usage(world, io, ["--log-stream-name"])
    if name in st["logs"][r[0]]["streams"]:
        return _fail(world, io, "ResourceAlreadyExistsException", "CreateLogStream",
                     "The specified log stream already exists")
    st["logs"][r[0]]["streams"][name] = []


def _log_events(raw):
    """--log-events shorthand (timestamp=…,message=…) or JSON, both list-of-events."""
    m = re.fullmatch(r"timestamp=(\d+),message=(.*)", raw, re.S)
    if m:
        return [{"timestamp": int(m.group(1)), "message": m.group(2)}]
    events = json.loads(raw)
    return [{"timestamp": int(e["timestamp"]), "message": e["message"]} for e in events]


def logs_put_log_events(world, st, args, io, g):
    r = _log_target(world, st, io, args, "PutLogEvents")
    raw = _flag(args, "--log-events")
    if not r:
        return
    if raw is None:
        return _usage(world, io, ["--log-events"])
    try:
        events = _log_events(raw)
    except (ValueError, KeyError, TypeError):
        world.flags["_noop"] = True
        io.print("Parameter validation failed:\nMissing required parameter in logEvents[0]: "
                 '"timestamp"')
        return io.print(c("(shorthand is timestamp=<epoch-millis>,message=<text>)", "dim"))
    now = int(time.time() * 1000)
    reply = {"nextSequenceToken": str(int(_h(r[1], now)[:15], 16)).ljust(56, "0")}
    kept = 0
    for e in events:
        if e["timestamp"] < now - 14 * 86400 * 1000:
            reply["rejectedLogEventsInfo"] = {"tooOldLogEventEndIndex": events.index(e) + 1}
        else:
            st["logs"][r[0]]["streams"][r[1]].append({**e, "ingestionTime": now})
            kept += 1
    st["put_ok"] = st.get("put_ok") or bool(kept)
    _say(io, _json(reply))
    if kept < len(events):
        io.print(c("(rejected: that timestamp is from 1970 — CloudWatch wants epoch MILLISECONDS "
                   "and `date +%s` gives SECONDS. The lab's `date +%s%3N` is the fix; macOS date "
                   "has no %N, so there you add 000)", "yellow"))


def logs_get_log_events(world, st, args, io, g):
    world.flags["_noop"] = True
    r = _log_target(world, st, io, args, "GetLogEvents")
    if not r:
        return
    events = st["logs"][r[0]]["streams"][r[1]]
    st["got_events"] = st.get("got_events") or bool(events)
    _emit(io, g, {"events": events, "nextForwardToken": "f/" + _h(r[1], len(events))[:56],
                  "nextBackwardToken": "b/" + _h(r[1], "back")[:56]})


def logs_describe_log_groups(world, st, args, io, g):
    world.flags["_noop"] = True
    _audit(st, "logs")
    _emit(io, g, {"logGroups": [
        {"logGroupName": n, "creationTime": d["created"], "metricFilterCount": 0,
         "arn": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{n}:*", "storedBytes": 0}
        for n, d in st["logs"].items()]})


def logs_delete_log_group(world, st, args, io, g):
    r = _req(world, io, args, "--log-group-name")
    if not r:
        return
    if r[0] not in st["logs"]:
        return _fail(world, io, "ResourceNotFoundException", "DeleteLogGroup",
                     "The specified log group does not exist.",
                     "group names are exact — the Lambda one starts with /aws/lambda/")
    del st["logs"][r[0]]


# ---------------------------------------------------------------- the cli --
OPS = {
    ("iam", "create-user"): iam_create_user,
    ("iam", "attach-user-policy"): _attach("user"),
    ("iam", "detach-user-policy"): _detach("user"),
    ("iam", "list-attached-user-policies"): _list_attached("user"),
    ("iam", "list-users"): iam_list_users,
    ("iam", "delete-user"): _delete("user"),
    ("iam", "create-role"): iam_create_role,
    ("iam", "attach-role-policy"): _attach("role"),
    ("iam", "detach-role-policy"): _detach("role"),
    ("iam", "list-attached-role-policies"): _list_attached("role"),
    ("iam", "list-roles"): iam_list_roles,
    ("iam", "delete-role"): _delete("role"),
    ("s3", "mb"): s3_mb, ("s3", "cp"): s3_cp, ("s3", "ls"): s3_ls,
    ("s3", "rm"): s3_rm, ("s3", "rb"): s3_rb,
    ("s3api", "put-object-acl"): s3api_put_object_acl,
    ("s3api", "get-public-access-block"): s3api_get_public_access_block,
    ("ec2", "run-instances"): ec2_run_instances,
    ("ec2", "describe-instances"): ec2_describe_instances,
    ("ec2", "stop-instances"): _transition("stop", "stopping", ("stopped",), ("terminated",)),
    ("ec2", "start-instances"): _transition("start", "pending", ("running",), ("terminated",)),
    ("ec2", "terminate-instances"): _transition(
        "terminate", "shutting-down", ("terminated", "shutting-down"), ()),
    ("ec2", "create-vpc"): ec2_create_vpc, ("ec2", "create-subnet"): ec2_create_subnet,
    ("ec2", "describe-vpcs"): ec2_describe_vpcs, ("ec2", "describe-subnets"): ec2_describe_subnets,
    ("ec2", "describe-security-groups"): ec2_describe_sgs,
    ("ec2", "delete-subnet"): ec2_delete_subnet, ("ec2", "delete-vpc"): ec2_delete_vpc,
    ("lambda", "create-function"): lambda_create_function, ("lambda", "invoke"): lambda_invoke,
    ("lambda", "list-functions"): lambda_list_functions,
    ("lambda", "delete-function"): lambda_delete_function,
    ("logs", "create-log-group"): logs_create_log_group,
    ("logs", "create-log-stream"): logs_create_log_stream,
    ("logs", "put-log-events"): logs_put_log_events, ("logs", "get-log-events"): logs_get_log_events,
    ("logs", "describe-log-groups"): logs_describe_log_groups,
    ("logs", "delete-log-group"): logs_delete_log_group,
}
SERVICES = ("configure", "sts", "iam", "s3", "s3api", "ec2", "lambda", "logs")


def _configure(world, st, args, io):
    if args[:1] == ["list"]:
        world.flags["_noop"] = True
        key = secret = "<not set>"
        if st.get("key"):
            key, secret = "*" * 16 + st["key"][-4:], "*" * 16 + "EKEY"
        io.print("      Name                    Value             Type    Location")
        io.print("      ----                    -----             ----    --------")
        io.print("   profile                <not set>             None    None")
        io.print(f"access_key     {key:>20} shared-credentials-file    ")
        io.print(f"secret_key     {secret:>20} shared-credentials-file    ")
        io.print(f"    region     {st['region'] or '<not set>':>20}      config-file    ~/.aws/config")
        return
    key = io.input("AWS Access Key ID [None]: ").strip()
    secret = io.input("AWS Secret Access Key [None]: ").strip()
    region = io.input("Default region name [None]: ").strip()
    io.input("Default output format [None]: ")
    if _looks_real(key) or _looks_real(secret):
        world.flags["_noop"] = True
        io.print(c("⚠ that key looks REAL. This game refused it and stored nothing. Never type or "
                   "paste a real access key into a tutorial, a chat or a repo — if it was real, "
                   "deactivate it in IAM now. Use the docs' example keys here "
                   "(AKIAIOSFODNN7EXAMPLE).", "yellow"))
        return
    if region and not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region):
        world.flags["_noop"] = True
        io.print(c(f"(`{region}` is not a region name — they look like us-east-1 or eu-west-1; "
                   "nothing was saved)", "dim"))
        return
    if key and secret:
        st.update(configured=True, key=key)
    if region:
        st["region"] = region
    io.print(c("(saved to ~/.aws/credentials and ~/.aws/config. Those files ARE your account's "
               "keys — never commit them, never paste them. Long-lived keys on a laptop are what "
               "the best-practice slide warns about: roles and short-lived tokens beat them)",
               "dim"))


def _unknown(world, io, svc, op):
    world.flags["_noop"] = True
    ops = sorted(o for s, o in OPS if s == svc)
    if svc == "sts":
        ops = ["get-caller-identity"]
    if svc not in SERVICES:
        io.print("usage: aws [options] <command> <subcommand> [<subcommand> ...] [parameters]")
        io.print("aws: error: argument command: Invalid choice, valid choices are:\n\n  "
                 + "\n  ".join(SERVICES))
        if svc == "version":
            io.print(c("(the flag is `aws --version` — real aws has no `version` command)", "dim"))
    else:
        io.print("usage: aws [options] <command> <subcommand> [<subcommand> ...] [parameters]")
        io.print(f"aws: error: argument operation: Invalid choice, valid choices are:\n\n  "
                 + "\n  ".join(ops))
    io.print(c("(real AWS has ~300 services and thousands of operations; this lab simulates "
               "the ones class 10 uses — the list above is what answers)", "dim"))


def _run(world, args, io):
    st = _st(world)
    args, g = _globals(args)
    if args[:1] == ["--version"]:
        world.flags["_noop"] = True
        st["version"] = True
        io.print(TOOL_VERSION_LINES["aws"])
        return io.print(c("(it answered → the CLI is installed. `aws configure` is the next check: "
                          "credentials are a separate question from installation)", "dim"))
    if not args or args[0] == "help":
        world.flags["_noop"] = True
        io.print("usage: aws [options] <command> <subcommand> [<subcommand> ...] [parameters]")
        return io.print(c("(commands here: " + " · ".join(SERVICES) + ". e.g. `aws s3 ls`, "
                          "`aws ec2 describe-instances`)", "dim"))
    svc, op = args[0], (args[1] if len(args) > 1 else None)
    if svc == "configure":
        return _configure(world, st, args[1:], io)
    if not st["configured"]:
        world.flags["_noop"] = True
        io.print("Unable to locate credentials. You can configure credentials by running "
                 '"aws configure".')
        return io.print(c("(the CLI signs every request with your access keys — no keys, no "
                          "call. `aws configure` stores them)", "dim"))
    if not st["region"] and svc in ("ec2", "lambda", "logs"):
        world.flags["_noop"] = True
        io.print("You must specify a region. You can also configure your region by running "
                 '"aws configure".')
        return
    _settle(st)
    if (svc, op) == ("sts", "get-caller-identity"):
        world.flags["_noop"] = True
        st["whoami"] = True
        _say(io, _IDENTITY)
        return io.print(c("(who am I, which account — the sanity check before you build anything "
                          "that bills)", "dim"))
    fn = OPS.get((svc, op))
    if fn is None:
        return _unknown(world, io, svc, op)
    fn(world, st, args[2:], io, g)


_DATE_MS = re.compile(r"\$\(date\s+\+%s(%3N)?\)|`date\s+\+%s(%3N)?`")


def _aws(world, m, io):
    line = _DATE_MS.sub(lambda d: str(int(time.time() * (1000 if (d.group(1) or d.group(2)) else 1))),
                        m.group(0))
    line = re.sub(r"\$\(\(\s*(\d+)\s*\*\s*1000\s*\)\)", lambda d: str(int(d.group(1)) * 1000), line)
    try:
        args = shlex.split(line)[1:]
    except ValueError:
        args = line.split()[1:]
    op = next((a for a in args if a in ("|", ">", ">>")), None)
    if op is None:
        return _run(world, args, io)
    left = args[:args.index(op)]
    cap = _Split(io)
    if op == "|":
        def produce(_left):
            _run(world, left, cap)
            return "\n".join(cap.lines)
        return _host_pipe(world, args, io, produce)
    target = args[args.index(op) + 1:][:1]
    if not target:
        world.flags["_noop"] = True
        return io.print("bash: syntax error near unexpected token `newline'")
    _run(world, left, cap)
    text = "\n".join(cap.lines)
    old = world.files.get(target[0], "")
    world.files[target[0]] = (old.rstrip("\n") + "\n" + text) if op == ">>" and old else text
    world.flags.pop("_noop", None)  # a file was written: state changed, so it counts as a move


def _zip(world, m, io):
    st = _st(world)
    try:
        args = shlex.split(m.group(0))[1:]
    except ValueError:
        args = m.group(0).split()[1:]
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) < 2:
        world.flags["_noop"] = True
        return io.print("zip error: Nothing to do! (" + (pos[0] if pos else "zip") + ")")
    out = pos[0] if "." in pos[0] else pos[0] + ".zip"
    srcs = [p for p in pos[1:] if p in world.files]
    for p in pos[1:]:
        if p not in world.files:
            io.print(f"\tzip warning: name not matched: {p}")
    if not srcs:
        world.flags["_noop"] = True
        return io.print(f"\nzip error: Nothing to do! ({out})")
    for p in srcs:
        io.print(f"  adding: {p} (deflated 31%)")
    world.files[out] = "PK\x03\x04 (a zip archive — binary; the lab keeps the file list inside)"
    st["zips"][out] = {p: world.files[p] for p in srcs}


HANDLERS = [
    (r"aws(\s+.*)?", _aws),
    (r"zip(\s+.*)?", _zip),
]


# --------------------------------------------------------- objective checks --
def _s(w):
    return _st(w)


def _roles_with(w, arn):
    return any(arn in r["policies"] for r in _s(w)["roles"].values())


def _made(w, kind):
    return kind in _s(w)["made"]


I1 = _rid("i", 1)
V1 = _rid("vpc", 1)

BASE_HELP = [
    "   aws: configure · sts · iam · s3 · s3api · ec2 · lambda · logs   (--query a.b[] · --output text)",
    "   shell: ls · cat · echo > file · zip · | grep",
]

MISSIONS = [
    {
        "id": "aws-01",
        "topic": "aws",
        "title": "Cloud Counter ☁️ — identity, buckets and your first server",
        "vault_note": "AWS Cloud",
        "brief": ("Class 10's Free Tier lab, from the terminal. A cloud account is rented\n"
                  "infrastructure behind one API — so first prove the CLI is there, give it\n"
                  "(fake!) credentials, find out who you are, then touch three services:\n"
                  "IAM (a user), S3 (a bucket and a file) and EC2 (a t2.micro you launch,\n"
                  "stop and terminate). Everything you create is billable until you remove\n"
                  "it — the lab's console steps (MFA, the web server over Instance Connect)\n"
                  "can't be simulated; the AWS web console is where you do those for real."),
        "world": {"flags": {}},
        "help_lines": BASE_HELP,
        "handlers": HANDLERS,
        "objectives": [
            {"desc": "Check the AWS CLI is installed (the check-first reflex)", "xp": 5,
             "hint": "aws --version",
             "check": lambda w: _s(w).get("version")},
            {"desc": "Give the CLI credentials: aws configure (docs EXAMPLE keys + a region)",
             "xp": 10,
             "hint": "aws configure — key AKIAIOSFODNN7EXAMPLE, secret wJalrXUtnFEMI/K7MDENG/"
                     "bPxRfiCYEXAMPLEKEY, region us-east-1, format json. Never a real key.",
             "check": lambda w: _s(w)["configured"] and _s(w)["region"]},
            {"desc": "Ask AWS who you are", "xp": 10,
             "hint": "aws sts get-caller-identity",
             "check": lambda w: _s(w).get("whoami")},
            {"desc": "Create IAM user cli-test-user and attach AdministratorAccess", "xp": 15,
             "hint": "aws iam create-user --user-name cli-test-user, then aws iam "
                     "attach-user-policy --user-name cli-test-user --policy-arn "
                     "arn:aws:iam::aws:policy/AdministratorAccess",
             "check": lambda w: any(ADMIN in u["policies"] for u in _s(w)["users"].values())},
            {"desc": "List the users and find yours", "xp": 5,
             "hint": "aws iam list-users",
             "check": lambda w: _s(w).get("listed_users") and bool(_s(w)["users"])},
            {"desc": "Make an S3 bucket (names are global — put YOUR name in it)", "xp": 10,
             "hint": "aws s3 mb s3://aws-cli-lab-<yourname>. Pasting the lab's literal "
                     "'yourname' fails — everyone did.",
             "check": lambda w: bool(_s(w)["buckets"])},
            {"desc": "Create hello.txt and upload it to the bucket", "xp": 10,
             "hint": "echo \"Hello AWS CLI\" > hello.txt, then aws s3 cp hello.txt "
                     "s3://<your-bucket>/",
             "check": lambda w: any(b["keys"] for b in _s(w)["buckets"].values())},
            {"desc": "List the bucket to see the object is really there", "xp": 5,
             "hint": "aws s3 ls s3://<your-bucket>/",
             "check": lambda w: _s(w).get("listed_bucket")},
            {"desc": "Try to make hello.txt public — and read AWS's refusal", "xp": 15,
             "hint": "aws s3api put-object-acl --bucket <your-bucket> --key hello.txt --acl "
                     "public-read (it is SUPPOSED to fail; read why)",
             "check": lambda w: _s(w).get("acl_refused")},
            {"desc": "Launch a free-tier t2.micro", "xp": 20,
             "hint": "aws ec2 run-instances --image-id ami-0c02fb55956c7d316 --count 1 "
                     "--instance-type t2.micro --key-name MyKeyPair (leave --subnet-id and "
                     "--security-group-ids out: the default VPC supplies them)",
             "check": lambda w: any(i["type"] in FREE_TYPES for i in _s(w)["instances"].values())},
            {"desc": "Describe it until it says running", "xp": 10,
             "hint": "aws ec2 describe-instances — right after launch it was pending; ask again",
             "check": lambda w: _s(w).get("saw_running")},
            {"desc": "Stop the instance and confirm it reached 'stopped'", "xp": 10,
             "hint": f"aws ec2 stop-instances --instance-ids {I1}, then describe-instances again",
             "check": lambda w: any(i["stopped_once"] for i in _s(w)["instances"].values())},
            {"desc": "Terminate it — stopped still bills for the disk", "xp": 10,
             "hint": f"aws ec2 terminate-instances --instance-ids {I1}, then describe-instances "
                     "to see 'terminated'",
             "check": lambda w: bool(_s(w)["instances"]) and all(
                 i["state"] == "terminated" for i in _s(w)["instances"].values())},
            {"desc": "Remove the IAM user: detach the policy FIRST, then delete", "xp": 15,
             "hint": "aws iam detach-user-policy --user-name cli-test-user --policy-arn "
                     "arn:aws:iam::aws:policy/AdministratorAccess, then aws iam delete-user "
                     "--user-name cli-test-user",
             "check": lambda w: _made(w, "user") and not _s(w)["users"]},
        ],
        "teach": [
            "`--version` is the check-first reflex: it proves the binary is on PATH, and says "
            "nothing about credentials — those are a separate question.",
            "The CLI signs every request with an access key pair stored in ~/.aws. Treat them "
            "like a password: never paste a real one into a chat, a repo or a tutorial. Long-lived "
            "keys are the thing the best-practice slide warns about; roles beat them.",
            "get-caller-identity is the safest call in AWS (it needs no permission) and the one to "
            "run before anything that bills: wrong account is the most expensive typo.",
            "A new IAM user can do nothing until a policy is attached. The lab attaches "
            "AdministratorAccess as a shortcut because it touches seven services — in real work "
            "you grant the single policy the job needs (least privilege).",
            "list-users is how you verify a change landed: create, then look, rather than trusting "
            "the silence of a command that printed nothing.",
            "S3 bucket names are global across every AWS customer, so the lab's `…-yourname` is "
            "already taken — a bucket name is a public identifier, not a folder name.",
            "S3 stores objects, not files in folders: the key `hello.txt` is the whole name, and "
            "`s3 cp` is an HTTPS API upload, not a copy to a disk.",
            "Listing after writing is the habit — it is the only proof a cloud call did what you "
            "meant, because the CLI answers 'ok' to a request, not to your intent.",
            "Since 2023 new buckets block public ACLs and ACLs are off (BucketOwnerEnforced). "
            "That refusal is a safety default: leaked public buckets are the classic cloud breach. "
            "Share via presigned URL or a deliberate bucket policy instead.",
            "t2.micro (and t3.micro) is the free-tier size: 750 hours a month. Any other size is "
            "billed from the first second — the type is the cost, so read it before you press Enter.",
            "Cloud calls are eventually consistent: run-instances answers `pending` before the "
            "server exists. Describe again, don't assume — scripts poll for `running`.",
            "Stopped instances stop the compute meter but keep the EBS disk — and its bill. A "
            "stopped server also loses its public IP. Only terminate ends the charges.",
            "Terminate is the cleanup verb: 'I will not use this again'. State goes shutting-down "
            "then terminated, and the instance stays visible for about an hour — terminated is free.",
            "IAM refuses to delete a user that still holds a policy (DeleteConflict). Teardown runs "
            "in reverse build order: detach, then delete — the same rule as emptying a bucket before removing it.",
        ],
        "solution": [
            "aws --version",
            "aws configure",
            "AKIAIOSFODNN7EXAMPLE",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "us-east-1",
            "json",
            "aws sts get-caller-identity",
            "aws iam create-user --user-name cli-test-user",
            "aws iam attach-user-policy --user-name cli-test-user "
            "--policy-arn arn:aws:iam::aws:policy/AdministratorAccess",
            "aws iam list-users",
            "aws s3 mb s3://aws-cli-lab-quester",
            'echo "Hello AWS CLI" > hello.txt',
            "aws s3 cp hello.txt s3://aws-cli-lab-quester/",
            "aws s3 ls s3://aws-cli-lab-quester/",
            "aws s3api put-object-acl --bucket aws-cli-lab-quester --key hello.txt --acl public-read",
            "aws ec2 run-instances --image-id ami-0c02fb55956c7d316 --count 1 "
            "--instance-type t2.micro --key-name MyKeyPair",
            "aws ec2 describe-instances",
            f"aws ec2 stop-instances --instance-ids {I1}",
            "aws ec2 describe-instances --query 'Reservations[].Instances[].State.Name'",
            f"aws ec2 terminate-instances --instance-ids {I1}",
            "aws ec2 describe-instances --query 'Reservations[].Instances[].State.Name'",
            "aws iam detach-user-policy --user-name cli-test-user "
            "--policy-arn arn:aws:iam::aws:policy/AdministratorAccess",
            "aws iam delete-user --user-name cli-test-user",
        ],
    },
    {
        "id": "aws-02",
        "topic": "aws",
        "title": "Cloud Cleanup 🧹 — network, serverless, logs and a zero bill",
        "vault_note": "AWS Cloud",
        "brief": ("The second half of the lab, and its graded part. Build a private network\n"
                  "(VPC + subnet), run code with no server (a Lambda function behind an IAM\n"
                  "role), and watch it log to CloudWatch. Then the part that decides your\n"
                  "bill: the account you inherited already carries a bucket with a file in it\n"
                  "and an instance somebody only stopped. Remove EVERYTHING — in the order\n"
                  "AWS forces on you — and prove the account is empty. (trust-policy.json and\n"
                  "lambda_function.py are already here: cat them.)"),
        "world": {"files": {"trust-policy.json": TRUST_POLICY, "lambda_function.py": LAMBDA_PY},
                  "flags": {"aws_seed": "leftovers"}},
        "help_lines": BASE_HELP,
        "handlers": HANDLERS,
        "objectives": [
            {"desc": "Create the lab VPC 10.0.0.0/16", "xp": 15,
             "hint": "aws ec2 describe-vpcs first (see the default one), then aws ec2 create-vpc "
                     "--cidr-block 10.0.0.0/16",
             "check": lambda w: any(v["cidr"] == "10.0.0.0/16" and not v.get("default")
                                    for v in _s(w)["vpcs"].values())},
            {"desc": "Carve a subnet 10.0.1.0/24 inside it", "xp": 15,
             "hint": f"aws ec2 create-subnet --vpc-id {V1} --cidr-block 10.0.1.0/24 "
                     "(copy the VpcId create-vpc printed)",
             "check": lambda w: any(s["cidr"] == "10.0.1.0/24" and s["vpc"] != DEFAULT_VPC
                                    for s in _s(w)["subnets"].values())},
            {"desc": "Verify with describe-vpcs: the default VPC and yours", "xp": 5,
             "hint": "aws ec2 describe-vpcs",
             "check": lambda w: _s(w).get("verified_net")},
            {"desc": "Create the Lambda role from the trust policy", "xp": 15,
             "hint": "cat trust-policy.json, then aws iam create-role --role-name lambda-cli-role "
                     "--assume-role-policy-document file://trust-policy.json",
             "check": lambda w: any("lambda.amazonaws.com" in r["services"]
                                    for r in _s(w)["roles"].values())},
            {"desc": "Give the role permission to write logs (the right ARN!)", "xp": 15,
             "hint": "aws iam attach-role-policy --role-name lambda-cli-role --policy-arn "
                     "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole — the "
                     "service-role/ part is not optional",
             "check": lambda w: _roles_with(w, LAMBDA_LOGS)},
            {"desc": "Zip the handler and create the function", "xp": 20,
             "hint": "zip function.zip lambda_function.py, then aws lambda create-function "
                     "--function-name hello-cli-lambda --runtime python3.11 --role "
                     f"{ARN}:role/lambda-cli-role --handler lambda_function.lambda_handler "
                     "--zip-file fileb://function.zip",
             "check": lambda w: bool(_s(w)["functions"])},
            {"desc": "Invoke it and read its answer in output.txt", "xp": 15,
             "hint": "aws lambda invoke --function-name hello-cli-lambda output.txt, then "
                     "cat output.txt",
             "check": lambda w: _s(w).get("invoke_ok")},
            {"desc": "Create CloudWatch log group lab-log-group and stream lab-stream", "xp": 10,
             "hint": "aws logs create-log-group --log-group-name lab-log-group, then aws logs "
                     "create-log-stream --log-group-name lab-log-group --log-stream-name lab-stream",
             "check": lambda w: any(not n.startswith("/aws/lambda/") and d["streams"]
                                    for n, d in _s(w)["logs"].items())},
            {"desc": "Push a log event (timestamp in MILLISECONDS)", "xp": 15,
             "hint": "aws logs put-log-events --log-group-name lab-log-group --log-stream-name "
                     "lab-stream --log-events timestamp=$(date +%s%3N),message=\"Hello CloudWatch CLI\"",
             "check": lambda w: _s(w).get("put_ok")},
            {"desc": "Read it back", "xp": 5,
             "hint": "aws logs get-log-events --log-group-name lab-log-group --log-stream-name "
                     "lab-stream",
             "check": lambda w: _s(w).get("got_events")},
            {"desc": "Empty the inherited bucket, THEN remove it", "xp": 15,
             "hint": "aws s3 ls to find it, aws s3 rm s3://<bucket> --recursive, aws s3 rb "
                     "s3://<bucket> (rb alone says BucketNotEmpty)",
             "check": lambda w: not _s(w)["buckets"]},
            {"desc": "Terminate the instance somebody only stopped", "xp": 10,
             "hint": f"aws ec2 describe-instances to find it, then aws ec2 terminate-instances "
                     f"--instance-ids {I1}",
             "check": lambda w: all(i["state"] in ("terminated", "shutting-down")
                                    for i in _s(w)["instances"].values())},
            {"desc": "Delete the Lambda function", "xp": 10,
             "hint": "aws lambda delete-function --function-name hello-cli-lambda",
             "check": lambda w: (_made(w, "function") and _s(w).get("invoke_ok")
                                 and not _s(w)["functions"])},
            {"desc": "Delete the subnet, THEN the VPC", "xp": 15,
             "hint": f"aws ec2 delete-subnet --subnet-id <id>, then aws ec2 delete-vpc --vpc-id "
                     f"{V1} (the other order says DependencyViolation)",
             "check": lambda w: (_made(w, "vpc") and _made(w, "subnet")
                                 and set(_s(w)["vpcs"]) == {DEFAULT_VPC}
                                 and set(_s(w)["subnets"]) == {DEFAULT_SUBNET})},
            {"desc": "Detach the role's policy, THEN delete the role", "xp": 15,
             "hint": "aws iam detach-role-policy --role-name lambda-cli-role --policy-arn "
                     "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole, then "
                     "aws iam delete-role --role-name lambda-cli-role",
             "check": lambda w: (_made(w, "role") and _made(w, "function")
                                 and not _s(w)["roles"])},
            {"desc": "Delete BOTH log groups (Lambda made one of its own)", "xp": 10,
             "hint": "aws logs describe-log-groups, then aws logs delete-log-group "
                     "--log-group-name lab-log-group and --log-group-name /aws/lambda/hello-cli-lambda",
             "check": lambda w: (_made(w, "logs") and _s(w).get("got_events")
                                 and not _s(w)["logs"])},
            {"desc": "Prove the account is empty (three different list calls)", "xp": 20,
             "hint": "once everything is gone: aws s3 ls · aws ec2 describe-instances · aws lambda "
                     "list-functions · aws ec2 describe-vpcs — nothing left (a TERMINATED instance "
                     "may still be listed for an hour; that is free)",
             "check": lambda w: (_clean(_s(w)) and len(_s(w)["audits"]) >= 3
                                 and {"vpc", "subnet", "role", "function", "logs"} <= set(_s(w)["made"])
                                 and all(_s(w).get(k) for k in
                                         ("verified_net", "invoke_ok", "put_ok", "got_events")))},
        ],
        "teach": [
            "A VPC is your own private network inside AWS; every account also ships a default one. "
            "10.0.0.0/16 is 65,536 private addresses — pick ranges that won't overlap what you'll "
            "later connect to.",
            "A subnet is a slice of the VPC pinned to one availability zone. It must sit inside "
            "its VPC's range and not overlap a sibling — AWS checks both.",
            "Describe is the verify step of every cloud change: the default VPC and yours side by "
            "side. AWS lets two VPCs share a CIDR, so a repeated create-vpc is a leak, not an error.",
            "A role has two halves: the TRUST policy (who may assume it — here the Lambda service) "
            "and its permission policies (what it may do). Confusing the two is the classic IAM "
            "mistake.",
            "Managed policy ARNs are exact strings: the Lambda logging policy lives under "
            "service-role/. No permission to write logs means a function that runs and says nothing.",
            "Lambda runs code with no server to manage: you ship a zip plus a handler name "
            "(file.function). Billing is per request and per millisecond — idle costs nothing.",
            "Invoke returns StatusCode 200 when the CALL worked; what the function returned is in "
            "the output file, and a crash inside shows up as FunctionError. Two separate layers.",
            "CloudWatch Logs is group → stream → events. Lambda also writes its own group "
            "(/aws/lambda/<name>) on its first invocation (given the logging policy) — which you will have to "
            "clean up too.",
            "Log timestamps are epoch MILLISECONDS. `date +%s` is seconds and lands in 1970 and is "
            "rejected; `%3N` gives milliseconds on GNU date (macOS: append 000).",
            "get-log-events is the read side: write, then read back — the same verify habit as "
            "listing a bucket.",
            "A bucket must be empty before it can be removed (BucketNotEmpty): rm --recursive, "
            "then rb. Teardown always runs in reverse build order.",
            "Stopped is not free: the disk still bills. An inherited stopped instance is exactly "
            "the leak a graded cleanup hides — terminate it.",
            "Deleting a function leaves its log group behind. Anything the platform creates on "
            "your behalf is yours to delete.",
            "A subnet comes out before its VPC (DependencyViolation otherwise) — dependencies are "
            "deleted children-first, the reverse of how you built them.",
            "A role with a policy attached refuses to die (DeleteConflict): detach, then delete. "
            "IAM identities are the last thing to go because everything else needed them.",
            "Log groups keep data forever and bill for storage unless you set a retention or "
            "delete them. Two groups here: yours and Lambda's.",
            "'Empty' is something you prove with list calls, not something you assume: s3 ls, "
            "describe-instances, list-functions, describe-vpcs all returning nothing. That is the "
            "graded check — and the habit that keeps a free-tier account free.",
        ],
        "solution": [
            "aws ec2 describe-vpcs",
            "aws ec2 create-vpc --cidr-block 10.0.0.0/16",
            f"aws ec2 create-subnet --vpc-id {V1} --cidr-block 10.0.1.0/24",
            "aws ec2 describe-vpcs",
            "cat trust-policy.json",
            "aws iam create-role --role-name lambda-cli-role "
            "--assume-role-policy-document file://trust-policy.json",
            "aws iam attach-role-policy --role-name lambda-cli-role "
            "--policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
            "cat lambda_function.py",
            "zip function.zip lambda_function.py",
            "aws lambda create-function --function-name hello-cli-lambda --runtime python3.11 "
            f"--role {ARN}:role/lambda-cli-role --handler lambda_function.lambda_handler "
            "--zip-file fileb://function.zip",
            "aws lambda invoke --function-name hello-cli-lambda output.txt",
            "cat output.txt",
            "aws logs create-log-group --log-group-name lab-log-group",
            "aws logs create-log-stream --log-group-name lab-log-group --log-stream-name lab-stream",
            "aws logs put-log-events --log-group-name lab-log-group --log-stream-name lab-stream "
            '--log-events timestamp=$(date +%s%3N),message="Hello CloudWatch CLI"',
            "aws logs get-log-events --log-group-name lab-log-group --log-stream-name lab-stream",
            "aws s3 ls",
            "aws s3 rm s3://aws-cli-lab-student --recursive",
            "aws s3 rb s3://aws-cli-lab-student",
            "aws ec2 describe-instances",
            f"aws ec2 terminate-instances --instance-ids {I1}",
            "aws lambda delete-function --function-name hello-cli-lambda",
            f"aws ec2 delete-subnet --subnet-id {_rid('subnet', 1)}",
            f"aws ec2 delete-vpc --vpc-id {V1}",
            "aws iam detach-role-policy --role-name lambda-cli-role "
            "--policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
            "aws iam delete-role --role-name lambda-cli-role",
            "aws logs describe-log-groups",
            "aws logs delete-log-group --log-group-name lab-log-group",
            "aws logs delete-log-group --log-group-name /aws/lambda/hello-cli-lambda",
            "aws s3 ls",
            "aws ec2 describe-instances",
            "aws lambda list-functions",
            "aws ec2 describe-vpcs",
        ],
    },
]
