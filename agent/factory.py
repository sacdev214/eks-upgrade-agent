"""Builds an Engine for the CLI and the web server."""
import getpass, json, os

from .adapters import AwsAdapter, SimAdapter, SimWorld
from .audit import Audit
from .engine import Engine, FileHistory

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = ROOT                      # where audit/, reports/, snapshots/ and kb/ live


def load_policy():
    with open(os.path.join(ROOT, "policy.json")) as f:
        return json.load(f)


def make_engine(approver, profile, cluster, region, world=None, user=None, policy=None):
    policy = policy or load_policy()
    if world is not None:
        adapter, history = SimAdapter(world, profile, region, cluster), world.history
    else:
        adapter = AwsAdapter(profile, region, cluster, poll_seconds=policy.get("poll_seconds", 30), timeouts=policy.get("timeouts_seconds"))
        history = FileHistory(os.path.join(DATA, "kb", "insight_history"))
    return Engine(adapter, policy, Audit(os.path.join(DATA, "audit", "audit.jsonl")), approver, user or getpass.getuser(),
                  history, os.path.join(DATA, "reports"), os.path.join(DATA, "snapshots"))


def list_profiles(world=None):
    return SimAdapter.list_profiles(world) if world is not None else AwsAdapter.list_profiles()
