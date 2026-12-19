# -*- coding: utf-8 -*-
# ***************************************************************************
# cutter_ch_post.py - FreeCAD CAM postprocessor for Cutter CH (DDCS V3.1,
# single-tool 3/4-axis CNC) in the style of Siemens NX post "2.Cutter CH"
# (NX_WM_github/2.Cutter CH).  FreeCAD 26.3.
#
# Key features mirrored from NX "2.Cutter CH":
#   * Single-tool machine: NO active M6 / M06 tool changes (tool info in
#     ASCII comment only).
#   * Supports 3-axis (X, Y, Z) and 4th rotary axis (A around X; B/C also
#     preserved if present).
#   * Program header: %, tool comment, G91 G28 Z0.0, G40 G17 G49 G80 G21.
#   * Initial move: G00 G90 G54 X.. Y.., S.. M03, G00 G90 Z..
#   * Program end (exact 2.Cutter CH G59 zero-return sequence):
#       G91 G28 Z0.0
#       G00 G90 G59 X0.0 Y0.0
#       G54
#       M05
#       G49
#       M30
#       %
#   * Pure ASCII (Cyrillic transliterated to Latin), CRLF line endings.
#
# Works in both FreeCAD 26.3 flows:
#   * legacy flow (Job without Machine, GUI "Post process"): export()
#   * machine flow (Job with Machine): export2()
# Select it as post "cutter_ch".
# ***************************************************************************
import math
import re

import FreeCAD
import Path

from Path.Post.scripts.fanuc_post import FanucPost

# No POST_TYPE = "machine": Jobs without a Machine list only legacy-classified
# posts, and the class-based export() below works in that legacy flow too.

# ----------------------------- settings ------------------------------------
DEFAULTS = {
    "fixture": "",          # "" = from job Fixtures (fallback G54)
    "prefix": "",           # optional prefix for operation names
    "g59": True,            # end-of-program return to G59 X0.0 Y0.0 + restore fixture
    "g59_a0": False,        # also return A0.0 on G59 line if 4th axis was used
    "g43": False,           # emit G43 Z.. H.. (off by default for single-tool Cutter CH)
    "keep_comments": True,  # keep operation comments (transliterated to ASCII)
    "fix_rapids": False,    # optional: convert low-Z G0 XY to G1
    "safe_z": 1.0,          # threshold for fix_rapids
    "rapid_feed": 3000.0,   # feed for converted low-Z rapids
    "plunge_feed": 600.0,   # feed for converted rapid plunge below Z0
}

TRANSLIT = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "E", "Ж": "ZH",
    "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M", "Н": "N", "О": "O",
    "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U", "Ф": "F", "Х": "KH", "Ц": "TS",
    "Ч": "CH", "Ш": "SH", "Щ": "SHCH", "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E",
    "Ю": "YU", "Я": "YA", "№": "N", "Ø": "D", "ø": "d", "×": "x", "°": "deg",
    "–": "-", "—": "-", "«": '"', "»": '"',
}


def translit(s):
    out = []
    for ch in s:
        if 32 <= ord(ch) < 127:
            out.append(ch)
            continue
        up = ch.upper()
        if up in TRANSLIT:
            t = TRANSLIT[up]
            out.append(t if ch.isupper() else t.lower())
        else:
            out.append("_")
    return "".join(out).replace("(", "[").replace(")", "]").strip()


def fcoord(v):
    """Coordinate / rotary / arc offset: up to 3 decimals, at least 1 decimal (0 -> 0.0)."""
    if math.isnan(v) or math.isinf(v):
        raise ValueError("Invalid non-finite coordinate value: %r" % (v,))
    if abs(v) < 5e-4:
        return "0.0"
    s = "%.3f" % v
    ip, dp = s.split(".")
    dp = dp.rstrip("0")
    if not dp:
        dp = "0"
    if ip == "-0" and dp == "0":
        return "0.0"
    return ip + "." + dp


def ffeed(v):
    """Feedrate: integer with trailing dot (e.g. 700.), matching NX Feed_MMPM."""
    if math.isnan(v) or math.isinf(v):
        raise ValueError("Invalid non-finite feed value: %r" % (v,))
    if abs(v - round(v)) < 1e-4:
        return "%d." % int(round(v))
    return fcoord(v)


def gname(v):
    if v == int(v):
        return "G%02d" % int(v)
    return "G%g" % v


WORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")


def parse(line):
    """Return (g/m codes list, dict of words, comment or None)."""
    m = re.match(r"^\s*\((.*)\)\s*$", line)
    if m:
        return [], {}, m.group(1)
    codes, words = [], {}
    for a, v in WORD.findall(line.upper()):
        fv = float(v)
        if a in ("G", "M"):
            codes.append((a, fv))
        else:
            words[a] = fv
    return codes, words, None


class Rewriter(object):
    def __init__(self, cfg, fixture="G54"):
        self.cfg = cfg
        self.fixture = fixture
        self.used_a = False
        self.coolant_on = False
        self.cur_spindle = None

    # ---- parse FreeCAD FanucPost output into operations --------------------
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
            m = re.match(r"^M0?6\s*T(\d+)|^T(\d+)\s*M0?6", ln)
            if m:
                t = int(m.group(1) or m.group(2))
            m = re.match(r"^M0?3\s*S(\d+)|^S(\d+)\s*M0?3", ln)
            if m:
                s = int(m.group(1) or m.group(2))
        nm = name
        m = re.match(r"^T\d+[_\s]+(.*)$", nm)
        if m:
            nm = m.group(1)
        nm = re.sub(r"\s+F\d+(\.\d+)?$", "", nm)
        return t, s, nm

    def run(self, text):
        ops = self.split_ops(text)
        seq = []
        cur_tool = None
        cur_tname = ""
        cur_s = None
        tools_used = {}
        for op in ops:
            if op["name"].lower().startswith("fixture"):
                continue
            if any(re.match(r"^(?:M0?6\s*T\d+|T\d+\s*M0?6)", l) for l in op["lines"]):
                t, s, nm = self.tool_info(op)
                if t is not None:
                    cur_tool = t
                if s is not None:
                    cur_s = s
                cur_tname = nm
                tools_used.setdefault(cur_tool, cur_tname)
                continue
            seq.append({
                "name": op["name"],
                "tool": cur_tool,
                "tname": cur_tname,
                "spindle": cur_s,
                "lines": op["lines"],
            })

        if not seq:
            return "%\r\nM30\r\n%\r\n"

        # Program header (modeled on NX 2.Cutter CH PB_start_of_program)
        out = ["%"]
        if tools_used:
            for t in sorted(k for k in tools_used if k is not None):
                out.append("(TOOL NAME: T%d %s)" % (t, translit(tools_used[t])))
            if len([k for k in tools_used if k is not None]) > 1:
                out.append("(WARNING: MULTIPLE TOOLS IN JOB - SINGLE-TOOL MACHINE, NO M6)")
        out.append("G91 G28 Z0.0")
        out.append("G40 G17 G49 G80 G21")

        self.pos = {"X": None, "Y": None, "Z": None, "A": None, "B": None, "C": None}
        self.used_a = False
        self.coolant_on = False
        self.cur_spindle = None

        for i, o in enumerate(seq):
            out.extend(self.emit_op(o, is_first=(i == 0)))

        # Program end (EXACT NX 2.Cutter CH MOM_end_of_program G59 sequence)
        if self.coolant_on:
            out.append("M09")
        out.append("G91 G28 Z0.0")
        if self.cfg["g59"]:
            g59_line = "G00 G90 G59 X0.0 Y0.0"
            if self.cfg["g59_a0"] and self.used_a:
                g59_line += " A0.0"
            out.append(g59_line)
            out.append(self.fixture)
        out.append("M05")
        out.append("G49")
        out.append("M30")
        out.append("%")
        return "\r\n".join(out) + "\r\n"

    # ---- single operation --------------------------------------------------
    def emit_op(self, o, is_first):
        cfg = self.cfg
        res = []
        res.append("(OPERATION NAME: %s%s)" % (cfg["prefix"], translit(o["name"])))

        body, op_has_coolant = self.prepare_body(o)

        # Find initial XY and clearance Z before first cut
        fx = fy = fa = None
        for b in body:
            if b["kind"] in ("move", "cycle"):
                w = b["w"]
                if fa is None and "A" in w and "X" not in w and "Y" not in w and "Z" not in w and fx is None and fy is None:
                    fa = w["A"]
                if fx is None and "X" in w:
                    fx = w["X"]
                if fy is None and "Y" in w:
                    fy = w["Y"]
            if fx is not None and fy is not None:
                break

        clear = None
        for b in body:
            if b["kind"] == "move" and b["g"] == 0 and "Z" in b["w"] and b["w"]["Z"] > 0 \
                    and "X" not in b["w"] and "Y" not in b["w"]:
                clear = b["w"]["Z"]
                break
            if b["kind"] == "cycle" or (b["kind"] == "move" and b["g"] != 0):
                break
        if clear is None:
            clear = self.pos["Z"] if (self.pos["Z"] is not None and self.pos["Z"] > 0) else 10.0

        # Initial XY + fixture move (matches NX 2.Cutter CH end_of_program_1)
        if is_first:
            init_parts = ["G00", "G90", self.fixture]
            if fx is not None:
                init_parts.append("X" + fcoord(fx))
                self.pos["X"] = fx
            if fy is not None:
                init_parts.append("Y" + fcoord(fy))
                self.pos["Y"] = fy
            if fa is not None:
                init_parts.append("A" + fcoord(fa))
                self.pos["A"] = fa
                self.used_a = True
            res.append(" ".join(init_parts))
        else:
            if fx is not None or fy is not None or fa is not None:
                init_parts = ["G00", "G90"]
                if fx is not None and (self.pos["X"] is None or abs(fx - self.pos["X"]) > 1e-7):
                    init_parts.append("X" + fcoord(fx))
                    self.pos["X"] = fx
                if fy is not None and (self.pos["Y"] is None or abs(fy - self.pos["Y"]) > 1e-7):
                    init_parts.append("Y" + fcoord(fy))
                    self.pos["Y"] = fy
                if fa is not None and (self.pos["A"] is None or abs(fa - self.pos["A"]) > 1e-7):
                    init_parts.append("A" + fcoord(fa))
                    self.pos["A"] = fa
                    self.used_a = True
                if len(init_parts) > 2:
                    res.append(" ".join(init_parts))

        # Spindle on (if first op or RPM changed)
        if o["spindle"] and o["spindle"] != self.cur_spindle:
            res.append("S%d M03" % o["spindle"])
            self.cur_spindle = o["spindle"]

        # Initial Z rapid (matches NX 2.Cutter CH initial_move, optional G43)
        if cfg["g43"] and o["tool"] is not None:
            res.append("G43 Z%s H%02d" % (fcoord(clear), o["tool"]))
        else:
            res.append("G00 G90 Z%s" % fcoord(clear))
        self.pos["Z"] = clear

        if op_has_coolant and not self.coolant_on:
            res.append("M08")
            self.coolant_on = True

        res.extend(self.emit_body(body, clear, fx, fy, fa))
        return res

    # ---- body preparation --------------------------------------------------
    def prepare_body(self, o):
        body = []
        modal_g = None
        op_has_coolant = False
        for ln in o["lines"]:
            codes, w, comment = parse(ln)
            if comment is not None:
                c = comment.strip()
                if not self.cfg["keep_comments"]:
                    continue
                if re.match(
                    r"^(Machine units|Begin|Finish|Coolant|Exported|Post Processor|Tool type:|End of step|part \d+)",
                    c, re.I
                ):
                    continue
                if re.match(r"^T\d+[\s_]", c):
                    continue
                if c == o["name"]:
                    continue
                tc = translit(c)
                if tc:
                    body.append({"kind": "comment", "text": tc})
                continue

            gs = [v for a, v in codes if a == "G"]
            ms = [v for a, v in codes if a == "M"]
            if 8 in ms or 7 in ms:
                op_has_coolant = True

            motion = None
            for g in gs:
                if g in (0, 1, 2, 3) or (73 <= g <= 89 and g != 80):
                    motion = g
            if motion is None and not gs and w and modal_g is not None and \
                    any(k in w for k in ("X", "Y", "Z", "A", "B", "C", "I", "J", "K")):
                motion = modal_g
            if motion is None:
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
        return body, op_has_coolant

    def fix_rapids(self, body):
        cfg = self.cfg
        out = []
        z = self.pos["Z"] if self.pos["Z"] is not None else 50.0
        for b in body:
            if b["kind"] == "move" and b["g"] == 0:
                w = b["w"]
                if "Z" in w and w["Z"] < 0.0 and z > w["Z"] and "X" not in w and "Y" not in w and "A" not in w:
                    nb = {"kind": "move", "g": 1, "w": dict(w)}
                    nb["w"]["F"] = cfg["plunge_feed"]
                    out.append(nb)
                    z = w["Z"]
                    continue
                if ("X" in w or "Y" in w) and "Z" not in w and "A" not in w and z < cfg["safe_z"]:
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

    # ---- body output -------------------------------------------------------
    def emit_body(self, body, clear, fx, fy, fa):
        res = []
        modal = 0  # G00 is active from initial_move Z
        last = dict(self.pos)
        feed = None
        cyc = None
        cycw = {}
        skipped_clear = False
        first_xy_pending = True
        first_a_pending = (fa is not None)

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
                parts = [gname(g)] if cyc != g else []
                for a in ("X", "Y"):
                    if a in w:
                        parts.append(a + fcoord(w[a]))
                        last[a] = w[a]
                for a in ("Z", "R", "Q", "P"):
                    if a in w and (cyc != g or a not in cycw or abs(cycw[a] - w[a]) > 1e-7):
                        parts.append(a + fcoord(w[a]))
                    if a in w:
                        cycw[a] = w[a]
                if "F" in w and (cyc != g or feed is None or abs(feed - w["F"]) > 1e-6):
                    parts.append("F" + ffeed(w["F"]))
                    feed = w["F"]
                elif cyc != g and feed is not None:
                    parts.append("F" + ffeed(feed))
                cyc = g
                modal = None
                res.append(" ".join(parts))
                first_xy_pending = False
                first_a_pending = False
                continue

            if cyc is not None:
                res.append("G80")
                cyc = None

            g = b["g"]
            # Skip redundant leading header moves already emitted in emit_op
            if first_a_pending and g == 0 and "A" in w and "X" not in w and "Y" not in w and "Z" not in w:
                if abs(w["A"] - fa) < 1e-6:
                    first_a_pending = False
                    continue
            if first_xy_pending and g == 0:
                only_z = "Z" in w and "X" not in w and "Y" not in w and "A" not in w
                if only_z and not skipped_clear and abs(w["Z"] - clear) < 1e-6:
                    skipped_clear = True
                    continue
                if ("X" in w or "Y" in w) and "Z" not in w and "A" not in w and \
                        ("X" not in w or fx is None or abs(w["X"] - fx) < 1e-6) and \
                        ("Y" not in w or fy is None or abs(w["Y"] - fy) < 1e-6):
                    first_xy_pending = False
                    continue
            first_xy_pending = False
            first_a_pending = False

            parts = []
            if modal != g:
                parts.append(gname(g))

            moved = False
            for a in ("X", "Y", "Z", "A", "B", "C"):
                if a in w:
                    if a == "A":
                        self.used_a = True
                    if last[a] is None or abs(w[a] - last[a]) > 1e-7:
                        parts.append(a + fcoord(w[a]))
                        moved = True
                    last[a] = w[a]

            if g in (2, 3):
                # NX 2.Cutter CH forces I and J on circular moves; K if non-zero
                iv = w.get("I", 0.0)
                jv = w.get("J", 0.0)
                kv = w.get("K", 0.0)
                parts.append("I" + fcoord(iv))
                parts.append("J" + fcoord(jv))
                if abs(kv) > 1e-7:
                    parts.append("K" + fcoord(kv))
                moved = True

            if g != 0 and "F" in w and (feed is None or abs(w["F"] - feed) > 1e-6):
                parts.append("F" + ffeed(w["F"]))
                feed = w["F"]

            if not moved:
                continue

            modal = g
            res.append(" ".join(parts))

        if cyc is not None:
            res.append("G80")
        self.pos.update(last)
        return res


class Cutter_Ch(FanucPost):
    """FreeCAD 26.3 postprocessor for Cutter CH (modeled on NX 2.Cutter CH)."""

    def __init__(self, job, tooltip=None, tooltipargs=None, units="Metric"):
        super().__init__(
            job=job,
            tooltip=tooltip or "Cutter CH (DDCS V3.1, 3/4-axis, G59 end) post",
            tooltipargs=tooltipargs or [],
            units=units,
        )

    def _cfg(self):
        cfg = dict(DEFAULTS)
        args = ""
        try:
            args = self._job.PostProcessorArgs or ""
        except Exception:
            args = ""
        for m in re.finditer(r"--cch-([\w-]+)(?:=(\S+))?", args):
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


# Aliases for FreeCAD PostProcessorFactory lookup
CutterCh = Cutter_Ch
CUTTER_CH = Cutter_Ch


def export(objectslist, filename, argstring):
    raise RuntimeError("cutter_ch_post is a class-based post; use Cutter_Ch")
