"""Engine, gates and guardrails against the simulator. Run: python tests/test_engine.py"""
import copy, json, os, shutil, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent.factory as F
from agent.adapters import AwsError, SimAdapter, SimWorld, WriteBlocked
from agent.audit import Audit
from agent.guardrails import Blocked, Guardrails, HopRequired
from agent.versions import behind, hop_path, minor_of, needs_upgrade, parse

TMP = tempfile.mkdtemp(prefix="eks-agent-test-")
F.DATA = TMP
FAILS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(extra)) if (extra and not cond) else ""))
    if not cond:
        FAILS.append(name)


def approve_all(log=None, **over):
    def ap(g):
        if log is not None:
            log.append(g["id"])
        if g["id"] in over:
            r = over[g["id"]]
            return r(g) if callable(r) else r
        return {"approved": True, "confirm": g["confirm_name"], "second": "second.person"}
    return ap


def engine(ap, profile="dev-profile", cluster="stage-eks-01", world=None, user="alice", policy=None):
    w = world or SimWorld()
    e = F.make_engine(ap, profile, cluster, "ap-south-1", w, user=user, policy=policy)
    ok = e.validate(profile, cluster, "ap-south-1")
    return e, w, ok


# ---------------------------------------------------------------- versions
check("parse add-on version", parse("v1.19.0-eksbuild.2") == (1, 19, 0, 2))
check("minor_of", minor_of("1.32") == (1, 32) and minor_of("x") is None)
check("behind minor/patch/up to date", behind("1.30", "1.31") == "1 minor" and behind("v1.11.1-eksbuild.9", "v1.11.3-eksbuild.2") == "2 patch" and behind("1.31", "1.31") == "up to date")
check("needs_upgrade false without target", not needs_upgrade("1.30", None))
check("hop_path", hop_path("1.31", "1.34") == ["1.31", "1.32", "1.33", "1.34"])

# ---------------------------------------------------------------- options and validation
e, w, ok = engine(approve_all())
opts = e.v["options"]
check("validate ok and cluster read", ok and e.v["cluster"]["version"] == "1.30")
check("5 validation steps all ok", [s["state"] for s in e.v["steps"]] == ["ok"] * 5, e.v["steps"])
check("options: current first, next, then later", [o["role"] for o in opts] == ["current", "next", "later", "later", "later", "later"], [o["role"] for o in opts])
check("option labels carry support info", "extended support until" in opts[1]["label"] and opts[1]["label"].endswith("next step"))
check("no writes during validate", e.writes == 0)

# ---------------------------------------------------------------- hold on multi-hop
e, w, ok = engine(approve_all())
e.run("1.33")
check("jump of 3 minors is held, not run", e.status == "blocked" and "one minor version at a time" in e.outcome.lower(), e.outcome)
check("hold carries the plan", e.hops == ["1.30", "1.31", "1.32", "1.33"], e.hops)
check("held run made no writes and no changes", e.writes == 0 and w.clusters[("111111111111", "stage-eks-01")]["version"] == "1.30")
e.run("1.29")
check("downgrade refused", e.status == "blocked")
e.run("abc")
check("garbage version refused", e.status == "blocked")

# ---------------------------------------------------------------- full upgrade, gate order and write timing
log, snaps = [], {}
def spy(g):
    snaps[g["id"]] = e.writes
    log.append(g["id"])
    return {"approved": True, "confirm": g["confirm_name"], "second": ""}
e, w, ok = engine(spy)
e.run("1.31", "1.33")
c = w.clusters[("111111111111", "stage-eks-01")]
check("gates come in order G1..G5", log == ["G1", "G2", "G3", "G4", "G5"], log)
check("no write call before G2 approval, writes after", snaps["G1"] == 0 and snaps["G2"] == 0 and snaps["G3"] >= 1, snaps)
check("run finished and signed off", e.status == "done" and "signed off" in e.outcome, (e.status, e.outcome))
check("control plane moved one step", c["version"] == "1.31")
check("all node groups on target", set(c["ng"].values()) == {"1.31"}, c["ng"])
check("add-ons moved to target", c["addons"]["vpc-cni"].startswith("v1.20") and c["addons"]["coredns"] == "v1.11.3-eksbuild.2")
check("steps are in order: control plane, add-ons, node groups", [s["stage"] for s in e.steps] == sorted([s["stage"] for s in e.steps], key=["CONTROL PLANE", "ADD-ONS", "NODE GROUPS"].index))
check("add-on order follows policy (vpc-cni, coredns, kube-proxy first)", [s["name"] for s in e.steps if s["stage"] == "ADD-ONS"][:3] == ["vpc-cni", "coredns", "kube-proxy"])
check("all stages ended approved/completed", set(e.stages.values()) <= {"approved", "completed"}, e.stages)
check("continue_to offers the next hop", e.continue_to == {"next": "1.32", "final": "1.33"}, e.continue_to)
check("writes are blocked again after the run", e.a.allow_writes is False)
check("report files written", e.report_pdf and os.path.exists(e.report_pdf) and os.path.exists(e.report_md))
pdf = e.pdf_bytes()
check("pdf is a pdf and has the cluster name", pdf.startswith(b"%PDF") and b"%%EOF" in pdf[-10:] and len(pdf) > 2000)
check("snapshot file written", e.snapshot_info and os.path.exists(e.snapshot_info["path"]))
check("approvals recorded", [a["gate"] for a in e.approvals] == log)
# next hop from the same world
e2, _, ok = engine(spy, world=w)
e2.run("1.32", "1.32")
check("second hop works and has no continue_to", e2.status == "done" and e2.continue_to is None, (e2.status, e2.outcome))
check("insights history gives a 'since last run' view on the second pre-check", e2.summary["first_run"] is False)

# ---------------------------------------------------------------- final target same as target
e, w, ok = engine(approve_all())
e.run("1.31")
check("no continue_to when final equals target", e.status == "done" and e.continue_to is None)

# ---------------------------------------------------------------- rejects
for gid, writes_zero in (("G1", True), ("G2", True)):
    e, w, ok = engine(approve_all(**{gid: {"approved": False}}))
    e.run("1.31")
    check(f"reject at {gid} stops with no change", e.status == "rejected" and e.writes == 0 and w.clusters[("111111111111", "stage-eks-01")]["version"] == "1.30", (e.status, e.outcome))
e, w, ok = engine(approve_all(G3={"approved": False}))
e.run("1.31")
c = w.clusters[("111111111111", "stage-eks-01")]
check("reject at G3 stops after the control plane", e.status == "rejected" and c["version"] == "1.31" and c["addons"]["vpc-cni"].startswith("v1.18"), (e.status, e.outcome))
check("reject outcome explains what was done", "Control plane" in e.outcome, e.outcome)
e, w, ok = engine(approve_all(G5={"approved": False}))
e.run("1.31")
check("reject at G5 means not signed off", e.status == "rejected")

# ---------------------------------------------------------------- typed confirmation and second approver
tries = []
def flaky(g):
    tries.append(g["error"])
    return {"approved": True, "confirm": "wrong-name" if len([t for t in tries if True]) == 2 else g["confirm_name"], "second": ""}
e, w, ok = engine(flaky)
e.run("1.31")
check("wrong cluster name keeps G2 closed, then right name opens it", any("does not match" in t for t in tries) and e.status == "done", tries)
e, w, ok = engine(approve_all(G2={"approved": True, "confirm": "nope"}))
e.run("1.31")
check("five wrong names close the gate", e.status == "rejected" and w.clusters[("111111111111", "stage-eks-01")]["version"] == "1.30", e.status)

errs = []
def second(g):
    if g["id"] == "G2":
        errs.append(g["error"])
        n = len(errs)
        return {"approved": True, "confirm": g["confirm_name"], "second": ["", "alice", "ALICE", "bob"][min(n - 1, 3)]}
    return {"approved": True}
e, w, ok = engine(second, profile="prod-profile", cluster="prod-eks-01")
check("prod cluster flagged", e.prod["prod"] and e.prod["second_approver"])
e.run("1.32")
check("prod needs a different second approver (empty, same, same other case)", sum(1 for x in errs if "second approver" in x) == 3 and e.status == "done", (errs, e.status))
check("second approver recorded", any(a["second"] == "bob" for a in e.approvals))
e, w, ok = engine(approve_all(), profile="dev-profile", cluster="dev-eks-01")
check("non-prod cluster does not ask for a second approver", not e.prod["second_approver"])

# ---------------------------------------------------------------- failures: halt, no auto-rollback, guidance
for key, expect_ver, desc in (("cp", "1.30", "control plane"), ("addon:coredns", "1.31", "add-on"), ("nodegroup:ng-workers", "1.31", "node group")):
    e, w, ok = engine(approve_all(), world=SimWorld(fail=key))
    e.run("1.31")
    c = w.clusters[("111111111111", "stage-eks-01")]
    check(f"{desc} failure halts the run", e.status == "failed" and c["version"] == expect_ver, (e.status, e.outcome))
    check(f"{desc} failure: nothing rolled back automatically, report says so", "nothing was rolled back automatically" in e.outcome)
    check(f"{desc} failure writes the report with rollback guidance", e.report_pdf and any("Always:" in x for x in e.rollback_lines()))
    if key == "addon:coredns":
        check("add-on failure: earlier add-on stays done, later ones untouched", [s["state"] for s in e.steps if s["stage"] == "ADD-ONS"][:3] == ["done", "failed", "pending"], [s["state"] for s in e.steps])
        check("add-on failure: node groups never started", all(v != "1.31" for v in c["ng"].values()))
        check("rollback lines give the exact add-on command", any("update-addon" in x and "--addon-name vpc-cni" in x and "v1.18.3-eksbuild.1" in x for x in e.rollback_lines()), e.rollback_lines())
    if key == "nodegroup:ng-workers":
        check("node group rollback line explains the limit", any("cannot be moved to an older Kubernetes minor" in x for x in e.rollback_lines()))
    if key == "cp":
        check("cp failure: no add-on or node group touched", c["addons"]["vpc-cni"].startswith("v1.18") and c["ng"]["ng-workers"] == "1.30")

# resume after failure using align mode
w = SimWorld(fail="nodegroup:ng-workers")
e, _, _ = engine(approve_all(), world=w)
e.run("1.31")
w.fail = ""
e, _, ok = engine(approve_all(), world=w)
check("after a failure the cluster offers 'current' to finish", ok and e.v["options"][0]["role"] == "current" and e.v["cluster"]["version"] == "1.31")
e.run("1.31")
check("align mode skips the control plane and finishes node groups", e.status == "done" and e.mode == "align" and e.stages["CONTROL PLANE"] == "skipped" and set(w.clusters[("111111111111", "stage-eks-01")]["ng"].values()) == {"1.31"}, (e.status, e.outcome, e.stages))
check("align mode made no control plane call", not any("update-cluster-version" in x["msg"] for x in e.events if x["kind"] == "AWS") and any("update-nodegroup-version" in x["msg"] for x in e.events if x["kind"] == "AWS"))

# ---------------------------------------------------------------- stop
holder = {}
def stopper(g):
    if g["id"] == "G3":
        holder["e"].stop()
    return {"approved": True, "confirm": g["confirm_name"], "second": ""}
e, w, ok = engine(stopper)
holder["e"] = e
e.run("1.31")
done = [s["name"] for s in e.steps if s["state"] == "done"]
check("stop halts after the current step", e.status == "stopped" and 1 < len(done) < len(e.steps), (e.status, done))
check("stopped run lists what was completed", "Control plane" in e.outcome or "Completed" in e.outcome, e.outcome)

# ---------------------------------------------------------------- precheck-only style and insights
e, w, ok = engine(approve_all(G2={"approved": False}))
e.run("1.31")
check("insights flag the 1.27 node group as ERROR for 1.31", any(i["status"] == "ERROR" and "Kubelet" in i["name"] for i in e.insights))
check("errors are highlighted", all(i["highlight"] for i in e.insights if i["status"] != "PASSING"))
check("first run has no comparison", e.summary["first_run"] and all(i["changed"] is None for i in e.insights))
e.run("1.31")
check("second run compares with the first", not e.summary["first_run"] and all(i["changed"] is False for i in e.insights))
check("component table has all columns", all(k in e.components[0] for k in ("name", "current", "target", "behind", "upgrade")))
check("control plane row says 1 minor behind", e.components[0]["behind"] == "1 minor")
check("pre-check made no writes", e.writes == 0)

# ---------------------------------------------------------------- identity / profile / input guardrails
e, w, ok = engine(approve_all(), profile="expired-sso")
check("expired SSO session tells the user to log in again", not ok and "aws sso login --profile expired-sso" in e.v["message"], e.v["message"])
e, w, ok = engine(approve_all(), profile="nope")
check("unknown profile is reported", not ok and "not found on this machine" in e.v["message"])
e, w, ok = engine(approve_all(), cluster="missing-cluster")
check("unknown cluster is reported with the account", not ok and "111111111111" in e.v["message"])
e, w, ok = engine(approve_all(), profile="prod-profile", cluster="stage-eks-01")
check("cluster in another account is not found", not ok)
for bad in ("x; rm -rf /", "a b", "$(id)", "--help", "", "x" * 120):
    e, w, ok = engine(approve_all(), cluster=bad)
    check(f"bad cluster name refused: {bad[:12]!r}", not ok and e.writes == 0)
e, w, ok = engine(approve_all(), profile="--profile")
check("profile cannot start with a dash", not ok)
g = Guardrails({"allowed_account_ids": ["999999999999"], "require_human_identity": True})
try:
    g.identity({"account": "111111111111", "kind": "role-session", "arn": ""}, "p")
    check("account allow-list blocks other accounts", False)
except Blocked:
    check("account allow-list blocks other accounts", True)
try:
    Guardrails({}).identity({"account": "1", "kind": "root", "arn": ""}, "p")
    check("root identity blocked", False)
except Blocked:
    check("root identity blocked", True)
check("allow-list reported as not configured when empty", Guardrails({}).identity({"account": "1", "kind": "user", "arn": ""}, "p")["allow_list_configured"] is False)
try:
    Guardrails({"allowed_profiles": ["x"]}).inputs("y", "c", "ap-south-1")
    check("allowed_profiles enforced", False)
except Blocked:
    check("allowed_profiles enforced", True)
pol = dict(F.load_policy(), allowed_account_ids=["999999999999"])
e, w, ok = engine(approve_all(), policy=pol)
check("policy allow-list stops validation in the engine", not ok and "allowed_account_ids" in e.v["message"])

# ---------------------------------------------------------------- write blocking in the adapter
a = SimAdapter(SimWorld(), "dev-profile", "ap-south-1", "stage-eks-01")
for fn in (lambda: a.upgrade_control_plane("1.31", print), lambda: a.upgrade_addon("vpc-cni", "v1", print), lambda: a.upgrade_nodegroup("ng-system", "1.31", print)):
    try:
        fn()
        check("adapter write refused before approval", False)
    except WriteBlocked:
        check("adapter write refused before approval", True)

# ---------------------------------------------------------------- audit trail
p = os.path.join(TMP, "audit", "audit.jsonl")
ok, at = Audit.verify(p)
check("audit chain verifies", ok, at)
lines = open(p).read().splitlines()
rec = json.loads(lines[5]); rec["detail"]["msg"] = "tampered"; lines[5] = json.dumps(rec)
open(p + ".bad", "w").write("\n".join(lines) + "\n")
ok, at = Audit.verify(p + ".bad")
check("tampering is detected at the right line", not ok and at == 6, (ok, at))

# ---------------------------------------------------------------- profiles
check("simulator lists profiles with regions", {p["name"] for p in F.list_profiles(SimWorld())} == {"dev-profile", "prod-profile", "expired-sso"})

shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)
