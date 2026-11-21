#!/usr/bin/env python3
"""
Peripheral resolver: maps the mouse / keyboard CONFIGURED for each seat to live xinput devices.

Manual configuration is authoritative. There is no priority queue, no short-term memory,
no stand-in adoption and no promotion: a seat gets exactly the device its config names
(or the one on its bound USB port), and nothing else. If that device is missing, the slot
stays empty. Nothing in here ever rewrites the saved config.

Matching, per (seat, class) slot:
  1. If the slot has a bound USB port ("Bind to this USB port"), the device on that port.
  2. Otherwise the device whose name equals the configured name (optionally narrowed by the
     saved identity: vendor:product / serial). When several identical devices match, the one
     with the previously configured xinput id / already attached to the seat's master wins.
A device is never assigned to two seats.
"""

import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("xinput_seating.resolver")

CORE = {"pointer": 2, "keyboard": 3}
KEYS = {
    "pointer": ("mouse_name", "mouse_id", "mouse_ident", "mouse_port"),
    "keyboard": ("keyboard_name", "keyboard_id", "keyboard_ident", "keyboard_port"),
}

PROMOTE_AFTER_SEC = 3 * 3600  # kept only for import compatibility; unused

# Nodes that are never a mouse/keyboard a person uses
DENY = ("power button", "sleep button", "video bus", "lid switch", "consumer control", "system control",
        "hotkey", "speaker", "headset", "headphone", "webcam", "camera", "hdmi", "wmi", "virtual", "xtest")


def read_identity(dev_id: int) -> Dict:
    """Returns {'product': (vendor, product)|None, 'usb_path': str|None, 'serial': str|None}."""
    ident = {"product": None, "usb_path": None, "serial": None}
    try:
        p = subprocess.run(["xinput", "list-props", str(dev_id)],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return ident
    if p.returncode != 0:
        return ident
    out = p.stdout
    m = re.search(r"Device Product ID \(\d+\):\s*(\d+),\s*(\d+)", out)
    if m:
        ident["product"] = (int(m.group(1)), int(m.group(2)))
    m = re.search(r'Device Node \(\d+\):\s*"([^"]+)"', out)
    if m:
        cur = os.path.realpath(f"/sys/class/input/{os.path.basename(m.group(1))}/device")
        while cur and cur not in ("/", "/sys"):
            if os.path.exists(os.path.join(cur, "idVendor")):
                ident["usb_path"] = cur
                try:
                    with open(os.path.join(cur, "serial")) as f:
                        ident["serial"] = f.read().strip() or None
                except OSError:
                    pass
                break
            cur = os.path.dirname(cur)
    return ident


def _prod(i: Dict) -> tuple:
    return tuple(i["product"]) if i.get("product") else ()


def _denied(name: str) -> bool:
    n = name.lower()
    return any(d in n for d in DENY)


def port_matches(bound_port: Optional[str], cand_ident: Dict) -> bool:
    """True if candidate sits on the configured USB physical port."""
    if not bound_port:
        return False
    bp = str(bound_port).strip().lower()
    if not bp:
        return False
    c_port = str(cand_ident.get("port") or "").strip().lower()
    c_path = str(cand_ident.get("usb_path") or "").strip().lower()
    return bp == c_port or bp == c_path or bp in c_path or (bool(c_port) and c_port in bp)


class PeripheralMemory:
    """No-op placeholder (the short-term memory feature was removed). Kept for API compatibility."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.lock = threading.RLock()
        self.data: Dict = {"slots": {}}
        self.dirty = False

    def load(self):
        pass

    def save(self):
        pass

    def slot(self, sid: str, cls: str) -> Dict:
        return {"recent": [], "sub": None}

    def remember(self, sid: str, cls: str, ident: Dict, now: float):
        pass

    def has_subs(self) -> bool:
        return False


class PeripheralResolver:
    def __init__(self, promote_after: float = PROMOTE_AFTER_SEC):
        self.promote_after = promote_after  # unused

    def resolve(
        self,
        seats: List[Dict],
        ptrs: List[Dict],
        kbds: List[Dict],
        seat_masters: Dict[str, Dict[str, Optional[int]]],
        memory=None,
        now: Optional[float] = None,
    ):
        """
        Returns (resolved_seats, assignments, events, spares).
          assignments[(seat_id, cls)] = live device dict or None
          events / spares are always empty (no automatic lock changes, no automatic parking).
        Resolved seats carry live mouse_id / keyboard_id (None if absent). Saved names,
        idents and ports are never modified.
        """
        resolved = [dict(s) for s in seats]
        assignments: Dict[Tuple[str, str], Optional[Dict]] = {}
        cache: Dict[int, Dict] = {}

        def ident(c) -> Dict:
            if c["id"] not in cache:
                raw = read_identity(c["id"]) if ("usb_path" not in c and "port" not in c) else {}
                usb_p = c.get("usb_path") or c.get("port") or raw.get("usb_path")
                port_val = c.get("port") or (os.path.basename(usb_p) if usb_p else None)
                cache[c["id"]] = {
                    "name": c["name"],
                    "product": c.get("product") or raw.get("product"),
                    "usb_path": usb_p,
                    "serial": c.get("serial") or raw.get("serial"),
                    "port": port_val,
                }
            return cache[c["id"]]

        for cls in ("pointer", "keyboard"):
            pool = ptrs if cls == "pointer" else kbds
            cands = [c for c in pool if not c.get("is_xtest")]
            name_k, id_k, ident_k, port_k = KEYS[cls]

            slots = []
            for idx, s in enumerate(resolved):
                sid = s.get("id", f"seat{idx + 1}")
                name = (s.get(name_k) or "").strip().lower()
                if not name and s.get(id_k) is not None:
                    cur = next((c for c in cands if c["id"] == s.get(id_k)), None)
                    name = cur["name"].strip().lower() if cur else ""
                lid = s.get(ident_k) or {}
                if lid and (lid.get("name") or "").strip().lower() != name:
                    lid = {}  # stale identity: the device was changed by hand
                bound_port = str(s.get(port_k) or "").strip() or None
                slots.append({"idx": idx, "sid": sid, "seat": s, "name": name, "lid": lid,
                              "port": bound_port, "primary": s.get("is_primary", False),
                              "mine": seat_masters.get(sid, {}).get(cls),
                              "cfg_id": s.get(id_k)})

            pairs = []
            for sl in slots:
                for c in cands:
                    ci = ident(c)
                    score = 0
                    if sl["port"]:
                        if port_matches(sl["port"], ci):
                            score = 200
                    elif sl["name"] and c["name"].strip().lower() == sl["name"]:
                        lid = sl["lid"]
                        ok = True
                        if lid:
                            if _prod(lid) and _prod(ci) and _prod(lid) != _prod(ci):
                                ok = False
                            elif lid.get("serial") and ci.get("serial") and lid["serial"] != ci["serial"]:
                                ok = False
                        if ok:
                            score = 100
                            if lid.get("serial") and lid["serial"] == ci.get("serial"):
                                score += 50
                            if lid.get("usb_path") and lid["usb_path"] in (ci.get("usb_path"), ci.get("port")):
                                score += 20
                    if score <= 0:
                        continue
                    # tie-breakers between identical devices
                    if sl["cfg_id"] is not None and c["id"] == sl["cfg_id"]:
                        score += 10
                    att = c.get("attachment")
                    if att is not None:
                        if sl["primary"] and att == CORE[cls]:
                            score += 1
                        elif not sl["primary"] and sl["mine"] is not None and att == sl["mine"]:
                            score += 5
                    pairs.append((score, sl["idx"], c["id"], c))

            pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
            chosen: Dict[int, Dict] = {}
            used = set()
            for score, idx, cid, c in pairs:
                if idx in chosen or cid in used:
                    continue
                chosen[idx] = c
                used.add(cid)

            for sl in slots:
                s, sid = sl["seat"], sl["sid"]
                c = chosen.get(sl["idx"])
                assignments[(sid, cls)] = c
                s[id_k] = c["id"] if c else None
                s[f"{cls}_connected"] = bool(c)

        return resolved, assignments, [], []
