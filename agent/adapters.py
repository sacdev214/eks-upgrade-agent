"""Talks to AWS through the AWS CLI using a named local profile (AwsAdapter), or to a built-in simulator (SimAdapter).
Both expose the same methods so the engine does not care which one it has."""
import configparser, json, os, shutil, subprocess, tempfile, time

from .versions import component_row, minor_of, parse


class AwsError(Exception):
    pass


class AuthError(AwsError):
    pass


class NotFound(AwsError):
    pass


class WriteBlocked(AwsError):
    pass


WRITE_PREFIXES = ("update-", "create-", "delete-", "associate-", "disassociate-", "put-", "tag-", "untag-", "register-", "deregister-")
AUTH_HINTS = ("expiredtoken", "token has expired", "sso session", "sso login", "unable to locate credentials", "invalidclienttokenid",
              "error loading sso token", "the security token included in the request is invalid", "unrecognizedclientexception",
              "could not be found", "profile", "refresh failed")


def _is_write(args):
    return len(args) > 1 and args[1].startswith(WRITE_PREFIXES)


def _short(args):
    return "aws " + " ".join(a if len(a) < 60 else a[:57] + "..." for a in args)


# ============================================================== real AWS
class AwsAdapter:
    kind = "aws"

    def __init__(self, profile, region, cluster, aws_bin=None, poll_seconds=30, timeouts=None, sleep=time.sleep):
        self.profile, self.region, self.cluster = profile, region, cluster
        self.aws = aws_bin or os.environ.get("EKS_AGENT_AWS_BIN") or "aws"
        self.poll = poll_seconds
        self.timeouts = {"control_plane": 3600, "addon": 1200, "nodegroup": 3600, **(timeouts or {})}
        self.sleep = sleep
        self.allow_writes = False
        self.on_call = None
        self._kube = None
        self.versions_source = "describe-cluster-versions"

    # ---------------------------------------------------------- profiles
    @staticmethod
    def _bin():
        return os.environ.get("EKS_AGENT_AWS_BIN") or "aws"

    @staticmethod
    def _profiles_from_files():
        names = []
        cfg = os.environ.get("AWS_CONFIG_FILE", os.path.expanduser("~/.aws/config"))
        cred = os.environ.get("AWS_SHARED_CREDENTIALS_FILE", os.path.expanduser("~/.aws/credentials"))
        for path, is_cfg in ((cfg, True), (cred, False)):
            cp = configparser.RawConfigParser()
            try:
                cp.read(path)
            except configparser.Error:
                continue
            for s in cp.sections():
                n = s
                if is_cfg:
                    if s == "default":
                        n = "default"
                    elif s.startswith("profile "):
                        n = s[8:].strip()
                    else:
                        continue
                if n not in names:
                    names.append(n)
        return names

    @classmethod
    def profile_names(cls):
        env = {**os.environ, "AWS_PAGER": ""}
        try:
            r = subprocess.run([cls._bin(), "configure", "list-profiles"], capture_output=True, text=True, timeout=20, env=env)
            if r.returncode == 0:
                names = [x.strip() for x in r.stdout.splitlines() if x.strip()]
                if names:
                    return names
        except FileNotFoundError:
            raise AwsError("The AWS CLI was not found. Install AWS CLI v2 and make sure 'aws' is on your PATH.")
        except subprocess.TimeoutExpired:
            pass
        return cls._profiles_from_files()          # AWS CLI v1 has no list-profiles

    @classmethod
    def list_profiles(cls):
        env = {**os.environ, "AWS_PAGER": ""}
        out = []
        for n in cls.profile_names():
            region = ""
            try:
                r = subprocess.run([cls._bin(), "configure", "get", "region", "--profile", n], capture_output=True, text=True, timeout=15, env=env)
                region = r.stdout.strip() if r.returncode == 0 else ""
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
            out.append({"name": n, "region": region})
        return out

    def profile_exists(self):
        return self.profile in self.profile_names()

    # ---------------------------------------------------------- plumbing
    def _run(self, args, quiet=False, timeout=90):
        write = _is_write(args)
        if write and not self.allow_writes:
            raise WriteBlocked(f"Blocked a write call before approval: {_short(args)}")
        cmd = [self.aws] + args + ["--profile", self.profile, "--region", self.region, "--output", "json"]
        env = {**os.environ, "AWS_PAGER": ""}
        t0 = time.time()
        ok, err = True, ""
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            if r.returncode != 0:
                ok, err = False, (r.stderr or r.stdout or "").strip()
        except FileNotFoundError:
            ok, err = False, "The AWS CLI was not found. Install AWS CLI v2 and make sure 'aws' is on your PATH."
        except subprocess.TimeoutExpired:
            ok, err = False, f"Timed out after {timeout}s: {_short(args)}"
        if self.on_call and not quiet:
            self.on_call(_short(args), ok, int((time.time() - t0) * 1000), write)
        if not ok:
            low = err.lower()
            if "aws cli was not found" in low:
                raise AwsError(err)
            if any(h in low for h in AUTH_HINTS) and "resourcenotfound" not in low and "accessdenied" not in low:
                raise AuthError(f"AWS did not accept the credentials for profile '{self.profile}'. If you use SSO, run: aws sso login --profile {self.profile}   ({err.splitlines()[-1][:160] if err else ''})")
            if "resourcenotfoundexception" in low or "no cluster found" in low or "no such" in low:
                raise NotFound(err.splitlines()[-1][:300] if err else "not found")
            if "accessdenied" in low or "not authorized" in low:
                raise AwsError(f"Permission denied for {args[0]} {args[1]}. Ask for the read or update permission listed in the README. ({err.splitlines()[-1][:200]})")
            raise AwsError(err.splitlines()[-1][:400] if err else "AWS CLI failed")
        try:
            return json.loads(r.stdout) if r.stdout.strip() else {}
        except ValueError:
            raise AwsError(f"AWS returned something that is not JSON for {_short(args)}")

    def close(self):
        if self._kube and os.path.exists(self._kube):
            try:
                os.remove(self._kube)
            except OSError:
                pass

    # ---------------------------------------------------------- reads
    def identity(self):
        j = self._run(["sts", "get-caller-identity"])
        arn = j.get("Arn", "")
        kind = "root" if arn.endswith(":root") else "role-session" if ":assumed-role/" in arn else "user" if ":user/" in arn else "other"
        return {"arn": arn, "account": j.get("Account", ""), "kind": kind}

    def find_cluster(self):
        try:
            c = self._run(["eks", "describe-cluster", "--name", self.cluster])["cluster"]
        except NotFound:
            return {"exists": False}
        sup = ((c.get("upgradePolicy") or {}).get("supportType") or "").lower()
        return {"exists": True, "name": c["name"], "version": c.get("version", ""), "status": c.get("status", ""),
                "support": {"extended": "extended", "standard": "standard"}.get(sup, sup or "standard"), "arn": c.get("arn", "")}

    def cluster_versions(self):
        try:
            rows = self._run(["eks", "describe-cluster-versions"]).get("clusterVersions", [])
            out = []
            for r in rows:
                if r.get("clusterType", "eks") != "eks":
                    continue
                vs = (r.get("versionStatus") or r.get("status") or "").upper()
                st = {"STANDARD_SUPPORT": "standard", "EXTENDED_SUPPORT": "extended", "UNSUPPORTED": "unsupported"}.get(vs, "standard")
                end = r.get("endOfExtendedSupportDate") if st == "extended" else r.get("endOfStandardSupportDate")
                out.append({"version": r["clusterVersion"], "status": st, "end": str(end or "")[:10]})
            if out:
                self.versions_source = "describe-cluster-versions"
                return sorted(out, key=lambda v: parse(v["version"]))
        except AuthError:
            raise
        except AwsError:
            pass
        self.versions_source = "describe-addon-versions"          # fallback for older CLIs or missing permission
        seen = set()
        j = self._run(["eks", "describe-addon-versions", "--addon-name", "vpc-cni"])
        for a in j.get("addons", []):
            for av in a.get("addonVersions", []):
                for c in av.get("compatibilities", []):
                    seen.add(c["clusterVersion"])
        return [{"version": v, "status": "standard", "end": ""} for v in sorted(seen, key=parse)]

    def _addon_target(self, name, target):
        j = self._run(["eks", "describe-addon-versions", "--addon-name", name, "--kubernetes-version", target])
        best, default = None, None
        for a in j.get("addons", []):
            for av in a.get("addonVersions", []):
                for c in av.get("compatibilities", []):
                    if c.get("clusterVersion") == target:
                        if c.get("defaultVersion"):
                            default = av["addonVersion"]
                        if best is None or parse(av["addonVersion"]) > parse(best):
                            best = av["addonVersion"]
        return default or best

    def components(self, target):
        c = self._run(["eks", "describe-cluster", "--name", self.cluster])["cluster"]
        rows = [component_row("Control plane", "control plane", c["version"], target)]
        for n in self._run(["eks", "list-addons", "--cluster-name", self.cluster]).get("addons", []):
            a = self._run(["eks", "describe-addon", "--cluster-name", self.cluster, "--addon-name", n])["addon"]
            rows.append(component_row(n, "add-on", a.get("addonVersion", ""), self._addon_target(n, target)))
        for n in self._run(["eks", "list-nodegroups", "--cluster-name", self.cluster]).get("nodegroups", []):
            g = self._run(["eks", "describe-nodegroup", "--cluster-name", self.cluster, "--nodegroup-name", n])["nodegroup"]
            manual = g.get("amiType") == "CUSTOM"
            rows.append(component_row(n, "node group", g.get("version", ""), target,
                                      "custom AMI: you must publish a new launch template version, this tool will not change it" if manual else "", manual))
        return rows

    def insights(self, target):
        flt = json.dumps({"categories": ["UPGRADE_READINESS"], "kubernetesVersions": [target]})
        j = self._run(["eks", "list-insights", "--cluster-name", self.cluster, "--filter", flt])
        out = []
        for i in j.get("insights", []):
            st = i.get("insightStatus") or {}
            status = st.get("status", "UNKNOWN")
            rec = ""
            if status != "PASSING":
                try:
                    rec = self._run(["eks", "describe-insight", "--cluster-name", self.cluster, "--id", i["id"]])["insight"].get("recommendation", "") or ""
                except AwsError:
                    pass
            out.append({"name": i.get("name", i.get("id", "")), "status": status, "reason": st.get("reason") or i.get("description", ""), "rec": rec})
        return out

    def snapshot(self, path):
        snap = {"taken": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "profile": self.profile, "region": self.region, "addons": {}, "nodegroups": {}}
        snap["cluster"] = self._run(["eks", "describe-cluster", "--name", self.cluster])["cluster"]
        for n in self._run(["eks", "list-addons", "--cluster-name", self.cluster]).get("addons", []):
            snap["addons"][n] = self._run(["eks", "describe-addon", "--cluster-name", self.cluster, "--addon-name", n])["addon"]
        for n in self._run(["eks", "list-nodegroups", "--cluster-name", self.cluster]).get("nodegroups", []):
            snap["nodegroups"][n] = self._run(["eks", "describe-nodegroup", "--cluster-name", self.cluster, "--nodegroup-name", n])["nodegroup"]
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump(snap, f, indent=2, default=str)
        return {"path": path, "addons": len(snap["addons"]), "nodegroups": len(snap["nodegroups"])}

    # ---------------------------------------------------------- writes
    def _wait_update(self, update_id, extra, limit, what, progress):
        t0 = time.time()
        while True:
            u = self._run(["eks", "describe-update", "--name", self.cluster, "--update-id", update_id] + extra, quiet=True)["update"]
            st = u.get("status", "")
            if st == "Successful":
                return
            if st in ("Failed", "Cancelled"):
                errs = "; ".join(f"{e.get('errorCode','')}: {e.get('errorMessage','')}" for e in u.get("errors", []))
                raise AwsError(f"{what} {st.lower()}. {errs}".strip())
            waited = time.time() - t0
            if waited > limit:
                raise AwsError(f"{what}: still {st or 'in progress'} after {int(limit // 60)} minutes. Check the update with: aws eks describe-update --name {self.cluster} --update-id {update_id} --profile {self.profile}")
            progress(f"{st or 'InProgress'}, {int(waited)}s")
            self.sleep(self.poll)

    def upgrade_control_plane(self, target, progress):
        j = self._run(["eks", "update-cluster-version", "--name", self.cluster, "--kubernetes-version", target])
        progress("update requested")
        self._wait_update(j["update"]["id"], [], self.timeouts["control_plane"], "control plane", progress)

    def upgrade_addon(self, name, version, progress):
        j = self._run(["eks", "update-addon", "--cluster-name", self.cluster, "--addon-name", name, "--addon-version", version, "--resolve-conflicts", "NONE"])
        progress("update requested")
        self._wait_update(j["update"]["id"], ["--addon-name", name], self.timeouts["addon"], f"add-on {name}", progress)

    def upgrade_nodegroup(self, name, target, progress):
        j = self._run(["eks", "update-nodegroup-version", "--cluster-name", self.cluster, "--nodegroup-name", name, "--kubernetes-version", target])
        progress("update requested")
        self._wait_update(j["update"]["id"], ["--nodegroup-name", name], self.timeouts["nodegroup"], f"node group {name}", progress)

    # ---------------------------------------------------------- post-check
    def postcheck(self, target, manual=()):
        checks = []
        c = self.find_cluster()
        ok = c.get("status") == "ACTIVE" and c.get("version") == target
        checks.append({"name": "Control plane", "status": "PASS" if ok else "FAIL", "detail": f"{c.get('version')} · {c.get('status')}"})
        bad = []
        for a in self._run(["eks", "list-addons", "--cluster-name", self.cluster]).get("addons", []):
            d = self._run(["eks", "describe-addon", "--cluster-name", self.cluster, "--addon-name", a])["addon"]
            if d.get("status") != "ACTIVE":
                bad.append(f"{a} is {d.get('status')}")
        checks.append({"name": "Add-ons ACTIVE", "status": "FAIL" if bad else "PASS", "detail": "; ".join(bad) or "all ACTIVE"})
        bad, warn = [], []
        for n in self._run(["eks", "list-nodegroups", "--cluster-name", self.cluster]).get("nodegroups", []):
            g = self._run(["eks", "describe-nodegroup", "--cluster-name", self.cluster, "--nodegroup-name", n])["nodegroup"]
            if n in manual:
                warn.append(f"{n} is on {g.get('version')} (custom AMI, yours to update)")
            elif g.get("status") != "ACTIVE" or g.get("version") != target:
                bad.append(f"{n} is {g.get('status')} on {g.get('version')}")
        checks.append({"name": "Node groups ACTIVE on target version", "status": "FAIL" if bad else "WARN" if warn else "PASS", "detail": "; ".join(bad + warn) or "all ACTIVE"})
        checks += self._kubectl_checks()
        return checks

    def _kubectl_checks(self):
        if not shutil.which("kubectl"):
            return [{"name": "Nodes Ready (kubectl)", "status": "WARN", "detail": "kubectl is not installed, so nodes and pods were not checked"}]
        try:
            fd, self._kube = tempfile.mkstemp(prefix="eks-agent-kube-")
            os.close(fd)
            self._run(["eks", "update-kubeconfig", "--name", self.cluster, "--kubeconfig", self._kube], quiet=True)
            env = {**os.environ, "KUBECONFIG": self._kube}

            def k(*a):
                r = subprocess.run(["kubectl", *a], capture_output=True, text=True, timeout=60, env=env)
                if r.returncode != 0:
                    raise AwsError((r.stderr or "kubectl failed").strip().splitlines()[-1][:200])
                return json.loads(r.stdout)
            nodes = k("get", "nodes", "-o", "json")["items"]
            notready = [n["metadata"]["name"] for n in nodes if not any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"]["conditions"])]
            pods = k("get", "pods", "-A", "-o", "json")["items"]
            badpods = [f"{p['metadata']['namespace']}/{p['metadata']['name']}" for p in pods if p["status"].get("phase") not in ("Running", "Succeeded")]
            return [{"name": "Nodes Ready (kubectl)", "status": "FAIL" if notready else "PASS", "detail": f"{len(nodes) - len(notready)} of {len(nodes)} Ready" + (f"; not ready: {', '.join(notready[:5])}" if notready else "")},
                    {"name": "Pods running (kubectl)", "status": "WARN" if badpods else "PASS", "detail": (f"{len(badpods)} pod(s) not Running: {', '.join(badpods[:5])}" if badpods else "no pods pending or failing")}]
        except (AwsError, subprocess.TimeoutExpired, ValueError, KeyError) as e:
            return [{"name": "Nodes Ready (kubectl)", "status": "WARN", "detail": f"could not run the kubectl check: {e}"}]


# ============================================================== simulator
class MemoryHistory:
    def __init__(self):
        self.d = {}

    def get(self, key):
        return self.d.get(key)

    def put(self, key, val):
        self.d[key] = dict(val)


SIM_VERSIONS = [("1.30", "extended", "2026-11-26"), ("1.31", "extended", "2026-11-26"), ("1.32", "extended", "2027-03-23"),
                ("1.33", "standard", "2026-07-29"), ("1.34", "standard", "2026-12-02"), ("1.35", "standard", "2027-03-27")]


def _sim_addon_targets(minor):
    return {"vpc-cni": f"v1.{minor - 11}.0-eksbuild.1", "coredns": f"v1.11.{minor - 28}-eksbuild.2",
            "kube-proxy": f"v1.{minor}.0-eksbuild.1", "aws-ebs-csi-driver": f"v1.{minor + 7}.0-eksbuild.1",
            "eks-pod-identity-agent": "v1.3.4-eksbuild.1"}


class SimWorld:
    """Shared fake AWS state, so several runs in one process see each other's changes."""

    def __init__(self, speed=0.0, fail=""):
        self.speed, self.fail, self.history = speed, fail, MemoryHistory()
        self.profiles = {"dev-profile": {"account": "111111111111", "region": "ap-south-1", "arn": "arn:aws:sts::111111111111:assumed-role/PlatformEngineer/demo.user"},
                         "prod-profile": {"account": "222222222222", "region": "ap-south-1", "arn": "arn:aws:sts::222222222222:assumed-role/PlatformEngineer/demo.user"},
                         "expired-sso": {"account": "111111111111", "region": "ap-south-1", "arn": "", "expired": True}}
        self.clusters = {
            ("111111111111", "dev-eks-01"): self._c("1.31", {"ng-apps": "1.31"}),
            ("111111111111", "stage-eks-01"): self._c("1.30", {"ng-system": "1.30", "ng-workers": "1.30", "ng-legacy": "1.27"}),
            ("222222222222", "prod-eks-01"): self._c("1.31", {"ng-prod-a": "1.31", "ng-prod-b": "1.31"}),
        }

    @staticmethod
    def _c(ver, ng):
        m = int(ver.split(".")[1])
        old = _sim_addon_targets(m - 1)
        return {"version": ver, "status": "ACTIVE", "support": "extended" if m <= 32 else "standard",
                "addons": {n: (v if n != "eks-pod-identity-agent" else v) for n, v in old.items()} if m > 30 else
                {"vpc-cni": "v1.18.3-eksbuild.1", "coredns": "v1.11.1-eksbuild.9", "kube-proxy": "v1.30.0-eksbuild.2",
                 "aws-ebs-csi-driver": "v1.35.0-eksbuild.1", "eks-pod-identity-agent": "v1.3.4-eksbuild.1"},
                "ng": dict(ng)}


class SimAdapter:
    kind = "simulator"

    def __init__(self, world, profile, region, cluster):
        self.w, self.profile, self.region, self.cluster = world, profile, region, cluster
        self.allow_writes = False
        self.on_call = None
        self.versions_source = "simulator"

    @staticmethod
    def list_profiles(world):
        return [{"name": n, "region": p["region"]} for n, p in world.profiles.items()]

    def close(self):
        pass

    def _call(self, cmd, ms=400, write=False):
        if write and not self.allow_writes:
            raise WriteBlocked(f"Blocked a write call before approval: aws {cmd}")
        time.sleep(ms / 1000 * self.w.speed)
        if self.on_call:
            self.on_call(f"aws {cmd} --profile {self.profile} --region {self.region}", True, ms, write)

    def _p(self):
        return self.w.profiles[self.profile]

    def _c(self):
        c = self.w.clusters.get((self._p()["account"], self.cluster))
        if not c:
            raise NotFound(self.cluster)
        return c

    def profile_exists(self):
        return self.profile in self.w.profiles

    def identity(self):
        self._call("sts get-caller-identity", 600)
        p = self._p()
        if p.get("expired"):
            raise AuthError(f"AWS did not accept the credentials for profile '{self.profile}'. If you use SSO, run: aws sso login --profile {self.profile}")
        return {"arn": p["arn"], "account": p["account"], "kind": "role-session"}

    def find_cluster(self):
        self._call(f"eks describe-cluster --name {self.cluster}", 500)
        try:
            c = self._c()
        except NotFound:
            return {"exists": False}
        return {"exists": True, "name": self.cluster, "version": c["version"], "status": c["status"], "support": c["support"], "arn": ""}

    def cluster_versions(self):
        self._call("eks describe-cluster-versions", 600)
        return [{"version": v, "status": s, "end": e} for v, s, e in SIM_VERSIONS]

    def components(self, target):
        c = self._c()
        self._call("eks describe-addon-versions (per add-on)", 700)
        self._call("eks list-nodegroups / describe-nodegroup", 500)
        tg = _sim_addon_targets(int(target.split(".")[1]))
        rows = [component_row("Control plane", "control plane", c["version"], target)]
        rows += [component_row(n, "add-on", v, tg.get(n)) for n, v in c["addons"].items()]
        rows += [component_row(n, "node group", v, target) for n, v in c["ng"].items()]
        return rows

    def insights(self, target):
        c = self._c()
        self._call(f"eks list-insights --cluster-name {self.cluster}", 540)
        t = int(target.split(".")[1])
        tg = _sim_addon_targets(t)
        n_add = sum(1 for a, v in c["addons"].items() if parse(v) < parse(tg[a]))
        bad = [(n, v) for n, v in c["ng"].items() if t - int(v.split(".")[1]) > 3]
        out = [{"name": f"Deprecated APIs removed in Kubernetes v{target}", "status": "PASSING", "reason": "No deprecated API calls seen in the audit window", "rec": ""}]
        if bad:
            n, v = bad[0]
            out.append({"name": "Kubelet version skew", "status": "ERROR",
                        "reason": f"Node group {n} runs {v}, which is {t - int(v.split('.')[1])} minor versions behind {target}. The supported skew is 3.",
                        "rec": f"Upgrade or replace {n} before upgrading the control plane."})
        else:
            out.append({"name": "Kubelet version skew", "status": "PASSING", "reason": "All node groups are within the supported skew", "rec": ""})
        out.append({"name": "kube-proxy version skew", "status": "PASSING", "reason": "kube-proxy matches the control plane minor version", "rec": ""})
        out.append({"name": "EKS add-on version compatibility", "status": "WARNING" if n_add else "PASSING",
                    "reason": f"{n_add} add-ons are older than the default version for {target}" if n_add else "All add-ons are current",
                    "rec": "Upgrade the listed add-ons after the control plane upgrade." if n_add else ""})
        out.append({"name": "Cluster health issues", "status": "PASSING", "reason": "No cluster health issues reported", "rec": ""})
        return out

    def snapshot(self, path):
        c = self._c()
        self._call("eks describe-cluster / describe-addon / describe-nodegroup (snapshot)", 500)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump({"simulated": True, "cluster": self.cluster, "version": c["version"], "addons": c["addons"], "nodegroups": c["ng"]}, f, indent=2)
        return {"path": path, "addons": len(c["addons"]), "nodegroups": len(c["ng"])}

    def _work(self, key, cmd, what, progress):
        self._call(cmd, 300, write=True)
        progress("update requested")
        for i in range(3):
            time.sleep(0.6 * self.w.speed)
            progress(f"InProgress, {(i + 1) * 20}s")
        if self.w.fail == key:
            raise AwsError(f"{what} failed. (simulated) UpdateFailed: injected by --sim-fail {key}")

    def upgrade_control_plane(self, target, progress):
        self._work("cp", f"eks update-cluster-version --name {self.cluster} --kubernetes-version {target}", "control plane", progress)
        self._c()["version"] = target

    def upgrade_addon(self, name, version, progress):
        self._work(f"addon:{name}", f"eks update-addon --addon-name {name} --addon-version {version} --resolve-conflicts NONE", f"add-on {name}", progress)
        self._c()["addons"][name] = version

    def upgrade_nodegroup(self, name, target, progress):
        self._work(f"nodegroup:{name}", f"eks update-nodegroup-version --nodegroup-name {name} --kubernetes-version {target}", f"node group {name}", progress)
        self._c()["ng"][name] = target

    def postcheck(self, target, manual=()):
        c = self._c()
        self._call("eks describe-cluster / describe-addon / describe-nodegroup (post-check)", 700)
        ng_bad = [n for n, v in c["ng"].items() if v != target and n not in manual]
        return [{"name": "Control plane", "status": "PASS" if c["version"] == target else "FAIL", "detail": f"{c['version']} · {c['status']}"},
                {"name": "Add-ons ACTIVE", "status": "PASS", "detail": "all ACTIVE"},
                {"name": "Node groups ACTIVE on target version", "status": "FAIL" if ng_bad else "PASS", "detail": ("; ".join(f"{n} on {c['ng'][n]}" for n in ng_bad)) or "all ACTIVE"},
                {"name": "Nodes Ready (kubectl)", "status": "PASS", "detail": f"{3 * len(c['ng'])} nodes Ready (simulated)"},
                {"name": "Pods running (kubectl)", "status": "PASS", "detail": "no pods pending or failing (simulated)"}]
