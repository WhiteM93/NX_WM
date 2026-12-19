# -*- coding: utf-8 -*-
# ***************************************************************************
# ai_3ax_post.py - FreeCAD CAM postprocessor (Fanuc 3-axis) in the style of
# the NX post NX_WM "1.ai_3ax".  FreeCAD 26.3.
#
# Works in both FreeCAD flows:
#   * legacy flow (Job without Machine, GUI "Post process"): export()
#   * machine flow (Job with Machine): export2()
# Select it as post "ai_3ax".
# ***************************************************************************
import re

import FreeCAD
import Path

from Path.Post.scripts.fanuc_post import FanucPost

# No POST_TYPE = "machine": Jobs without a Machine list only legacy-classified posts,
# and the class-based export() below works in that legacy flow too.

# ----------------------------- settings ------------------------------------
DEFAULTS = {
    "safe_z": 1.0,          # G0 XY below this Z (current Z) -> G1 F<rapid_feed>
    "rapid_feed": 3000.0,   # feed for those converted rapids
    "plunge_feed": 600.0,   # feed for G0 down below Z0 (thread mill entry etc.)
    "fix_rapids": True,
    "keep_comments": True,  # keep operation comments (transliterated)
    "preselect": True,      # Tnn preselect line after Tnn M6
    "optional_stop": True,  # M1 after tool change
    "fixture": "",          # "" = from job Fixtures, else e.g. G54
    "prefix": "",           # optional prefix for operation names, e.g. U1_
}

TRANSLIT = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "E", "Ж": "ZH",
    "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M", "Н": "N", "О": "O",
    "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U", "Ф": "F", "Х": "KH", "Ц": "TS",
    "Ч": "CH", "Ш": "SH", "Щ": "SCH", "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "YU",
    "Я": "YA", "№": "N", "Ø": "D", "×": "X", "°": "DEG",
}


def translit(s):
    out = []
    for ch in s:
        if ord(ch) < 128:
            out.append(ch)
            continue
        up = ch.upper()
        if up in TRANSLIT:
            t = TRANSLIT[up]
            out.append(t if ch.isupper() else t.lower())
        else:
            out.append("_")
    return "".join(out).replace("(", "[").replace(")", "]").rstrip("]")


def fxy(v):
    """X/Y/I/J: 3 decimals, trailing zeros stripped, leading zero stripped, 0 -> 0.0"""
    s = "%.3f" % v
    s = s.rstrip("0")
    if s.endswith("."):
        s += "0"
    if s.startswith("0."):
        s = s[1:]
    elif s.startswith("-0."):
        s = "-" + s[2:]
    if s in ("-.0", ".0"):
        s = "0.0"
    return s


def fz(v):
    """Z: 4 decimals, trailing zeros stripped down to 1 decimal, leading zero stripped"""
    s = "%.4f" % v
    ip, dp = s.split(".")
    dp = dp.rstrip("0")
    if not dp:
        dp = "0"
    s = ip + "." + dp
    if s.startswith("0."):
        s = s[1:]
    elif s.startswith("-0."):
        s = "-" + s[2:]
    if s == "-.0":
        s = ".0"
    return s


def fnum(v):
    s = "%.3f" % v
    s = s.rstrip("0")
    if s.endswith("."):
        s += "0"
    return s


WORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")
AXES = ("X", "Y", "Z", "A", "B", "C", "I", "J", "K", "R", "Q", "P", "F", "S", "H", "T")


def parse(line):
    """Return (g/m codes list, dict of words, comment or None)."""
    comment = None
    m = re.match(r"^\s*\((.*)\)\s*$", line)
    if m:
        return [], {}, m.group(1)
    codes, words = [], {}
    for a, v in WORD.findall(line.upper()):
        if a in ("G", "M"):
            codes.append((a, float(v)))
        else:
            words[a] = float(v)
    return codes, words, None


def gname(v):
    if v == int(v):
        return "G%02d" % int(v)
    return "G%g" % v


class Rewriter(object):
    def __init__(self, cfg, fixture="G54"):
        self.cfg = cfg
        self.fixture = fixture

    # ---- parse FreeCAD output into operations ------------------------------
    def split_ops(self, text):
        ops = []
        cur = None
        for raw in text.replace("\r", "").split("\n"):
            ln = raw.strip()
            if not ln:
                continue
            m = re.match(r"^\((?:BEGIN|Begin) operation:\s*(.*)\)$", ln)
            if m:
                cur = {"name": m.group(1).strip(), "lines": []}
                continue
            if re.match(r"^\((?:FINISH|Finish) operation:.*\)$", ln):
                if cur is not None:
                    ops.append(cur)
                cur = None
                continue
            if cur is not None:
                cur["lines"].append(ln)
        return ops

    def tool_info(self, op):
        t = None
        s = None
        name = op["name"]
        for ln in op["lines"]:
            m = re.match(r"^M0?6\s*T(\d+)", ln)
            if m:
                t = int(m.group(1))
            m = re.match(r"^M0?3\s*S(\d+)|^S(\d+)\s*M0?3", ln)
            if m:
                s = int(m.group(1) or m.group(2))
        nm = name
        m = re.match(r"^T\d+\s+(.*)$", nm)
        if m:
            nm = m.group(1)
        nm = re.sub(r"\s+F\d+(\.\d+)?$", "", nm)
        return t, s, nm

    def run(self, text):
        ops = self.split_ops(text)
        # attach tool controllers to following operations
        seq = []  # list of dict(name, tool, tname, spindle, lines)
        cur_tool = None
        cur_tname = ""
        cur_s = None
        tools_used = {}
        for op in ops:
            if op["name"].lower().startswith("fixture"):
                continue
            if any(re.match(r"^M0?6\s*T\d+", l) for l in op["lines"]):
                t, s, nm = self.tool_info(op)
                if t is not None:
                    cur_tool = t
                if s is not None:
                    cur_s = s
                cur_tname = nm
                tools_used.setdefault(cur_tool, cur_tname)
                continue
            seq.append({"name": op["name"], "tool": cur_tool, "tname": cur_tname,
                        "spindle": cur_s, "lines": op["lines"]})
        if not seq:
            return "%\nM30\n%\n"

        # tool change points
        for i, o in enumerate(seq):
            o["tc"] = (i == 0) or (o["tool"] != seq[i - 1]["tool"])
        tc_idx = [i for i, o in enumerate(seq) if o["tc"]]

        out = ["%"]
        out.append("(TOOL LIST)")
        for t in sorted(k for k in tools_used if k is not None):
            out.append("(T%d - %s  %s)" % (t, translit(tools_used[t]), self.fixture))
        out.append("G91 G28 Z0.")
        out.append("G91 G28 Y0.0")
        out.append("G40 G17 G49 G80")

        self.pos = {"X": None, "Y": None, "Z": None}
        for i, o in enumerate(seq):
            out.extend(self.emit_op(o, seq, i, tc_idx))

        out.append("M05")
        out.append("G91 G28 Z0.")
        out.append("G91 G28 Y0.0")
        out.append("G49")
        first_t = seq[0]["tool"]
        if self.cfg["preselect"] and first_t is not None:
            out.append("T%02d" % first_t)
        out.append("M30")
        out.append("%")
        return "\r\n".join(out) + "\r\n"

    # ---- one operation -------------------------------------------------------
    def emit_op(self, o, seq, i, tc_idx):
        cfg = self.cfg
        res = []
        res.append("(OPERATION NAME: %s%s)" % (cfg["prefix"], translit(o["name"])))
        if o["tc"] and o["tool"] is not None:
            res.append("T%02d M6 (TOOL NAME: %s)" % (o["tool"], translit(o["tname"])))
            if cfg["preselect"]:
                nxt = [k for k in tc_idx if k > i]
                nt = seq[nxt[0]]["tool"] if nxt else seq[0]["tool"]
                if nt is not None and nt != o["tool"]:
                    res.append("T%02d" % nt)

        body, comments_first = self.prepare_body(o)
        # first XY of the operation
        fx = fy = None
        for b in body:
            if b["kind"] == "move" or b["kind"] == "cycle":
                if fx is None and "X" in b["w"]:
                    fx = b["w"]["X"]
                if fy is None and "Y" in b["w"]:
                    fy = b["w"]["Y"]
            if fx is not None and fy is not None:
                break
        # clearance Z: first rapid Z > 0 before any cutting, else last known
        clear = None
        for b in body:
            if b["kind"] == "move" and b["g"] == 0 and "Z" in b["w"] and b["w"]["Z"] > 0 \
                    and "X" not in b["w"] and "Y" not in b["w"]:
                clear = b["w"]["Z"]
                break
            if b["kind"] == "cycle" or (b["kind"] == "move" and b["g"] != 0):
                break
        if clear is None:
            clear = self.pos["Z"] if self.pos["Z"] and self.pos["Z"] > 0 else 10.0

        res.append("G90 %s" % self.fixture)
        if fx is not None or fy is not None:
            s = "G00"
            if fx is not None:
                s += " X" + fxy(fx)
            if fy is not None:
                s += " Y" + fxy(fy)
            res.append(s)
            if fx is not None:
                self.pos["X"] = fx
            if fy is not None:
                self.pos["Y"] = fy
        if o["tc"] and cfg["optional_stop"]:
            res.append("M1")
        sp = "S%d M03" % o["spindle"] if o["spindle"] else None
        g43 = "G43 Z%s H%02d M08" % (fz(clear), o["tool"] or 0)
        if o["tc"]:
            if sp:
                res.append(sp)
            res.append(g43)
        else:
            res.append(g43)
            if sp:
                res.append(sp)
        self.pos["Z"] = clear

        res.extend(self.emit_body(body, clear, fx, fy))
        res.append("M09")
        return res

    # ---- body preparation: parse, drop aux codes, apply rapid fixes ---------
    def prepare_body(self, o):
        body = []
        modal_g = None
        for ln in o["lines"]:
            codes, w, comment = parse(ln)
            if comment is not None:
                c = comment.strip()
                if not self.cfg["keep_comments"]:
                    continue
                if re.match(r"^(Machine units|Begin|Finish|Coolant|Exported|Post Processor)", c, re.I):
                    continue
                if re.match(r"^T\d+\s", c):
                    continue
                if c == o["name"]:
                    continue
                body.append({"kind": "comment", "text": translit(c)})
                continue
            gs = [v for a, v in codes if a == "G"]
            ms = [v for a, v in codes if a == "M"]
            # drop spindle/coolant/tool codes: emitted by the operation header
            motion = None
            for g in gs:
                if g in (0, 1, 2, 3) or (73 <= g <= 89 and g != 80):
                    motion = g
            if motion is None and not gs and w and modal_g is not None and \
                    any(k in w for k in ("X", "Y", "Z", "I", "J", "K")):
                motion = modal_g
            if motion is None:
                # G80, G98, G90 etc: keep G80 only
                if 80 in gs:
                    body.append({"kind": "g80"})
                    modal_g = None
                continue
            modal_g = motion if motion != 80 else None
            if motion in (0, 1, 2, 3):
                body.append({"kind": "move", "g": int(motion), "w": w})
            else:
                body.append({"kind": "cycle", "g": motion, "w": w})
        if self.cfg["fix_rapids"]:
            body = self.fix_rapids(body)
        return body, None

    def fix_rapids(self, body):
        cfg = self.cfg
        out = []
        z = self.pos["Z"] if self.pos["Z"] is not None else 50.0
        for b in body:
            if b["kind"] == "move" and b["g"] == 0:
                w = b["w"]
                if "Z" in w and w["Z"] < 0.0 and z > w["Z"] and "X" not in w and "Y" not in w:
                    # rapid plunge below Z0 (e.g. thread mill entry) -> G1
                    nb = {"kind": "move", "g": 1, "w": dict(w)}
                    nb["w"]["F"] = cfg["plunge_feed"]
                    out.append(nb)
                    z = w["Z"]
                    continue
                if ("X" in w or "Y" in w) and "Z" not in w and z < cfg["safe_z"]:
                    nb = {"kind": "move", "g": 1, "w": dict(w)}
                    nb["w"]["F"] = cfg["rapid_feed"]
                    out.append(nb)
                    continue
            if b["kind"] == "move" and "Z" in b["w"]:
                z = b["w"]["Z"]
            elif b["kind"] == "cycle" and "R" in b["w"]:
                z = b["w"]["R"]
            out.append(b)
        return out

    # ---- body output ---------------------------------------------------------
    def emit_body(self, body, clear, fx, fy):
        res = []
        modal = None
        last = {"X": self.pos["X"], "Y": self.pos["Y"], "Z": self.pos["Z"]}
        feed = None
        arc_ij = {}
        cyc = None
        cycw = {}
        skipped_clear = False
        first_xy_pending = True
        for b in body:
            k = b["kind"]
            if k == "comment":
                res.append("(%s)" % b["text"])
                continue
            if k == "g80":
                if cyc is not None:
                    res.append("G80")
                    cyc = None
                    modal = None
                continue
            w = b["w"]
            if k == "cycle":
                g = b["g"]
                s = ""
                if cyc != g:
                    s = gname(g)
                parts = [s] if s else []
                for a in ("X", "Y"):
                    if a in w:
                        parts.append(a + fxy(w[a]))
                        last[a] = w[a]
                for a, fn in (("Z", fz), ("R", fxy), ("Q", fnum), ("P", fnum)):
                    if a in w and (cyc != g or a not in cycw or abs(cycw[a] - w[a]) > 1e-7):
                        parts.append(a + fn(w[a]))
                    if a in w:
                        cycw[a] = w[a]
                if "F" in w and (cyc != g or feed != w["F"]):
                    parts.append("F" + fnum(w["F"]).rstrip("0").rstrip(".") + ".")
                    feed = w["F"]
                if cyc != g and "F" not in w and feed is not None:
                    parts.append("F" + ("%g" % feed) + ("" if feed != int(feed) else "."))
                cyc = g
                modal = None
                res.append(" ".join(parts))
                first_xy_pending = False
                continue
            if cyc is not None:
                res.append("G80")
                cyc = None
            g = b["g"]
            # skip the leading clearance move (already in G43) and the header XY
            if first_xy_pending and g == 0:
                only_z = "Z" in w and "X" not in w and "Y" not in w
                if only_z and not skipped_clear and abs(w["Z"] - clear) < 1e-6:
                    skipped_clear = True
                    continue
                if ("X" in w or "Y" in w) and "Z" not in w and \
                        ("X" not in w or fx is None or abs(w["X"] - fx) < 1e-6) and \
                        ("Y" not in w or fy is None or abs(w["Y"] - fy) < 1e-6):
                    first_xy_pending = False
                    continue
            first_xy_pending = False
            parts = []
            if modal != g:
                parts.append(gname(g))
            moved = False
            changed_g = modal != g
            for a in ("X", "Y"):
                if a in w and (last[a] is None or abs(w[a] - last[a]) > 1e-7):
                    parts.append(a + fxy(w[a]))
                    moved = True
                if a in w:
                    last[a] = w[a]
            if "Z" in w and (last["Z"] is None or abs(w["Z"] - last["Z"]) > 1e-7):
                parts.append("Z" + fz(w["Z"]))
                moved = True
            if "Z" in w:
                last["Z"] = w["Z"]
            if g in (2, 3):
                for a in ("I", "J"):
                    v = w.get(a, 0.0)
                    if changed_g or a not in arc_ij or abs(arc_ij[a] - v) > 1e-7:
                        parts.append(a + fxy(v))
                    arc_ij[a] = v
                moved = True
            else:
                arc_ij.clear()
            newfeed = None
            if g != 0 and "F" in w and (feed is None or abs(w["F"] - feed) > 1e-6):
                fv = w["F"]
                parts.append("F" + (("%d." % int(fv)) if fv == int(fv) else fnum(fv)))
                newfeed = fv
            if not moved:
                # stroka ne vyvoditsya (nulevoe peremeshchenie) - podachu ne zapominat'
                continue
            if newfeed is not None:
                feed = newfeed
            modal = g
            res.append(" ".join(parts))
        if cyc is not None:
            res.append("G80")
        self.pos.update(last)
        return res


class Ai_3Ax(FanucPost):
    """FreeCAD post in the style of NX post NX_WM 1.ai_3ax (Fanuc 3-axis)."""

    def __init__(self, job, tooltip=None, tooltipargs=None, units="Metric"):
        super().__init__(job=job,
                         tooltip=tooltip or "NX_WM ai_3ax style Fanuc post",
                         tooltipargs=tooltipargs or [], units=units)

    def _cfg(self):
        cfg = dict(DEFAULTS)
        args = ""
        try:
            args = self._job.PostProcessorArgs or ""
        except Exception:
            args = ""
        for m in re.finditer(r"--ai3-([\w-]+)(?:=(\S+))?", args):
            key = m.group(1).replace("-", "_")
            if key not in cfg:
                continue
            v = m.group(2)
            if isinstance(cfg[key], bool):
                cfg[key] = (v is None) or v.lower() not in ("0", "false", "no", "off")
            elif isinstance(cfg[key], float):
                cfg[key] = float(v)
            else:
                cfg[key] = v or ""
        return cfg

    def _fixture(self):
        cfg = self._cfg()
        if cfg["fixture"]:
            return cfg["fixture"]
        try:
            fx = list(self._job.Fixtures)
            if fx:
                return fx[0]
        except Exception:
            pass
        return "G54"

    def _rewrite(self, sections):
        if not sections:
            return sections
        rw = Rewriter(self._cfg(), self._fixture())
        return [(name, rw.run(code)) for name, code in sections]

    def export(self):
        return self._rewrite(super().export())

    def export2(self):
        return self._rewrite(super().export2())


# aliases
Ai3Ax = Ai_3Ax
AI_3AX = Ai_3Ax


def export(objectslist, filename, argstring):
    raise RuntimeError("ai_3ax_post is a class-based post; use Ai_3Ax")
