"""The playbook. Fixed order, fixed gates. Nothing here decides anything by itself: a person approves each stage."""
import json, os, re, time

from .adapters import AwsError, WriteBlocked
from .guardrails import Blocked, Guardrails, HopRequired
from .pdfreport import build_pdf
from .versions import fmt, minor_of, parse

STAGES = ["PRE-CHECK", "CONTROL PLANE", "ADD-ONS", "NODE GROUPS", "POST-CHECK"]
LABELS = {"queued": "Queued", "starting": "Starting", "running": "Running", "completed": "Completed", "waiting_approval": "Waiting for approval",
          "approved": "Approved", "rejected": "Rejected", "failed": "Failed", "skipped": "Not needed", "stopped": "Stopped"}
VSTEPS = ["AWS profile found", "Signed in", "Account and identity allowed", "Cluster exists", "Available versions loaded"]
SUPPORT_TEXT = {"standard": "standard support", "extended": "extended support"}


class Stopped(Exception):
    pass


class StepFailed(Exception):
    pass


class FileHistory:
    """Remembers the last Insight statuses per profile and cluster, so the next pre-check can show what changed."""

    def __init__(self, folder):
        self.dir = folder

    def _p(self, key):
        return os.path.join(self.dir, re.sub(r"[^A-Za-z0-9_.-]", "_", key) + ".json")

    def get(self, key):
        try:
            with open(self._p(key)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def put(self, key, val):
        os.makedirs(self.dir, exist_ok=True)
        with open(self._p(key), "w") as f:
            json.dump(val, f)


class Engine:
    def __init__(self, adapter, policy, audit, approver, user, history, report_dir, snapshot_dir):
        self.a, self.policy, self.audit, self.approver, self.user = adapter, policy, audit, approver, user
        self.history, self.report_dir, self.snapshot_dir = history, report_dir, snapshot_dir
        self.g = Guardrails(policy)
        self.profile, self.cluster, self.region = adapter.profile, adapter.cluster, adapter.region
        self.a.on_call = self._on_call
        self.events, self.calls, self.writes = [], 0, 0
        self.v = {"state": "idle", "message": "", "steps": []}
        self.prod = {}
        self.stopflag = False
        self._reset_run()

    # ------------------------------------------------------------ state
    def _reset_run(self):
        self.status, self.outcome, self.mode, self.target, self.final, self.current = "idle", "", None, None, None, None
        self.stages = {s: "queued" for s in STAGES}
        self.components, self.insights, self.summary, self.steps, self.postcheck, self.approvals = [], [], None, [], [], []
        self.notes, self.hops, self.continue_to, self.gate_info = [], [], None, None
        self.report_md = self.report_pdf = self.snapshot_info = None
        self.account = ""

    def emit(self, level, msg, kind="ENGINE", detail=""):
        self.events.append({"t": time.strftime("%H:%M:%S"), "level": level, "kind": kind, "msg": msg, "detail": detail})
        self.audit.log(self.user, self.cluster, f"{kind.lower()}:{level}", {"msg": msg})

    def _on_call(self, cmd, ok, ms, write):
        self.calls += 1
        self.writes += 1 if write else 0
        self.events.append({"t": time.strftime("%H:%M:%S"), "level": "ok" if ok else "fail", "kind": "AWS", "msg": cmd,
                            "detail": f"{'OK' if ok else 'ERROR'} · {ms} ms · {'WRITE' if write else 'read-only'}"})

    def set_stage(self, name, state):
        self.stages[name] = state

    def stop(self):
        self.stopflag = True
        self.emit("warn", "Stop requested. The run will stop after the step that is running now.", "YOU")

    def _check_stop(self):
        if self.stopflag:
            raise Stopped()

    def snapshot(self):
        return {"user": self.user, "status": self.status, "outcome": self.outcome, "mode": self.mode, "target": self.target,
                "validation": self.v, "events": list(self.events)[-600:], "gate": self.gate_info,
                "stages": [{"name": s, "state": self.stages[s], "label": LABELS[self.stages[s]]} for s in STAGES],
                "components": self.components, "insights": self.insights, "summary": self.summary,
                "steps": [dict(s) for s in self.steps], "postcheck": self.postcheck, "approvals": self.approvals,
                "notes": self.notes, "hops": self.hops, "continue_to": self.continue_to,
                "calls": self.calls, "writes": self.writes, "prod": self.prod,
                "report_ready": bool(self.summary), "report_md": self.report_md, "report_pdf": self.report_pdf,
                "snapshot": self.snapshot_info, "p": self.profile}

    # ------------------------------------------------------------ validate
    def _vs(self, i, state, detail=""):
        self.v["steps"][i] = {"name": VSTEPS[i], "state": state, "detail": detail}

    def validate(self, profile, cluster, region):
        self._reset_run()
        self.events, self.calls, self.writes, self.stopflag = [], 0, 0, False
        self.profile, self.cluster, self.region = profile, cluster, region
        self.v = {"state": "checking", "message": "", "steps": [{"name": n, "state": "pending", "detail": ""} for n in VSTEPS]}
        i = 0
        try:
            self.g.inputs(profile, cluster, region)
            self.emit("info", f"Validate: profile '{profile}', cluster '{cluster}', region {region}", "YOU")
            self._vs(0, "run")
            self.emit("info", f"Looking for AWS profile '{profile}' in your local AWS config")
            if not self.a.profile_exists():
                raise Blocked(f"AWS profile '{profile}' was not found on this machine. List yours with: aws configure list-profiles")
            self._vs(0, "ok", "found")
            i = 1
            self._vs(1, "run")
            ident = self.a.identity()
            self._vs(1, "ok", ident["arn"])
            i = 2
            self._vs(2, "run")
            gi = self.g.identity(ident, profile)
            note = "" if gi["allow_list_configured"] else " (no account allow-list set in policy.json)"
            if not gi["allow_list_configured"]:
                self.notes.append("No allowed_account_ids are set in policy.json, so any account your profile reaches is accepted. Set the list to restrict this.")
            self._vs(2, "ok", f"account {ident['account']}, {ident['kind']}{note}")
            self.account = ident["account"]
            self.emit("ok", f"Signed in as {ident['arn']} (account {ident['account']})", "GUARD")
            i = 3
            self._vs(3, "run")
            c = self.a.find_cluster()
            if not c["exists"]:
                raise Blocked(f"Cluster '{cluster}' was not found in account {ident['account']}, region {region}. Check the profile, name and region.")
            self._vs(3, "ok", f"version {c['version']} · {c['status']} · {SUPPORT_TEXT.get(c['support'], c['support'])}")
            i = 4
            self._vs(4, "run")
            vers = self.a.cluster_versions()
            options = self._options(c["version"], vers)
            self._vs(4, "ok", f"{len([o for o in options if o['role'] != 'current'])} newer version(s) available")
            self.prod = self.g.prod_info(cluster, profile)
            self.v.update({"state": "ok", "message": f"Cluster found on {c['version']}", "identity": ident["arn"], "account_id": ident["account"],
                           "cluster": c, "options": options, "versions": vers, "profile": profile, "region": region})
            self.emit("ok", f"Cluster is on {c['version']} ({c['status']}). {len(options) - 1} newer version(s) offered by EKS.", "ENGINE")
        except (Blocked, AwsError) as e:
            self._vs(i, "bad", "")
            self.v.update({"state": "failed", "message": str(e)})
            self.emit("fail", str(e), "GUARD" if isinstance(e, Blocked) else "ENGINE")
        return self.v["state"] == "ok"

    def _options(self, current, versions):
        cur = minor_of(current)
        opts = [{"version": current, "role": "current", "status": "", "label": f"{current} (current): align add-ons and node groups only"}]
        nxt = fmt((cur[0], cur[1] + 1)) if cur else ""
        for v in versions:
            m = minor_of(v["version"])
            if not m or not cur or m <= cur or v["status"] == "unsupported":
                continue
            role = "next" if v["version"] == nxt else "later"
            label = f"{v['version']}"
            if v["status"] in SUPPORT_TEXT:
                label += f" · {SUPPORT_TEXT[v['status']]}" + (f" until {v['end']}" if v["end"] else "")
            label += " · next step" if role == "next" else " · needs earlier steps first"
            opts.append({"version": v["version"], "role": role, "status": v["status"], "label": label})
        return opts

    # ------------------------------------------------------------ gates
    def _gate(self, gid, stage, title, summary, details, labels, second=False, confirm=""):
        err = ""
        for _ in range(5):
            self.gate_info = {"id": gid, "title": title, "summary": summary, "details": details, "labels": labels,
                              "second_approver": bool(second), "confirm_name": confirm, "error": err, "stage": stage}
            self.set_stage(stage, "waiting_approval")
            self.emit("warn", f"Waiting for a person at gate {gid}: {title}", "ENGINE")
            d = self.approver(dict(self.gate_info)) or {}
            self.gate_info = None
            if not d.get("approved"):
                self.emit("warn", f"{self.user} rejected gate {gid}", "YOU")
                self.approvals.append({"gate": gid, "title": title, "approved": False, "by": self.user, "second": ""})
                return False
            if confirm and (d.get("confirm") or "").strip() != confirm:
                err = "The name you typed does not match the cluster name. The gate stays closed."
                self.emit("fail", f"Gate {gid}: cluster name did not match", "GUARD")
                continue
            sec = (d.get("second") or "").strip()
            if second and (not sec or sec.lower() == self.user.lower()):
                err = "Production needs a second approver, and it must be a different person from you."
                self.emit("fail", f"Gate {gid}: second approver missing or same as the first", "GUARD")
                continue
            self.emit("ok", f"{self.user} approved gate {gid}" + (f" (second approver: {sec})" if sec else ""), "YOU")
            self.approvals.append({"gate": gid, "title": title, "approved": True, "by": self.user, "second": sec})
            return True
        self.emit("fail", f"Gate {gid} closed after 5 failed confirmations", "GUARD")
        self.approvals.append({"gate": gid, "title": title, "approved": False, "by": self.user, "second": ""})
        return False

    # ------------------------------------------------------------ run
    def run(self, target, final_target=None):
        self._reset_run()
        self.stopflag = False
        self.status = "running"
        try:
            self._run(target, final_target or target)
        except Stopped:
            self.status = "stopped"
            self.outcome = "Stopped after the step that was running. " + self.rollback_where()
            for s in STAGES:
                if self.stages[s] in ("queued", "running", "starting", "waiting_approval"):
                    self.stages[s] = "stopped"
            self.emit("warn", self.outcome)
        except HopRequired as e:
            self.status, self.outcome, self.hops = "blocked", str(e), e.plan
            self.emit("fail", str(e), "GUARD")
        except Blocked as e:
            self.status, self.outcome = "blocked", str(e)
            self.emit("fail", str(e), "GUARD")
        except StepFailed:
            pass                                                     # already recorded by _fail
        except AwsError as e:
            self.status, self.outcome = "failed", f"{e}"
            for s in STAGES:
                if self.stages[s] in ("running", "starting"):
                    self.stages[s] = "failed"
            self.emit("fail", self.outcome)
        finally:
            self.a.allow_writes = False
            self.gate_info = None
            if self.summary:
                self.write_report()
        return self.status

    def _fail(self, stage, e, where=""):
        self.status = "failed"
        self.set_stage(stage, "failed")
        for s in STAGES:
            if self.stages[s] == "queued":
                self.stages[s] = "stopped"
        self.outcome = f"{stage.title()} failed: {e}. The run stopped here and nothing was rolled back automatically. {self.rollback_where()}"
        self.emit("fail", self.outcome)
        raise StepFailed()

    def _reject(self, gid, stage):
        self.status = "rejected"
        self.set_stage(stage, "rejected")
        for s in STAGES:
            if self.stages[s] == "queued":
                self.stages[s] = "skipped" if gid in ("G1", "G2") else "stopped"
        done = [s for s in self.steps if s["state"] == "done"]
        self.outcome = (f"Stopped at gate {gid}. " + ("No change was made to the cluster." if not done and not self.writes else self.rollback_where()))
        self.emit("warn", self.outcome)

    def _run(self, target, final):
        c = self.v.get("cluster") if self.v.get("state") == "ok" else None
        if not c:
            raise Blocked("Validate the profile and cluster first.")
        live = self.a.find_cluster()
        if not live.get("exists"):
            raise Blocked(f"Cluster '{self.cluster}' is no longer found.")
        if live["status"] != "ACTIVE":
            raise Blocked(f"The cluster status is {live['status']}, not ACTIVE. Wait for it to settle before starting.")
        cur = live["version"]
        self.current, self.target, self.final = cur, target, final
        avail = [o["version"] for o in self.v["options"]]
        self.mode, plan = self.g.target(cur, target, avail)
        self.emit("info", f"Run requested: {cur} to {target} ({self.mode})", "YOU")
        self.emit("ok", f"Guardrail: " + (f"one minor step ({cur} to {target}). " if self.mode == "upgrade" else f"align mode, the control plane stays on {cur}. ")
                  + "Writes are blocked until you approve the upgrade.", "GUARD")
        self._precheck()
        s = self.summary
        errs = [i for i in self.insights if i["status"] == "ERROR"]
        if not self._gate("G1", "PRE-CHECK", "Approve the pre-check",
                          f"Review the pre-upgrade summary and EKS Upgrade Insights for {cur} to {target}.",
                          [f"{s['need']} of {s['total']} components need an upgrade",
                           f"EKS Upgrade Insights reporting ERROR: {len(errs)}" + (" (" + ", ".join(i['name'] for i in errs) + ")" if errs else ""),
                           f"Insights changed since the last run: {'first run' if s['first_run'] else len(s['changed'])}",
                           "The PDF report has the full detail. Nothing has been changed so far."],
                          {"approve": "Approve pre-check", "reject": "Reject"}):
            return self._reject("G1", "PRE-CHECK")
        self.set_stage("PRE-CHECK", "approved")

        up = self.mode == "upgrade"
        order = self.policy.get("addon_order", [])
        adds = [x for x in self.components if x["kind"] == "add-on" and x["upgrade"] and x["has_target"]]
        adds.sort(key=lambda x: (order.index(x["name"]) if x["name"] in order else len(order), x["name"]))
        ngs = [x for x in self.components if x["kind"] == "node group" and x["upgrade"]]
        title = f"Proceed with the upgrade to {target}?" if up else f"Align add-ons and node groups to {cur}?"
        if not self._gate("G2", "CONTROL PLANE", title,
                          ("Order: control plane, then add-ons, then node groups. Each of the last two asks again." if up
                           else "The control plane is not changed. Add-ons and node groups are brought up to the current version."),
                          ["A configuration snapshot is saved first. It covers EKS settings, not workloads or volumes.",
                           "EKS control plane upgrades cannot be reversed once they succeed." if up else "Node group changes cannot be undone in place either.",
                           "Stop here is always allowed."] + (["PRODUCTION cluster: a second approver is required."] if self.prod.get("prod") else []),
                          {"approve": "Start upgrade" if up else "Start", "reject": "Stop here"},
                          second=self.prod.get("second_approver"), confirm=self.cluster):
            return self._reject("G2", "CONTROL PLANE")

        self.a.allow_writes = True
        self.emit("ok", "Writes are now allowed, for the approved steps only.", "GUARD")
        self.steps = self._plan(up, adds, ngs)
        path = os.path.join(self.snapshot_dir, f"{self.cluster}-{time.strftime('%Y%m%d-%H%M%S')}-pre-{target}.json")
        self.snapshot_info = self.a.snapshot(path)
        self.emit("ok", f"Snapshot saved: {path} ({self.snapshot_info['addons']} add-ons, {self.snapshot_info['nodegroups']} node groups)")
        self._check_stop()

        # ---- control plane
        if up:
            self.set_stage("CONTROL PLANE", "running")
            self._exec("CONTROL PLANE", [x for x in self.steps if x["stage"] == "CONTROL PLANE"][0], lambda p: self.a.upgrade_control_plane(target, p))
            self.set_stage("CONTROL PLANE", "completed")
        else:
            self.set_stage("CONTROL PLANE", "skipped")
        self._check_stop()

        # ---- add-ons
        todo = [x for x in self.steps if x["stage"] == "ADD-ONS" and x["state"] == "pending"]
        if todo:
            if not self._gate("G3", "ADD-ONS", "Upgrade add-ons?", f"{len(todo)} add-on(s) will move to the default version for {target}, in this order.",
                              [f"{x['name']}: {x['from']} to {x['to']}" for x in todo] + ["Conflicts are never overwritten (--resolve-conflicts NONE)."],
                              {"approve": "Upgrade add-ons", "reject": "Stop here"}):
                return self._reject("G3", "ADD-ONS")
            self.set_stage("ADD-ONS", "running")
            for st in todo:
                self._exec("ADD-ONS", st, lambda p, st=st: self.a.upgrade_addon(st["name"], st["to"], p))
                self._check_stop()
            self.set_stage("ADD-ONS", "completed")
        else:
            self.set_stage("ADD-ONS", "skipped")

        # ---- node groups
        todo = [x for x in self.steps if x["stage"] == "NODE GROUPS" and x["state"] == "pending"]
        manual = [x for x in self.steps if x["stage"] == "NODE GROUPS" and x["state"] == "manual"]
        if todo:
            if not self._gate("G4", "NODE GROUPS", "Roll node groups?", "Nodes are replaced in batches and pods are drained. Make sure your PodDisruptionBudgets are in place.",
                              [f"{x['name']}: {x['from']} to {x['to']}" for x in todo] + [f"{x['name']}: custom AMI, not changed by this tool" for x in manual],
                              {"approve": "Roll node groups", "reject": "Stop here"}):
                return self._reject("G4", "NODE GROUPS")
            self.set_stage("NODE GROUPS", "running")
            for st in todo:
                self._exec("NODE GROUPS", st, lambda p, st=st: self.a.upgrade_nodegroup(st["name"], st["to"], p))
                self._check_stop()
            self.set_stage("NODE GROUPS", "completed")
        else:
            self.set_stage("NODE GROUPS", "skipped")
        for x in manual:
            self.notes.append(f"Node group {x['name']} uses a custom AMI. Publish a new launch template version and update it yourself.")

        # ---- post-check
        self.set_stage("POST-CHECK", "running")
        self.emit("info", "Post-check: verifying the control plane, add-ons, node groups and (if kubectl is available) nodes and pods.")
        self.postcheck = self.a.postcheck(target, [x["name"] for x in manual])
        for ck in self.postcheck:
            self.emit("ok" if ck["status"] == "PASS" else "warn" if ck["status"] == "WARN" else "fail", f"{ck['name']}: {ck['status']} ({ck['detail']})")
        if any(ck["status"] == "FAIL" for ck in self.postcheck):
            return self._fail("POST-CHECK", "one or more post-checks did not pass")
        if not self._gate("G5", "POST-CHECK", "Sign off", f"The cluster is on {target}. Review the post-check and sign off.",
                          [f"{ck['name']}: {ck['status']} ({ck['detail']})" for ck in self.postcheck], {"approve": "Sign off", "reject": "Do not sign off"}):
            return self._reject("G5", "POST-CHECK")
        self.set_stage("POST-CHECK", "approved")
        self.status = "done"
        self.outcome = "Upgrade completed and signed off" if up else "Add-ons and node groups aligned and signed off"
        fm, tm = minor_of(final), minor_of(target)
        if fm and tm and fm > tm:
            self.continue_to = {"next": fmt((tm[0], tm[1] + 1)), "final": final}
        self.emit("ok", self.outcome)

    def _plan(self, up, adds, ngs):
        t = self.target
        steps = []
        if up:
            steps.append({"stage": "CONTROL PLANE", "name": "Control plane", "from": self.current, "to": t, "state": "pending"})
        for c in adds:
            steps.append({"stage": "ADD-ONS", "name": c["name"], "from": c["current"], "to": c["target"], "state": "pending"})
        for c in self.components:
            if c["kind"] == "add-on" and c["upgrade"] and not c["has_target"]:
                steps.append({"stage": "ADD-ONS", "name": c["name"], "from": c["current"], "to": "none available", "state": "skipped", "note": "no compatible version for the target"})
        for c in ngs:
            steps.append({"stage": "NODE GROUPS", "name": c["name"], "from": c["current"], "to": t,
                          "state": "manual" if c["manual"] else "pending", "note": c["note"] if c["manual"] else ""})
        for i, s in enumerate(steps):
            s.update({"id": f"s{i}", "elapsed": 0, "started": None, **{k: s.get(k, "") for k in ("note",)}})
        return steps

    def _exec(self, stage, step, fn):
        step["state"], step["started"] = "running", time.time()
        self.emit("info", f"START {stage.lower()}: {step['name']} {step['from']} to {step['to']}")
        try:
            fn(self._progress(step))
        except AwsError as e:
            step["state"], step["note"], step["elapsed"] = "failed", str(e), round(time.time() - step["started"])
            self._fail(stage, f"{step['name']}: {e}")
        step["state"], step["note"], step["elapsed"] = "done", "", round(time.time() - step["started"])
        self.emit("ok", f"DONE {stage.lower()}: {step['name']} ({step['elapsed']}s)")

    def _progress(self, step):
        def f(msg):
            step["note"] = msg
        return f

    # ------------------------------------------------------------ pre-check
    def _precheck(self):
        t = self.target
        self.set_stage("PRE-CHECK", "starting")
        self.set_stage("PRE-CHECK", "running")
        self.emit("info", "Pre-check started. Reading add-ons, node groups and EKS Upgrade Insights. Nothing is changed.")
        key = f"{self.profile}__{self.cluster}"
        prev = self.history.get(key)
        comps = self.a.components(t)
        ins = self.a.insights(t)
        self.components = comps
        rows = []
        for i in ins:
            if prev is None:
                before, changed = None, None
            elif i["name"] in prev:
                before, changed = prev[i["name"]], prev[i["name"]] != i["status"]
            else:
                before, changed = "not seen before", False
            rows.append({**i, "previous": before, "changed": changed, "highlight": bool(changed) or i["status"] != "PASSING"})
        self.insights = rows
        self.history.put(key, {i["name"]: i["status"] for i in ins})
        need = [c for c in comps if c["upgrade"]]
        counts = {}
        for i in rows:
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        changed = [i["name"] for i in rows if i["changed"]]
        first = prev is None
        parts = [f"{len(need)} of {len(comps)} components need an upgrade",
                 "Insights: " + (", ".join(f"{n} {k.lower()}" for k, n in sorted(counts.items())) or "none returned"),
                 "no earlier run to compare Insights against" if first else f"{len(changed)} Insight(s) changed since the last run"]
        self.summary = {"headline": "; ".join(parts), "need": len(need), "total": len(comps), "counts": counts, "changed": changed, "first_run": first,
                        "from": self.current, "to": t, "mode": self.mode}
        if not ins:
            self.notes.append("EKS returned no Upgrade Insights for this version. They refresh periodically; re-run later if you expect findings.")
        errs = [i for i in rows if i["status"] == "ERROR"]
        if errs:
            self.notes.append(f"{len(errs)} Insight(s) report ERROR. Review them before approving: " + "; ".join(i["name"] for i in errs))
        ver = next((v for v in self.v.get("versions", []) if v["version"] == t), None)
        if ver and ver["status"] == "extended":
            self.notes.append(f"{t} is in extended support. Extended support is billed at a higher per-cluster rate.")
        if getattr(self.a, "versions_source", "") == "describe-addon-versions":
            self.notes.append("The version list came from add-on compatibility, because describe-cluster-versions was not available. Support dates are not shown.")
        self.notes.append("Only EKS add-ons and EKS managed node groups are covered. Self-managed nodes, Karpenter and Fargate are not.")
        self.emit("ok", f"Pre-check done: {self.summary['headline']}")
        self.set_stage("PRE-CHECK", "completed")

    # ------------------------------------------------------------ rollback guidance
    def rollback_where(self):
        done = [s for s in self.steps if s["state"] == "done"]
        failed = [s for s in self.steps if s["state"] == "failed"]
        if not self.steps or (not done and not failed):
            return "No change was made to the cluster." if not self.writes else "Check the cluster state before retrying."
        bits = []
        if done:
            bits.append("Completed: " + ", ".join(f"{s['name']} ({s['from']} to {s['to']})" for s in done))
        if failed:
            bits.append("Failed: " + ", ".join(s["name"] for s in failed))
        return " ".join(bits) + "."

    def rollback_lines(self):
        done = [s for s in self.steps if s["state"] in ("done", "failed")]
        snap = self.snapshot_info["path"] if self.snapshot_info else "the pre-upgrade snapshot"
        out = [f"Where the run stopped: {self.rollback_where()}", f"Settings before the change are in {snap}."]
        cp = [s for s in done if s["stage"] == "CONTROL PLANE"]
        if cp and cp[0]["state"] == "done":
            out.append(f"Control plane: it is now on {self.target} and EKS cannot take it back. The way forward is to fix the add-on or node issue and finish the upgrade.")
        elif cp:
            out.append(f"Control plane: the update failed. The cluster normally stays on {self.current}. Read the errors with: aws eks describe-update --name {self.cluster} --update-id <id> --profile {self.profile}")
        for s in done:
            if s["stage"] == "ADD-ONS" and s["state"] == "done":
                out.append(f"Add-on {s['name']}: set it back with: aws eks update-addon --cluster-name {self.cluster} --addon-name {s['name']} --addon-version {s['from']} --resolve-conflicts NONE --profile {self.profile}")
            if s["stage"] == "NODE GROUPS":
                out.append(f"Node group {s['name']}: a node group cannot be moved to an older Kubernetes minor version. Create a new node group on {s['from']} (if it is within the supported skew), move the workloads, then remove this one.")
        out.append("Always: check that workloads are healthy (kubectl get pods -A) before retrying. Retrying: choose the current version as target to finish add-ons and node groups.")
        return out

    # ------------------------------------------------------------ report
    def report_data(self):
        return {"title": f"EKS upgrade report: {self.cluster}", "cluster": self.cluster, "profile": self.profile, "region": self.region,
                "account": self.account, "user": self.user, "generated": time.strftime("%Y-%m-%d %H:%M:%S"), "from": self.current, "to": self.target,
                "mode": self.mode, "status": self.status, "outcome": self.outcome, "summary": self.summary, "components": self.components,
                "insights": self.insights, "steps": self.steps, "postcheck": self.postcheck, "approvals": self.approvals,
                "where_stopped": self.rollback_where(), "rollback": self.rollback_lines(), "notes": self.notes, "snapshot": self.snapshot_info}

    def pdf_bytes(self):
        return build_pdf(self.report_data())

    def write_report(self):
        os.makedirs(self.report_dir, exist_ok=True)
        base = os.path.join(self.report_dir, f"{self.cluster}-upgrade-report-{time.strftime('%Y%m%d-%H%M%S')}")
        d = self.report_data()
        s = d["summary"]
        md = [f"# {d['title']}", f"{d['from']} to {d['to']} ({d['mode']}) · profile {d['profile']} · account {d['account']} · {d['generated']} · by {d['user']}", "",
              f"**Status:** {d['status']}. {d['outcome']}", "", "## Summary", s["headline"], "", "## Components", "| Component | Current | Target | Behind | Upgrade needed |", "|---|---|---|---|---|"]
        md += [f"| {c['name']} | {c['current']} | {c['target']} | {c['behind']} | {'Yes' if c['upgrade'] else 'No'} |" for c in d["components"]]
        md += ["", "## EKS Upgrade Insights", "| Insight | Status | Finding | Since last run |", "|---|---|---|---|"]
        md += [f"| {i['name']} | {i['status']} | {i['reason']} | {'first run' if i['changed'] is None else ('CHANGED from ' + str(i['previous']) if i['changed'] else 'no change')} |" for i in d["insights"]]
        if d["steps"]:
            md += ["", "## Upgrade log", "| Stage | Component | From | To | Result |", "|---|---|---|---|---|"]
            md += [f"| {x['stage']} | {x['name']} | {x['from']} | {x['to']} | {x['state']} |" for x in d["steps"]]
        if d["postcheck"]:
            md += ["", "## Post-check"] + [f"- {c['name']}: {c['status']} ({c['detail']})" for c in d["postcheck"]]
        md += ["", "## Approvals"] + [f"- {a['gate']} {a['title']}: {'approved' if a['approved'] else 'rejected'} by {a['by']}" + (f", second approver {a['second']}" if a["second"] else "") for a in d["approvals"]]
        md += ["", "## Rollback"] + [f"- {x}" for x in d["rollback"]] + ["", "## Notes"] + [f"- {n}" for n in d["notes"]]
        with open(base + ".md", "w") as f:
            f.write("\n".join(md) + "\n")
        with open(base + ".pdf", "wb") as f:
            f.write(self.pdf_bytes())
        self.report_md, self.report_pdf = base + ".md", base + ".pdf"
        self.emit("ok", f"Report saved: {self.report_pdf} and .md")
