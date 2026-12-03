#!/usr/bin/env python3
"""
Convert old onboarding YAML (flat backup/copy lists) into the new structure:

  backup:                      backup:
    - sourcePath: ...            binary:
      desgPath: .../x/             - sourcePath: ...
                          ->         desgPath: .../x/binary
                                 config:
                                   - sourcePath: ...
                                     desgPath: .../x/config
  copy: (same split, desgPath unchanged)

Usage:
  ./add_binary_config.py file1.yaml [file2.yaml | dir ...] --out-dir DIR [--dry-run] [-q]

Input files are NEVER modified. For each input 'name.yaml' a new file
'DIR/name-newconfig.yaml' is written. Already-converted files (backup/copy are mappings) are skipped, so it is safe to re-run.
Requires: pip install --user ruamel.yaml
"""
import argparse, shutil, subprocess, sys
from pathlib import Path
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

# ---- classification rules (first match wins) ----
BINARY_EXT = (".jar", ".war", ".ear", ".zip", ".tar.gz", ".tgz", ".tar" )
CONFIG_EXT = (".properties", ".yml", ".yaml", ".xml", ".conf", ".cfg", ".ini", ".json", ".env" )
CONFIG_DIRS = {"config", "configs", "conf", "configuration", "properties", "cfg"}

def norm(p):
    return str(p).strip().rstrip("/")

def classify(item, config_dirs=frozenset()):
    """return (kind, reason). config_dirs = desgPaths of config copies on same server."""
    src = norm(item.get("sourcePath", ""))
    low = src.lower()
    parts = low.split("/")
    last = parts[-1]
    if low.endswith(BINARY_EXT):
        return "binary", "artifact extension"
    if low.startswith("appconfigs/"):
        return "config", "AppConfigs/ source"
    if "*" in last:
        return "config", "wildcard source"
    if low.endswith(CONFIG_EXT):
        return "config", "config file extension"
    if last in CONFIG_DIRS:
        return "config", f"folder name '{last}'"
    if any(x in CONFIG_DIRS for x in parts[:-1]):
        return "config", "inside a config folder"
    if src in config_dirs:
        return "config", "matches a config copy destination"
    return "binary", "default"

def make_yaml():
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096                            # never wrap long paths
    y.indent(mapping=2, sequence=4, offset=2) # "- key" style like your slide
    return y

# backup desgPaths ending in one of these already carry the config separation
CONFIG_SUFFIXES = ("/config", "/conf")

def split(items, section, add_suffix, ctx, warn, config_dirs):
    out = CommentedMap()
    binary, config = [], []
    for it in items:
        kind, reason = classify(it, config_dirs)
        if add_suffix:
            d = norm(it["desgPath"])
            low = d.lower()
            if kind == "config" and low.endswith(CONFIG_SUFFIXES):
                it["desgPath"] = d                    # already separated: leave as is
                warn(f"{ctx} {section}: desgPath already ends in config/conf, not appending")
            elif kind == "binary" and low.endswith("/binary"):
                it["desgPath"] = d
            else:
                it["desgPath"] = f"{d}/{kind}"
        flag = "  ?? REVIEW" if reason == "default" else ""
        warn(f"{ctx} {section}: {it['sourcePath']} -> {kind} ({reason}){flag}")
        (config if kind == "config" else binary).append(it)
    if binary: out["binary"] = binary
    if config: out["config"] = config
    return out

def first_binary_base(items, config_dirs):
    """desgPath (before any suffix) of the first binary backup item, or None."""
    for it in items:
        if classify(it, config_dirs)[0] == "binary" and "desgPath" in it:
            return norm(it["desgPath"])
    return None

def add_missing_config_backup(srv, bin_base, ctx, warn):
    """If copy has config entries but backup has none, create the backup config entries.
       sourcePath = where the config is deployed (copy config desgPath)
       desgPath   = binary backup path + /config"""
    cp, bk = srv.get("copy"), srv.get("backup")
    if not (isinstance(cp, CommentedMap) and cp.get("config") and isinstance(bk, CommentedMap)):
        return False
    if bk.get("config"):
        return False                                   # config backup already exists
    if not bin_base:
        warn(f"{ctx} backup: config copy exists but no binary backup to derive path from  ?? REVIEW")
        return False
    if bin_base.lower().endswith(CONFIG_SUFFIXES):
        bin_base = bin_base.rsplit("/", 1)[0]
    new_items, seen = [], set()
    for c in cp["config"]:
        src = norm(c["desgPath"])
        if src in seen:
            continue
        seen.add(src)
        e = CommentedMap()
        e["sourcePath"] = src
        e["desgPath"] = f"{bin_base}/config"
        new_items.append(e)
        warn(f"{ctx} backup: ADDED config backup {e['sourcePath']} -> {e['desgPath']}")
    bk["config"] = new_items
    return True

def convert(data, fname, log):
    changed = False
    servers = (data or {}).get("onboarding", {}).get("servers") or []
    for i, srv in enumerate(servers):
        ctx = f"{fname} [server {i} env={srv.get('env')}]"
        config_dirs = set()
        cp = srv.get("copy")
        if isinstance(cp, list):
            config_dirs = {norm(c["desgPath"]) for c in cp
                           if classify(c)[0] == "config" and "desgPath" in c}
        bin_base = None
        bk = srv.get("backup")
        if isinstance(bk, list):
            bin_base = first_binary_base(bk, config_dirs)
        srv_changed = False
        for section, suffix in (("copy", False), ("backup", True)):
            val = srv.get(section)
            if isinstance(val, list):
                srv[section] = split(val, section, suffix, ctx, log, config_dirs)
                srv_changed = changed = True
        if srv_changed:
            if not srv.get("backup") and isinstance(srv.get("copy"), CommentedMap) and srv["copy"].get("config"):
                log(f"{ctx} backup: no backup section at all, config backup NOT created  ?? REVIEW")
            else:
                add_missing_config_backup(srv, bin_base, ctx, log)
    return changed

def collect(paths):
    for p in map(Path, paths):
        if p.is_dir():
            files = sorted(list(p.glob("*.yaml")) + list(p.glob("*.yml")))
        else:
            files = [p]
        for f in files:
            if f.stem.endswith("-newconfig"):
                continue                      # never re-process generated files
            yield f

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out-dir", required=True,
                    help="directory for the new <name>-newconfig.yaml files (created if missing)")
    ap.add_argument("-q", "--quiet", action="store_true", help="hide per-item mapping lines")
    a = ap.parse_args()

    y = make_yaml()
    log = (lambda m: None) if a.quiet else (lambda m: print("   ", m))
    ok = skipped = failed = 0

    for f in collect(a.paths):
        try:
            with open(f) as fh:
                data = y.load(fh)
            if not convert(data, f.name, log):
                print(f"SKIP  {f} (nothing to convert / already new format)")
                skipped += 1
                continue
            target = Path(a.out_dir, f"{f.stem}-newconfig{f.suffix}")
            if a.dry_run:
                print(f"DRY   {f}")
                y.dump(data, sys.stdout)
                continue
            Path(a.out_dir).mkdir(parents=True, exist_ok=True)
            with open(target, "w") as fh:
                y.dump(data, fh)
            # validate with yq if present
            if shutil.which("yq"):
                r = subprocess.run(["yq", "e", ".", str(target)], capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError("yq validation failed: " + r.stderr.strip())
            print(f"OK    {f} -> {target}")
            ok += 1
        except Exception as e:
            print(f"FAIL  {f}: {e}")
            failed += 1

    print(f"\nDone: {ok} converted, {skipped} skipped, {failed} failed")
    sys.exit(1 if failed else 0)

if __name__ == "__main__":
    main()
