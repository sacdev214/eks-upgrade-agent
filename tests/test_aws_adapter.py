"""AwsAdapter against a fake aws/kubectl, then (optionally) a syntax replay through a real AWS CLI.
Run: python tests/test_aws_adapter.py [path-to-real-aws]"""
import json, os, shutil, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agent.factory as F
from agent.adapters import AuthError, AwsAdapter, AwsError, NotFound, WriteBlocked
from agent.audit import Audit
from agent.engine import Engine, FileHistory

TMP = tempfile.mkdtemp(prefix="eks-agent-aws-test-")
FAKE = os.path.join(ROOT, "tests", "fakeaws")
os.environ["EKS_AGENT_AWS_BIN"] = os.path.join(FAKE, "aws")
os.environ["FAKE_STATE"] = os.path.join(TMP, "state.json")
os.environ["FAKE_LOG"] = os.path.join(TMP, "calls.log")
os.environ["PATH"] = FAKE + os.pathsep + os.environ["PATH"]
FAILS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(extra)) if (extra and not cond) else ""))
    if not cond:
        FAILS.append(name)


def fresh(cluster="demo", profile="dev"):
    if os.path.exists(os.environ["FAKE_STATE"]):
        os.remove(os.environ["FAKE_STATE"])
    return AwsAdapter(profile, "ap-south-1", cluster, poll_seconds=0, sleep=lambda s: None)


def state():
    return json.load(open(os.environ["FAKE_STATE"]))


# ------------------------------------------------------------ profiles and identity
check("profile names come from the CLI", AwsAdapter.profile_names() == ["dev", "prod"])
check("profiles carry a region", AwsAdapter.list_profiles() == [{"name": "dev", "region": "ap-south-1"}, {"name": "prod", "region": "ap-south-1"}])
os.environ["FAKE_PROFILES"] = ""
cfg = os.path.join(TMP, "config")
open(cfg, "w").write("[default]\nregion=us-east-1\n[profile dev one]\nregion=ap-south-1\n[profile prod]\n[sso-session x]\nsso_region=us-east-1\n")
os.environ["AWS_CONFIG_FILE"], os.environ["AWS_SHARED_CREDENTIALS_FILE"] = cfg, os.path.join(TMP, "nocreds")
check("falls back to parsing the config file (CLI v1 has no list-profiles)", AwsAdapter.profile_names() == ["default", "dev one", "prod"], AwsAdapter.profile_names())
del os.environ["FAKE_PROFILES"]
a = fresh()
check("profile_exists true/false", a.profile_exists() and not AwsAdapter("zzz", "ap-south-1", "demo").profile_exists())
i = a.identity()
check("identity kind role-session", i["kind"] == "role-session" and i["account"] == "111111111111")
os.environ["FAKE_ARN"] = "arn:aws:iam::111111111111:root"
check("root arn detected", a.identity()["kind"] == "root")
os.environ["FAKE_ARN"] = "arn:aws:iam::111111111111:user/alice"
check("user arn detected", a.identity()["kind"] == "user")
del os.environ["FAKE_ARN"]
os.environ["FAKE_MODE"] = "expired"
try:
    a.identity()
    check("expired token raises AuthError with the login hint", False)
except AuthError as e:
    check("expired token raises AuthError with the login hint", "aws sso login --profile dev" in str(e), e)
del os.environ["FAKE_MODE"]
try:
    AwsAdapter("dev", "ap-south-1", "x", aws_bin="/nonexistent/aws").identity()
    check("missing aws binary is explained", False)
except AwsError as e:
    check("missing aws binary is explained", "not found" in str(e).lower(), e)

# ------------------------------------------------------------ reads
c = a.find_cluster()
check("find_cluster reads version, status, support", c == {"exists": True, "name": "demo", "version": "1.31", "status": "ACTIVE", "support": "extended", "arn": c["arn"]}, c)
check("missing cluster returns exists False", not fresh("ghost").find_cluster()["exists"])
v = a.cluster_versions()
check("cluster versions: statuses and dates mapped", {x["version"]: (x["status"], x["end"]) for x in v}["1.32"] == ("standard", "2026-03-23") and {x["version"]: x["status"] for x in v}["1.31"] == "extended", v)
check("versions sorted and unsupported kept (engine filters)", [x["version"] for x in v] == ["1.29", "1.30", "1.31", "1.32", "1.33"])
os.environ["FAKE_MODE"] = "denied-versions"
v2 = a.cluster_versions()
check("falls back to add-on compatibility when describe-cluster-versions is denied", a.versions_source == "describe-addon-versions" and "1.32" in [x["version"] for x in v2], v2)
del os.environ["FAKE_MODE"]
comps = a.components("1.32")
byn = {r["name"]: r for r in comps}
check("control plane row", byn["Control plane"]["current"] == "1.31" and byn["Control plane"]["target"] == "1.32" and byn["Control plane"]["upgrade"])
check("add-on target is the default for the target version", byn["vpc-cni"]["target"] == "v1.21.0-eksbuild.1" and byn["coredns"]["target"] == "v1.11.4-eksbuild.2", (byn["vpc-cni"], byn["coredns"]))
check("custom AMI node group flagged manual", byn["ng-custom"]["manual"] and not byn["ng-a"]["manual"] and "custom AMI" in byn["ng-custom"]["note"])
ins = a.insights("1.32")
check("insights read, recommendation fetched only for non-passing", ins[0]["rec"] == "" and ins[1]["rec"] == "Update the node group." and ins[1]["status"] == "WARNING", ins)
snap = a.snapshot(os.path.join(TMP, "snap", "s.json"))
sj = json.load(open(snap["path"]))
check("snapshot holds cluster, add-ons and node groups", snap["addons"] == 3 and snap["nodegroups"] == 2 and sj["cluster"]["name"] == "demo" and "vpc-cni" in sj["addons"])

# ------------------------------------------------------------ writes
for fn in (lambda: a.upgrade_control_plane("1.32", print), lambda: a.upgrade_addon("coredns", "v1", print), lambda: a.upgrade_nodegroup("ng-a", "1.32", print)):
    try:
        fn()
        check("writes refused until allowed", False)
    except WriteBlocked:
        check("writes refused until allowed", True)
check("no update command reached the CLI", not any(x[1].startswith("update-") for x in map(json.loads, open(os.environ["FAKE_LOG"]))))
a.allow_writes = True
msgs = []
a.upgrade_control_plane("1.32", msgs.append)
check("control plane update waits for Successful and the state changed", state()["cluster"]["version"] == "1.32" and any("InProgress" in m for m in msgs), msgs)
a.upgrade_addon("coredns", "v1.11.4-eksbuild.2", msgs.append)
a.upgrade_nodegroup("ng-a", "1.32", msgs.append)
check("add-on and node group updates applied", state()["addons"]["coredns"] == "v1.11.4-eksbuild.2" and state()["ng"]["ng-a"]["version"] == "1.32")
os.environ["FAKE_FAIL"] = "update-addon"
try:
    a.upgrade_addon("vpc-cni", "v1.21.0-eksbuild.1", msgs.append)
    check("failed update raises with the AWS error", False)
except AwsError as e:
    check("failed update raises with the AWS error", "failed" in str(e).lower() and "NodeCreationFailure" in str(e), e)
del os.environ["FAKE_FAIL"]
t = AwsAdapter("dev", "ap-south-1", "demo", poll_seconds=0, timeouts={"addon": -1}, sleep=lambda s: None)
t.allow_writes = True
try:
    t.upgrade_addon("kube-proxy", "v1.32.0-eksbuild.1", msgs.append)
    check("timeout names the command to check", False)
except AwsError as e:
    check("timeout names the command to check", "aws eks describe-update" in str(e), e)

# ------------------------------------------------------------ post-check
pc = a.postcheck("1.32", manual=["ng-custom"])
st = {x["name"]: x["status"] for x in pc}
check("post-check: custom AMI group is a WARN, not a FAIL", st["Node groups ACTIVE on target version"] == "WARN" and st["Control plane"] == "PASS", pc)
check("post-check: kubectl nodes and pods pass", st["Nodes Ready (kubectl)"] == "PASS" and st["Pods running (kubectl)"] == "PASS", pc)
os.environ["FAKE_NODE_NOTREADY"] = "1"
check("post-check: a NotReady node fails", {x["name"]: x["status"] for x in a.postcheck("1.32", ["ng-custom"])}["Nodes Ready (kubectl)"] == "FAIL")
del os.environ["FAKE_NODE_NOTREADY"]
os.environ["FAKE_PODS_BAD"] = "1"
check("post-check: a pending pod warns", {x["name"]: x["status"] for x in a.postcheck("1.32", ["ng-custom"])}["Pods running (kubectl)"] == "WARN")
del os.environ["FAKE_PODS_BAD"]
oldpath = os.environ["PATH"]
os.environ["PATH"] = os.path.dirname(sys.executable)
pc = AwsAdapter("dev", "ap-south-1", "demo").postcheck("1.32", ["ng-custom"])
os.environ["PATH"] = oldpath
check("post-check: no kubectl gives a warning", any("kubectl is not installed" in x["detail"] for x in pc), pc)
a.close()

# ------------------------------------------------------------ whole engine on the AwsAdapter
a = fresh()
log = []
def ap(g):
    log.append(g["id"])
    return {"approved": True, "confirm": g["confirm_name"], "second": ""}
pol = dict(F.load_policy(), poll_seconds=0)
e = Engine(a, pol, Audit(os.path.join(TMP, "audit.jsonl")), ap, "alice", FileHistory(os.path.join(TMP, "hist")), os.path.join(TMP, "reports"), os.path.join(TMP, "snaps"))
a.sleep = lambda s: None
check("engine validate via AwsAdapter", e.validate("dev", "demo", "ap-south-1") and e.v["options"][0]["version"] == "1.31")
check("target list offers 1.32 as next and 1.33 as later", [o["role"] for o in e.v["options"]] == ["current", "next", "later"], e.v["options"])
e.run("1.32")
s = state()
check("full run: all gates, cluster upgraded", log == ["G1", "G2", "G3", "G4", "G5"] and e.status == "done" and s["cluster"]["version"] == "1.32", (log, e.status, e.outcome))
check("full run: add-ons and the managed node group moved, custom AMI group untouched", s["ng"]["ng-a"]["version"] == "1.32" and s["ng"]["ng-custom"]["version"] == "1.31" and s["addons"]["vpc-cni"] == "v1.21.0-eksbuild.1", s)
check("full run: custom AMI group reported as manual and in notes", any(x["state"] == "manual" for x in e.steps) and any("custom AMI" in n for n in e.notes))
calls = [json.loads(x) for x in open(os.environ["FAKE_LOG"])]
check("the engine only used flags the CLI has: no --force, resolve-conflicts NONE", not any("--force" in c for c in calls) and all("NONE" in c for c in calls if c[1] == "update-addon"))
check("pdf report generated", os.path.getsize(e.report_pdf) > 2000)

# ------------------------------------------------------------ optional replay through the real AWS CLI
real = sys.argv[1] if len(sys.argv) > 1 else None
if real:
    cr = os.path.join(TMP, "creds")
    open(cr, "w").write("[dev]\naws_access_key_id=AKIAEXAMPLE\naws_secret_access_key=secret\n")
    env = {**os.environ, "AWS_SHARED_CREDENTIALS_FILE": cr, "AWS_CONFIG_FILE": os.path.join(TMP, "nocfg"), "AWS_MAX_ATTEMPTS": "1", "AWS_PAGER": ""}
    seen, bad = set(), []
    for c in calls:
        if c[0] == "configure":
            continue
        shape = tuple(x for i, x in enumerate(c) if x.startswith("--") or i < 2)
        if shape in seen:
            continue
        seen.add(shape)
        r = subprocess.run([real] + c + ["--profile", "dev", "--region", "ap-south-1", "--output", "json", "--endpoint-url", "http://127.0.0.1:9", "--cli-connect-timeout", "2"],
                           capture_output=True, text=True, env=env, timeout=60)
        if "Could not connect to the endpoint URL" not in r.stderr:
            bad.append((c[:2], r.stderr.strip()[-200:]))
    check(f"real AWS CLI accepts the syntax of all {len(seen)} command shapes", not bad, bad)
    r = subprocess.run([real, "--version"], capture_output=True, text=True)
    print("   (real CLI:", (r.stdout or r.stderr).strip(), ")")

shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)
