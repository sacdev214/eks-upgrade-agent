"""Hard guardrails. These are code, not prompts, so they cannot be talked around."""
import re

from .versions import fmt, hop_path, minor_of

PROFILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 _.@:+/-]{0,127}$")      # cannot start with '-'
CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")


class Blocked(Exception):
    pass


class HopRequired(Blocked):
    def __init__(self, current, target, plan):
        self.current, self.target, self.plan = current, target, plan
        super().__init__(f"Upgrade one minor version at a time. Plan: {' to '.join(plan)}. "
                         f"Run the pre-check for {plan[1]} first, then continue to the next version when it finishes.")


class Guardrails:
    def __init__(self, policy):
        self.p = policy

    def inputs(self, profile, cluster, region):
        if not PROFILE_RE.match(profile or ""):
            raise Blocked("Enter an AWS profile name (letters, numbers, spaces and . _ @ : + / - only; it cannot start with a dash).")
        if not CLUSTER_RE.match(cluster or ""):
            raise Blocked("Enter the exact cluster name (letters, numbers, dash and underscore).")
        if not REGION_RE.match(region or ""):
            raise Blocked("Enter an AWS region such as ap-south-1.")
        allowed = self.p.get("allowed_profiles") or []
        if allowed and profile not in allowed:
            raise Blocked(f"Profile '{profile}' is not in allowed_profiles in policy.json.")

    def identity(self, ident, profile):
        if ident["kind"] == "root":
            raise Blocked("The AWS root user is never allowed. Use an IAM role or SSO profile.")
        if self.p.get("require_human_identity", True) and ident["kind"] not in ("user", "role-session"):
            raise Blocked(f"Identity type '{ident['kind']}' is not allowed. Use a person's IAM user or SSO/role session.")
        accounts = self.p.get("allowed_account_ids") or []
        if accounts and ident["account"] not in accounts:
            raise Blocked(f"AWS account {ident['account']} is not in allowed_account_ids in policy.json.")
        return {"allow_list_configured": bool(accounts)}

    def target(self, current, target, available):
        """Returns ('align'|'upgrade', plan). Raises Blocked / HopRequired."""
        c, t = minor_of(current), minor_of(target)
        if not c or not t or (target and len(str(target).split(".")) != 2):
            raise Blocked(f"'{target}' is not a valid Kubernetes version. Use a value like {fmt((c[0], c[1] + 1)) if c else '1.33'}.")
        if t[0] != c[0] or t[1] < c[1]:
            raise Blocked(f"Cannot go from {current} to {target}. Kubernetes control planes only move forward.")
        if t == c:
            return "align", [current]
        if target not in available:
            raise Blocked(f"EKS does not offer {target} for this cluster today.")
        plan = hop_path(current, target)
        if len(plan) > 2:
            raise HopRequired(current, target, plan)
        return "upgrade", plan

    def prod_info(self, cluster, profile):
        rx = self.p.get("prod_name_regex") or "prod"
        prod = bool(re.search(rx, cluster, re.I) or re.search(rx, profile, re.I))
        return {"prod": prod, "second_approver": prod and bool(self.p.get("prod_requires_second_approver", True))}
