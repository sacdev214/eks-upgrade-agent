"""Knowledge base = the agent's ONLY source of judgement.

approved.json : rules humans have reviewed. The engine applies these.
proposed.jsonl: lessons the agent noticed during runs. Never applied until a
                human approves them (`agent.cli learn --approve ID`).
"""
import json, os, time, hashlib


class KnowledgeBase:
    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.approved_path = os.path.join(root, "approved.json")
        self.proposed_path = os.path.join(root, "proposed.jsonl")
        if not os.path.exists(self.approved_path):
            self._write_approved([])

    # ---- approved rules -------------------------------------------------
    def _read_approved(self):
        with open(self.approved_path) as f:
            return json.load(f)

    def _write_approved(self, rules):
        with open(self.approved_path, "w") as f:
            json.dump(rules, f, indent=2)

    def rules_for(self, target_version):
        """Rules whose `applies_to` matches the target (or '*')."""
        return [r for r in self._read_approved()
                if r["applies_to"] in ("*", target_version)]

    # ---- learning loop --------------------------------------------------
    def propose(self, lesson, applies_to, severity, source):
        lid = hashlib.sha1(f"{lesson}|{applies_to}".encode()).hexdigest()[:8]
        if any(p["id"] == lid for p in self.proposed()):
            return lid
        if any(r["id"] == lid for r in self._read_approved()):
            return lid
        rec = {"id": lid, "message": lesson, "applies_to": applies_to,
               "severity": severity, "source": source,
               "proposed_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with open(self.proposed_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return lid

    def proposed(self):
        if not os.path.exists(self.proposed_path):
            return []
        with open(self.proposed_path) as f:
            return [json.loads(l) for l in f if l.strip()]

    def approve(self, lid, reviewer):
        items = self.proposed()
        hit = next((p for p in items if p["id"] == lid), None)
        if not hit:
            raise KeyError(lid)
        hit["approved_by"] = reviewer
        hit["approved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        rules = self._read_approved()
        rules.append(hit)
        self._write_approved(rules)
        with open(self.proposed_path, "w") as f:
            for p in items:
                if p["id"] != lid:
                    f.write(json.dumps(p) + "\n")
        return hit

    def reject(self, lid):
        items = [p for p in self.proposed() if p["id"] != lid]
        with open(self.proposed_path, "w") as f:
            for p in items:
                f.write(json.dumps(p) + "\n")
