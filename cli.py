#!/usr/bin/env python3
"""EKS Upgrade Agent - CLI.

  python cli.py profiles
  python cli.py run --profile my-profile --cluster my-cluster --region ap-south-1 [--target 1.33] [--precheck-only]
  python cli.py audit-verify
Add --sim to use the built-in simulator (no AWS needed).  --sim-fail cp|addon:vpc-cni|nodegroup:ng-workers injects a failure.
"""
import argparse, getpass, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from agent.adapters import AwsError, SimWorld
from agent.audit import Audit
from agent.factory import list_profiles, load_policy, make_engine
from agent.versions import minor_of


def approver(gate):
    print(f"\n=== GATE {gate['id']}: {gate['title']} ===")
    print(gate["summary"])
    for d in gate["details"]:
        print("  -", d)
    if gate["error"]:
        print("  !!", gate["error"])
    ans = input(f"Type APPROVE for '{gate['labels']['approve']}' (anything else means '{gate['labels']['reject']}'): ").strip()
    if ans != "APPROVE":
        return {"approved": False}
    out = {"approved": True}
    if gate["confirm_name"]:
        out["confirm"] = input(f"Type the cluster name '{gate['confirm_name']}' to confirm: ")
    if gate["second_approver"]:
        out["second"] = input("PRODUCTION: second approver username (must be a different person): ")
    return out


def table(headers, rows):
    w = [max(len(str(x)) for x in col) for col in zip(headers, *rows)]
    line = lambda r: "  ".join(str(x).ljust(n) for x, n in zip(r, w))
    print(line(headers)); print(line(["-" * n for n in w]))
    for r in rows:
        print(line(r))


def show_new(eng, n):
    for e in eng.events[n:]:
        print(f"{e['t']} [{e['kind']:<6}] {e['level']:<8} {e['msg']}" + (f"   ({e['detail']})" if e["detail"] else ""))
    return len(eng.events)


def pick_target(eng, wanted):
    opts = eng.v["options"]
    cur = eng.v["cluster"]["version"]
    print(f"\nCluster {eng.cluster} is on {cur}. Versions EKS offers today:")
    for i, o in enumerate(opts, 1):
        print(f"  {i}. {o['label']}")
    if not wanted:
        ans = input("Pick a number or type a version: ").strip()
        wanted = opts[int(ans) - 1]["version"] if ans.isdigit() and 0 < int(ans) <= len(opts) else ans
    c, t = minor_of(cur), minor_of(wanted)
    if t and c and t[1] - c[1] > 1:
        nxt = f"{c[0]}.{c[1] + 1}"
        plan = " to ".join([cur] + [f"{c[0]}.{k}" for k in range(c[1] + 1, t[1] + 1)])
        print(f"\nHold on. Upgrade one minor version at a time (best practice). Plan: {plan}")
        if input(f"Start with {nxt} now? [y/N] ").strip().lower() != "y":
            sys.exit("Stopped. Nothing was changed.")
        return nxt, wanted
    return wanted, wanted


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("profiles")
    r = sub.add_parser("run")
    r.add_argument("--profile", required=True)
    r.add_argument("--cluster", required=True)
    r.add_argument("--region")
    r.add_argument("--target")
    r.add_argument("--precheck-only", action="store_true", help="decline the upgrade prompt automatically")
    r.add_argument("--sim", action="store_true")
    r.add_argument("--sim-fail", default="")
    sub.add_parser("audit-verify")
    a = ap.parse_args()

    if a.cmd == "audit-verify":
        print(Audit.verify(os.path.join(HERE, "audit", "audit.jsonl")))
        return
    if a.cmd == "profiles":
        try:
            for p in list_profiles():
                print(f"{p['name']:<30} {p['region'] or '(no region set)'}")
        except AwsError as e:
            sys.exit(str(e))
        return

    policy = load_policy()
    region = a.region or policy["default_region"]
    world = SimWorld(speed=0.0, fail=a.sim_fail) if a.sim else None
    target, final = a.target, a.target
    while True:
        ap_fn = (lambda g: {"approved": False} if (a.precheck_only and g["id"] == "G2") else approver(g))
        eng = make_engine(ap_fn, a.profile, a.cluster, region, world)
        eng.validate(a.profile, a.cluster, region)
        n = show_new(eng, 0)
        if eng.v["state"] != "ok":
            sys.exit(1)
        target, final = pick_target(eng, target) if not (target and final and target != final) else (target, final)
        eng.run(target, final)
        show_new(eng, n)
        print()
        table(["Component", "Current", "Target", "Behind", "Upgrade needed"],
              [[f"{c['kind']}: {c['name']}", c["current"], c["target"], c["behind"], "Yes" if c["upgrade"] else "No"] for c in eng.components])
        print()
        table(["Insight", "Status", "Since last run", "Detail"],
              [[i["name"], i["status"], "first run" if i["changed"] is None else ("CHANGED from " + str(i["previous"]) if i["changed"] else "no change"), i["reason"]] for i in eng.insights])
        if eng.steps:
            print()
            table(["Stage", "Component", "From", "To", "Result", "Sec"], [[s["stage"], s["name"], s["from"], s["to"], s["state"], s["elapsed"]] for s in eng.steps])
        print(f"\nSTATUS: {eng.status}. {eng.outcome}\nReport: {eng.report_pdf}\nAWS calls: {eng.calls} (write calls: {eng.writes})")
        eng.a.close()
        if eng.continue_to and input(f"\nContinue to the next version {eng.continue_to['next']} (final target {eng.continue_to['final']})? [y/N] ").strip().lower() == "y":
            target, final = eng.continue_to["next"], eng.continue_to["final"]
            continue
        break


if __name__ == "__main__":
    main()
