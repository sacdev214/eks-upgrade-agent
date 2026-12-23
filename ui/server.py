#!/usr/bin/env python3
"""Local web UI for the EKS upgrade agent. Binds to 127.0.0.1 only.

  python ui/server.py                                  # real AWS, using your local profiles
  python ui/server.py --sim                            # simulator, nothing real is touched
  python ui/server.py --sim --sim-fail addon:vpc-cni --sim-speed 0.3
"""
import argparse, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from agent.adapters import AwsError, SimWorld
from agent.audit import Audit
from agent.factory import list_profiles, load_policy, make_engine

ARGS = None
POLICY = load_policy()
WORLD = None
S = {"engine": None, "decision": None, "evt": threading.Event()}
BUSY = threading.Lock()
EMPTY = {"validation": {"state": "idle", "steps": []}, "stages": [], "events": [], "components": [], "insights": [], "summary": None, "gate": None,
         "status": "idle", "notes": [], "steps": [], "postcheck": [], "approvals": [], "calls": 0, "writes": 0, "outcome": "", "target": None,
         "continue_to": None, "report_ready": False, "report_pdf": None, "report_md": None, "snapshot": None, "hops": [], "prod": {}}


def approver(gate):
    S["evt"].clear()
    S["evt"].wait()
    return S["decision"]


def in_thread(fn, *a):
    def run():
        with BUSY:
            try:
                fn(*a)
            except Exception as e:                       # never leave the UI waiting on a dead thread
                eng = S["engine"]
                if eng:
                    eng.status = "failed"
                    eng.outcome = f"Unexpected error: {type(e).__name__}: {e}"
                    eng.emit("fail", eng.outcome)
    threading.Thread(target=run, daemon=True).start()


class H(BaseHTTPRequestHandler):
    def _ok_origin(self):
        host, origin = self.headers.get("Host", ""), self.headers.get("Origin")
        good = {f"127.0.0.1:{ARGS.port}", f"localhost:{ARGS.port}"}
        return host in good and (origin is None or origin.replace("http://", "") in good)

    def _send(self, body, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, default=str).encode(), "application/json", code)

    def do_GET(self):
        if not self._ok_origin():
            return self._json({"error": "forbidden origin"}, 403)
        e = S["engine"]
        if self.path == "/api/state":
            snap = e.snapshot() if e else dict(EMPTY)
            snap["config"] = {"simulator": ARGS.sim, "region": POLICY["default_region"], "busy": BUSY.locked()}
            return self._json(snap)
        if self.path == "/api/profiles":
            try:
                return self._json({"profiles": list_profiles(WORLD), "simulator": ARGS.sim})
            except AwsError as ex:
                return self._json({"profiles": [], "error": str(ex)})
        if self.path == "/api/report.pdf":
            if not e or not e.summary:
                return self._json({"error": "Run a pre-check first"}, 409)
            return self._send(e.pdf_bytes(), "application/pdf", 200,
                              {"Content-Disposition": f'attachment; filename="{e.cluster}-eks-upgrade-report.pdf"'})
        if self.path == "/api/audit/verify":
            p = os.path.join(ROOT, "audit", "audit.jsonl")
            ok, at = Audit.verify(p) if os.path.exists(p) else (True, None)
            return self._json({"ok": ok, "broken_at": at})
        if self.path.split("?")[0] not in ("/", "/index.html"):
            return self._json({"error": "not found"}, 404)
        html = open(os.path.join(HERE, "index.html"), encoding="utf-8").read()
        self._send(html.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        if not self._ok_origin():
            return self._json({"error": "forbidden origin"}, 403)
        if "application/json" not in self.headers.get("Content-Type", ""):
            return self._json({"error": "JSON required"}, 415)
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._json({"error": "bad JSON"}, 400)
        e = S["engine"]
        if self.path == "/api/validate":
            if BUSY.locked():
                return self._json({"ok": False, "error": "A run is in progress"}, 409)
            profile, cluster = str(d.get("profile", "")).strip(), str(d.get("cluster", "")).strip()
            region = str(d.get("region", "")).strip() or POLICY["default_region"]
            S["engine"] = make_engine(approver, profile, cluster, region, WORLD)
            in_thread(S["engine"].validate, profile, cluster, region)
        elif self.path == "/api/run":
            if not e or BUSY.locked():
                return self._json({"ok": False, "error": "Not ready"}, 409)
            in_thread(e.run, str(d.get("target", "")), d.get("final_target") or None)
        elif self.path == "/api/decide":
            if not e or not e.gate_info:
                return self._json({"ok": False, "error": "No approval is pending"}, 409)
            S["decision"] = {"approved": bool(d.get("approve")), "second": str(d.get("second", "")), "confirm": str(d.get("confirm", ""))}
            S["evt"].set()
        elif self.path == "/api/stop":
            if e and BUSY.locked():
                e.stop()
        else:
            return self._json({"error": "not found"}, 404)
        return self._json({"ok": True})

    def log_message(self, *a):
        pass


def main():
    global ARGS, WORLD
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--sim", action="store_true")
    ap.add_argument("--sim-fail", default="")
    ap.add_argument("--sim-speed", type=float, default=0.25)
    ARGS = ap.parse_args()
    if ARGS.sim:
        WORLD = SimWorld(speed=ARGS.sim_speed, fail=ARGS.sim_fail)
    srv = ThreadingHTTPServer(("127.0.0.1", ARGS.port), H)
    print(f"UI on http://localhost:{ARGS.port}  ({'simulator' if ARGS.sim else 'live AWS, your local profiles'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
