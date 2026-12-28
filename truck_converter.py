#!/usr/bin/env python3
"""Turn a SnowRunner truck mod into one Expeditions: A MudRunner Game can load.

The window lives in truck_converter_app.py. This file does the work and can be run alone:

    python truck_converter.py check   <mod .zip | mod folder | .pak>
    python truck_converter.py convert <mod .zip | mod folder | .pak> [--name "My Truck"] [--out FOLDER]
    python truck_converter.py list
    python truck_converter.py remove <id>

`check` changes nothing. `convert` installs into the game; with --out it only writes the files to FOLDER.

What a conversion does
----------------------
* Textures keep the author's paint. A SnowRunner .pct has one extra field (tag 0x104, 10 bytes) in front of the
  pixels. Take it out, move the two offsets behind it, and the result is byte for byte what the Expeditions
  converter writes (checked on 140 textures that exist in both forms).
* Meshes are the same format in both games and are copied as they are.
* Parts that lean on SnowRunner's own models or files (which Expeditions doesn't have) are left out, and every
  reference to them goes too.
* Engines, gearboxes, winches and tires that exist only in SnowRunner are swapped for ones that work.
* The Expeditions fields a SnowRunner truck has never heard of are added (battery, signal, inventory, recovery).
* Engine sounds are converted from the player's own SnowRunner, or matched to an Expeditions engine without it.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field

import expeditions_features as xf
import game_paths as gp

MARK = "truck_converter.json"                 # written next to every converted truck, so only ours can be removed
TYPE_MAP = {"HEAVY_DUTY": "HEAVY", "HIGHWAY": "OFFROAD"}      # SnowRunner classes Expeditions doesn't have
STOCK_WHEELS = {"SCOUT": "wheels_scout_yar_871", "OFFROAD": "wheels_medium_double", "HEAVY": "wheels_heavy_single"}
STOCK_LANDMARK = {"SCOUT": "landmarks/don_71_lmk", "OFFROAD": "landmarks/step_310e_01_lmk",
                  "HEAVY": "landmarks/tatra_force_t815_7_lmk"}
PARTS = (("EngineSocket", "engines"), ("GearboxSocket", "gearboxes"),
         ("SuspensionSocket", "suspensions"), ("WinchUpgradeSocket", "winches"))
MATERIAL_SWAP = {"TruckExteriorLessSnowDensity": "TruckExterior", "TruckExteriorMoreLessSnowDensity": "TruckExterior"}
TRUCK_FILE = re.compile(r"classes/trucks/[^/]+\.xml$", re.I)
COMMENT = re.compile(r"<!--.*?-->", re.S)


class Problem(Exception):
    """Something the player should read, in plain words."""


# ------------------------------------------------------------------------------------------------ small helpers

def text(b: bytes) -> str:
    return b.decode("utf-8", "surrogateescape")


def raw(s: str) -> bytes:
    return s.encode("utf-8", "surrogateescape")


def attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag)
    return m[1] if m else None


def set_attr(tag: str, name: str, value: str) -> str:
    if re.search(rf'\b{name}\s*=\s*"', tag):
        return re.sub(rf'(\b{name}\s*=\s*")[^"]*"', lambda m: m[1] + value + '"', tag, count=1)
    return re.sub(r"\s*(/?)>$", lambda m: f' {name}="{value}"' + (" />" if m[1] else ">"), tag, count=1)


def split_list(s: str | None) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def stem(name: str) -> str:
    return name.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()


# ------------------------------------------------------------------------------------------------ textures

def convert_pct(b: bytes) -> bytes:
    """SnowRunner .pct to Expeditions .pct. A file that is already Expeditions' comes back unchanged."""
    out, at, cut, fields = bytearray(b), 0, None, []
    while at + 6 <= len(out):
        tag, nxt = struct.unpack_from("<HI", out, at)
        fields.append((tag, at, nxt))
        if tag == 0x104:
            cut = (at, nxt)
        if tag == 1 or nxt <= at:
            break
        at = nxt
    if not fields or fields[-1][0] != 1 or fields[-1][2] != len(out):
        raise ValueError("not a texture file this tool knows")
    if not cut:
        return bytes(b)
    size = cut[1] - cut[0]
    for _tag, where, nxt in fields:
        if where >= cut[1]:
            struct.pack_into("<I", out, where + 2, nxt - size)
    return bytes(out[:cut[0]] + out[cut[1]:])


# ------------------------------------------------------------------------------------------------ sounds

_ADAPT = (230, 230, 230, 230, 307, 409, 512, 614, 768, 614, 512, 409, 307, 230, 230, 230)


def to_wav48(data: bytes) -> bytes:
    """SnowRunner's .pcm (really a WAV holding MS ADPCM or PCM) to 16-bit mono PCM at 48 kHz."""
    import numpy as np
    if data[:4] != b"RIFF":
        raise ValueError("not a WAV")
    i, fmt, body = 12, None, b""
    while i + 8 <= len(data):
        cid, size = data[i:i + 4], struct.unpack_from("<I", data, i + 4)[0]
        if cid == b"fmt ":
            fmt = data[i + 8:i + 8 + size]
        elif cid == b"data":
            body = data[i + 8:i + 8 + size]
        i += 8 + size + (size & 1)
    if not fmt:
        raise ValueError("no format")
    tag, ch, rate, _bps, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == 1 and bits == 16:
        pcm = np.frombuffer(body[:len(body) // 2 * 2], "<i2").astype(np.float32)
        if ch > 1:
            pcm = pcm[:len(pcm) // ch * ch].reshape(-1, ch).mean(1)
    elif tag == 2 and ch in (1, 2):
        n = struct.unpack_from("<H", fmt, 20)[0]
        coef = [struct.unpack_from("<hh", fmt, 22 + 4 * k) for k in range(n)]
        lanes: list[list[int]] = [[] for _ in range(ch)]
        for s in range(0, len(body) - 7 * ch + 1, align):
            blk = body[s:s + align]
            if len(blk) < 7 * ch or any(k >= n for k in blk[:ch]):
                break
            nibs = [x for byte in blk[7 * ch:] for x in (byte >> 4, byte & 15)]
            for c in range(ch):                                  # stereo nibbles alternate left, right
                c1, c2 = coef[blk[c]]
                delta, s1, s2 = (struct.unpack_from("<h", blk, ch + 2 * (ch * k + c))[0] for k in range(3))
                out = lanes[c]
                out += (s2, s1)
                for nib in nibs[c::ch]:
                    p = ((s1 * c1 + s2 * c2) >> 8) + (nib - 16 if nib > 7 else nib) * delta
                    p = -32768 if p < -32768 else 32767 if p > 32767 else p
                    out.append(p)
                    s2, s1 = s1, p
                    delta = max(16, (_ADAPT[nib] * delta) >> 8)
        pcm = np.mean(np.array(lanes, np.float32), 0)
    else:
        raise ValueError(f"sound format {tag} with {ch} channels")
    if rate != 48000 and len(pcm):
        n = int(round(len(pcm) * 48000 / rate))
        pcm = np.interp(np.arange(n) * (len(pcm) / n), np.arange(len(pcm)), pcm)
    d = np.clip(np.round(pcm), -32768, 32767).astype("<i2").tobytes()
    return (b"RIFF" + struct.pack("<I", 36 + len(d)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48000, 96000, 2, 16)
            + b"data" + struct.pack("<I", len(d)) + d)


# ------------------------------------------------------------------------------------------------ the two games

class Game:
    """What a game ships: every file name, the truck classes, and the shared templates."""

    def __init__(self, root: str, initial: str):
        self.root, self.initial = root, initial
        self.where: dict[str, tuple[str, str]] = {}              # lower-case name -> (pak, real name)
        for base, _d, files in os.walk(os.path.dirname(os.path.dirname(initial))):
            for f in files:
                if f.lower().endswith(".pak"):
                    p = os.path.join(base, f)
                    try:
                        with zipfile.ZipFile(p) as z:
                            for n in z.namelist():
                                self.where.setdefault(n.replace("\\", "/").lower(), (p, n))
                    except (zipfile.BadZipFile, OSError):
                        continue
        self.classes: dict[str, dict[str, str]] = {}             # kind -> {name: file}
        self.meshes: set[str] = set()                            # "trucks_foo_foo", from every file with that name
        self.sounds: dict[str, list[str]] = {}                   # reference -> files (random sets have several)
        for n in self.where:
            m = re.search(r"/classes/([^/]+)/(?:.*/)?([^/]+)\.xml$", n)
            if m:
                self.classes.setdefault(m[1], {}).setdefault(m[2], n)
            elif n.startswith("[sound]/") and n.endswith(".pcm"):
                self.sounds.setdefault(re.sub(r"__\d+$", "", n[8:-4]), []).append(n)
            elif "mesh" in n.split("/", 1)[0]:
                self.meshes.add(re.sub(r"^\[?meshes\]?/", "", n).replace("/", "_"))
        self.templates = self._templates()

    def read(self, name: str) -> bytes:
        pak, real = self.where[name.lower()]
        with zipfile.ZipFile(pak) as z:
            return z.read(real)

    def _templates(self) -> set[str]:
        t = COMMENT.sub("", text(self.read("[media]/_templates/trucks.xml")))
        out, stack = set(), []
        for m in re.finditer(r"<(/?)(\w+)([^>]*?)(/?)>", t):
            if m[1]:
                if stack:
                    stack.pop()
                continue
            if len(stack) == 2:
                out.add(m[2])
            if not m[4]:
                stack.append(m[2])
        return out

    def has_mesh(self, ref: str) -> bool:
        return ref.replace("\\", "/").replace("/", "_").lower() in self.meshes

    def variant_names(self, kind: str, cls: str) -> list[str]:
        f = self.classes.get(kind, {}).get(cls.lower())
        return variant_names(text(self.read(f))) if f else []

    def stock_part(self, socket: str, kind: str, truck_type: str) -> tuple[str, str] | None:
        """(Type, Default) of the first stock truck of this size: a part that is known to work."""
        for n in sorted(self.classes.get("trucks", {}).values()):
            if n.startswith("[media]/classes/trucks/") and n.count("/") == 3:
                t = text(self.read(n))
                m = re.search(rf"<{socket}\b[^>]*>", t)
                if f'TruckType="{truck_type}"' in t and m and attr(m[0], "Type") and attr(m[0], "Default"):
                    first = split_list(attr(m[0], "Type"))[0]
                    if attr(m[0], "Default") in self.variant_names(kind, first):
                        return first, attr(m[0], "Default")
        return None


def variant_names(xml: str) -> list[str]:
    """Names of the parts in an engine, gearbox, winch or suspension file."""
    body = re.sub(r"<_templates\b.*?</_templates>", "", COMMENT.sub("", xml), flags=re.S)
    return re.findall(r'<(?:Engine|Gearbox|Winch|SuspensionSet)\b[^>]*?\bName\s*=\s*"([^"]+)"', body)


_games: dict[str, Game | None] = {}


def expeditions() -> Game:
    if "ex" not in _games:
        try:
            _games["ex"] = Game(gp.expeditions_dir(), gp.expeditions_initial_pak())
        except gp.GameNotFound as e:
            raise Problem("Expeditions wasn't found on this PC. Install it, or choose its folder by hand.") from e
    return _games["ex"]


def snowrunner() -> Game | None:
    if "sr" not in _games:
        try:
            _games["sr"] = Game(gp.snowrunner_dir(), gp.snowrunner_initial_pak())
        except (gp.GameNotFound, OSError, KeyError):
            _games["sr"] = None
    return _games["sr"]


# ------------------------------------------------------------------------------------------------ reading a mod

@dataclass
class Mod:
    name: str
    main: dict[str, bytes]
    pc: dict[str, bytes]
    main_name: str = "truck.pak"
    notes: list[str] = field(default_factory=list)


def _open_pak(data: bytes) -> dict[str, bytes] | None:
    if not data:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return {i.filename.replace("\\", "/"): z.read(i) for i in z.infolist() if not i.is_dir()}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError):
        return None


def load_mod(src: str) -> Mod:
    """A mod.io .zip, a mod folder, or one .pak (its pc.pak is picked up from the same folder)."""
    src = os.path.abspath(src.strip().strip('"'))
    if not os.path.exists(src):
        raise Problem(f"There's nothing at {src}")
    files: dict[str, bytes] = {}
    label = os.path.splitext(os.path.basename(src))[0]
    folder = src if os.path.isdir(src) else None
    if src.lower().endswith(".pak"):
        folder = os.path.dirname(src)
    if folder:
        for f in sorted(os.listdir(folder)):
            if f.lower().endswith(".pak") and (os.path.isdir(src) or f.lower() == os.path.basename(src).lower()
                                                or f.lower() == "pc.pak" or f.lower().endswith("_pc.pak")):
                files[f] = open(os.path.join(folder, f), "rb").read()
        if not files:
            raise Problem("There are no .pak files in that folder.")
    elif src.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(src) as z:
                for i in z.infolist():
                    if i.filename.lower().endswith(".pak"):
                        files[i.filename.replace("\\", "/").rsplit("/", 1)[-1]] = z.read(i)
        except (zipfile.BadZipFile, RuntimeError) as e:
            raise Problem("That .zip can't be opened. Download it again.") from e
        if not files:
            raise Problem("There are no .pak files in that .zip, so it isn't a SnowRunner mod download.")
    else:
        raise Problem("Pick a mod's .zip, its folder, or its .pak file.")

    paks = {f: _open_pak(b) for f, b in files.items()}
    pc_name = next((f for f in paks if f.lower() == "pc.pak"), None) or next((f for f in paks if "_pc" in f.lower()), None)
    console = re.compile(r"(ps4|ps5|xbox|switch|console)", re.I)
    mains = [f for f, m in paks.items() if f != pc_name and m and not console.search(f)
             and any(n.startswith(("classes/", "prebuild/")) or n == "level_desc.json" for n in m)]
    if not mains:
        raise Problem("The mod's main .pak is missing or can't be opened. Download the mod again.")
    main_name = next((f for f in mains if any(TRUCK_FILE.match(n) for n in paks[f])), mains[0])
    if folder and os.path.isfile(os.path.join(folder, "modio.json")):
        try:
            label = json.load(open(os.path.join(folder, "modio.json"), encoding="utf-8")).get("name") or label
        except (ValueError, OSError):
            pass
    elif folder:
        label = main_name[:-4]
    mod = Mod(label, paks[main_name], (paks.get(pc_name) or {}) if pc_name else {}, main_name)
    if not mod.pc:
        mod.notes.append("no pc.pak")
    return mod


# ------------------------------------------------------------------------------------------------ the report

@dataclass
class Report:
    name: str
    verdict: str = "good"                                        # good, partly, no
    headline: str = ""
    trucks: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)             # why it is a poor fit, or can't be done
    lost: list[str] = field(default_factory=list)                # what doesn't come across
    fixed: list[str] = field(default_factory=list)               # what was changed so it works
    removed: list[str] = field(default_factory=list)             # part files left out

    def as_text(self) -> str:
        out = [f"{self.name}", self.headline, ""]
        for title, rows in (("Why", self.reasons), ("What you lose", self.lost), ("What gets changed", self.fixed)):
            if rows:
                out += [title] + [f"  - {r}" for r in rows] + [""]
        return "\n".join(out).rstrip() + "\n"


def own_meshes(main: dict[str, bytes]) -> set[str]:
    return {n[len("prebuild/meshes/"):].lower() for n in main if n.lower().startswith("prebuild/meshes/")}


def mesh_found(ref: str, own: set[str], ex: Game) -> bool:
    r = ref.replace("\\", "/").replace("/", "_").lower()
    return r in own or any(o.startswith(r + ".") for o in own) or ex.has_mesh(ref)


def truck_files(main: dict[str, bytes]) -> list[str]:
    """Real trucks only: a trailer or a part file has no TruckType. A child file inherits it."""
    base = {n for n in main if TRUCK_FILE.match(n) and re.search(r'TruckType\s*=\s*"', text(main[n]))}
    names = {stem(n) for n in base}
    kids = {n for n in main if TRUCK_FILE.match(n) and n not in base
            and (m := re.search(r'<_parent[^>]*File="([^"]+)"', text(main[n]))) and m[1].lower() in names}
    return sorted(base) + sorted(kids)


# ------------------------------------------------------------------------------------------------ the conversion

def convert(mod: Mod, say=lambda s: None) -> tuple[Report, dict[str, bytes], dict[str, bytes]]:
    """Build the Expeditions version in memory. Nothing on disk changes. Raises Problem when it can't work."""
    rep = Report(mod.name)

    def refuse(headline: str, *why: str):
        rep.verdict, rep.headline, rep.reasons = "no", headline, list(why)
        return rep, {}, {}

    if any(n.startswith("level_") or n == "level_desc.json" for n in mod.main):
        return refuse("This is a map, not a truck. Maps can't be converted.")
    say("Reading Expeditions")
    ex = expeditions()
    main, own = dict(mod.main), own_meshes(mod.main)
    trucks = truck_files(main)
    if not trucks:
        if any(re.search(r'<Truck\b[^>]*\bType="Trailer"', text(b)) for n, b in main.items() if TRUCK_FILE.match(n)):
            return refuse("This is a trailer pack. Expeditions has no trailers.")
        return refuse("There's no truck in this mod.",
                      "It looks like a pack of parts for SnowRunner's own trucks, and Expeditions has different trucks.")
    say("Checking the truck's parts")
    bodies = {n: re.findall(r'<PhysicsModel\b[^>]*\bMesh="([^"]+)"', COMMENT.sub("", text(main[n]))) for n in trucks}
    gone = [n for n in trucks if any(not mesh_found(m, own, ex) for m in bodies[n])]
    if len(gone) == len(trucks):
        return refuse("This truck can't be converted.",
                      "The mod is a reworked version of one of SnowRunner's own trucks and doesn't include the truck's "
                      "model. Expeditions doesn't have that model, so there would be nothing to show.")
    for n in gone:
        del main[n]
        trucks.remove(n)
        rep.lost.append(f"{stem(n)}: this version borrows a SnowRunner truck model, so it's left out")
    clash = [stem(n) for n in trucks if stem(n) in ex.classes.get("trucks", {})]
    if clash:
        return refuse("This truck can't be converted.",
                      f"It uses the same internal name as a truck Expeditions already has ({', '.join(clash)}), so it "
                      "would replace that truck.")

    everything = " ".join(COMMENT.sub("", text(b)) for n, b in main.items() if n.endswith(".xml"))
    names = " ".join(main).lower()

    # -------------------------------------------------- templates only SnowRunner has
    for n in [n for n in main if n.endswith(".xml")]:
        t = text(main[n])
        for a, b in MATERIAL_SWAP.items():
            t = t.replace(f'_template="{a}"', f'_template="{b}"')
        main[n] = raw(t)

    # -------------------------------------------------- trailers: nothing in Expeditions can pull one
    trailers = [n for n in main if TRUCK_FILE.match(n) and re.search(r'<Truck\b[^>]*\bType="Trailer"', text(main[n]))]
    for n in trailers:
        del main[n]
    if trailers:
        rep.lost.append(f"{len(trailers)} trailer{'s' * (len(trailers) > 1)}: Expeditions has none")

    # -------------------------------------------------- tires and rims whose model stays behind
    wheels: dict[str, tuple[list[str], list[str]]] = {}
    dropped_tires = 0
    for n in [n for n in main if n.lower().startswith("classes/wheels/")]:
        t = text(main[n])
        for tag in ("TruckTire", "TruckRim"):
            for m in list(re.finditer(rf"<{tag}\b[^>]*/>|<{tag}\b[^>]*>.*?</{tag}>", re.sub(COMMENT, _blank, t), re.S)):
                mesh = attr(m[0].split(">", 1)[0] + ">", "Mesh")
                if mesh and attr(m[0], "Name") and not mesh_found(mesh, own, ex):
                    t = t.replace(t[m.start():m.end()], "\0" * (m.end() - m.start()), 1)
                    dropped_tires += 1
        t = t.replace("\0", "")
        main[n] = raw(t)
        body = re.sub(r"<_templates\b.*?</_templates>", "", COMMENT.sub("", t), flags=re.S)
        tires = re.findall(r'<TruckTire\b[^>]*?\bName="([^"]+)"', body)
        rims = re.findall(r'<TruckRim\b[^>]*?\bName="([^"]+)"', body)
        wheels[stem(n)] = (tires, rims)
    for n in [n for n in main if n.lower().startswith("classes/wheels/")]:
        p = re.search(r'<_parent[^>]*File="([^"]+)"', text(main[n]))
        if not p and not all(wheels[stem(n)]):
            del main[n], wheels[stem(n)]
        elif p and p[1].lower() not in wheels and p[1].lower() not in ex.classes.get("wheels", {}):
            del main[n], wheels[stem(n)]
    if dropped_tires:
        rep.lost.append(f"{dropped_tires} tire and rim choices that use SnowRunner's own tires")

    # -------------------------------------------------- bolt-on parts that need something SnowRunner has
    def is_part(n: str) -> bool:
        return n.lower().startswith("classes/trucks/") and n not in trucks and n.lower().endswith(".xml")

    cut: dict[str, str] = {}
    for _ in range(12):
        have = {stem(n) for n in main if n.lower().startswith("classes/trucks/")} | set(ex.classes.get("trucks", {}))
        bad = {}
        for n in filter(is_part, main):
            t = COMMENT.sub("", text(main[n]))
            if any(not mesh_found(m, own, ex) for m in re.findall(r'\bMesh="([^"]+)"', t)):
                bad[n] = "model"
            elif any(p.lower() not in have for p in re.findall(r'<_parent[^>]*File="([^"]+)"', t)):
                bad[n] = "parent"
        if not bad:
            break
        for n, why in bad.items():
            cut[n] = why
            del main[n]
    if cut:
        kinds = Counter(_kind(n) for n in cut)
        rep.removed = sorted(stem(n) for n in cut)
        rep.lost.append(f"{len(cut)} bolt-on part{'s' * (len(cut) > 1)} that use SnowRunner's own models: "
                        + ", ".join(f"{k} ({v})" if v > 1 else k for k, v in kinds.most_common()))
    left = {stem(n) for n in main if n.lower().startswith("classes/trucks/")} | set(ex.classes.get("trucks", {}))

    # -------------------------------------------------- the truck files
    sr = None
    for n in trucks:
        t = text(main[n])
        crlf = "\r\n" in t
        base_type = attr(t, "TruckType")
        kind = TYPE_MAP.get(base_type or "", base_type or "SCOUT")
        if kind not in xf.CLASS_DEFAULTS:
            kind = "OFFROAD"
        if base_type and base_type != kind:
            t = re.sub(r'(\bTruckType\s*=\s*")[^"]*"', rf'\g<1>{kind}"', t, count=1)
            rep.fixed.append(f"{stem(n)}: Expeditions has no {base_type.lower().replace('_', ' ')} class, "
                             f"so it's listed with the {kind.lower().replace('offroad', 'off-road')} trucks")
        t = _default_addons(t, left)
        for mesh in set(re.findall(r'<Landmark\b[^>]*\bMesh="([^"]+)"', t)):          # the small model on the map table
            if not mesh_found(mesh, own, ex):
                t = t.replace(f'"{mesh}"', f'"{STOCK_LANDMARK[kind]}"')
        t = _wheels(t, kind, wheels, ex, rep, stem(n), child=not base_type)
        for socket, folder in PARTS:
            m = re.search(rf"<{socket}\b[^>]*>", re.sub(COMMENT, _blank, t))
            if not m:
                continue
            types, keep = split_list(attr(m[0], "Type")), []
            for ty in types:
                f = next((x for x in main if x.lower() == f"classes/{folder}/{ty.lower()}.xml"), None)
                if f or ty.lower() in ex.classes.get(folder, {}):
                    keep.append(ty)
                    continue
                sr = sr or snowrunner()
                if folder != "suspensions" and sr and ty.lower() in sr.classes.get(folder, {}):
                    x = sr.read(sr.classes[folder][ty.lower()])
                    used = set(re.findall(r'_template="([^"]+)"', text(x)))
                    inside = set(re.findall(r"<(\w+)", text(x)))
                    if used <= ex.templates | inside:
                        main[f"classes/{folder}/{ty.lower()}.xml"] = x
                        keep.append(ty)
            known = {v for ty in keep for v in _variants(main, ex, folder, ty)}
            default = attr(m[0], "Default")
            if default not in known:
                stock = ex.stock_part(socket, folder, kind)
                if known:
                    default = next(v for ty in keep for v in _variants(main, ex, folder, ty))
                elif stock and folder != "suspensions":
                    keep, default = [stock[0]], stock[1]
                    rep.fixed.append(f"{stem(n)}: its {folder[:-2] if folder == 'winches' else folder[:-1].replace('gearboxe', 'gearbox')} is SnowRunner's, "
                                     "swapped for an Expeditions one of the same size")
            if keep and (keep != types or default != attr(m[0], "Default")):
                new = set_attr(set_attr(m[0], "Type", ", ".join(keep)), "Default", default or "")
                t = t[:m.start()] + new + t[m.end():]
        g = re.search(r"<GameData\b[^>]*>", re.sub(COMMENT, _blank, t))
        if g and base_type:
            tag = set_attr(set_attr(g[0], "UnlockByRank", "1"), "UnlockByExploration", "false")
            tag = re.sub(r'\s*\bUnlockByObjective\s*=\s*"[^"]*"', "", tag)
            t = t[:g.start()] + tag + t[g.end():]
            t, _notes = xf.fix_truck_fields(t, kind)
            t, _notes = xf.add_supply_cameras(t)
            t = _store_picture(t, main)
        if crlf:
            t = re.sub(r"(?<!\r)\n", "\r\n", t)
        main[n] = raw(t)
        rep.trucks.append(stem(n))
    if any(attr(text(main[n]), "TruckType") for n in trucks):
        rep.fixed.append("Battery, signal range, inventory limit and recovery price added, using the values of "
                         "Expeditions trucks of the same size")
    xf.fix_categories(main)

    # -------------------------------------------------- textures
    say("Converting the paint")
    pc, unknown = {}, 0
    for n, b in mod.pc.items():
        if n.lower().endswith(".pct"):
            try:
                pc[n] = convert_pct(b)
            except ValueError:
                pc[n] = b
                unknown += 1
        else:
            pc[n] = b
    count = sum(n.lower().endswith(".pct") for n in pc)
    if own and not count:
        return refuse("This truck can't be converted.",
                      "The file that holds its paint (pc.pak) is missing or empty. Download the mod again from mod.io.")
    if count:
        rep.fixed.append(f"{count - unknown} textures converted, so the truck keeps its own paint")
    if unknown:
        rep.reasons.append(f"{unknown} textures are in a format this tool doesn't know and may show up wrong")

    # -------------------------------------------------- sounds
    say("Converting the sounds")
    _sounds(main, pc, ex, rep)

    # -------------------------------------------------- how good a fit is it
    fits = rep.reasons
    if re.search(r"SemitrailerSocket|SaddleHigh|SaddleLow|TrailerSocket", everything):
        fits.append("It's built to pull trailers. Expeditions has no trailers, so that part of the truck is useless")
    if re.search(r"<(LoadArea|Cargo)\b|\bMinimalLoad", everything) or re.search(r"loglift|log_|_logs?\b|bunk", names):
        fits.append("It's set up to haul cargo or logs. Expeditions has no cargo or logging jobs")
    if re.search(r"crane", names) or re.search(r"<Crane\b", everything):
        fits.append("It has a crane. It may not work, and Expeditions has very little for it to lift")
    if re.search(r"tracks?[_/.\s]|tracked|caterpillar|crawler|snowmobile|sled|snowcat|\btank\b",
                 names + " " + mod.name.lower() + " "):
        fits.append("It seems to run on tracks or skis. Those may not turn or grip the way they do in SnowRunner, and "
                    "a mod that needs its own plugin won't work without one made for Expeditions")
    kinds_now = {attr(text(main[n]), "TruckType") for n in trucks} - {None}
    if kinds_now == {"HEAVY"}:
        fits.append("It's a heavy truck. Expeditions maps have narrow trails, and heavy trucks struggle on many of them")
    rep.lost.append("Racks for batteries, fuel and spare parts: a SnowRunner truck has no place for Expeditions gear")
    rep.lost.append("SnowRunner jobs the truck was made for: trailers, cargo, fuel and repair hauling")

    broken = [n for n in main if n.endswith(".xml") and n not in mod.main or n in trucks and not _balanced(text(main[n]))]
    broken = [n for n in broken if not _balanced(text(main[n]))]
    if broken:
        raise Problem("The converted truck file came out damaged, so nothing was installed: " + ", ".join(broken))
    rep.verdict = "partly" if fits else "good"
    rep.headline = ("This truck will convert, but it's a poor fit for Expeditions." if len(fits) > 1 else
                    "This truck will convert, with one thing to know first." if fits else
                    "This truck should convert well.")
    return rep, main, pc


def _blank(m) -> str:
    return " " * len(m[0])


def _kind(name: str) -> str:
    n = name.lower()
    for key, word in (("crane", "cranes"), ("trailer", "trailers"), ("saddle", "trailer hitches"), ("log", "logging gear"),
                      ("bumper", "bumpers"), ("snorkel", "snorkels"), ("exhaust", "exhausts"), ("roof", "roof parts"),
                      ("rack", "racks"), ("light", "lights"), ("beacon", "lights"), ("wheel", "spare wheels"),
                      ("frame_addon", "truck beds"), ("sideboard", "truck beds"), ("visor", "visors"), ("fender", "fenders")):
        if key in n:
            return word
    return "other parts"


def _balanced(xml: str) -> bool:
    stack = []
    for m in re.finditer(r"<(/?)([A-Za-z_][\w.\-]*)((?:\"[^\"]*\"|[^>\"])*?)(/?)>", COMMENT.sub("", xml)):
        if m[4]:
            continue
        if m[1]:
            if not stack or stack.pop() != m[2]:
                return False
        else:
            stack.append(m[2])
    return not stack


def _variants(main: dict[str, bytes], ex: Game, folder: str, cls: str) -> list[str]:
    f = next((x for x in main if x.lower() == f"classes/{folder}/{cls.lower()}.xml"), None)
    return variant_names(text(main[f])) if f else ex.variant_names(folder, cls)


def _default_addons(t: str, left: set[str]) -> str:
    """Drop a DefaultAddon whose part was left out: a socket that asks for a missing part is trouble."""
    def fix(m):
        keep = [a for a in split_list(m[2]) if a.lower() in left]
        return m[0] if len(keep) == len(split_list(m[2])) else (f'{m[1]}{", ".join(keep)}"' if keep else "")
    return re.sub(r'(\s*\bDefaultAddon\s*=\s*")([^"]*)"', fix, t)


def _wheels(t: str, kind: str, wheels: dict, ex: Game, rep: Report, name: str, child: bool) -> str:
    stock = ex.classes.get("wheels", {})

    def ok(w: str) -> bool:
        return w.lower() in wheels or w.lower() in stock

    seen = re.sub(COMMENT, _blank, t)
    spans = [(m.start(), m.end(), attr(m[0], "Type")) for m in re.finditer(r"<CompatibleWheels\b[^>]*/>", seen)]
    keep = [ty for *_x, ty in spans if ty and ok(ty)]
    scale = attr(seen[spans[0][0]:spans[0][1]], "Scale") if spans else None
    for a, b, ty in reversed(spans):
        if not ty or not ok(ty):
            t = t[:a] + t[b:]
    lost = len(spans) - len(keep)
    if lost:
        rep.lost.append(f"{name}: {lost} set{'s' * (lost > 1)} of tires that came from SnowRunner or from another mod")
    m = re.search(r"<Wheels\b[^>]*>", re.sub(COMMENT, _blank, t))
    if not m or child and not spans:
        return t
    want = attr(m[0], "DefaultWheelType")
    if spans and not keep:
        want = STOCK_WHEELS[kind]
        t = t[:m.start()] + f'<CompatibleWheels Scale="{scale or "0.5"}" Type="{want}" />\n\t\t' + t[m.start():]
        m = re.search(r"<Wheels\b[^>]*>", re.sub(COMMENT, _blank, t))
        rep.fixed.append(f"{name}: all its tires were SnowRunner's, so it gets Expeditions tires of about the same size")
    elif want and not ok(want):
        want = keep[0]
    if want:
        tires, rims = wheels.get(want.lower()) or _stock_wheel(ex, want)
        tag = set_attr(m[0], "DefaultWheelType", want)
        if tires and attr(tag, "DefaultTire") not in tires:
            tag = set_attr(tag, "DefaultTire", tires[0])
        if rims and attr(tag, "DefaultRim") not in rims:
            tag = set_attr(tag, "DefaultRim", rims[0])
        t = t[:m.start()] + tag + t[m.end():]
    return t


def _stock_wheel(ex: Game, cls: str) -> tuple[list[str], list[str]]:
    x = COMMENT.sub("", text(ex.read(ex.classes["wheels"][cls.lower()])))
    x = re.sub(r"<_templates\b.*?</_templates>", "", x, flags=re.S)
    return re.findall(r'<TruckTire\b[^>]*?\bName="([^"]+)"', x), re.findall(r'<TruckRim\b[^>]*?\bName="([^"]+)"', x)


def _store_picture(t: str, main: dict[str, bytes]) -> str:
    """Expeditions' store wants a 576x640 picture that SnowRunner never had. Make it from the 328x458 one."""
    m = re.search(r"<UiDesc\b[^>]*/>", t)
    pic = attr(m[0], "UiIcon328x458") if m else None
    if not pic or attr(m[0], "UiIcon576x640"):
        return t
    src = next((n for n in main if n.lower() == f"ui/textures/{pic.lower()}.png"), None)
    if not src:
        return t
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(main[src])).convert("RGBA")
        out = Image.new("RGBA", (576, 640), (0, 0, 0, 0))
        im = ImageOps.contain(im, (576, 640), Image.LANCZOS)
        out.paste(im, ((576 - im.width) // 2, (640 - im.height) // 2))
        buf = io.BytesIO()
        out.save(buf, "PNG")
    except (OSError, ValueError):
        return t
    main[f"ui/textures/{pic}_576.png"] = buf.getvalue()
    return t[:m.start()] + set_attr(m[0], "UiIcon576x640", f"{pic}_576") + t[m.end():]


def _sounds(main: dict[str, bytes], pc: dict[str, bytes], ex: Game, rep: Report) -> None:
    shipped = {re.sub(r"__\d+$", "", n[7:].rsplit(".", 1)[0]).lower() for n in list(pc) + list(main)
               if n.lower().startswith("sounds/")}
    refs: dict[str, set[str]] = {}
    for n, b in main.items():
        if n.lower().startswith("classes/") and n.lower().endswith(".xml"):
            for r in re.findall(r'\bSound\s*=\s*"([^"]+)"', COMMENT.sub("", text(b))):
                k = r.replace("\\", "/").lower()
                if k not in ex.sounds and k not in shipped and k.startswith("trucks/"):
                    refs.setdefault(k, set()).add(r)
    if not refs:
        return
    sr, swap, made, borrowed = snowrunner(), {}, 0, set()
    for k in sorted(refs):
        new = None
        if sr and k in sr.sounds:
            _t, bank, rest = k.split("/", 2)
            try:
                for f in sr.sounds[k]:
                    pc[f"sounds/sr_{bank}/{f[len('[sound]/trucks/') + len(bank) + 1:-4]}.wav"] = to_wav48(sr.read(f))
                    made += 1
                new = f"sr_{bank}/{rest}"
            except ValueError:
                new = None
        if new is None:                                         # no SnowRunner: nearest Expeditions engine
            _t, bank, rest = k.split("/", 2)
            tail = rest[len(bank):] if rest.startswith(bank) else "_" + rest.rsplit("_", 1)[-1]
            pick = _engine_bank(ex, {x.split("/", 2)[2][len(x.split("/")[1]):] for x in refs
                                     if x.split("/")[1] == bank})
            if pick and f"trucks/{pick}/{pick}{tail}" in ex.sounds:
                new = f"trucks/{pick}/{pick}{tail}"
                borrowed.add(bank)
        if new:
            swap[k] = new
    for n in [n for n in main if n.lower().startswith("classes/") and n.lower().endswith(".xml")]:
        main[n] = raw(re.sub(r'(\bSound\s*=\s*")([^"]+)"',
                             lambda m: m[1] + swap.get(m[2].replace("\\", "/").lower(), m[2]) + '"', text(main[n])))
    if made:
        rep.fixed.append(f"{made} sounds converted from your copy of SnowRunner")
    if borrowed:
        rep.lost.append("Some of its own engine sounds: they weren't found in a copy of SnowRunner on this PC, "
                        "so it uses an Expeditions engine for those")
    silent = len(set(refs) - set(swap))
    if silent:
        rep.lost.append(f"{silent} smaller sounds that weren't found in either game")


def _engine_bank(ex: Game, tails: set[str]) -> str | None:
    score = Counter()
    for r in ex.sounds:
        p = r.split("/")
        if len(p) == 3 and p[0] == "trucks" and p[2].startswith(p[1]) and p[2][len(p[1]):] in tails:
            score[p[1]] += 1
    return sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if score else None


# ------------------------------------------------------------------------------------------------ installing

def mods_folder() -> str:
    return os.path.join(gp.user_dir(), "base", "Mods", ".modio", "mods")


def write_pak(path: str, members: dict[str, bytes]) -> None:
    """Fresh entries with no extra fields (the game can't read a member that has them), then swap into place."""
    tmp = path + ".writing"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, data in members.items():
            zi = zipfile.ZipInfo(name)
            zi.compress_type, zi.external_attr = zipfile.ZIP_DEFLATED, 0o600 << 16
            z.writestr(zi, data)
    with zipfile.ZipFile(tmp) as z:
        if z.testzip() or len(z.namelist()) != len(members):
            raise Problem("The finished file didn't read back correctly. Is the disk full?")
    os.replace(tmp, path)


def game_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Expeditions*", "/NH"], capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "expeditions.exe" in out.lower() or "expeditionsedit" in out.lower()


def converted() -> list[dict]:
    out, root = [], mods_folder()
    for d in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            out.append(json.load(open(os.path.join(root, d, MARK), encoding="utf-8")) | {"id": int(d)})
        except (OSError, ValueError):
            continue
    return out


def _pick_id(key: str) -> int:
    """Same truck, same number, so converting again replaces it. The range is far above mod.io's real numbers."""
    root = mods_folder()
    n = 920000000 + zlib.crc32(key.lower().encode("utf-8", "replace")) % 9000000
    while os.path.isdir(os.path.join(root, str(n))) and not os.path.isfile(os.path.join(root, str(n), MARK)):
        n += 1
    return n


def _profiles() -> list[str]:
    root = os.path.join(gp.user_dir(), "base", "storage")
    found = [os.path.join(root, d, "user_profile.dat") for d in (os.listdir(root) if os.path.isdir(root) else [])]
    return [p for p in found if os.path.isfile(p)]               # folders deeper down are the game's own backups


def _switch(mod_id: int, on: bool) -> bool:
    """Turn the mod on in the game's profile, or take it off the list. Returns False if there's no list to edit."""
    done = False
    for p in _profiles():
        b = open(p, "rb").read()
        new = re.sub(rb'\{"modId":%d,"modState":(?:true|false)\},?' % mod_id, b"", b)
        new = re.sub(rb'("modStateList":\[[^\]]*?),\]', rb"\1]", new)
        if on:
            new = re.sub(rb'"modStateList":\[(\s*)(\]?)', lambda m: b'"modStateList":[{"modId":%d,"modState":true}' % mod_id
                         + (b"]" if m[2] else b","), new, count=1)
        done |= b'"modStateList":[' in b
        if new != b:
            shutil.copyfile(p, p + ".before_truck_converter")
            with open(p + ".writing", "wb") as f:
                f.write(new)
            os.replace(p + ".writing", p)
    return done


def install(mod: Mod, name: str, main: dict[str, bytes], pc: dict[str, bytes], out: str | None = None) -> str:
    if out is None and game_running():
        raise Problem("Expeditions or its editor is running. Close it, then convert again.")
    mod_id = _pick_id(mod.main_name)
    dest = os.path.join(out, str(mod_id)) if out else os.path.join(mods_folder(), str(mod_id))
    if not out and not os.path.isdir(os.path.join(gp.user_dir(), "base")):
        raise Problem("Start Expeditions once first, so it can make its folders. Then convert again.")
    need = sum(map(len, pc.values())) + sum(map(len, main.values()))
    os.makedirs(dest, exist_ok=True)
    if shutil.disk_usage(dest).free < need:
        raise Problem(f"Not enough disk space: about {need / 1e9:.1f} GB is needed.")
    pak = re.sub(r"[^\w.\-]+", "_", mod.main_name)
    write_pak(os.path.join(dest, pak), main)
    write_pak(os.path.join(dest, "pc.pak"), pc)
    now = int(time.time())
    meta = {"id": mod_id, "game_id": 5734, "status": 1, "visible": 1, "name": name,
            "name_id": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "converted-truck",
            "summary": "Converted from SnowRunner on this PC.", "date_added": now, "date_updated": now, "date_live": now,
            "modfile": {"id": mod_id, "mod_id": mod_id, "date_added": now, "filename": pak, "version": "1.0",
                        "filesize": os.path.getsize(os.path.join(dest, pak))},
            "platforms": [{"platform": "windows", "modfile_live": mod_id}],
            "tags": [], "dependencies": False, "metadata_kvp": []}
    for f, d in (("modio.json", meta), (MARK, {"name": name, "from": mod.name, "made": now})):
        with open(os.path.join(dest, f), "w", encoding="utf-8") as h:
            json.dump(d, h, indent=1)
    if not out:
        _switch(mod_id, True)
    return dest


def remove(mod_id: int) -> None:
    dest = os.path.join(mods_folder(), str(int(mod_id)))
    if not os.path.isfile(os.path.join(dest, MARK)):
        raise Problem("That isn't a truck this tool converted, so it's left alone.")
    if game_running():
        raise Problem("Expeditions or its editor is running. Close it first.")
    shutil.rmtree(dest)
    _switch(int(mod_id), False)


def snowrunner_mods() -> list[tuple[str, str]]:
    """(name, folder) of every truck mod in the player's own SnowRunner."""
    root = os.path.join(os.path.dirname(gp.user_dir()), "SnowRunner", "base", "Mods", ".modio", "mods")
    out = []
    for d in os.listdir(root) if os.path.isdir(root) else []:
        folder = os.path.join(root, d)
        try:
            paks = [f for f in os.listdir(folder) if f.lower().endswith(".pak") and f.lower() != "pc.pak"]
            if not paks:
                continue
            with zipfile.ZipFile(os.path.join(folder, paks[0])) as z:
                if not any(TRUCK_FILE.match(n.replace("\\", "/")) for n in z.namelist()):
                    continue
            name = paks[0][:-4]
            if os.path.isfile(os.path.join(folder, "modio.json")):
                name = json.load(open(os.path.join(folder, "modio.json"), encoding="utf-8")).get("name") or name
            out.append((name, folder))
        except (OSError, ValueError, zipfile.BadZipFile):
            continue
    return sorted(out, key=lambda x: x[0].lower())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("check", "convert"):
        p = sub.add_parser(c)
        p.add_argument("mod")
        if c == "convert":
            p.add_argument("--name")
            p.add_argument("--out", help="write the finished files here instead of installing them")
    sub.add_parser("list")
    sub.add_parser("remove").add_argument("id", type=int)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            for m in converted():
                print(m["id"], m["name"])
        elif a.cmd == "remove":
            remove(a.id)
            print("Removed.")
        else:
            mod = load_mod(a.mod)
            rep, main_m, pc = convert(mod, lambda s: print("...", s))
            print("\n" + rep.as_text())
            if rep.verdict == "no":
                return 1
            if a.cmd == "convert":
                print("Done:", install(mod, a.name or mod.name, main_m, pc, a.out))
    except Problem as e:
        print("Stopped:", e)
        return 1
    return 0


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        if s and hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
