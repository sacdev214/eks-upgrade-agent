"""Minimal PDF writer (standard library only). Helvetica base-14 fonts, A4, tables with coloured status cells, page footer."""
import re
import zlib

W, H, M = 595, 842, 40
_HW = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + [278, 278, 584, 584, 584, 556, 1015,
       667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611,
       278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278,
       556, 500, 722, 500, 500, 500, 334, 260, 334, 584]
_SUB = {"·": "-", "→": "to", "–": "-", "—": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "…": "...", "≥": ">=", "≤": "<=", "\u00a0": " "}
GREEN, AMBER, RED, GREY, INK, MUTE = (0.11, 0.48, 0.24), (0.56, 0.37, 0.0), (0.77, 0.16, 0.11), (0.4, 0.4, 0.4), (0.07, 0.13, 0.16), (0.35, 0.42, 0.46)
STATUS = {"PASSING": GREEN, "PASS": GREEN, "done": GREEN, "approved": GREEN, "NO": GREEN, "Yes": AMBER, "No": GREEN,
          "WARNING": AMBER, "WARN": AMBER, "manual": AMBER, "ERROR": RED, "FAIL": RED, "failed": RED, "rejected": RED}


def clean(s):
    s = str(s if s is not None else "")
    s = "".join(_SUB.get(c, c) for c in s)
    return s.encode("latin-1", "replace").decode("latin-1").replace("\n", " ")


def width(s, size, bold=False):
    w = sum(_HW[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in s)
    return w * size / 1000 * (1.06 if bold else 1)


def wrap(s, size, maxw, bold=False):
    out, line = [], ""
    for word in re.split(r"(?<=[ /,;])", clean(s)):
        if line and width(line + word, size, bold) > maxw:
            out.append(line.rstrip())
            line = word
        else:
            line += word
        while width(line, size, bold) > maxw and len(line) > 1:          # a single very long token
            k = len(line)
            while k > 1 and width(line[:k], size, bold) > maxw:
                k -= 1
            out.append(line[:k])
            line = line[k:]
    out.append(line.rstrip())
    return out or [""]


def esc(s):
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class Doc:
    def __init__(self):
        self.pages, self.y = [], 0
        self.new_page()

    def new_page(self):
        self.pages.append([])
        self.y = H - M - 10

    def _put(self, op):
        self.pages[-1].append(op)

    def text(self, x, y, s, size=9, bold=False, color=INK):
        self._put(f"BT /F{2 if bold else 1} {size} Tf {color[0]:.2f} {color[1]:.2f} {color[2]:.2f} rg {x:.1f} {y:.1f} Td ({esc(clean(s))}) Tj ET")

    def rect(self, x, y, w, h, color):
        self._put(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg {x:.1f} {y:.1f} {w:.1f} {h:.1f} re f")

    def line(self, y, color=(0.8, 0.85, 0.87)):
        self._put(f"{color[0]:.2f} {color[1]:.2f} {color[2]:.2f} RG 0.5 w {M} {y:.1f} m {W - M} {y:.1f} l S")

    def need(self, h):
        if self.y - h < M + 20:
            self.new_page()

    def para(self, s, size=9, bold=False, color=INK, indent=0, gap=3):
        for ln in wrap(s, size, W - 2 * M - indent, bold):
            self.need(size + 3)
            self.text(M + indent, self.y, ln, size, bold, color)
            self.y -= size + 3
        self.y -= gap

    def heading(self, s):
        self.need(40)
        self.y -= 8
        self.text(M, self.y, s, 12, True)
        self.y -= 5
        self.line(self.y)
        self.y -= 14

    def table(self, cols, rows, status_col=None, hl=None):
        """cols: [(title, width_fraction)]. rows: list of lists of strings."""
        tw = W - 2 * M
        ws = [tw * f for _, f in cols]
        size = 8

        def draw_head():
            self.need(24)
            self.rect(M, self.y - 4, tw, 14, (0.93, 0.95, 0.96))
            x = M
            for (t, _), w in zip(cols, ws):
                self.text(x + 3, self.y, t, 7.5, True, MUTE)
                x += w
            self.y -= 16
        draw_head()
        for ri, r in enumerate(rows):
            cells = [wrap(c, size, w - 6) for c, w in zip(r, ws)]
            h = max(len(c) for c in cells) * (size + 2.5) + 4
            if self.y - h < M + 20:
                self.new_page()
                draw_head()
            if hl and hl[ri]:
                self.rect(M, self.y - h + size + 1, tw, h, (0.99, 0.95, 0.85))
            x = M
            for ci, (c, w) in enumerate(zip(cells, ws)):
                col = INK
                if status_col is not None and ci == status_col:
                    col = STATUS.get(r[ci].split(":")[0], INK)
                yy = self.y
                for ln in c:
                    self.text(x + 3, yy, ln, size, col is not INK, col)
                    yy -= size + 2.5
                x += w
            self.y -= h
            self.line(self.y + size + 1)
        self.y -= 6

    def bytes(self):
        objs = []

        def add(b):
            objs.append(b)
            return len(objs)
        cat, pages_id = add(None), add(None)
        f1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        f2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        kids, n = [], len(self.pages)
        for i, ops in enumerate(self.pages):
            ops = ops + [f"0.35 0.42 0.46 rg BT /F1 7.5 Tf {M} 24 Td (EKS upgrade report) Tj ET",
                         f"BT /F1 7.5 Tf {W - M - 50} 24 Td (Page {i + 1} of {n}) Tj ET"]
            data = zlib.compress("\n".join(ops).encode("latin-1", "replace"))
            c = add(b"<< /Filter /FlateDecode /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
            p = add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {W} {H}] /Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> /Contents {c} 0 R >>".encode())
            kids.append(p)
        objs[cat - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
        objs[pages_id - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
        out, offs = bytearray(b"%PDF-1.4\n"), []
        for i, o in enumerate(objs, 1):
            offs.append(len(out))
            out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
        x = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        for o in offs:
            out += f"{o:010d} 00000 n \n".encode()
        out += f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
        return bytes(out)


def build_pdf(d):
    doc = Doc()
    doc.text(M, doc.y, d["title"], 18, True)
    doc.y -= 20
    doc.para(f"{d['from']} to {d['to']} ({d['mode']})  |  profile {d['profile']}  |  account {d['account']}  |  region {d['region']}", 9, color=MUTE)
    doc.para(f"Generated {d['generated']} by {d['user']}", 9, color=MUTE, gap=6)
    if d.get("status") and d["status"] != "idle":
        col = GREEN if d["status"] == "done" else RED if d["status"] in ("failed", "blocked") else AMBER
        doc.para(f"Status: {d['status']}. {d['outcome']}", 10, True, col)
    s = d["summary"]
    doc.heading("Summary")
    doc.para(s["headline"], 10)
    doc.heading("Components")
    doc.table([("Component", .22), ("Current version", .25), ("Target version", .25), ("Behind", .14), ("Upgrade needed", .14)],
              [[f"{c['name']} ({c['kind']})", c["current"], c["target"], c["behind"], "Yes" if c["upgrade"] else "No"] for c in d["components"]], status_col=4)
    doc.heading("EKS Upgrade Insights for the target version")
    if d["insights"]:
        doc.table([("Insight", .27), ("Status", .11), ("What it found", .42), ("Since last run", .20)],
                  [[i["name"], i["status"], i["reason"] + (f" Recommendation: {i['rec']}" if i.get("rec") else ""),
                    "first run" if i["changed"] is None else ("CHANGED from " + str(i["previous"]) if i["changed"] else "no change")] for i in d["insights"]],
                  status_col=1, hl=[i["highlight"] for i in d["insights"]])
    else:
        doc.para("EKS returned no Upgrade Insights for this version.")
    if d["steps"]:
        doc.heading("Upgrade log")
        doc.table([("Stage", .16), ("Component", .24), ("From", .22), ("To", .22), ("Result", .16)],
                  [[x["stage"].title(), x["name"], x["from"], x["to"], x["state"] + (": " + x["note"] if x["state"] == "failed" and x["note"] else "")] for x in d["steps"]], status_col=4)
    if d["postcheck"]:
        doc.heading("Post-check")
        doc.table([("Check", .34), ("Result", .12), ("Detail", .54)], [[c["name"], c["status"], c["detail"]] for c in d["postcheck"]], status_col=1)
    doc.heading("Approvals")
    if d["approvals"]:
        doc.table([("Gate", .08), ("Decision point", .52), ("Decision", .15), ("By", .25)],
                  [[a["gate"], a["title"], "approved" if a["approved"] else "rejected", a["by"] + (f" + {a['second']}" if a["second"] else "")] for a in d["approvals"]], status_col=2)
    else:
        doc.para("No approvals recorded yet.")
    doc.heading("Where the run stopped")
    doc.para(d["where_stopped"])
    doc.heading("Rollback strategy")
    for x in d["rollback"]:
        doc.para("- " + x, 9, indent=6)
    doc.heading("Notes")
    for n in d["notes"]:
        doc.para("- " + n, 9, indent=6)
    return doc.bytes()
