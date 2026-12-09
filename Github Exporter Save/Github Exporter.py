import adsk.core
import adsk.fusion
import traceback
import os
import json
import re
import shutil
import time
import zlib
import struct
from collections import deque
from datetime import datetime

try:
    import adsk.drawing as adsk_drawing
except Exception:
    adsk_drawing = None

try:
    import adsk.electron as adsk_electron      # official Electronics API (Fusion May 2026 or newer)
except Exception:
    adsk_electron = None

ADDIN_VERSION = "api-v2"

ADDIN_DIR = os.path.dirname(os.path.realpath(__file__))
CONFIG_FILE = os.path.join(ADDIN_DIR, "auto_github_export_config.json")
LOG_FILE = os.path.join(ADDIN_DIR, "export_log.txt")

RES_GREEN = os.path.join(ADDIN_DIR, "res_green")
RES_RED = os.path.join(ADDIN_DIR, "res_red")
RES_BLUE = os.path.join(ADDIN_DIR, "res_blue")
RES_ORANGE = os.path.join(ADDIN_DIR, "res_orange")

TOGGLE_CMD_ID = "AutoGitHubExportToggleBtn_v5"
FOLDER_CMD_ID = "AutoGitHubExportFolderBtn_v5"
NOW_CMD_ID = "AutoGitHubExportNowBtn_v5"
CUSTOM_EVENT_ID = "AutoGitHubExportRunEvent_v5"

DEFAULT_CFG = {
    "enabled": True,
    "repo_path": "",
    "include_children": True,            # files the saved file references
    "include_parents": True,             # files that use/reference the saved file
    "export_open_docs": True,            # also export every other open document
    "max_files": 100,                    # safety limit for connected files per export
    "export_drawings": True,             # export drawings as PDF
    "pcb_folder": "PCB",                 # sub-folder for PCB files + PCB drawings
    "case_folder": "Case",               # sub-folder for case files + case drawings
    "pcb_keywords": ["pcb"],             # a file whose name contains one of these counts as PCB
    "rename_duplicates": False,          # True: same type + same name in a folder gets _2, _3 ...
    "find_boards_in_folder": "related",  # "off", "related" (name matches / single design) or "all"
}

handlers = []
custom_event = None
is_exporting = False


# ---------------------------------------------------------------- log
def log(msg):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 500000:
            os.remove(LOG_FILE)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def reset_log():
    """Start every export with an empty log file (the log overwrites itself)."""
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write("")
    except Exception:
        pass


# ---------------------------------------------------------------- icons
def make_solid_png(filepath, r, g, b, size):
    """Generates a valid 32-bit RGBA PNG icon using bytes() so no brackets are needed."""
    filter_none = bytes((0,))
    border_px = bytes((30, 30, 30, 255))
    fill_px = bytes((r, g, b, 255))

    rows = []
    for y in range(size):
        row = bytearray(filter_none)
        for x in range(size):
            if x == 0 or y == 0 or x == size - 1 or y == size - 1:
                row.extend(border_px)
            else:
                row.extend(fill_px)
        rows.append(bytes(row))
    raw_data = b"".join(rows)

    def chunk(tag, data):
        return (
            struct.pack("!I", len(data))
            + tag
            + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_data))
        + chunk(b"IEND", b"")
    )
    with open(filepath, "wb") as f:
        f.write(png_bytes)


def ensure_icons():
    """Overwrites PNG icons in res_green, res_red, res_blue and res_orange."""
    specs = (
        (RES_GREEN, (34, 197, 94)),
        (RES_RED, (239, 68, 68)),
        (RES_BLUE, (59, 130, 246)),
        (RES_ORANGE, (249, 115, 22)),
    )
    for folder, rgb in specs:
        os.makedirs(folder, exist_ok=True)
        for sz in (16, 32):
            fpath = os.path.join(folder, f"{sz}x{sz}.png")
            make_solid_png(fpath, *rgb, sz)


# ---------------------------------------------------------------- config / names
def load_config():
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            log("config file unreadable, using defaults:\n" + traceback.format_exc())
    return cfg


def save_config(data):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def clean_name(raw_name):
    no_ver = re.sub(r"\s+v\d+$", "", raw_name.strip())
    cleaned = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in no_ver).strip("_")
    return re.sub(r"_+", "_", cleaned) or "Fusion_Export"


def clean_folder(raw_name, fallback):
    cleaned = "".join(c for c in str(raw_name) if c not in '\\/:*?"<>|').strip()
    return cleaned or fallback


def unique_base(base, folder_key, group, key, used, rename):
    """
    Only the same TYPE of file (board, schematic, 3D model, drawing) with the same name in the
    same folder counts as a duplicate. Different types keep the exact same name.
    """
    name, n = base, 2
    while (folder_key, name, group) in used and used[(folder_key, name, group)] != key:
        if not rename:
            log(f"WARNING: '{name}' exists twice ({group}) in {folder_key}/ - the later file overwrites the earlier one")
            break
        name = f"{base}_{n}"
        n += 1
    used[(folder_key, name, group)] = key
    return name


def get_version_string(doc):
    try:
        if doc.dataFile and doc.dataFile.versionNumber:
            return f"v{doc.dataFile.versionNumber}"
    except Exception:
        pass
    m = re.search(r"\b(v\d+)\b", doc.name.strip())
    return m.group(1) if m else "Local Draft"


def file_ext(df):
    try:
        return (df.fileExtension or "").lower()
    except Exception:
        return ""


def file_name(df):
    try:
        return df.name or ""
    except Exception:
        return ""


def is_electronics_ext(ext):
    # .fbrd (board) and .fsch (schematic). The project file .fprj is NOT included on purpose.
    return "brd" in ext or "sch" in ext


def is_project_ext(ext):
    return ext == "fprj"


# ---------------------------------------------------------------- electronics API helpers
def get_electronics_products(app, doc, use_links=True):
    """Returns (board, schematic) of an opened electronics document via the official Electronics API."""
    board, schematic = None, None
    if not adsk_electron:
        return None, None

    def from_design(ecad):
        b = s = None
        try:
            b = ecad.board
        except Exception:
            pass
        try:
            s = ecad.schematic
        except Exception:
            pass
        return b, s

    # 1) the document itself (EcadDesignDocument / BoardDocument / SchematicDocument)
    for cls_name, attr in (("EcadDesignDocument", "ecadDesign"), ("BoardDocument", "board"), ("SchematicDocument", "schematic")):
        try:
            cls = getattr(adsk_electron, cls_name, None)
            if not cls:
                continue
            d = cls.cast(doc)
            if not d:
                continue
            obj = getattr(d, attr)
            if attr == "ecadDesign":
                b, s = from_design(obj)
                if board is None:
                    board = b
                if schematic is None:
                    schematic = s
            elif attr == "board":
                if board is None:
                    board = obj
            else:
                if schematic is None:
                    schematic = obj
        except Exception:
            pass

    # 2) the products of the document
    try:
        for i in range(doc.products.count):
            p = doc.products.item(i)
            try:
                b = adsk_electron.Board.cast(p)
                if b and board is None:
                    board = b
                s = adsk_electron.Schematic.cast(p)
                if s and schematic is None:
                    schematic = s
                e = adsk_electron.EcadDesign.cast(p)
                if e:
                    b2, s2 = from_design(e)
                    if board is None:
                        board = b2
                    if schematic is None:
                        schematic = s2
            except Exception:
                pass
    except Exception:
        pass

    # 3) the active product (only meaningful when this document is the active one)
    if app is not None and board is None and schematic is None:
        try:
            p = app.activeProduct
            b = adsk_electron.Board.cast(p)
            if b:
                board = b
            s = adsk_electron.Schematic.cast(p)
            if s:
                schematic = s
            e = adsk_electron.EcadDesign.cast(p)
            if e:
                b2, s2 = from_design(e)
                board = board or b2
                schematic = schematic or s2
        except Exception:
            pass

    # 4) the other half of the same design (schematic <-> board)
    if use_links:
        try:
            if board is None and schematic is not None:
                lb = schematic.linkedBoard
                if lb:
                    board = lb
                    log("electronics API: board taken from schematic.linkedBoard")
        except Exception:
            log("schematic.linkedBoard failed:\n" + traceback.format_exc())
        try:
            if schematic is None and board is not None:
                ls = board.linkedSchematic
                if ls:
                    schematic = ls
                    log("electronics API: schematic taken from board.linkedSchematic")
        except Exception:
            log("board.linkedSchematic failed:\n" + traceback.format_exc())

    return board, schematic


def detect_electronics_type(doc):
    """'board' or 'schematic' (used for the duplicate check)."""
    try:
        if doc.dataFile and doc.dataFile.fileExtension:
            ext = doc.dataFile.fileExtension.lower()
            if "brd" in ext:
                return "board"
            if "sch" in ext:
                return "schematic"
    except Exception:
        pass
    try:
        b, s = get_electronics_products(None, doc, use_links=False)
        if b and not s:
            return "board"
        if s and not b:
            return "schematic"
    except Exception:
        pass
    try:
        prod_str = " ".join(doc.products.item(p).objectType for p in range(doc.products.count)).lower()
        if "schematic" in prod_str:
            return "schematic"
    except Exception:
        pass
    return "board"


def find_cached_file(doc, target_ext):
    """Best effort: the native .fbrd/.fsch from Fusion's local cache (exact id match, or a very fresh file)."""
    base = os.environ.get("LOCALAPPDATA", "")
    roots = [os.path.join(base, "Autodesk", n) for n in ("Autodesk Fusion 360", "Autodesk Fusion")]
    roots = [r for r in roots if os.path.exists(r)]
    if not roots:
        log("cache: Fusion cache folder not found")
        return None

    file_id = ""
    try:
        if doc.dataFile and doc.dataFile.id:
            parts = doc.dataFile.id.split(":")
            file_id = parts[-1] if parts else ""
    except Exception:
        pass

    deadline = time.time() + 8
    best_match, best_time, found, timed_out = None, 0, 0, False
    for root_dir in roots:
        for root, _, files in os.walk(root_dir):
            if time.time() > deadline:
                timed_out = True
                break
            if "W.login" not in root:
                continue
            for f in files:
                if not f.lower().endswith(target_ext):
                    continue
                found += 1
                fp = os.path.join(root, f)
                if file_id and file_id in f:
                    log(f"cache: exact match by file id: {fp}")
                    return fp
                try:
                    mt = os.path.getmtime(fp)
                except Exception:
                    continue
                if mt > best_time:
                    best_time, best_match = mt, fp
        if timed_out:
            break

    log(f"cache search for *{target_ext}: {found} candidate file(s){' (search stopped after 8 s)' if timed_out else ''}")
    if best_match and (time.time() - best_time) < 900:
        log(f"cache: using most recent file: {best_match}")
        return best_match
    if best_match:
        log("cache: newest candidate is older than 15 minutes, not used")
    return None


# ---------------------------------------------------------------- connected files
def safe_refs(df, attr):
    """Returns the data files of df.childReferences / df.parentReferences (or an empty list)."""
    try:
        coll = getattr(df, attr)
        return [coll.item(i) for i in range(coll.count)] if coll else []
    except Exception:
        return []


def collect_connected(root_df, cfg):
    """
    Walks the reference graph in both directions, starting at root_df.
    Returns a list of (data_file, relation) with the main file first.
    """
    found = {root_df.id: (root_df, "main")}
    queue = deque([root_df.id])
    max_files = max(1, int(cfg.get("max_files", 100)))

    while queue and len(found) < max_files:
        cur_df = found[queue.popleft()][0]
        edges = []
        if cfg.get("include_children", True):
            edges += [(d, "referenced") for d in safe_refs(cur_df, "childReferences")]
        if cfg.get("include_parents", True):
            edges += [(d, "used by") for d in safe_refs(cur_df, "parentReferences")]
        for d, rel in edges:
            if len(found) >= max_files:
                break
            try:
                did = d.id
            except Exception:
                continue
            if did in found:
                continue
            found[did] = (d, rel)
            queue.append(did)
    return list(found.values())


def find_open_doc(app, df_id):
    for i in range(app.documents.count):
        d = app.documents.item(i)
        try:
            if d.dataFile and d.dataFile.id == df_id:
                return d
        except Exception:
            pass
    return None


def needs_visible_open(ext):
    # electronics and drawings can only be exported from a visibly opened document
    return is_electronics_ext(ext) or ext == "f2d"


def open_datafile(app, df):
    """Opens a cloud file. Plain 3D files are opened hidden, electronics and drawings visibly."""
    ext = file_ext(df)
    if is_project_ext(ext):
        # opening a .fprj makes Fusion show a "Select Electronics Design File" dialog
        log(f"not opening electronics project file '{file_name(df)}' (.fprj)")
        return None
    if not needs_visible_open(ext):
        try:
            return app.documents.open(df, False)
        except Exception:
            pass
    try:
        return app.documents.open(df)
    except Exception:
        log("could not open data file:\n" + traceback.format_exc())
        return None


def doc_key(doc):
    try:
        if doc.dataFile and doc.dataFile.id:
            return doc.dataFile.id
    except Exception:
        pass
    return "local:" + doc.name


def norm_name(n):
    n = re.sub(r"\s+v\d+$", "", (n or "").strip().lower())
    n = re.sub(r"[^a-z0-9]", "", n)
    for w in ("3dpcb", "pcb3d", "pcb"):
        n = n.replace(w, "")
    return n


def names_related(a, b):
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return False
    return na == nb or (len(na) >= 3 and na in nb) or (len(nb) >= 3 and nb in na)


def build_entries(app, saved_doc, cfg, opened_by_us, skipped):
    """Saved doc first, then connected files, then boards/schematics from the same folder, then other open documents."""
    entries = []     # (doc, relation, key, data_file)
    seen = set()
    projects = []    # electronics project files (.fprj): never opened, only used to find board/schematic

    def add(doc, rel, df):
        k = doc_key(doc)
        if k in seen:
            return False
        seen.add(k)
        entries.append((doc, rel, k, df))
        return True

    def open_and_add(df, rel):
        try:
            doc = find_open_doc(app, df.id)
            if not doc:
                doc = open_datafile(app, df)
                if doc:
                    opened_by_us.append(doc)
            if doc:
                add(doc, rel, df)
                return True
            skipped.append((file_name(df) or df.id, "could not be opened"))
            log(f"could not open '{file_name(df)}' (.{file_ext(df)})")
        except Exception:
            log("error while opening a file:\n" + traceback.format_exc())
        return False

    root_df = None
    try:
        root_df = saved_doc.dataFile
    except Exception:
        pass
    add(saved_doc, "main", root_df)

    # 1) connected files through references
    if root_df:
        try:
            connected = collect_connected(root_df, cfg)
            log(f"references: {len(connected)} file(s) connected to '{saved_doc.name}'")
            for df, rel in connected:
                if df.id == root_df.id:
                    continue
                log(f"  reference: '{file_name(df)}' (.{file_ext(df)}) [{rel}]")
                if is_project_ext(file_ext(df)):
                    projects.append(df)
                    continue
                open_and_add(df, rel)
        except Exception:
            log("error while collecting connected files:\n" + traceback.format_exc())
    else:
        log("the saved document has no cloud data file (not saved to the cloud yet?)")

    # 2) board / schematic files that live next to the exported files (and next to .fprj project files)
    mode = str(cfg.get("find_boards_in_folder", "related")).lower()
    if mode != "off":
        try:
            folders = {}   # folder id -> (folder, [names of files in the export that live there])
            sources = [(doc.name, df) for doc, rel, key, df in entries if df is not None and file_ext(df) != "f2d"]
            sources += [(file_name(p), p) for p in projects]
            for nm, df in sources:
                try:
                    folder = df.parentFolder
                    if folder is None:
                        continue
                    fid = folder.id
                except Exception:
                    continue
                folders.setdefault(fid, (folder, []))[1].append(nm)

            for fid, (folder, names) in folders.items():
                try:
                    files = folder.dataFiles
                    cands, listing = [], []
                    for i in range(files.count):
                        f = files.item(i)
                        listing.append(f"{file_name(f)}(.{file_ext(f)})")
                        if is_electronics_ext(file_ext(f)) and f.id not in seen:
                            cands.append(f)
                    log(f"folder contains {files.count} file(s): {', '.join(listing[:20])}")
                    if not cands:
                        continue

                    if mode == "all":
                        chosen = cands
                    else:
                        chosen = [f for f in cands if any(names_related(file_name(f), n) for n in names)]
                        if not chosen and len({norm_name(file_name(f)) for f in cands}) == 1:
                            chosen = cands   # only one electronics design in this folder
                    if not chosen:
                        log("electronics files in the folder were skipped (several designs, names do not match): "
                            + ", ".join(file_name(f) for f in cands))
                        continue
                    for f in chosen:
                        if open_and_add(f, "same folder"):
                            log(f"added '{file_name(f)}' (.{file_ext(f)}) from the same folder")
                except Exception:
                    log("folder search failed:\n" + traceback.format_exc())
        except Exception:
            log("folder search failed:\n" + traceback.format_exc())

    # 3) every other open document
    if cfg.get("export_open_docs", True):
        for i in range(app.documents.count):
            d = app.documents.item(i)
            try:
                df = d.dataFile
            except Exception:
                df = None
            add(d, "open", df)

    for doc, rel, key, df in entries:
        log(f"entry: '{doc.name}' [{rel}] .{file_ext(df) if df else 'local'}")
    return entries


# ---------------------------------------------------------------- classification (PCB / Case)
def kind_of(doc, df):
    """'drawing', 'electronics' or 'design' (3D)."""
    ext = file_ext(df) if df else ""
    if ext == "f2d":
        return "drawing"
    if is_electronics_ext(ext) or is_project_ext(ext):
        return "electronics"
    try:
        for p in range(doc.products.count):
            prod = doc.products.item(p)
            if adsk.fusion.Design.cast(prod):
                return "design"
            if adsk_drawing:
                try:
                    if adsk_drawing.Drawing.cast(prod):
                        return "drawing"
                except Exception:
                    pass
    except Exception:
        pass
    return "electronics"


def has_pcb_keyword(name, cfg):
    n = (name or "").lower()
    for k in cfg.get("pcb_keywords", ["pcb"]):
        if str(k).strip() and str(k).strip().lower() in n:
            return True
    return False


def touches_electronics(df):
    """True if a board/schematic file is a direct neighbour (child or parent) of this data file."""
    for attr in ("childReferences", "parentReferences"):
        for c in safe_refs(df, attr):
            if is_electronics_ext(file_ext(c)) or is_project_ext(file_ext(c)):
                return True
    return False


def doc_references_electronics(doc):
    """True if the open document directly references a board/schematic file."""
    try:
        refs = doc.documentReferences
        for i in range(refs.count):
            try:
                if is_electronics_ext(file_ext(refs.item(i).dataFile)):
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def design_has_electronics_occurrence(doc):
    """True if a component placed directly in the design comes from a board/schematic file."""
    try:
        for p in range(doc.products.count):
            design = adsk.fusion.Design.cast(doc.products.item(p))
            if not design:
                continue
            occs = design.rootComponent.occurrences
            for i in range(occs.count):
                occ = occs.item(i)
                try:
                    if occ.isReferencedComponent and is_electronics_ext(file_ext(occ.documentReference.dataFile)):
                        return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


def pcb_reason_for_design(doc, df, cfg):
    """Returns why a 3D design counts as PCB (the 3D PCB model), or None for a case/mechanical part."""
    if df is not None and touches_electronics(df):
        return "linked to a board/schematic/project file"
    if doc_references_electronics(doc):
        return "document references a board/schematic file"
    if design_has_electronics_occurrence(doc):
        return "contains a component from a board/schematic file"
    if has_pcb_keyword(doc.name, cfg) or (df is not None and has_pcb_keyword(file_name(df), cfg)):
        return "name contains a PCB keyword"
    return None


def drawing_category(doc, df, cfg, cats):
    """A drawing goes where the file it was made from went."""
    if df is not None:
        children = safe_refs(df, "childReferences")
        for c in children:
            try:
                cid = c.id
            except Exception:
                continue
            if cats.get(cid) == "pcb":
                return "pcb", f"made from PCB file '{file_name(c)}'"
        for c in children:   # files that are not part of this export: judge by the file itself
            try:
                cid = c.id
            except Exception:
                continue
            if cid in cats:
                continue
            if is_electronics_ext(file_ext(c)) or touches_electronics(c) or has_pcb_keyword(file_name(c), cfg):
                return "pcb", f"made from '{file_name(c)}' which looks like PCB"
        if children:
            return "case", "made from a case/mechanical file"
    if has_pcb_keyword(doc.name, cfg):
        return "pcb", "name contains a PCB keyword"
    return "case", "no PCB link found"


# ---------------------------------------------------------------- export of one document
def export_design(doc, base, folder):
    out = []
    doc_ver = get_version_string(doc)
    design = None
    for p in range(doc.products.count):
        design = adsk.fusion.Design.cast(doc.products.item(p))
        if design:
            break
    if not design:
        return out
    em, rc = design.exportManager, design.rootComponent
    exports_3d = (
        (".step", lambda p: em.execute(em.createSTEPExportOptions(p, rc)), "3D STEP CAD model"),
        (".stl", lambda p: em.execute(em.createSTLExportOptions(rc, p)), "3D STL mesh"),
        (".3mf", lambda p: em.execute(em.createC3MFExportOptions(rc, p)), "3D 3MF archive"),
        (".f3d", lambda p: em.execute(em.createFusionArchiveExportOptions(p)), "Native Fusion 3D archive"),
    )
    for ext, fn, role in exports_3d:
        try:
            out_p = os.path.join(folder, base + ext)
            fn(out_p)
            if os.path.exists(out_p):
                out.append((base + ext, role, doc_ver))
            else:
                log(f"{base}{ext}: export ran but no file was created")
        except Exception:
            log(f"{base}{ext} failed:\n" + traceback.format_exc())
    return out


def settle(seconds=0.8):
    """Let Fusion finish loading/activating a document before we run commands on it."""
    end = time.time() + seconds
    while time.time() < end:
        adsk.doEvents()
        time.sleep(0.05)


def export_eagle_file(kind, product, path):
    """Official Electronics API: board -> .brd, schematic -> .sch (EAGLE 9.6.2 format)."""
    try:
        mgr = product.exportManager
        api_path = path.replace("\\", "/")
        if kind == "board":
            opts = mgr.createEagleBrdExportOptions(api_path)
        else:
            opts = mgr.createEagleSchExportOptions(api_path)
        ok = mgr.execute(opts)
        exists = os.path.exists(path)
        log(f"electronics API export of {kind} -> {os.path.basename(path)}: execute returned {ok}, file exists: {exists}")
        return exists
    except Exception:
        log(f"electronics API export of {kind} failed:\n" + traceback.format_exc())
        return False


def export_electronics(app, doc, base, folder):
    out = []
    doc_ver = get_version_string(doc)
    ext_df = file_ext(doc.dataFile) if getattr(doc, "dataFile", None) else ""

    try:
        prods = [doc.products.item(p).objectType for p in range(doc.products.count)]
    except Exception:
        prods = []
    log(f"electronics '{doc.name}' (.{ext_df}), products={prods}, electronics API available: {adsk_electron is not None}")

    try:
        doc.activate()
    except Exception:
        log(f"{base}: could not activate document:\n" + traceback.format_exc())
    settle(0.8)

    # 1) official API
    board, schematic = get_electronics_products(app, doc)
    log(f"electronics API found: board={'yes' if board else 'no'}, schematic={'yes' if schematic else 'no'}")
    if board:
        p = os.path.join(folder, base + ".brd")
        if export_eagle_file("board", board, p):
            out.append((base + ".brd", "2D PCB layout", doc_ver))
    if schematic:
        p = os.path.join(folder, base + ".sch")
        if export_eagle_file("schematic", schematic, p):
            out.append((base + ".sch", "2D Schematic", doc_ver))

    # 2) last resort: EAGLE text command (works on the active document)
    if not out:
        is_board = detect_electronics_type(doc) == "board"
        ext = ".brd" if is_board else ".sch"
        p_eagle = os.path.join(folder, base + ext).replace("\\", "/")
        for cmd in (f'Electron.run "WRITE \'{p_eagle}\'"', f'Electron.run "WRITE \'{p_eagle}\';"'):
            if os.path.exists(p_eagle):
                break
            try:
                res = app.executeTextCommand(cmd)
                log(f"text command Electron.run returned: {str(res)[:200]!r}")
                settle(0.5)
            except Exception as e:
                log(f"text command Electron.run failed: {str(e)[:200]}")
        if os.path.exists(p_eagle):
            out.append((base + ext, "2D PCB layout" if is_board else "2D Schematic", doc_ver))
        else:
            log(f"{base}{ext}: no EAGLE file could be written (API and text command both failed)")

    # 3) native Fusion file from the local cache (only when the document itself is a .fbrd / .fsch)
    native_ext = ".fbrd" if "brd" in ext_df else (".fsch" if "sch" in ext_df else "")
    if native_ext:
        try:
            cached_fp = find_cached_file(doc, native_ext)
            if cached_fp:
                shutil.copy2(cached_fp, os.path.join(folder, base + native_ext))
                out.append((base + native_ext,
                            "Native Fusion 2D PCB" if native_ext == ".fbrd" else "Native Fusion Schematic", doc_ver))
            else:
                log(f"{base}{native_ext}: not found in the local Fusion cache")
        except Exception:
            log(f"{base}{native_ext} copy failed:\n" + traceback.format_exc())
    return out


def export_drawing(doc, base, folder):
    """Exports a Fusion drawing as PDF (uses the Fusion drawing API)."""
    out = []
    if not adsk_drawing:
        log(f"{base}: adsk.drawing is not available in this Fusion version")
        return out
    drw = None
    for p in range(doc.products.count):
        try:
            drw = adsk_drawing.Drawing.cast(doc.products.item(p))
        except Exception:
            drw = None
        if drw:
            break
    if not drw:
        log(f"{base}: no drawing product found")
        return out
    try:
        out_p = os.path.join(folder, base + ".pdf")
        em = drw.exportManager
        opts = em.createPDFExportOptions(out_p)
        em.execute(opts)
        if os.path.exists(out_p):
            out.append((base + ".pdf", "Drawing (PDF)", get_version_string(doc)))
        else:
            log(f"{base}.pdf: export ran but no file was created")
    except Exception:
        log(f"{base}.pdf drawing export failed:\n" + traceback.format_exc())
    return out


# ---------------------------------------------------------------- main export
def perform_silent_export(saved_doc, force=False):
    """Exports the saved document and everything connected to it. Returns (files written, errors)."""
    global is_exporting
    if is_exporting:
        log("skip: an export is already running")
        return (0, 0)
    cfg = load_config()
    if not force and not cfg.get("enabled", True):
        return (0, 0)
    repo_path = cfg.get("repo_path", "")
    if not repo_path or not os.path.exists(repo_path):
        log(f"skip: target folder missing or invalid: '{repo_path}'")
        return (0, 0)

    app = adsk.core.Application.get()
    is_exporting = True
    opened_by_us = []
    active_doc = None
    exported_files = []   # (relative path, role, version, relation)
    skipped = []          # (name, reason)
    errors = 0
    try:
        active_doc = app.activeDocument or saved_doc
        project_name = clean_name(saved_doc.name)
        export_dir = os.path.join(repo_path, project_name)
        os.makedirs(export_dir, exist_ok=True)
        reset_log()
        log(f"=== export started (version {ADDIN_VERSION}): {saved_doc.name} -> {export_dir}")
        if adsk_electron is None:
            log("NOTE: adsk.electron (Electronics API) is not available in this Fusion version")

        pcb_folder = clean_folder(cfg.get("pcb_folder", "PCB"), "PCB")
        case_folder = clean_folder(cfg.get("case_folder", "Case"), "Case")
        rename_dups = bool(cfg.get("rename_duplicates", False))

        entries = build_entries(app, saved_doc, cfg, opened_by_us, skipped)
        log(f"{len(entries)} document(s) to export")

        # classify: first everything that is not a drawing, then the drawings
        kinds, cats = {}, {}
        for doc, rel, key, df in entries:
            try:
                kind = kind_of(doc, df)
                kinds[key] = kind
                if kind == "electronics":
                    cats[key] = "pcb"
                elif kind == "design":
                    reason = pcb_reason_for_design(doc, df, cfg)
                    cats[key] = "pcb" if reason else "case"
                    log(f"classified '{doc.name}' as {'PCB (' + reason + ')' if reason else 'Case'}")
            except Exception:
                kinds[key] = "design"
                cats[key] = "case"
                log(f"classification of '{doc.name}' failed, using Case:\n" + traceback.format_exc())
        for doc, rel, key, df in entries:
            if kinds.get(key) == "drawing":
                try:
                    cat, why = drawing_category(doc, df, cfg, cats)
                except Exception:
                    cat, why = "case", "classification failed"
                    log(f"drawing classification of '{doc.name}' failed:\n" + traceback.format_exc())
                cats[key] = cat
                log(f"classified drawing '{doc.name}' as {cat.upper()} ({why})")

        # export
        used_names = {}
        for doc, rel, key, df in entries:
            try:
                kind = kinds.get(key, "design")
                if kind == "drawing" and not cfg.get("export_drawings", True):
                    continue
                sub = pcb_folder if cats.get(key) == "pcb" else case_folder
                folder = os.path.join(export_dir, sub)
                os.makedirs(folder, exist_ok=True)

                # duplicate check only within the same type of file (board / schematic / 3D / drawing)
                group = detect_electronics_type(doc) if kind == "electronics" else kind
                base = unique_base(clean_name(doc.name), sub, group, key, used_names, rename_dups)
                log(f"exporting '{doc.name}' as {kind} [{rel}] -> {sub}/{base}")

                if kind == "design":
                    result = export_design(doc, base, folder)
                elif kind == "electronics":
                    result = export_electronics(app, doc, base, folder)
                else:
                    result = export_drawing(doc, base, folder)

                if not result:
                    skipped.append((doc.name, f"{kind} export produced no file (see export_log.txt)"))
                for f_name, f_role, f_ver in result:
                    exported_files.append((f"{sub}/{f_name}", f_role, f_ver, rel))
            except Exception:
                errors += 1
                log(f"export of '{doc.name}' failed:\n" + traceback.format_exc())

        # VERSION.txt
        lines = [
            f"Main File: {project_name}",
            f"Main Version: {get_version_string(saved_doc)}",
            f"Full Name: {saved_doc.name}",
            f"Exported At: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Documents processed: {len(entries)}",
            "",
            "=== Exported Files ===",
        ]
        for f_name, f_role, f_ver, f_rel in exported_files:
            lines.append(f"- {f_name} ({f_ver}): {f_role} [{f_rel}]")
        if skipped:
            lines += ["", "=== Not Exported ==="]
            for nm, reason in skipped:
                lines.append(f"- {nm}: {reason}")
        with open(os.path.join(export_dir, "VERSION.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        log(f"=== export finished: {len(exported_files)} file(s), {errors} error(s)")

    except Exception:
        errors += 1
        log("export crashed:\n" + traceback.format_exc())
    finally:
        # close the documents we opened only for the export
        for d in opened_by_us:
            try:
                d.close(False)
            except Exception:
                pass
        try:
            if active_doc:
                active_doc.activate()
        except Exception:
            pass
        is_exporting = False
    return (len(exported_files), errors)


def get_toggle_label(enabled):
    return "GitHub Auto-Export: ON" if enabled else "GitHub Auto-Export: OFF"


# ---------------------------------------------------------------- event handlers
def find_doc(app, doc_id, name):
    if doc_id:
        d = find_open_doc(app, doc_id)
        if d:
            return d
    for i in range(app.documents.count):
        d = app.documents.item(i)
        try:
            if d.name == name:
                return d
        except Exception:
            pass
    return app.activeDocument


class ExportRunHandler(adsk.core.CustomEventHandler):
    """Runs the export right AFTER the save event has finished (safe to open other documents)."""
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            info = json.loads(args.additionalInfo or "{}")
            app = adsk.core.Application.get()
            doc = find_doc(app, info.get("id", ""), info.get("name", ""))
            if doc:
                perform_silent_export(doc, force=False)
            else:
                log("save event: document not found anymore")
        except Exception:
            log("custom event handler failed:\n" + traceback.format_exc())


class DocumentSavedHandler(adsk.core.DocumentEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            ev = adsk.core.DocumentEventArgs.cast(args)
            if not ev or not ev.document:
                return
            if not load_config().get("enabled", True):
                return
            doc = ev.document
            df_id = ""
            try:
                if doc.dataFile:
                    df_id = doc.dataFile.id
            except Exception:
                pass
            app = adsk.core.Application.get()
            try:
                app.fireCustomEvent(CUSTOM_EVENT_ID, json.dumps({"id": df_id, "name": doc.name}))
            except Exception:
                log("custom event failed, exporting directly:\n" + traceback.format_exc())
                perform_silent_export(doc, force=False)
        except Exception:
            log("save handler failed:\n" + traceback.format_exc())


class ToggleExecHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        app = adsk.core.Application.get()
        ui = app.userInterface
        cfg = load_config()
        new_state = not cfg.get("enabled", True)
        cfg["enabled"] = new_state
        save_config(cfg)

        cmd_def = ui.commandDefinitions.itemById(TOGGLE_CMD_ID)
        if cmd_def:
            cmd_def.name = get_toggle_label(new_state)
            cmd_def.resourceFolder = RES_GREEN if new_state else RES_RED

        ui.messageBox(
            f"GitHub Auto-Export is now {'ON (Green)' if new_state else 'OFF (Red)'}.\n\n"
            f"Target Folder: {cfg.get('repo_path', '')}"
        )


class ToggleCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        on_exec = ToggleExecHandler()
        args.command.execute.add(on_exec)
        handlers.append(on_exec)


class NowExecHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        app = adsk.core.Application.get()
        ui = app.userInterface
        if not app.activeDocument:
            ui.messageBox("No active document open.")
            return
        count, errors = perform_silent_export(app.activeDocument, force=True)
        msg = f"Export complete! {count} file(s) written."
        if errors or count == 0:
            msg += f"\n\nSomething went wrong. See the log file:\n{LOG_FILE}"
        ui.messageBox(msg)


class NowCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        on_exec = NowExecHandler()
        args.command.execute.add(on_exec)
        handlers.append(on_exec)


class FolderExecHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        app = adsk.core.Application.get()
        ui = app.userInterface
        cfg = load_config()
        dlg = ui.createFolderDialog()
        dlg.title = "Select Local GitHub Repository Folder"
        if dlg.showDialog() == adsk.core.DialogResults.DialogOK:
            cfg["repo_path"] = dlg.folder
            save_config(cfg)
            ui.messageBox(f"Folder updated:\n{dlg.folder}")


class FolderCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        on_exec = FolderExecHandler()
        args.command.execute.add(on_exec)
        handlers.append(on_exec)


# ---------------------------------------------------------------- UI setup
def cleanup_ui(ui):
    qat = ui.toolbars.itemById("QAT")
    if qat:
        for cid in (TOGGLE_CMD_ID, NOW_CMD_ID, FOLDER_CMD_ID):
            c = qat.controls.itemById(cid)
            if c:
                c.deleteMe()

    for pid in ("SolidScriptsAddinsPanel", "PCBScriptsAddinsPanel"):
        panel = ui.allToolbarPanels.itemById(pid)
        if panel:
            for cid in (TOGGLE_CMD_ID, NOW_CMD_ID, FOLDER_CMD_ID):
                c = panel.controls.itemById(cid)
                if c:
                    c.deleteMe()

    for cid in (TOGGLE_CMD_ID, NOW_CMD_ID, FOLDER_CMD_ID):
        d = ui.commandDefinitions.itemById(cid)
        if d:
            d.deleteMe()


def add_to_top_bar(ui, cdef, cid):
    """Puts the command next to Save in the top bar and checks that it really appeared."""
    qat = ui.toolbars.itemById("QAT")
    if not qat:
        return "no top bar (QAT) found"
    if qat.controls.itemById(cid):
        return "ok"
    attempts = (
        lambda: qat.controls.addCommand(cdef, "SaveCommand", False),   # right after Save
        lambda: qat.controls.addCommand(cdef),                         # fallback: at the end
    )
    for attempt in attempts:
        try:
            attempt()
            ctrl = qat.controls.itemById(cid)
            if ctrl:
                try:
                    ctrl.isVisible = True
                except Exception:
                    pass
                return "ok"
        except Exception:
            log(f"top bar attempt failed for {cid}:\n" + traceback.format_exc())
    return "FAILED"


def run(context):
    global custom_event
    ui = None
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        ensure_icons()
        cleanup_ui(ui)
        log(f"add-in started, version {ADDIN_VERSION}")

        cfg = load_config()
        if not cfg.get("repo_path") or not os.path.exists(cfg["repo_path"]):
            dlg = ui.createFolderDialog()
            dlg.title = "Select Your Local GitHub Repository Folder"
            if dlg.showDialog() != adsk.core.DialogResults.DialogOK:
                return
            cfg["repo_path"] = dlg.folder
            save_config(cfg)

        is_on = cfg.get("enabled", True)
        toggle_icon_dir = RES_GREEN if is_on else RES_RED

        buttons = (
            (TOGGLE_CMD_ID, get_toggle_label(is_on), "Toggle auto-export on save", ToggleCreatedHandler(), toggle_icon_dir),
            (NOW_CMD_ID, "GitHub Export Now", "Export open file and all connected files immediately", NowCreatedHandler(), RES_BLUE),
            (FOLDER_CMD_ID, "GitHub Export Folder...", "Choose the target GitHub repository folder", FolderCreatedHandler(), RES_ORANGE),
        )

        # 1) create the command definitions and add them to the Scripts and Add-Ins panels
        cdefs = {}
        for cid, label, tip, created_handler, icon_dir in buttons:
            cdef = ui.commandDefinitions.addButtonDefinition(cid, label, tip, icon_dir)
            cdef.commandCreated.add(created_handler)
            handlers.append(created_handler)
            cdefs[cid] = cdef

            for pid in ("SolidScriptsAddinsPanel", "PCBScriptsAddinsPanel"):
                try:
                    panel = ui.allToolbarPanels.itemById(pid)
                    if panel:
                        ctrl = panel.controls.addCommand(cdef)
                        ctrl.isPromoted = True
                        ctrl.isPromotedByDefault = True
                except Exception:
                    log(f"could not add '{label}' to panel {pid}:\n" + traceback.format_exc())

        # 2) top bar next to Save. Added in reverse so the final order is Toggle, Now, Folder.
        results = {}
        for cid, label, tip, created_handler, icon_dir in reversed(buttons):
            results[cid] = add_to_top_bar(ui, cdefs[cid], cid)
            log(f"top bar button '{label}': {results[cid]}")

        # custom event: the export runs right after the save event has finished
        try:
            app.unregisterCustomEvent(CUSTOM_EVENT_ID)
        except Exception:
            pass
        custom_event = app.registerCustomEvent(CUSTOM_EVENT_ID)
        on_run = ExportRunHandler()
        custom_event.add(on_run)
        handlers.append(on_run)

        on_saved = DocumentSavedHandler()
        app.documentSaved.add(on_saved)
        handlers.append(on_saved)

        if not context.get("IsApplicationStartup", False):
            msg = (
                f"GitHub Auto-Export Add-In is active! (version {ADDIN_VERSION})\n\n"
                "Look next to Save in the top bar:\n"
                "• Green / Red square = Toggle Auto-Export ON / OFF\n"
                "• Blue square = Export Now (includes all connected files)\n"
                "• Orange square = Choose the target folder\n"
            )
            if adsk_electron is None:
                msg += "\nNote: this Fusion version has no Electronics API (adsk.electron), board export may not work.\n"
            if results.get(FOLDER_CMD_ID) != "ok":
                msg += (
                    "\nThe orange folder button could not be placed in the top bar "
                    f"({results.get(FOLDER_CMD_ID)}).\n"
                    "You can still find it in the Utilities tab > Add-Ins panel,\n"
                    "or edit repo_path in auto_github_export_config.json.\n"
                )
            msg += f"\nLog file: {LOG_FILE}"
            ui.messageBox(msg)

    except Exception:
        log("run failed:\n" + traceback.format_exc())
        if ui:
            ui.messageBox(traceback.format_exc(), "Add-In Error")


def stop(context):
    app = adsk.core.Application.get()
    cleanup_ui(app.userInterface)
    for h in handlers:
        try:
            app.documentSaved.remove(h)
        except Exception:
            pass
    try:
        if custom_event:
            for h in handlers:
                try:
                    custom_event.remove(h)
                except Exception:
                    pass
        app.unregisterCustomEvent(CUSTOM_EVENT_ID)
    except Exception:
        pass
    handlers.clear()
    log("add-in stopped")