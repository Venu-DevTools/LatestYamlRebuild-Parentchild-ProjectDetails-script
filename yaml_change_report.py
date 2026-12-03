#!/usr/bin/env python3
"""
Old-vs-new YAML change summary (read-only: never modifies any YAML).

Projects CSV - two columns:  spaceName,childProjectName
    CIAM,rk-ciam-authenticator
    QR,nps-qr-portal

Output - ONE csv:  YAML_change_summary_<timestamp>.csv   with columns
    Space | Child-project | Old YAML content | New YAML content | What changes

  * Old/New YAML content = the full text of the files (multi-line cells)
  * What changes = result of the entry-by-entry verification + every change, one per line
  * If the old/new file is not found: row keeps only Space + Child-project, message printed.

File lookup: exact name first, then tolerant (case-insensitive, '-' == '_').

Usage:
    python3 yaml_change_report.py projects.csv --old-dir oldyaml --new-dir newyaml --out-dir report
Requires: ruamel.yaml
"""
import argparse, csv, hashlib, sys
from datetime import datetime
from pathlib import Path
from ruamel.yaml import YAML

NEW_SUFFIX = "-newconfig"
CONFIG_SUFFIXES = ("/config", "/conf")           # same rule as add_binary_config.py
BINARY_EXT = (".jar", ".war", ".ear", ".zip", ".tar.gz", ".tgz")
CONFIG_EXT = (".properties", ".yml", ".yaml", ".xml", ".conf", ".cfg", ".ini", ".json", ".env", ".toml")
CONFIG_DIRS = {"config", "configs", "conf", "configuration", "properties", "cfg"}
VALID_ENVS = ("SIT", "UAT", "Prod")              # the only envs the onboarding script handles
REQUIRED_KEYS = ("env", "serverHost", "serverIP", "userId", "serviceName", "start", "stop")


# ----------------------------------------------------------------- helpers
def norm(p):
    return "" if p is None else str(p).strip().rstrip("/")

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def load_yaml(path):
    with open(path) as f:
        return YAML(typ="safe").load(f)

def flatten(val):
    """backup/copy value -> [(group or None, entry dict)]. list = old format, dict = new format."""
    out = []
    if isinstance(val, list):
        out = [(None, e if isinstance(e, dict) else {}) for e in val]
    elif isinstance(val, dict):
        for g, lst in val.items():
            for e in (lst or []):
                out.append((g, e if isinstance(e, dict) else {}))
    return out

def group_sanity(src, group):
    """independent sanity check of the binary/config decision."""
    low = norm(src).lower()
    last = low.split("/")[-1]
    is_bin = low.endswith(BINARY_EXT)
    is_cfg = (low.startswith("appconfigs/") or "*" in last
              or low.endswith(CONFIG_EXT) or last in CONFIG_DIRS)
    if group == "config" and is_bin:
        return "config group but source looks like an artifact"
    if group == "binary" and is_cfg and not is_bin:
        return "binary group but source looks like config"
    return ""


# ------------------------------------------------- per-entry relation rules
def relation_backup(old_d, new_d, new_group, old_group):
    """Return (change_type, note) if new desgPath is an allowed result of old desgPath, else None."""
    o, n = "" if old_d is None else str(old_d), "" if new_d is None else str(new_d)
    if old_group is not None:                       # old file already in new format
        return ("UNCHANGED", "") if o == n else None
    base = norm(o)
    trimmed = "trailing slash trimmed (equivalent path)" if o != base else ""
    if new_group == "config" and base.lower().endswith(CONFIG_SUFFIXES):
        return ("SUFFIX_SKIPPED_ALREADY_CONFIG", trimmed) if n == base else None
    if new_group == "binary" and base.lower().endswith("/binary"):
        return ("SUFFIX_SKIPPED_ALREADY_BINARY", trimmed) if n == base else None
    if new_group in ("binary", "config") and n == f"{base}/{new_group}":
        return (f"SUFFIX_APPENDED_/{new_group}", "")
    return None

def relation_copy(old_d, new_d, new_group, old_group):
    o, n = "" if old_d is None else str(old_d), "" if new_d is None else str(new_d)
    return ("REGROUPED_ONLY (path unchanged)" if old_group is None else "UNCHANGED", "") if o == n else None

def match_section(old_items, new_items, rel):
    """Match each OLD entry to a NEW entry (same sourcePath, allowed desgPath)."""
    used = [False] * len(new_items)
    rows = []
    for og, oe in old_items:
        osrc = str(oe.get("sourcePath"))
        found = cand = None
        for ni, (ng, ne) in enumerate(new_items):
            if used[ni] or str(ne.get("sourcePath")) != osrc:
                continue
            if cand is None:
                cand = ni
            r = rel(oe.get("desgPath"), ne.get("desgPath"), ng, og)
            if r:
                found = (ni, r)
                break
        if found:
            ni, (ctype, note) = found
            used[ni] = True
            rows.append(dict(old=oe, new=new_items[ni][1], group=new_items[ni][0],
                             change=ctype, note=note, ok=True))
        elif cand is not None:
            used[cand] = True
            rows.append(dict(old=oe, new=new_items[cand][1], group=new_items[cand][0],
                             change="DESGPATH_ALTERED", note="path differs from the allowed rule", ok=False))
        else:
            rows.append(dict(old=oe, new=None, group="", change="MISSING_IN_NEW",
                             note="old entry not found in new file", ok=False))
    leftovers = [new_items[i] for i, u in enumerate(used) if not u]
    return rows, leftovers


# ------------------------------------------------------- project comparison
def compare(old_path, new_path):
    R = dict(status="PASS", notes=[], details=[], servers=0, envs="", old_backup=0, old_copy=0,
             n_bin_bk=0, n_cfg_bk=0, n_bin_cp=0, n_cfg_cp=0, app_bin=0, app_cfg=0, skipped=0,
             added=0, altered=0, unexpected=0, other_changed=0, group_review=0, trimmed=0,
             ready_issues=0)
    fail = lambda m: (R["notes"].append("FAIL: " + m), R.__setitem__("status", "FAIL"))
    review = lambda m: (R["notes"].append("REVIEW: " + m),
                        R.__setitem__("status", "FAIL" if R["status"] == "FAIL" else "REVIEW"))

    try:
        old, new = load_yaml(old_path), load_yaml(new_path)
    except Exception as e:
        fail(f"YAML parse error: {str(e).splitlines()[0]}")
        return R

    # ---- structure outside servers
    if not (isinstance(old, dict) and isinstance(new, dict)):
        fail("YAML root is not a mapping")
        return R
    for k in sorted(set(old) | set(new)):
        if k != "onboarding" and old.get(k) != new.get(k):
            R["other_changed"] += 1; fail(f"top-level key '{k}' differs")
    oo, no = old.get("onboarding") or {}, new.get("onboarding") or {}
    for k in sorted(set(oo) | set(no)):
        if k != "servers" and oo.get(k) != no.get(k):
            R["other_changed"] += 1; fail(f"onboarding.{k} differs")
    osv, nsv = oo.get("servers") or [], no.get("servers") or []
    R["servers"] = len(nsv)
    R["envs"] = "/".join(sorted({str(s.get("env")) for s in nsv if isinstance(s, dict)}))
    if len(osv) != len(nsv):
        fail(f"server count differs (old {len(osv)} vs new {len(nsv)})")
        return R

    for i, (os_, ns_) in enumerate(zip(osv, nsv), start=1):
        ctx = dict(n=i, env=ns_.get("env"), host=ns_.get("serverHost"))

        # ---- every non-backup/copy field must be identical
        for k in sorted((set(os_) | set(ns_)) - {"backup", "copy"}):
            if os_.get(k) != ns_.get(k):
                R["other_changed"] += 1
                fail(f"server {i}: field '{k}' differs")
                R["details"].append(dict(ctx, section=f"field:{k}", osrc=os_.get(k), odst="", nsrc=ns_.get(k),
                                         ndst="", group="", change="FIELD_ALTERED", ok="MISMATCH", note=""))

        # ---- onboarding readiness of the NEW file
        miss = [k for k in REQUIRED_KEYS if ns_.get(k) in (None, "")]
        if miss:
            R["ready_issues"] += 1; review(f"server {i}: missing/empty {','.join(miss)} (onboarding script will skip/fail)")
        if ns_.get("env") not in VALID_ENVS:
            R["ready_issues"] += 1; review(f"server {i}: env '{ns_.get('env')}' not one of {'/'.join(VALID_ENVS)} (case-sensitive)")

        # ---- copy first (needed to validate an added config backup)
        old_copy, new_copy = flatten(os_.get("copy")), flatten(ns_.get("copy"))
        old_bk, new_bk = flatten(os_.get("backup")), flatten(ns_.get("backup"))
        R["old_copy"] += len(old_copy); R["old_backup"] += len(old_bk)
        R["n_bin_cp"] += sum(1 for g, _ in new_copy if g == "binary")
        R["n_cfg_cp"] += sum(1 for g, _ in new_copy if g == "config")
        R["n_bin_bk"] += sum(1 for g, _ in new_bk if g == "binary")
        R["n_cfg_bk"] += sum(1 for g, _ in new_bk if g == "config")

        for section, oi, ni, rel in (("copy", old_copy, new_copy, relation_copy),
                                     ("backup", old_bk, new_bk, relation_backup)):
            rows, left = match_section(oi, ni, rel)
            for r in rows:
                ct = r["change"]
                if ct == "SUFFIX_APPENDED_/binary": R["app_bin"] += 1
                elif ct == "SUFFIX_APPENDED_/config": R["app_cfg"] += 1
                elif ct.startswith("SUFFIX_SKIPPED"): R["skipped"] += 1
                if "trimmed" in r["note"]: R["trimmed"] += 1
                if not r["ok"]:
                    R["altered"] += 1; fail(f"server {i} {section}: {r['old'].get('sourcePath')} -> {ct}")
                ne = r["new"] or {}
                gs = group_sanity(ne.get("sourcePath"), r["group"]) if r["new"] else ""
                if gs:
                    R["group_review"] += 1; review(f"server {i} {section}: {ne.get('sourcePath')} - {gs}")
                R["details"].append(dict(ctx, section=section, osrc=r["old"].get("sourcePath"), odst=r["old"].get("desgPath"),
                                         nsrc=ne.get("sourcePath", ""), ndst=ne.get("desgPath", ""), group=r["group"],
                                         change=ct, ok="OK" if r["ok"] else "MISMATCH",
                                         note="; ".join(x for x in (r["note"], gs) if x)))
            # ---- entries present only in the new file
            for g, ne in left:
                src, dst = ne.get("sourcePath"), str(ne.get("desgPath"))
                cfg_dests = {norm(c.get("desgPath")) for cg, c in new_copy if cg == "config"}
                bin_bases = {norm(b.get("desgPath")).rsplit("/", 1)[0] for bg, b in new_bk if bg == "binary"}
                if (section == "backup" and g == "config" and norm(src) in cfg_dests
                        and dst.endswith("/config")):
                    R["added"] += 1
                    note = "new config backup (copy config existed without backup)"
                    if dst.rsplit("/", 1)[0] not in bin_bases:
                        review(f"server {i}: added config backup path not under the binary backup path")
                        note += "; path differs from binary backup base"
                    R["details"].append(dict(ctx, section=section, osrc="", odst="", nsrc=src, ndst=dst, group=g,
                                             change="ADDED_CONFIG_BACKUP", ok="OK", note=note))
                else:
                    R["unexpected"] += 1; fail(f"server {i} {section}: unexpected new entry {src}")
                    R["details"].append(dict(ctx, section=section, osrc="", odst="", nsrc=src, ndst=dst, group=g,
                                             change="UNEXPECTED_NEW_ENTRY", ok="MISMATCH", note=""))
    return R


def format_changes(R):
    """Human-readable, line-by-line description of what changed (and proof that nothing else did)."""
    st = R["status"]
    clean = R["altered"] == R["unexpected"] == R["other_changed"] == 0
    L = []
    if st == "PASS":
        L.append("RESULT: PASS - no existing path was altered (verified entry by entry)")
    elif st == "REVIEW":
        L.append("RESULT: PASS, CHECK 'REVIEW' LINES - no existing path was altered")
    else:
        L.append("RESULT: FAIL - see the lines marked !!")
    if R["details"]:
        bits = []
        if R["app_bin"]: bits.append(f"{R['app_bin']} backup desgPath(s) got /binary")
        if R["app_cfg"]: bits.append(f"{R['app_cfg']} backup desgPath(s) got /config")
        if R["skipped"]: bits.append(f"{R['skipped']} backup desgPath(s) kept as-is (already end in config/conf/binary)")
        if R["added"]: bits.append(f"{R['added']} config backup entr{'y' if R['added'] == 1 else 'ies'} added")
        L.append("SUMMARY: " + ("; ".join(bits) if bits else "no desgPath changes")
                 + ("; all copy paths, all sourcePaths and all server fields unchanged" if clean else ""))

    rank = {"backup": 1, "copy": 2}
    order, by_server = [], {}
    for d in R["details"]:
        if d["n"] not in by_server:
            order.append(d["n"]); by_server[d["n"]] = []
        by_server[d["n"]].append(d)

    for n in order:
        items = sorted(by_server[n], key=lambda d: rank.get(d["section"], 0))
        L.append("")
        L.append(f"Server {n}  [{items[0]['env']} / {items[0]['host']}]")
        for d in items:
            ct, g, sec = d["change"], d["group"], d["section"]
            if ct == "FIELD_ALTERED":
                L.append(f"  !! field '{sec[6:]}' differs: old={d['osrc']}  new={d['nsrc']}")
            elif ct.startswith("SUFFIX_APPENDED"):
                L.append(f"  backup > {g}: sourcePath {d['osrc']}")
                L.append(f"      desgPath: {d['odst']}  ->  {d['ndst']}   ({ct.split('_')[-1]} appended)")
            elif ct.startswith("SUFFIX_SKIPPED"):
                L.append(f"  backup > {g}: sourcePath {d['osrc']}")
                extra = "; trailing slash removed" if "trimmed" in d["note"] else ""
                L.append(f"      desgPath: {d['odst']}  ->  {d['ndst']}   (kept - already ends with /{ 'binary' if g == 'binary' else 'config or /conf' }{extra})")
            elif ct == "ADDED_CONFIG_BACKUP":
                L.append("  backup > config: NEW ENTRY ADDED (config copy existed but had no backup)")
                L.append(f"      sourcePath: {d['nsrc']}")
                L.append(f"      desgPath:   {d['ndst']}")
            elif ct.startswith("REGROUPED") or ct == "UNCHANGED":
                L.append(f"  {sec} > {g}: sourcePath {d['osrc']}  |  desgPath {d['odst']}   (unchanged, grouped under {g})")
            elif ct == "DESGPATH_ALTERED":
                L.append(f"  !! {sec} > {g}: sourcePath {d['osrc']}")
                L.append(f"      desgPath: {d['odst']}  ->  {d['ndst']}   ALTERED (not the agreed rule)")
            elif ct == "MISSING_IN_NEW":
                L.append(f"  !! {sec}: sourcePath {d['osrc']}  |  desgPath {d['odst']}   MISSING in new file")
            elif ct == "UNEXPECTED_NEW_ENTRY":
                L.append(f"  !! {sec} > {g}: UNEXPECTED new entry sourcePath {d['nsrc']}  |  desgPath {d['ndst']}")

    notes = [x for x in R["notes"] if x.startswith("REVIEW:") or (x.startswith("FAIL:") and not R["details"])]
    if notes:
        L.append(""); L.append("NOTES:")
        L.extend("  " + x for x in notes)
    return "\n".join(L)


# -------------------------------------------------------------- CSV driving
def read_projects(path):
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.reader(f):
            r = [c.strip() for c in r]
            if len(r) < 2 or not r[0] or not r[1] or r[0].startswith("#"):
                continue
            if r[0].lower().replace(" ", "") in ("space", "spacename") :
                continue                                   # header row
            rows.append((r[0], r[1]))
    return rows

def tkey(name):
    """tolerant match key: lower-case, '_' == '-'"""
    return name.strip().lower().replace("_", "-")

def build_index(folder, is_new):
    idx = {}
    for f in sorted(list(folder.glob("*.yaml")) + list(folder.glob("*.yml"))):
        stem = f.stem[: -len(NEW_SUFFIX)] if (is_new and f.stem.endswith(NEW_SUFFIX)) else f.stem
        idx.setdefault(tkey(stem), []).append(f)
    return idx

def find_file(project, folder, idx, is_new):
    """exact name first, then tolerant match. returns (path or None, problem text)."""
    exact = folder / (project + (NEW_SUFFIX if is_new else "") + ".yaml")
    if exact.is_file():
        return exact, ""
    hits = idx.get(tkey(project), [])
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return None, "AMBIGUOUS, several files match: " + ", ".join(h.name for h in hits)
    return None, "not found"

COLS = ["Space", "Child-project", "Old YAML content", "New YAML content", "What changes"]
CELL_LIMIT = 32000                                   # Excel cell limit is 32,767 characters

def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().replace("\r\n", "\n").rstrip()

def cap(text, name):
    if len(text) <= CELL_LIMIT:
        return text
    print(f"[WARN] {name}: content longer than Excel's cell limit, truncated in the CSV")
    return text[:CELL_LIMIT - 60] + "\n...[TRUNCATED - Excel cell limit]"

def main():
    ap = argparse.ArgumentParser(description="Old-vs-new YAML change summary (read-only)")
    ap.add_argument("projects_csv", help="CSV with: spaceName,childProjectName")
    ap.add_argument("--old-dir", required=True)
    ap.add_argument("--new-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    a = ap.parse_args()

    old_dir, new_dir, out_dir = Path(a.old_dir), Path(a.new_dir), Path(a.out_dir)
    for d in (old_dir, new_dir):
        if not d.is_dir():
            sys.exit(f"ERROR: folder not found: {d}")
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    old_idx, new_idx = build_index(old_dir, False), build_index(new_dir, True)
    projects = read_projects(a.projects_csv)
    print(f"Projects in CSV: {len(projects)} | old yaml files: {sum(len(v) for v in old_idx.values())} "
          f"| new yaml files: {sum(len(v) for v in new_idx.values())}\n")

    rows, counts, used_old, used_new = [], {}, set(), set()

    for space, proj in projects:
        base = {"Space": space, "Child-project": proj}
        op, why_o = find_file(proj, old_dir, old_idx, False)
        np_, why_n = None, "old yaml not found"
        if op is not None:                               # prefer <old name>-newconfig.yaml
            derived = new_dir / f"{op.stem}{NEW_SUFFIX}{op.suffix}"
            np_, why_n = (derived, "") if derived.is_file() else find_file(proj, new_dir, new_idx, True)

        if op is None or np_ is None:
            if op is None:
                print(f"[MISSING] {space} / {proj}: old yaml {why_o} in '{old_dir}' -> row left empty")
            else:
                print(f"[MISSING] {space} / {proj}: new yaml {why_n} in '{new_dir}' (old: {op.name}) -> row left empty")
            rows.append(base)                             # empty row: only Space + Child-project
            counts["MISSING"] = counts.get("MISSING", 0) + 1
            continue

        used_old.add(op.name); used_new.add(np_.name)
        R = compare(op, np_)
        print(f"[{R['status']}] {space} / {proj}: {op.name} vs {np_.name}"
              + (f"  -> {' | '.join(R['notes'])[:160]}" if R["notes"] else ""))
        counts[R["status"]] = counts.get(R["status"], 0) + 1
        rows.append(dict(base, **{
            "Old YAML content": cap(read_text(op), op.name),
            "New YAML content": cap(read_text(np_), np_.name),
            "What changes": cap(format_changes(R), f"{proj} (changes)")}))

    unlisted = [f"{d.name}/{f.name}" for d, used in ((old_dir, used_old), (new_dir, used_new))
                for f in sorted(list(d.glob("*.yaml")) + list(d.glob("*.yml"))) if f.name not in used]
    if unlisted:
        print(f"\n[INFO] {len(unlisted)} yaml file(s) in the folders were not matched to any CSV row:")
        for u in unlisted:
            print(f"       {u}")

    out = out_dir / f"YAML_change_summary_{ts}.csv"
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader(); w.writerows(rows)

    print(f"\nSummary CSV: {out}\n")
    for k in ("PASS", "REVIEW", "FAIL", "MISSING"):
        if counts.get(k):
            print(f"  {k:8} {counts[k]}")
    sys.exit(1 if counts.get("FAIL") or counts.get("MISSING") else 0)

if __name__ == "__main__":
    main()
