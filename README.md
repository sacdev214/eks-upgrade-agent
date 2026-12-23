# EKS Upgrade Agent

A fixed playbook that upgrades an EKS cluster one minor version at a time. It makes no free-form decisions. A person approves every stage. It runs from your own terminal using an AWS profile you already have.

## Run it

Needs Python 3.9+, AWS CLI v2, and optionally kubectl (for the node and pod post-check). No pip packages.

```
aws sso login --profile my-profile          # if your profile uses SSO
python cli.py profiles                      # lists profiles found locally
python cli.py run --profile my-profile --cluster my-cluster --precheck-only
python cli.py run --profile my-profile --cluster my-cluster          # full flow
python ui/server.py                         # same flow in the browser at http://localhost:8765
```

Try it with no AWS account: add `--sim` to `cli.py run` or `ui/server.py` (profiles `dev-profile`, `prod-profile`, `expired-sso`; cluster `stage-eks-01`). Add `--sim-fail addon:vpc-cni` to see a failure.

## Flow

1. **Connect.** Profile, cluster, region. Checks the profile exists, signs in, checks the identity (root is blocked), finds the cluster, loads versions.
2. **Target version.** The dropdown lists every version EKS offers today (from `describe-cluster-versions`), plus "current" to finish an upgrade that stopped part-way. Choosing a later version shows a hold message with the plan, for example 1.32 → 1.33 → 1.34, and starts with the next one. After each success you can continue to the next.
3. **Pre-check (G1).** Component table (current, target, behind, upgrade needed) and EKS Upgrade Insights with changes since the last run highlighted. Export it as PDF. Read-only.
4. **Proceed (G2).** Type the cluster name. Prod clusters also need a second approver. "Stop here" is always allowed.
5. **Control plane**, then **add-ons (G3)**, then **node groups (G4)**, then **post-check and sign-off (G5)**.

Write calls are blocked in code until G2. A failed step stops the run. Nothing rolls back automatically; a report states where it stopped and what to do. A configuration snapshot is saved before the first change.

## IAM permissions

Read: `sts:GetCallerIdentity`, `eks:DescribeCluster`, `eks:DescribeClusterVersions`, `eks:ListAddons`, `eks:DescribeAddon`, `eks:DescribeAddonVersions`, `eks:ListNodegroups`, `eks:DescribeNodegroup`, `eks:ListInsights`, `eks:DescribeInsight`, `eks:DescribeUpdate`, `eks:AccessKubernetesApi` (kubectl check).
Write: `eks:UpdateClusterVersion`, `eks:UpdateAddon`, `eks:UpdateNodegroupVersion`. Pre-check needs read only. Node group updates may also need `iam:PassRole` depending on your setup.

## Configuration

`policy.json`: `allowed_account_ids` and `allowed_profiles` (empty means no restriction, and the tool says so), `prod_name_regex`, `addon_order`, `poll_seconds`, `timeouts_seconds`.

## Tests

```
python tests/test_engine.py                      # engine, gates, guardrails, failures (simulator)
python tests/test_aws_adapter.py [path-to-aws]   # command shapes against a fake CLI; pass a real aws to replay syntax
python ui/server.py --sim --sim-speed 0.05 &     # then:
node tests/ui_smoke.js                           # browser test of the UI (needs Node and Playwright)
```

## Limits to know about

- **Not yet run against a real AWS account.** Command syntax was replayed through the real AWS CLI without a network, and the logic through fake CLIs. A first real run on a non-production cluster, pre-check only, is the next step.
- The second approver is a name typed by the same person at the same keyboard. It is a process control, not a technical one.
- The snapshot holds EKS settings (cluster, add-ons, node groups). It does not hold workloads or volumes.
- Add-on updates use `--resolve-conflicts NONE`, so a customised add-on can fail rather than be overwritten.
- EKS may reject a node group that is too many minor versions behind. The pre-check flags this.
- Self-managed nodes, Karpenter and Fargate are not upgraded. Custom-AMI node groups are reported, not changed.
- The kubectl post-check is best-effort and shows a warning if kubectl is missing or has no access.
- `agent/knowledge.py` (an approved-knowledge learning loop) is parked and not wired in.
- `showcase.html` is a simulation for demos. Rebuild it with `python tools/build_showcase.py`.
