"""Tamper-evident audit log: every line carries the hash of the previous line."""
import hashlib, json, os, time


class Audit:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.prev = "GENESIS"
        if os.path.exists(path):
            with open(path) as f:
                for line in f:
                    self.prev = json.loads(line)["hash"]

    def log(self, user, cluster, action, detail=None):
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "user": user,
               "cluster": cluster, "action": action, "detail": detail or {},
               "prev": self.prev}
        rec["hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()
        with open(self.path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        self.prev = rec["hash"]

    @staticmethod
    def verify(path):
        prev = "GENESIS"
        with open(path) as f:
            for n, line in enumerate(f, 1):
                rec = json.loads(line)
                h = rec.pop("hash")
                if rec["prev"] != prev or hashlib.sha256(
                        json.dumps(rec, sort_keys=True).encode()).hexdigest() != h:
                    return False, n
                prev = h
        return True, None
