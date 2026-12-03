#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RemoteBuilder PC Agent (Windows / Linux / macOS)
- Phone-friendly file manager + Gradle build runner.
- Standard library only. No pip install needed. Python 3.9+.
- Serves a mobile web UI at  http://<PC-IP>:8765/
- The Android app in ../android-app talks to the same API.

Security:
- Every API call requires the token from config.json (header X-Token or ?token=).
- File access is limited to the folders listed in config.json "roots".
- For use outside the home, use Tailscale (do NOT port-forward this server
  directly to the internet). The agent prints LAN and Tailscale addresses
  at startup.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
IS_WINDOWS = os.name == "nt"


def _resolve_data_dir():
    """User data (config, key vault, results registry) lives apart from the
    program files, so the agent folder can be replaced wholesale without
    losing settings. Windows: %LOCALAPPDATA%\\RemoteBuilder."""
    try:
        if IS_WINDOWS:
            base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
            d = os.path.join(base, "RemoteBuilder")
        else:
            d = os.path.join(os.path.expanduser("~"), ".remotebuilder")
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        return BASE_DIR


DATA_DIR = _resolve_data_dir()
DATA_CONFIG_PATH = os.path.join(DATA_DIR, "config.json")


# ---------------------------------------------------------------- config
def load_config():
    cfg = {"port": 8765, "token": "", "roots": [], "project_parents": []}
    src = DATA_CONFIG_PATH if os.path.exists(DATA_CONFIG_PATH) else CONFIG_PATH
    if os.path.exists(src):
        try:
            with open(src, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("config.json read error:", e)
    if not cfg.get("token"):
        import secrets
        cfg["token"] = secrets.token_hex(6)  # 12 hex chars, easy to type
        save_config(cfg)
    if not cfg.get("roots"):
        cfg["roots"] = default_roots()
    return cfg


def save_config(cfg):
    # Primary copy in the data dir; a mirror stays beside agent.py so the
    # self-update helper (which reads the beside-agent config) and older
    # agent versions keep working.
    for path in (DATA_CONFIG_PATH, CONFIG_PATH):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print("config.json write error:", e)


def default_roots():
    # New installs: the local fixed drives that exist. (Installs that
    # already saved roots in config keep them untouched; the app can add
    # more drives/folders via /api/roots/add.)
    if IS_WINDOWS:
        roots = []
        try:
            import ctypes
            for i in range(26):
                drive = chr(65 + i) + ":\\"
                if os.path.exists(drive) and \
                        ctypes.windll.kernel32.GetDriveTypeW(drive) == 3:
                    roots.append(drive)
        except Exception:
            roots = []
        if roots:
            return roots
        home = os.path.expanduser("~")
        return [home] if home else ["C:\\"]
    return ["/"]


CFG = load_config()
TOKEN = str(CFG.get("token", ""))
PORT = int(CFG.get("port", 8765))
ROOTS = [os.path.abspath(os.path.expandvars(str(r))) for r in CFG.get("roots", [])]
AGENT_VERSION = "1.1.24"

# Self-update helper, written next to agent.py at update time and run
# detached: starts the new agent, and if it never answers /api/ping,
# restores agent.py.bak and starts the old one instead. Deletes itself.
_UPDATER_SRC = '''import json, os, subprocess, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(BASE, "agent.py")
BAK = AGENT + ".bak"


def _cfg():
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ping(port, token):
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/ping?token=%s" % (port, token))
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _start():
    subprocess.Popen([sys.executable, AGENT], cwd=BASE,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True)


def _main():
    c = _cfg()
    port = int(c.get("port", 8765))
    token = str(c.get("token", ""))
    time.sleep(1.2)  # let the old agent exit and free the port
    _start()         # the NEW agent
    ok = False
    for _ in range(40):  # wait up to ~20s for it to answer
        if _ping(port, token):
            ok = True
            break
        time.sleep(0.5)
    if not ok:
        try:
            if os.path.exists(BAK):
                if os.path.exists(AGENT):
                    os.remove(AGENT)
                os.rename(BAK, AGENT)
        except OSError:
            pass
        _start()     # back to the old agent
    try:
        os.remove(os.path.abspath(__file__))
    except OSError:
        pass


_main()
'''


# ---------------------------------------------------------------- v2: store features
UPDATE_MANIFEST_URL = CFG.get("update_url") or \
    "https://mikurazi8282-arch.github.io/remotebuilder/agent_version.json"
RESULTS_PATH = os.path.join(DATA_DIR, "results.json")
KEYS_PATH = os.path.join(DATA_DIR, "keys.json")
KEYVAULT_DIR = os.path.join(DATA_DIR, "keyvault")
INBOX_DIR = os.path.join(DATA_DIR, "inbox")


def _load_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json_file(path, obj):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def project_display_name(folder):
    """rootProject.name from the settings file — the name the project
    calls itself. Folder names mislead for nested projects (the Gradle
    root of RemoteBuilder itself is a subfolder named 'android-app')."""
    for fn in ("settings.gradle.kts", "settings.gradle"):
        fp = os.path.join(folder, fn)
        if os.path.isfile(fp):
            try:
                text = open(fp, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            m = re.search(r'rootProject\.name\s*=\s*"([^"]+)"', text) or \
                re.search(r"rootProject\.name\s*=\s*'([^']+)'", text)
            if m and m.group(1).strip():
                return m.group(1).strip()
    return ""


def _output_base_name(project):
    """Name stamped on a project's outputs and backup zips: the
    project's own rootProject.name when it has one, else the folder
    name. Folder names mislead for nested projects -- RemoteBuilder's
    Gradle root is a subfolder named 'android-app', which used to
    stamp every APK 'android-app_...' (user, 2026-12-03)."""
    return _sanitize_name_part(
        project_display_name(project) or
        os.path.basename(project.rstrip("/\\")) or "app")


def parse_app_id(project):
    """applicationId from the project's Gradle files ('' when unknown)."""
    try:
        folders = [project] + [os.path.join(project, d)
                               for d in sorted(os.listdir(project))
                               if os.path.isdir(os.path.join(project, d))]
    except OSError:
        folders = [project]
    for folder in folders:
        for fn in ("build.gradle.kts", "build.gradle"):
            p = os.path.join(folder, fn)
            if os.path.isfile(p):
                try:
                    text = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                m = re.search(r'applicationId\s*=\s*"([^"]+)"', text) or \
                    re.search(r'applicationId\s+"([^"]+)"', text)
                if m:
                    return m.group(1)
    return ""


def project_version(project):
    for _name, mod_dir in _find_modules(project):
        v = _module_version(mod_dir)
        if v:
            return v
    # No build outputs yet: read the module Gradle files directly.
    try:
        for d in sorted(os.listdir(project)):
            full = os.path.join(project, d)
            if os.path.isdir(full):
                v = _module_version(full)
                if v:
                    return v
    except OSError:
        pass
    return _module_version(project)


# ---- results registry (APK tab) ----
def load_results():
    items = _load_json_file(RESULTS_PATH, [])
    return items if isinstance(items, list) else []


def save_results(items):
    _save_json_file(RESULTS_PATH, items)


def register_result(project, path, kind, version="", app_id="", set_dir=""):
    try:
        st = os.stat(path)
    except OSError:
        return
    items = [i for i in load_results() if i.get("path") != path]
    items.append({"project": project, "path": path,
                  "name": os.path.basename(path), "kind": kind,
                  "version": version, "appId": app_id,
                  "size": st.st_size, "builtAt": st.st_mtime,
                  "set": set_dir})
    items.sort(key=lambda x: x.get("builtAt", 0), reverse=True)
    save_results(items[:300])


def prune_and_list_results():
    items = [i for i in load_results() if os.path.isfile(i.get("path", ""))]
    save_results(items)
    return items


def _copy_one_to_upload(src, udir, name):
    """Copy src into udir under a unique name; returns the final basename.
    Falls back to a data-only copy when the metadata copy fails, which
    some cloud sync folders (Drive / Dropbox virtual drives) reject."""
    target = unique_dest(udir, name)
    try:
        shutil.copy2(src, target)
    except OSError:
        shutil.copyfile(src, target)
    return os.path.basename(target)


def _copy_outputs_to_upload_dir(done, project):
    """Copy a finished build's outputs (plus their renamed mapping pairs)
    into the configured upload folder. Point that folder at a Dropbox (or
    OneDrive / Google Drive) sync folder and the files upload on their
    own; the agent itself needs no cloud account or token."""
    udir = CFG.get("upload_dir") or ""
    if not udir or not done:
        return set()
    try:
        os.makedirs(udir, exist_ok=True)
    except OSError as e:
        BUILD.append("[agent] 업로드 폴더를 만들 수 없어요: " + udir +
                     " (" + str(e) + ")")
        return set()
    if not os.path.isdir(udir):
        BUILD.append("[agent] 업로드 폴더가 지금은 안 보여요: " + udir +
                     " — 구글 드라이브 같은 동기화 앱이 실행 중인지 확인해 주세요")
        return set()
    if os.path.dirname(udir) == udir:
        BUILD.append("[agent] 업로드 폴더가 드라이브 맨 위(" + udir + ")로 돼 있어요. " +
                     "가상 드라이브는 맨 위에 파일을 바로 못 만들어요. " +
                     "드라이브 안에 폴더를 하나 만들어 그 폴더로 지정해 주세요")
        return set()
    # Per-project subfolder, same label rule as the backups (user,
    # 2026-12-03): upload_dir/<project name>/<outputs>.
    label = _backup_label(project)
    target_dir = os.path.join(udir, label)
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as e:
        BUILD.append("[agent] 업로드 폴더에 프로젝트 폴더를 만들 수 없어요: " +
                     target_dir + " (" + str(e) + ")")
        return set()
    confirmed = set()
    for path, name in done:
        try:
            if not os.path.isfile(path):
                BUILD.append("[agent] 결과 파일을 찾을 수 없어 건너뛰었어요: " +
                             path)
                continue
            same = os.path.join(target_dir, name)
            if os.path.isfile(same) and \
                    os.path.getsize(same) == os.path.getsize(path):
                BUILD.append("[agent] 업로드 폴더에 같은 파일이 있어 건너뛰었어요: " +
                             name)
                confirmed.add(name)
                continue
            copied = _copy_one_to_upload(path, target_dir, name)
            BUILD.append("[agent] 결과물을 업로드 폴더에 복사했어요: " +
                         label + "/" + copied)
            confirmed.add(copied)
            confirmed.add(name)
            # the paired mapping lives under
            # <module>/build/outputs/mapping/<variant>/, not next to the
            # output -- reuse the collect helper's pairing to find it
            pair = None
            try:
                root = path
                for _ in range(6):
                    root = os.path.dirname(root)
                    if os.path.basename(root) == "outputs":
                        variant = os.path.basename(os.path.dirname(path))
                        mp = os.path.join(root, "mapping", variant,
                                          os.path.splitext(name)[0] +
                                          "_mapping.txt")
                        if os.path.isfile(mp):
                            pair = mp
                        break
            except Exception:
                pair = None
            if pair:
                pcopied = _copy_one_to_upload(
                    pair, target_dir, os.path.splitext(name)[0] + "_mapping.txt")
                BUILD.append("[agent] 매핑 파일도 복사했어요: " + pcopied)
        except OSError as e:
            BUILD.append("[agent] 업로드 폴더 복사 실패: " + path + " -> " +
                         target_dir + " (" + str(e) + ")")
    return confirmed


def _module_of(project, path):
    """Module folder name for an output path ('app', 'wear', ...), or
    '' for a root-level module. Used to keep phone and wear outputs
    apart when one build produces several modules' files."""
    rel = os.path.relpath(path, project).replace("\\", "/").split("/")
    if len(rel) >= 2 and rel[1] == "build":
        return _sanitize_name_part(rel[0])
    return ""


def register_build_outputs(project, task):
    """After a successful build: rename generic Gradle outputs to
    <Project>_<version>_<kind>.<ext> and register them for the APK tab."""
    try:
        started = BUILD.started or 0
        low = task.lower()
        kind = "debug" if "debug" in low else ("aab" if "bundle" in low else "release")
        ver = project_version(project)
        app_id = parse_app_id(project)
        proj_name = _output_base_name(project)
        fresh = []
        for item in find_apks(project):
            if item.get("kind") == "mapping":
                continue
            if item["mtime"] < started - 2:
                continue
            fresh.append(item)
        # Phone and wear outputs rename to the same string when the
        # module is left out (NotiPop_1.7.109_aab.aab twice, colliding
        # in the upload folder). When a build produced more than one
        # module's outputs, put the module in the name; single-module
        # projects keep the shorter name they already had.
        multi = len({_module_of(project, it["path"]) for it in fresh}) > 1
        done = []
        for item in fresh:
            path, name = item["path"], item["name"]
            ext = os.path.splitext(name)[1]
            generic = re.match(r"^[A-Za-z0-9_.-]+-(debug|release)\.(apk|aab)$",
                               name, re.IGNORECASE)
            if generic:
                label = "aab" if ext.lower() == ".aab" else kind
                mod = _module_of(project, path)
                new_name = proj_name + (("_" + ver) if ver else "") + \
                    (("_" + mod) if multi and mod else "") + "_" + label + ext
                target = os.path.join(os.path.dirname(path), new_name)
                if os.path.abspath(target) != os.path.abspath(path) and \
                        not os.path.exists(target):
                    try:
                        os.rename(path, target)
                        _rename_paired_mapping(target, new_name)
                        path, name = target, new_name
                    except OSError:
                        pass
            register_result(project, path, kind, ver, app_id)
            done.append((path, name))
        confirmed = _copy_outputs_to_upload_dir(done, project)
        _cleanup_after_build(project, done, confirmed)
    except Exception as e:
        try:
            BUILD.append("[agent] 결과물 정리 중 오류: " + str(e))
        except Exception:
            pass


def _backup_label(dest):
    """Subfolder name for a project's backups, from the project itself.

    The old rule used the work folder's name, which misleads: when the
    registered work folder is a module folder or a shared container
    named 'app', every project's backups pile into one 'app' folder.
    Find the Gradle root inside the work folder (the folder itself,
    else a first-level subfolder holding a settings file) and prefer
    its rootProject.name, then its folder name; a generic 'app' root
    falls back to its parent folder's name."""
    cands = [dest]
    try:
        subs = [os.path.join(dest, d) for d in sorted(os.listdir(dest))
                if os.path.isdir(os.path.join(dest, d))]
        cands += subs
        # Delivered project zips nest one wrapper folder deeper
        # (work folder / <Project> / android-app): scan one more
        # level, or the extract-time zip backup gets labeled by the
        # work folder instead of the project inside it.
        for sub in subs:
            try:
                cands += [os.path.join(sub, d)
                          for d in sorted(os.listdir(sub))
                          if os.path.isdir(os.path.join(sub, d))]
            except OSError:
                pass
    except OSError:
        pass
    root = None
    for cand in cands:
        if os.path.isfile(os.path.join(cand, "settings.gradle")) or \
                os.path.isfile(os.path.join(cand, "settings.gradle.kts")):
            root = cand
            break
    if root:
        name = project_display_name(root)
        if name:
            return _sanitize_name_part(name)
        base = os.path.basename(root.rstrip("/\\"))
        if base and base.lower() != "app":
            return _sanitize_name_part(base)
        parent = os.path.basename(os.path.dirname(root.rstrip("/\\")))
        if parent:
            return _sanitize_name_part(parent)
    return _sanitize_name_part(
        os.path.basename(dest.rstrip("/\\")) or "app")


def _store_file_target(props_path, project):
    """The key file a keystore.properties points at. Upload keys often
    live outside the project (only the properties travels with the
    sources), so a key backup has to follow the pointer. Tries the
    value as written and with properties escapes undone; only .jks /
    .keystore targets count."""
    try:
        text = open(props_path, encoding="utf-8", errors="replace").read()
    except OSError:
        return ""
    val = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        m = re.match(r"storeFile\s*[=:]\s*(.+)$", line)
        if m:
            val = m.group(1).strip()
            break
    if not val:
        return ""
    variants = [val, val.replace("\\\\", "\\").replace("\\:", ":")]
    for v in variants:
        cands = []
        if os.path.isabs(v) or re.match(r"^[A-Za-z]:", v):
            cands.append(v)
        else:
            cands.append(os.path.join(os.path.dirname(props_path), v))
            cands.append(os.path.join(project, v))
        for cand in cands:
            cand = os.path.normpath(cand)
            if os.path.isfile(cand) and \
                    cand.lower().endswith((".jks", ".keystore")):
                return cand
    return ""


def _backup_keys(project, bdir):
    """Copy the keys this project builds with into
    <backup_dir>/<label>/keys/ (user, 2026-12-03): this PC's debug
    keystore, the vault key linked to the project (the upload key and
    its files), and any key files sitting in the project root. The
    project backup zip itself still leaves key files out; they live
    next to it so a restore has everything a rebuild needs. Latest
    copy wins. Returns the file names copied."""
    if not bdir or not os.path.isdir(bdir):
        return []
    kdir = os.path.join(bdir, _backup_label(project), "keys")
    copied = []

    def _put(src_path):
        if not src_path or not os.path.isfile(src_path):
            return
        try:
            os.makedirs(kdir, exist_ok=True)
            shutil.copy2(src_path, os.path.join(
                kdir, os.path.basename(src_path)))
            name = os.path.basename(src_path)
            if name not in copied:
                copied.append(name)
        except OSError:
            pass

    _put(os.path.join(os.path.expanduser("~"), ".android",
                      "debug.keystore"))
    app_id = parse_app_id(project)
    if app_id:
        data = load_keys()
        kid = data.get("links", {}).get(app_id)
        key = None
        if kid:
            key = next((k for k in data.get("keys", [])
                        if k.get("id") == kid), None)
        if key:
            vdir = os.path.join(KEYVAULT_DIR, kid)
            for fn in key.get("files", []):
                _put(os.path.join(vdir, fn))
    try:
        for fn in sorted(os.listdir(project)):
            low = fn.lower()
            if low == "keystore.properties" or \
                    low.endswith((".jks", ".keystore")):
                _put(os.path.join(project, fn))
    except OSError:
        pass
    # Follow storeFile pointers: the upload key itself may sit
    # outside the project with only its properties inside.
    props_dirs = [project]
    try:
        props_dirs += [os.path.join(project, d)
                       for d in sorted(os.listdir(project))
                       if os.path.isdir(os.path.join(project, d))]
    except OSError:
        pass
    for d in props_dirs:
        target = _store_file_target(
            os.path.join(d, "keystore.properties"), project)
        if target:
            _put(target)
    return copied


def _label_for(dest, app_id):
    """Backup subfolder label for the app just extracted into dest.

    A work folder can be a container holding several projects, and
    _backup_label(dest) then picks the first settings-bearing folder
    it finds -- alphabetically -- which filed every extracted zip
    under the wrong project's name (NotiPop's and RemoteBuilder's
    zip backups both landed in 'CoupangEncyclopedia'). Prefer the
    Gradle root whose applicationId matches the extracted app."""
    if app_id and parse_app_id(dest) == app_id:
        # The work folder IS the app module folder (named 'app'):
        # the project root is its parent.
        parent = os.path.dirname(dest.rstrip("/\\"))
        if parent and (os.path.isfile(os.path.join(parent, "settings.gradle")) or
                       os.path.isfile(os.path.join(parent, "settings.gradle.kts"))):
            return _backup_label(parent)
    if app_id:
        cands = [dest]
        try:
            subs = [os.path.join(dest, d) for d in sorted(os.listdir(dest))
                    if os.path.isdir(os.path.join(dest, d))]
            cands += subs
            for sub in subs:
                try:
                    cands += [os.path.join(sub, d)
                              for d in sorted(os.listdir(sub))
                              if os.path.isdir(os.path.join(sub, d))]
                except OSError:
                    pass
        except OSError:
            pass
        for cand in cands:
            if (os.path.isfile(os.path.join(cand, "settings.gradle")) or
                    os.path.isfile(os.path.join(cand, "settings.gradle.kts"))) and \
                    parse_app_id(cand) == app_id:
                return _backup_label(cand)
    return _backup_label(dest)


def restore_keyset(kdir, app_id, project):
    """Restore one backed-up keyset (backup_dir/<label>/keys) into a
    project (user, 2026-12-03): the upload key files are registered
    in the vault under the backup's label, linked to the app, and
    copied into the project root; debug.keystore goes back to
    ~/.android, keeping a timestamped .bak of a different existing
    one. Returns a result dict for the route to send."""
    files = [fn for fn in sorted(os.listdir(kdir))
             if os.path.isfile(os.path.join(kdir, fn))]
    key_files = [fn for fn in files if fn != "debug.keystore"]
    result = {"ok": True, "files": [], "debug": "none",
              "linked": "", "keyName": ""}
    if key_files:
        import secrets as _secrets
        kid = "k" + _secrets.token_hex(4)
        vdir = os.path.join(KEYVAULT_DIR, kid)
        os.makedirs(vdir, exist_ok=True)
        for fn in key_files:
            shutil.copy2(os.path.join(kdir, fn), os.path.join(vdir, fn))
            shutil.copy2(os.path.join(kdir, fn),
                         os.path.join(project, fn))
        label = os.path.basename(
            os.path.dirname(kdir.rstrip("/\\"))) or "복원된 키"
        kdata = load_keys()
        kdata["keys"].append({"id": kid, "name": label,
                              "files": key_files,
                              "createdAt": time.time()})
        if app_id:
            kdata["links"][app_id] = kid
            result["linked"] = app_id
        save_keys(kdata)
        result["files"] = key_files
        result["keyName"] = label
    dbg = os.path.join(kdir, "debug.keystore")
    if os.path.isfile(dbg):
        home_ks = os.path.join(os.path.expanduser("~"), ".android",
                               "debug.keystore")
        try:
            os.makedirs(os.path.dirname(home_ks), exist_ok=True)
            if os.path.isfile(home_ks):
                same = os.path.getsize(home_ks) == os.path.getsize(dbg) and \
                    open(home_ks, "rb").read() == open(dbg, "rb").read()
                if same:
                    result["debug"] = "same"
                else:
                    bak = home_ks + ".bak-" + time.strftime("%Y%m%d-%H%M")
                    shutil.copy2(home_ks, bak)
                    shutil.copy2(dbg, home_ks)
                    result["debug"] = "installed_with_backup"
            else:
                shutil.copy2(dbg, home_ks)
                result["debug"] = "installed"
        except OSError as e:
            result["debug"] = "failed"
            result["debugError"] = str(e)
    return result


def _note_extract(dest, zip_path, backup_path):
    """Remember that dest was filled from a zip (any extract route), so a
    later successful build can clean the working copy up: once the APK
    sits in the upload folder and the zip survives elsewhere, the
    extracted folder and the inbox zip only eat disk (user, 2026-12-02)."""
    try:
        key = os.path.normcase(os.path.abspath(dest))
        CFG.setdefault("extracted", {})[key] = {
            "dest": dest, "zip": zip_path or "",
            "backup": backup_path or "", "ts": time.time()}
        save_config(CFG)
    except Exception:
        pass


def _cleanup_after_build(project, done, confirmed):
    """Tidy up after a successful build of an extract-born project whose
    outputs are all confirmed in the upload folder. Order matters
    (user, 2026-12-02): FIRST back the project up into the backup
    folder when one is configured (the app's own project backup --
    sources only), and only then delete. The deletion itself removes
    the build outputs (every build/ dir and the project .gradle/ --
    the disk hogs) but KEEPS the project folder, so the project stays
    in the list and the next zip extracts over it. The inbox zip is
    deleted too, but only when a backup of the source exists; a
    PC-side original zip is never deleted. A folder the user manages
    directly (never extracted through the agent) is never touched."""
    try:
        if CFG.get("cleanup_after_build") is False:
            return
        reg = CFG.get("extracted", {})
        if not reg or not done:
            BUILD.append("[agent] 정리는 건너뛰었어요: 앱으로 푼 프로젝트가 아니에요")
            return
        def _norm(p):
            import unicodedata
            return os.path.normcase(unicodedata.normalize(
                "NFC", os.path.abspath(p)))
        proj = _norm(project)
        match = None
        for key in reg:
            k = _norm(key)
            if proj == k or proj.startswith(k + os.sep):
                if match is None or len(k) > len(match):
                    match = key
        if match is None:
            # Junctions and re-extracted copies: compare real paths,
            # then accept a registry folder that contains this exact
            # project root (same applicationId, settings-bearing).
            rp = os.path.normcase(os.path.realpath(project))
            for key in reg:
                rk = os.path.normcase(os.path.realpath(key))
                if rp == rk or rp.startswith(rk + os.sep):
                    match = key
                    break
            if match is None:
                pid = parse_app_id(project)
                if pid:
                    for key in reg:
                        cands = [key]
                        try:
                            subs = [os.path.join(key, d)
                                    for d in sorted(os.listdir(key))
                                    if os.path.isdir(os.path.join(key, d))]
                            cands += subs
                            for sub in subs:
                                try:
                                    cands += [os.path.join(sub, d)
                                              for d in sorted(os.listdir(sub))
                                              if os.path.isdir(os.path.join(sub, d))]
                                except OSError:
                                    pass
                        except OSError:
                            pass
                        hit = False
                        for cand in cands:
                            if _norm(cand) == proj and \
                                    parse_app_id(cand) == pid:
                                hit = True
                                break
                        if hit:
                            match = key
                            break
        if match is None:
            BUILD.append("[agent] 정리는 건너뛰었어요: 푼 기록과 빌드 폴더가 안 맞아요")
            BUILD.append("[agent] 빌드 폴더: " + project)
            BUILD.append("[agent] 푼 기록: " + ", ".join(sorted(reg.keys())))
            return
        info = reg.get(match) or {}
        dest = info.get("dest") or match
        udir = CFG.get("upload_dir") or ""
        if not udir:
            BUILD.append("[agent] 정리는 건너뛰었어요: 업로드 폴더가 지정되지 않았어요")
            return
        names = set(n for _p, n in done)
        if not names.issubset(confirmed):
            BUILD.append("[agent] 정리는 건너뛰었어요: 결과물이 업로드 폴더에 다 복사되지 않았어요")
            return
        # Backup BEFORE anything is deleted (user, 2026-12-02): when a
        # backup folder is configured, zip the project into it first --
        # the same backup the app's backup button makes (sources only,
        # build outputs and key files left out). If it fails, nothing
        # is cleaned up.
        backed_up = False
        bdir = CFG.get("backup_dir") or ""
        if bdir and os.path.isdir(bdir):
            try:
                base = _output_base_name(project)
                sub = os.path.join(bdir, _backup_label(project))
                os.makedirs(sub, exist_ok=True)
                ver = project_version(project)
                zname = base + (("_" + ver) if ver else "") + "_" + \
                    time.strftime("%Y%m%d-%H%M") + ".zip"
                zpath = unique_dest(sub, zname)
                zip_project_backup(project, zpath)
                backed_up = True
                BUILD.append("[agent] 정리 전 백업: " + zpath)
                keys = _backup_keys(project, bdir)
                if keys:
                    BUILD.append("[agent] 키 백업: " + ", ".join(keys))
            except Exception as e:
                BUILD.append("[agent] 정리는 건너뛰었어요: 백업 실패 (" +
                             str(e) + ")")
                return
        zip_path = info.get("zip") or ""
        backup = info.get("backup") or ""
        if backup and os.path.isfile(backup):
            backed_up = True
        zip_in_inbox = bool(zip_path) and os.path.normcase(
            os.path.dirname(os.path.abspath(zip_path))) == os.path.normcase(
            os.path.abspath(INBOX_DIR))
        if zip_in_inbox and backed_up and os.path.isfile(zip_path):
            try:
                os.remove(zip_path)
                BUILD.append("[agent] 정리: 올린 zip을 지웠어요: " + zip_path)
            except OSError:
                pass
        removed = []
        for dirpath, dirnames, _files in os.walk(dest):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for d in list(dirnames):
                if d in ("build", ".gradle"):
                    target = os.path.join(dirpath, d)
                    ok, _locked = _delete_tree_hard(target)
                    if ok:
                        removed.append(target)
                    dirnames.remove(d)
        if removed:
            BUILD.append("[agent] 정리: 빌드 산출물을 지웠어요: " +
                         ", ".join(removed))
    except Exception:
        pass


# ---- key vault ----
def load_keys():
    data = _load_json_file(KEYS_PATH, {"keys": [], "links": {}})
    if not isinstance(data, dict):
        data = {"keys": [], "links": {}}
    data.setdefault("keys", [])
    data.setdefault("links", {})
    return data


def save_keys(data):
    _save_json_file(KEYS_PATH, data)


def copy_linked_key(project, app_id):
    """Copy the key linked to this app into the project root before a
    release/bundle build. Returns a log line, or None."""
    data = load_keys()
    kid = data.get("links", {}).get(app_id)
    if not kid:
        return None
    key = next((k for k in data.get("keys", []) if k.get("id") == kid), None)
    if not key:
        return None
    vdir = os.path.join(KEYVAULT_DIR, kid)
    copied = []
    for fn in key.get("files", []):
        src = os.path.join(vdir, fn)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, os.path.join(project, fn))
                copied.append(fn)
            except OSError:
                pass
    if copied:
        return "[agent] 키보관함: '%s' 키를 프로젝트에 복사했어요 (%s)" % (
            key.get("name", ""), ", ".join(copied))
    return None


# ---- drives ----
def list_all_drives():
    drives = []
    if IS_WINDOWS:
        import ctypes
        types = {2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ramdisk"}
        for i in range(26):
            root = chr(65 + i) + ":\\"
            if not os.path.exists(root):
                continue
            try:
                t = ctypes.windll.kernel32.GetDriveTypeW(root)
            except Exception:
                t = 0
            free = total = -1
            try:
                u = shutil.disk_usage(root)
                free, total = u.free, u.total
            except Exception:
                pass
            drives.append({"path": root, "type": types.get(t, "unknown"),
                           "free": free, "total": total,
                           "allowed": check_path(root) is not None})
    else:
        for r in ROOTS:
            drives.append({"path": r, "type": "fixed", "free": -1,
                           "total": -1, "allowed": True})
    return drives


def dir_size(path):
    """Folder size in bytes; -1 for remote drives, -2 when too big to scan."""
    try:
        if _is_remote_drive(path):
            return -1
    except Exception:
        pass
    total, count = 0, 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            count += 1
            if count > 60000:
                return -2
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


_BACKUP_SKIP_DIRS = {"build", ".gradle", ".git", ".cxx", "node_modules"}


def zip_project_backup(project, dest_zip):
    """Zip a project folder for backup: build outputs and key files are
    left out on purpose (size, and keys must never ride along)."""
    count = 0
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, dirnames, filenames in os.walk(project):
            dirnames[:] = [d for d in dirnames if d not in _BACKUP_SKIP_DIRS]
            for fn in filenames:
                low = fn.lower()
                if low == "keystore.properties" or low.endswith((".jks", ".keystore")):
                    continue
                full = os.path.join(dirpath, fn)
                z.write(full, os.path.relpath(full, project))
                count += 1
    return count


def _delete_tree_hard(p):
    """Delete a tree, clearing read-only flags on the way (Git objects are
    read-only and defeat a plain rmtree). Falls back to _delete_path."""
    def onerr(func, path, exc_info):
        try:
            os.chmod(path, 0o700)
            func(path)
            return
        except Exception:
            pass
        raise exc_info[1]
    try:
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, onerror=onerr)
        else:
            os.remove(p)
        return True, None
    except OSError:
        return _delete_path(p)



def check_path(path):
    """Return normalized absolute path if it is inside an allowed root."""
    if not path:
        return None
    p = os.path.abspath(os.path.expandvars(unquote(str(path))))
    for root in ROOTS:
        try:
            if os.path.commonpath([p, root]) == root:
                return p
        except ValueError:
            continue  # different drive on Windows
    return None


# ---------------------------------------------------------------- build state
class BuildState:
    def __init__(self):
        self.lock = threading.Lock()
        self.lines = deque(maxlen=5000)
        self.running = False
        self.project = ""
        self.task = ""
        self.exit_code = None
        self.started = None
        self.finished = None
        self.proc = None
        self.stop_requested = False

    def reset(self, project, task):
        with self.lock:
            self.lines.clear()
            self.running = True
            self.project = project
            self.task = task
            self.exit_code = None
            self.started = time.time()
            self.finished = None
            self.stop_requested = False

    def append(self, line):
        with self.lock:
            self.lines.append(line)

    def status(self):
        with self.lock:
            return {
                "running": self.running,
                "project": self.project,
                "task": self.task,
                "exitCode": self.exit_code,
                "started": self.started,
                "finished": self.finished,
                "lineCount": len(self.lines),
            }

    def log_from(self, after):
        with self.lock:
            lines = list(self.lines)
        after = max(0, min(after, len(lines)))
        return lines[after:], len(lines)


BUILD = BuildState()
TASK_RE = re.compile(r"^:?[A-Za-z0-9_]+(:[A-Za-z0-9_]+)*$")


def java_major(java_home):
    """Major version (17, 21, 25...) read from the JDK's release file, or None."""
    try:
        with open(os.path.join(java_home, "release"), "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("JAVA_VERSION="):
                    ver = line.split("=", 1)[1].strip().strip('"')
                    first = ver.split(".")[0]
                    return int(first) if first.isdigit() else None
    except Exception:
        pass
    return None


def detect_java_home():
    """Android Studio ships its own JDK (jbr). The agent runs outside Studio,
    so JAVA_HOME is usually unset — find a suitable JDK automatically.
    Gradle 8.9 / AGP 8.7 need JDK 17-21; JDK 25 makes Gradle fail with a
    bare '25.0.x' error, so prefer a 17-21 install over a newer one."""
    java_exe = "java.exe" if IS_WINDOWS else "java"
    candidates = []
    current = os.environ.get("JAVA_HOME")
    if current:
        candidates.append(current)
    if IS_WINDOWS:
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        local = os.environ.get("LOCALAPPDATA", "")
        for base in (pf, os.environ.get("ProgramFiles(x86)", ""), local):
            if not base:
                continue
            candidates += [
                os.path.join(base, "Android", "Android Studio", "jbr"),
                os.path.join(base, "Android", "Android Studio 1", "jbr"),
                os.path.join(base, "Android", "Android Studio 2", "jbr"),
                os.path.join(base, "Programs", "Android Studio", "jbr"),
            ]
        java_root = os.path.join(pf, "Java")
        ms_root = os.path.join(pf, "Microsoft")
        temurin_root = os.path.join(pf, "Eclipse Adoptium")
        for root in (java_root, ms_root, temurin_root):
            try:
                for name in sorted(os.listdir(root), reverse=True):
                    if "17" in name or "21" in name:
                        candidates.append(os.path.join(root, name))
            except OSError:
                continue
    else:
        candidates += ["/usr/lib/android-studio/jbr", "/opt/android-studio/jbr"]
    fallback = None
    for c in candidates:
        if c and os.path.exists(os.path.join(c, "bin", java_exe)):
            major = java_major(c)
            if major is not None and 17 <= major <= 21:
                return c
            if fallback is None:
                fallback = c
    return fallback


def detect_android_sdk():
    """Default Android SDK location (what Android Studio installs). AGP finds
    the SDK via ANDROID_HOME when the project has no local.properties."""
    candidates = []
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "")
        home = os.path.expanduser("~")
        if local:
            candidates.append(os.path.join(local, "Android", "Sdk"))
        if home:
            candidates.append(os.path.join(home, "AppData", "Local", "Android", "Sdk"))
        candidates.append(r"C:\Android\Sdk")
    else:
        candidates = [os.path.expanduser("~/Android/Sdk"), "/opt/android-sdk"]
    for c in candidates:
        if c and os.path.isdir(c) and (os.path.isdir(os.path.join(c, "platforms")) or os.path.isdir(os.path.join(c, "platform-tools"))):
            return c
    return None


HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def find_adb():
    names = ["adb.exe", "adb"] if IS_WINDOWS else ["adb"]
    homes = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            homes.append(os.environ[var])
    sdk = detect_android_sdk()
    if sdk:
        homes.append(sdk)
    for h in homes:
        for n in names:
            p = os.path.join(h, "platform-tools", n)
            if os.path.isfile(p):
                return p
    return shutil.which("adb")


def run_adb(args, timeout=60):
    adb = find_adb()
    if not adb:
        return False, "adb not found (Android SDK platform-tools missing)"
    try:
        p = subprocess.run([adb] + args, capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return p.returncode == 0, out
    except subprocess.TimeoutExpired:
        return False, "adb timed out"
    except OSError as e:
        return False, str(e)


def ensure_wrapper(project):
    """Fill in missing wrapper pieces from another project. Covers both a
    missing gradlew AND a missing gradle-wrapper.jar (gradlew.bat present
    but the jar gone dies with 'ClassNotFoundException:
    GradleWrapperMain'). The project's own gradle-wrapper.properties is
    never overwritten — it carries the version pin, and replacing it with
    a donor's older pin is exactly how the Gradle 8.9 trap happened.
    Returns a log line, or None."""
    bat_name = "gradlew.bat" if IS_WINDOWS else "gradlew"
    bat_path = os.path.join(project, bat_name)
    jar_path = os.path.join(project, "gradle", "wrapper", "gradle-wrapper.jar")
    props_path = os.path.join(project, "gradle", "wrapper",
                               "gradle-wrapper.properties")
    bat_missing = not os.path.exists(bat_path)
    jar_missing = not os.path.isfile(jar_path)
    if not bat_missing and not jar_missing:
        return None
    want = wrapper_version(project)
    parents = project_scan_parents()
    try:
        projects = find_projects(parents)
    except Exception:
        projects = []
    donors = []
    for cand in projects:
        src_dir = cand.get("path")
        if not src_dir or os.path.abspath(src_dir) == os.path.abspath(project):
            continue
        jar = os.path.join(src_dir, "gradle", "wrapper", "gradle-wrapper.jar")
        if not (os.path.isfile(jar)
                and os.path.isfile(os.path.join(src_dir, bat_name))):
            continue
        donors.append(cand)
    # Prefer a donor whose wrapper version matches the project's own pin.
    donors.sort(key=lambda c: 0 if (want and c.get("wrapper") == want) else 1)
    for cand in donors:
        src_dir = cand.get("path")
        try:
            os.makedirs(os.path.join(project, "gradle", "wrapper"),
                        exist_ok=True)
            for name in ("gradlew", "gradlew.bat"):
                s = os.path.join(src_dir, name)
                d = os.path.join(project, name)
                if os.path.isfile(s) and not os.path.exists(d):
                    shutil.copy2(s, d)
            if jar_missing:
                shutil.copy2(os.path.join(src_dir, "gradle", "wrapper",
                                          "gradle-wrapper.jar"), jar_path)
            if not os.path.isfile(props_path):
                sp = os.path.join(src_dir, "gradle", "wrapper",
                                  "gradle-wrapper.properties")
                if os.path.isfile(sp):
                    shutil.copy2(sp, props_path)
            what = "gradle-wrapper.jar" if jar_missing else "gradlew"
            return ("[agent] " + what + "가 없어서 '" + src_dir +
                    "' 프로젝트에서 복사했어요.")
        except OSError:
            continue
    return None


def _missing_key_files(project):
    """Key files a build cannot live without. Transfers/extractions have
    silently dropped these before (gradle-wrapper.jar, app/build.gradle
    .kts), surfacing as cryptic Gradle errors — name them up front."""
    missing = []
    settings = None
    for name in ("settings.gradle.kts", "settings.gradle"):
        sp = os.path.join(project, name)
        if os.path.isfile(sp):
            settings = sp
            break
    if settings is None:
        missing.append("settings.gradle(.kts)")
        return missing
    try:
        with open(settings, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return missing
    modules = re.findall(r"include\(\s*\":([A-Za-z0-9_.\-]+)\"", text)
    modules += re.findall(r"include\s+\(?\s*\":([A-Za-z0-9_.\-]+)\"", text)
    for m in dict.fromkeys(modules):
        d = os.path.join(project, *m.split(":"))
        if not (os.path.isfile(os.path.join(d, "build.gradle"))
                or os.path.isfile(os.path.join(d, "build.gradle.kts"))):
            missing.append(m.replace(":", "/") + "/build.gradle(.kts)")
    return missing


# ------------------------------------------------------------- wrapper guard
# Minimum Gradle version per AGP (major, minor). Building with an older
# wrapper fails with a bare "Minimum supported Gradle version is X" error,
# which cost a real debugging round (a wrapper copied from this very project,
# Gradle 8.9, into a project whose AGP 8.9 needs 8.11.1). Check BEFORE the
# build starts and offer to raise the wrapper version in place.
AGP_MIN_GRADLE = {
    (8, 0): "8.0", (8, 1): "8.0", (8, 2): "8.2", (8, 3): "8.4",
    (8, 4): "8.6", (8, 5): "8.7", (8, 6): "8.7", (8, 7): "8.9",
    (8, 8): "8.10.2", (8, 9): "8.11.1", (8, 10): "8.11.1",
    (8, 11): "8.13", (8, 12): "8.13", (8, 13): "8.13",
}


def _ver_tuple(s):
    parts = []
    for p in str(s).split("."):
        digits = ""
        for ch in p:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _ver_lt(a, b):
    ta, tb = _ver_tuple(a), _ver_tuple(b)
    n = max(len(ta), len(tb))
    ta += (0,) * (n - len(ta))
    tb += (0,) * (n - len(tb))
    return ta < tb


def detect_agp(project):
    """AGP version used by the project, or None. Checks the version catalog
    first, then the root build files."""
    toml = os.path.join(project, "gradle", "libs.versions.toml")
    try:
        with open(toml, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r'\s*agp\s*=\s*"([^"]+)"', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    for name in ("build.gradle.kts", "build.gradle"):
        try:
            with open(os.path.join(project, name), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        m = re.search(r'com\.android\.(?:application|library)"\)?\s+version\s+"([^"]+)"', text)
        if m:
            return m.group(1)
        m = re.search(r"com\.android\.(?:application|library)'\)?\s+version\s+'([^']+)'", text)
        if m:
            return m.group(1)
        m = re.search(r'com\.android\.tools\.build:gradle:([0-9][0-9A-Za-z.\-]*)', text)
        if m:
            return m.group(1)
    return None


def wrapper_version(project):
    """Gradle version pinned in gradle-wrapper.properties, or None."""
    props = os.path.join(project, "gradle", "wrapper", "gradle-wrapper.properties")
    try:
        with open(props, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip().startswith("distributionUrl"):
                    m = re.search(r'gradle-([0-9]+(?:\.[0-9]+)*)-(?:bin|all)\.zip', line)
                    if m:
                        return m.group(1)
    except OSError:
        pass
    return None


def wrapper_check(project):
    """{agp, wrapper, required, ok}; ok is True/False, or None when either
    version cannot be determined (then the build is left alone)."""
    agp = detect_agp(project)
    wrapper = wrapper_version(project)
    required = None
    if agp:
        t = _ver_tuple(agp)
        if len(t) >= 2:
            required = AGP_MIN_GRADLE.get((t[0], t[1]))
    ok = None
    if wrapper and required:
        ok = not _ver_lt(wrapper, required)
    return {"agp": agp, "wrapper": wrapper, "required": required, "ok": ok}


def fix_wrapper(project):
    """Raise the wrapper's Gradle version to the AGP minimum by rewriting
    only the version token in distributionUrl. The wrapper jar bootstraps
    the new distribution. Returns (ok, message)."""
    chk = wrapper_check(project)
    if not chk["required"]:
        return False, "필요한 Gradle 버전을 알 수 없어요 (AGP 버전을 못 찾았어요)"
    if not chk["wrapper"]:
        return False, "gradle-wrapper.properties에서 래퍼 버전을 못 찾았어요"
    if chk["ok"]:
        return True, "이미 충분한 버전이에요 (%s)" % chk["wrapper"]
    props = os.path.join(project, "gradle", "wrapper", "gradle-wrapper.properties")
    try:
        with open(props, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return False, "래퍼 파일을 읽지 못했어요: " + str(e)
    changed = False
    out = []
    for line in lines:
        if line.strip().startswith("distributionUrl"):
            nl = re.sub(r'gradle-[0-9]+(?:\.[0-9]+)*-(?=(?:bin|all)\.zip)',
                        "gradle-%s-" % chk["required"], line)
            changed = changed or (nl != line)
            out.append(nl)
        else:
            out.append(line)
    if not changed:
        return False, "distributionUrl을 고치지 못했어요"
    try:
        with open(props, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(out) + "\n")
    except OSError as e:
        return False, "래퍼 파일을 쓰지 못했어요: " + str(e)
    return True, "래퍼를 %s → %s 로 올렸어요" % (chk["wrapper"], chk["required"])


# ------------------------------------------------------------- debug key SHA-1
_SHA1_CACHE = {"tried": False, "value": None}


def _find_keytool():
    names = ["keytool.exe"] if IS_WINDOWS else ["keytool"]
    homes = []
    cur = os.environ.get("JAVA_HOME")
    if cur:
        homes.append(cur)
    det = detect_java_home()
    if det:
        homes.append(det)
    if IS_WINDOWS:
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        homes.append(os.path.join(pf, "Android", "Android Studio", "jbr"))
    for h in homes:
        for n in names:
            p = os.path.join(h, "bin", n)
            if os.path.isfile(p):
                return p
    return shutil.which("keytool")


def debug_key_sha1():
    """SHA-1 of THIS PC's Android debug keystore. Builds made on different
    PCs are signed by different debug keys, and Google OAuth (Drive backup)
    only accepts SHA-1s registered in Cloud Console — surfacing the value
    makes that check a 10-second job instead of a debugging round.
    Cached after the first lookup; None when unavailable."""
    if _SHA1_CACHE["tried"]:
        return _SHA1_CACHE["value"]
    _SHA1_CACHE["tried"] = True
    ks = os.path.join(os.path.expanduser("~"), ".android", "debug.keystore")
    kt = _find_keytool()
    if not (os.path.isfile(ks) and kt):
        return None
    try:
        p = subprocess.run(
            [kt, "-J-Duser.language=en", "-J-Duser.country=US",
             "-list", "-v", "-keystore", ks,
             "-alias", "androiddebugkey", "-storepass", "android"],
            capture_output=True, text=True, timeout=20, errors="replace")
        m = re.search(r"SHA1:\s*([0-9A-Fa-f:]+)", p.stdout or "")
        if m:
            _SHA1_CACHE["value"] = m.group(1).upper()
    except Exception:
        pass
    return _SHA1_CACHE["value"]


def _kill_tree(proc):
    """Kill the build process AND its children. gradlew.bat itself only hosts
    the build — the Gradle client JVM doing the work is a child process, so
    proc.terminate() alone kills the empty shell and the build keeps running
    (user report, 2026-11-18: '중지해도 강행하네'). Windows: taskkill /T.
    Elsewhere the build runs in its own process group and is killed by group."""
    if proc is None:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=20)
        else:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


def run_build(project, task, force=False):
    note = ensure_wrapper(project)
    if note:
        BUILD.append(note)
    gradlew = os.path.join(project, "gradlew.bat" if IS_WINDOWS else "gradlew")
    if not os.path.exists(gradlew):
        BUILD.append("[agent] ERROR: gradlew not found in project folder.")
        BUILD.append("[agent] Open the project once in Android Studio, or check the folder.")
        with BUILD.lock:
            BUILD.running = False
            BUILD.exit_code = -1
            BUILD.finished = time.time()
        return
    if not force:
        chk = wrapper_check(project)
        if chk["ok"] is False:
            BUILD.append("[agent] ERROR: Gradle 래퍼가 %s인데 이 프로젝트(AGP %s)는 %s 이상이 필요해요. 빌드를 중단했어요." % (chk["wrapper"], chk["agp"], chk["required"]))
            BUILD.append("[agent] 앱의 프로젝트 탭에서 빌드를 다시 누르면 자동으로 고칠 수 있어요.")
            with BUILD.lock:
                BUILD.running = False
                BUILD.exit_code = -1
                BUILD.finished = time.time()
            return
    miss = _missing_key_files(project)
    if miss:
        BUILD.append("[agent] 경고: 프로젝트 파일이 빠져 있어요: " + ", ".join(miss) +
                     " — 압축 해제나 복사 과정에서 빠진 것일 수 있어요. 빌드가 실패하면 이 파일부터 확인하세요.")
    cmd = [gradlew, task, "--console=plain"]
    BUILD.append("[agent] $ " + " ".join(cmd))
    BUILD.append("[agent] cwd: " + project)
    env = dict(os.environ)
    java_home = detect_java_home()
    if java_home:
        env["JAVA_HOME"] = java_home
        BUILD.append("[agent] JAVA_HOME = " + java_home)
        major = java_major(java_home)
        if major is not None and major > 21:
            BUILD.append("[agent] WARNING: Java %d is too new for Gradle 8.9 / AGP 8.7 (needs JDK 17-21). The build may fail showing only the version number. Install JDK 17, or set JAVA_HOME in run.bat to the JDK that Android Studio uses (Settings > Build Tools > Gradle > Gradle JDK)." % major)
    else:
        BUILD.append("[agent] WARNING: JAVA_HOME not set and Android Studio jbr not found. Build will likely fail; set JAVA_HOME to Studio's jbr folder.")
    if not env.get("ANDROID_HOME") and not env.get("ANDROID_SDK_ROOT"):
        sdk = detect_android_sdk()
        if sdk:
            env["ANDROID_HOME"] = sdk
            env["ANDROID_SDK_ROOT"] = sdk
            BUILD.append("[agent] ANDROID_HOME = " + sdk)
    try:
        proc = subprocess.Popen(
            cmd, cwd=project, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            shell=False, text=True, encoding="utf-8", errors="replace",
            bufsize=1, start_new_session=not IS_WINDOWS,
        )
        BUILD.proc = proc
        if BUILD.stop_requested:
            _kill_tree(proc)
        for line in proc.stdout:
            BUILD.append(line.rstrip("\n"))
        proc.wait()
        code = proc.returncode
    except Exception as e:
        BUILD.append("[agent] ERROR: " + str(e))
        code = -1
    with BUILD.lock:
        BUILD.running = False
        BUILD.exit_code = code
        BUILD.finished = time.time()
        BUILD.proc = None
    BUILD.append("[agent] BUILD FINISHED exitCode=%s" % code)
    if code == 0:
        register_build_outputs(project, task)


# ---------------------------------------------------------------- helpers
def fmt_size(n):
    try:
        n = float(n)
    except Exception:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.0f %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024
    return "%.1f TB" % n


def list_dir(path):
    items = []
    with os.scandir(path) as it:
        for entry in it:
            try:
                st = entry.stat()
                is_dir = entry.is_dir(follow_symlinks=False)
                count = -1
                if is_dir:
                    try:
                        count = sum(1 for _ in os.scandir(entry.path))
                    except OSError:
                        count = -1
                items.append({
                    "name": entry.name,
                    "path": os.path.join(path, entry.name),
                    "dir": is_dir,
                    "size": st.st_size if entry.is_file(follow_symlinks=False) else 0,
                    "mtime": st.st_mtime,
                    "count": count,
                })
            except OSError:
                continue
    items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return items


def _is_remote_drive(path):
    """True when the path sits on a network-mapped drive (e.g. a cloud N:).
    Project scans skip remote drives: walking them is slow and projects
    live on the local disk. Detection is Windows-only; elsewhere False."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        drive = os.path.splitdrive(os.path.abspath(path))[0]
        if not drive:
            return False
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4  # DRIVE_REMOTE
    except Exception:
        return False


def project_scan_parents():
    configured = CFG.get("project_parents") or []
    if configured:
        return configured
    return [r for r in ROOTS if not _is_remote_drive(r)]


def _rooted_dest(raw):
    """Resolve a registered work folder to a usable destination.

    Registration accepts any real folder (adding it to ROOTS on the
    spot), but the in-memory ROOTS of a long-running agent can lag the
    saved config, leaving check_path() to refuse a folder that is
    legitimately registered. Registered work folders are trusted: when
    the folder exists and check_path refuses it, add it to ROOTS (the
    same thing the workfolder route does) and resolve it again."""
    if not raw:
        return None
    dest = check_path(raw)
    if dest:
        return dest
    cand = os.path.abspath(os.path.expandvars(unquote(str(raw))))
    if os.path.isdir(cand):
        if cand not in ROOTS:
            ROOTS.append(cand)
            CFG["roots"] = list(ROOTS)
            save_config(CFG)
        return cand
    return None


def _ensure_scan_parent(dest):
    """Make an extraction target findable AND buildable afterwards.

    The project scan starts at the scan parents and walks at most 3
    levels, skipping folders named build/.gradle/.git/.cxx/node_modules
    (and dot folders). A work folder can sit outside that coverage in
    several ways -- beyond the depth, under a skipped name, or outside
    every parent -- and then the extract succeeds but the follow-up auto
    build cannot find the project. /api/build also refuses paths that
    are not inside a root.

    So register the destination itself as a scan parent whenever the
    current parents do not already reach it, and add it to ROOTS when
    it is outside every root. Registering the folder itself (rather
    than checking path coverage) also covers the skipped-name cases,
    because the walk checks the starting folder itself first."""
    try:
        dd = os.path.abspath(dest)
        changed = False
        rooted = False
        for r in ROOTS:
            try:
                if os.path.commonpath([dd, r]) == r:
                    rooted = True
                    break
            except ValueError:
                continue
        if not rooted:
            ROOTS.append(dd)
            CFG["roots"] = list(ROOTS)
            changed = True
        parents = CFG.get("project_parents") or []
        covered = False
        for par in project_scan_parents():
            ap = os.path.abspath(par)
            if dd == ap:
                covered = True
                break
            try:
                rel = os.path.relpath(dd, ap)
            except ValueError:
                continue
            parts = rel.split(os.sep)
            if rel != "." and not rel.startswith("..") and \
                    len(parts) <= 2 and \
                    all(pt not in ("build", ".gradle", ".git", ".cxx",
                                   "node_modules") and not pt.startswith(".")
                        for pt in parts):
                covered = True
                break
        if not covered and dd not in parents:
            CFG.setdefault("project_parents", []).append(dd)
            changed = True
        if changed:
            save_config(CFG)
    except Exception:
        pass


def _extract_new_project(parent, zpath):
    """Extract a project zip as a BRAND-NEW app (2026-12-02).

    Creates <parent>/<zip stem> as the work folder -- refusing a non-empty
    existing folder so an old project is never clobbered -- extracts the
    zip into it, finds the Android project inside (the folder holding
    settings.gradle, else the first folder an applicationId parses from),
    registers the work folder for that appId and returns
    (dest, file_count, app_id). Raises ValueError with a user message."""
    stem = _sanitize_name_part(
        os.path.splitext(os.path.basename(zpath))[0]) or "project"
    dest = os.path.join(parent, stem)
    if os.path.isdir(dest) and os.listdir(dest):
        raise ValueError("이미 폴더가 있어요: " + dest)
    os.makedirs(dest, exist_ok=True)
    count = 0
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = unzip_member_relpath(info)
            if not rel:
                continue
            target = os.path.join(dest, *rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    if count == 0:
        raise ValueError("zip에 파일이 없어요")
    candidates = [dest]
    try:
        candidates += [os.path.join(dest, d) for d in sorted(os.listdir(dest))
                       if os.path.isdir(os.path.join(dest, d))]
    except OSError:
        pass
    project = None
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "settings.gradle")) or \
                os.path.isfile(os.path.join(cand, "settings.gradle.kts")):
            project = cand
            break
    if project is None:
        for cand in candidates:
            if parse_app_id(cand):
                project = cand
                break
    app_id = parse_app_id(project) if project else ""
    if not app_id:
        raise ValueError("앱 ID를 못 찾았어요. "
                         "안드로이드 프로젝트 zip이 맞는지 확인하세요")
    CFG.setdefault("work_folders", {})[app_id] = dest
    save_config(CFG)
    _ensure_scan_parent(dest)
    return dest, count, app_id


def _newest_apk_mtime(module_dir):
    """Newest .apk mtime under <module>/build/outputs/apk, else 0."""
    apk_root = os.path.join(module_dir, "build", "outputs", "apk")
    best = 0.0
    if not os.path.isdir(apk_root):
        return best
    for dirpath, dirnames, filenames in os.walk(apk_root):
        for fn in filenames:
            if fn.lower().endswith(".apk"):
                try:
                    best = max(best, os.path.getmtime(os.path.join(dirpath, fn)))
                except OSError:
                    pass
    return best


def _project_mtime(folder):
    """Recency of a project for 최신순 sorting. A bare folder mtime is a bad
    proxy on Windows (deep edits do not touch it), so take the max of the
    folder mtime, top-level file mtimes, and the newest built APK in the
    root module and each top-level module folder."""
    try:
        best = os.path.getmtime(folder)
    except OSError:
        best = 0.0
    best = max(best, _newest_apk_mtime(folder))
    try:
        names = os.listdir(folder)
    except OSError:
        return best
    for name in names:
        p = os.path.join(folder, name)
        try:
            if os.path.isfile(p):
                best = max(best, os.path.getmtime(p))
            elif os.path.isdir(p):
                best = max(best, _newest_apk_mtime(p))
        except OSError:
            continue
    return best


def find_projects(parents, max_depth=3):
    found = []
    visited = [0]
    skip_names = {".git", ".gradle", ".idea", "node_modules", "build", ".cxx"}

    def walk(folder, depth):
        if len(found) >= 200 or visited[0] > 25000:
            return
        visited[0] += 1
        try:
            names = os.listdir(folder)
        except OSError:
            return
        lower = [n.lower() for n in names]
        if "settings.gradle" in lower or "settings.gradle.kts" in lower:
            if "gradlew.bat" in lower or "gradlew" in lower or "build.gradle" in lower or "build.gradle.kts" in lower:
                chk = wrapper_check(folder)
                found.append({"name": project_display_name(folder) or
                              os.path.basename(folder.rstrip("/\\")) or folder,
                              "path": folder, "mtime": _project_mtime(folder),
                              "agp": chk["agp"], "wrapper": chk["wrapper"],
                              "required": chk["required"], "wrapperOk": chk["ok"]})
                return  # do not descend into a project
        if depth >= max_depth:
            return
        for name in names:
            if name in skip_names or name.startswith("."):
                continue
            sub = os.path.join(folder, name)
            if os.path.isdir(sub):
                walk(sub, depth + 1)

    for parent in parents:
        p = check_path(parent)
        if p and os.path.isdir(p):
            walk(p, 0)
    # 최신순 (최근에 손댄 프로젝트 먼저)
    found.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return found


def find_apks(project):
    apks = []
    mappings = []
    for dirpath, dirnames, filenames in os.walk(project):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".gradle", ".idea", COLLECT_DIR, "intermediates")]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if fn.lower().endswith((".apk", ".aab")):
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                apks.append({"name": fn, "path": full, "size": st.st_size,
                             "mtime": st.st_mtime})
            elif fn == "mapping.txt" or fn.lower().endswith("_mapping.txt"):
                # R8 mapping files all share the name mapping.txt, so present
                # them under a synthesized "<module>-<variant>-mapping.txt"
                # name that pairs them with their build output. A mapping that
                # was already pair-renamed keeps its real name so the rename
                # is visible in the list.
                parts = full.replace("\\", "/").split("/")
                if "outputs" in parts and "mapping" in parts:
                    oi = parts.index("outputs")
                    mi = parts.index("mapping")
                    module = parts[oi - 2] if oi >= 2 else ""
                    variant = parts[mi + 1] if mi + 1 < len(parts) - 1 else ""
                    if fn == "mapping.txt":
                        disp = ((module + "-") if module else "") + \
                               ((variant + "-") if variant else "") + "mapping.txt"
                    else:
                        disp = fn
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    mappings.append({"name": disp, "path": full,
                                     "size": st.st_size, "mtime": st.st_mtime,
                                     "kind": "mapping"})
    apks.sort(key=lambda x: x["mtime"], reverse=True)
    mappings.sort(key=lambda x: x["mtime"], reverse=True)
    # Mappings go last so existing consumers that take the first entry as the
    # newest build output keep working unchanged.
    return (apks + mappings)[:50]


def _rename_paired_mapping(src, new_name):
    """Pair-rename for build outputs: renaming an .aab/.apk that lives under
    <module>/build/outputs/(bundle|apk)/<variant>/ also renames that module's
    mapping.txt (same variant) to <newBase>_mapping.txt, so the pair stays
    identifiable. Only while the mapping still carries its default name, and
    never over an existing file. Returns the new mapping path, or None."""
    try:
        if not src.lower().endswith((".apk", ".aab")):
            return None
        out_dir = os.path.dirname(src)
        variant = os.path.basename(out_dir)
        outputs_dir = os.path.dirname(os.path.dirname(out_dir))
        if os.path.basename(outputs_dir) != "outputs":
            return None
        map_dir = os.path.join(outputs_dir, "mapping", variant)
        map_src = os.path.join(map_dir, "mapping.txt")
        if not os.path.isfile(map_src):
            return None
        base = os.path.splitext(new_name)[0]
        map_target = os.path.join(map_dir, base + "_mapping.txt")
        if os.path.exists(map_target):
            return None
        os.rename(map_src, map_target)
        return map_target
    except Exception:
        return None


COLLECT_DIR = "수집파일"


def _module_version(module_dir):
    """Read versionName from a module's build.gradle(.kts); '' when unknown."""
    for fn in ("build.gradle.kts", "build.gradle"):
        p = os.path.join(module_dir, fn)
        if os.path.isfile(p):
            try:
                text = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            m = re.search(r'versionName\s*=\s*"([^"]+)"', text) or \
                re.search(r'versionName\s+"([^"]+)"', text)
            if m:
                return m.group(1)
    return ""


def _find_modules(project):
    """First-level subfolders that hold Gradle build outputs."""
    mods = []
    try:
        names = sorted(os.listdir(project))
    except OSError:
        return mods
    for name in names:
        full = os.path.join(project, name)
        if os.path.isdir(full) and os.path.isdir(os.path.join(full, "build", "outputs")):
            mods.append((name, full))
    return mods


def _collect_plan(project, kind):
    """Plan a '필요파일 복사' set. kind: debug | release | bundle.
    Returns (items, missing); items are {src, name, module} with the target
    name '<module>_<version>.<ext>' (mapping: '<module>_<version>_mapping.txt')."""
    if kind == "debug":
        art_kind, variant, exts, want_mapping = "apk", "debug", (".apk",), False
    elif kind == "release":
        art_kind, variant, exts, want_mapping = "apk", "release", (".apk",), True
    else:  # bundle
        art_kind, variant, exts, want_mapping = "bundle", "release", (".aab",), True
    items, missing = [], []
    for mod_name, mod_dir in _find_modules(project):
        ver = _module_version(mod_dir)
        suffix = ("_" + ver) if ver else ""
        art_dir = os.path.join(mod_dir, "build", "outputs", art_kind, variant)
        arts = []
        if os.path.isdir(art_dir):
            arts = [fn for fn in sorted(os.listdir(art_dir))
                    if fn.lower().endswith(exts) and os.path.isfile(os.path.join(art_dir, fn))]
        if not arts:
            missing.append(mod_name + " 산출물 없음")
        elif len(arts) == 1:
            fn = arts[0]
            items.append({"src": os.path.join(art_dir, fn),
                          "name": mod_name + suffix + os.path.splitext(fn)[1],
                          "module": mod_name})
        else:
            for fn in arts:
                stem, ext = os.path.splitext(fn)
                items.append({"src": os.path.join(art_dir, fn),
                              "name": mod_name + suffix + "_" + stem + ext,
                              "module": mod_name})
        if want_mapping:
            map_dir = os.path.join(mod_dir, "build", "outputs", "mapping", variant)
            msrc = None
            if os.path.isdir(map_dir):
                exact = os.path.join(map_dir, "mapping.txt")
                if os.path.isfile(exact):
                    msrc = exact
                else:
                    cands = [f for f in os.listdir(map_dir) if f.endswith("_mapping.txt")]
                    if cands:
                        cands.sort(key=lambda f: os.path.getmtime(os.path.join(map_dir, f)),
                                   reverse=True)
                        msrc = os.path.join(map_dir, cands[0])
            if msrc:
                items.append({"src": msrc,
                              "name": mod_name + suffix + "_mapping.txt",
                              "module": mod_name})
            else:
                missing.append(mod_name + " 매핑 없음")
    return items, missing


def collect_sets(project):
    """Which collect sets actually exist on disk, newest first."""
    sets = []
    for kind, label in (("debug", "디버그 APK"), ("release", "릴리스 APK"),
                        ("bundle", "AAB (배포용)")):
        items, _missing = _collect_plan(project, kind)
        arts = [i for i in items if not i["name"].endswith("_mapping.txt")]
        if arts:
            newest = max(os.path.getmtime(i["src"]) for i in items)
            sets.append({"kind": kind, "label": label, "count": len(items),
                         "newest": newest})
    sets.sort(key=lambda s: s["newest"], reverse=True)
    return sets


def run_collect(project, kind):
    items, missing = _collect_plan(project, kind)
    if not items:
        return {"ok": False, "error": "복사할 산출물이 없어요", "missing": missing}
    # One subfolder per set: debug and release APKs share the same target
    # name (app_<version>.apk), so a flat folder would let one overwrite
    # the other.
    sub = {"debug": "디버그", "release": "릴리스", "bundle": "AAB"}[kind]
    dest = os.path.join(project, COLLECT_DIR, sub)
    os.makedirs(dest, exist_ok=True)
    copied = []
    for i in items:
        target = os.path.join(dest, i["name"])
        shutil.copy2(i["src"], target)
        copied.append({"name": i["name"], "size": os.path.getsize(target)})
    return {"ok": True, "dest": dest, "files": copied, "missing": missing}


def _stop_gradle_daemon(project, bat):
    """Stop Gradle daemons via the project's own wrapper. Harmless when no
    daemon is running (prints 'No Gradle daemons are running')."""
    try:
        env = dict(os.environ)
        jh = detect_java_home()
        if jh:
            env["JAVA_HOME"] = jh
        subprocess.run([bat, "--stop"], cwd=project, env=env,
                       capture_output=True, timeout=45)
        time.sleep(0.8)
    except Exception:
        pass


def _find_wrappers(folder, max_depth=3):
    """(project_dir, wrapper) pairs at or below folder, shallow first.
    A delete target is often a PARENT of the project (an extracted
    RemoteBuilder_v1_1_2/ holding RemoteBuilder/android-app), whose own
    level has no wrapper — a daemon holding that tree can only be
    stopped through the nested project's wrapper."""
    bat_name = "gradlew.bat" if IS_WINDOWS else "gradlew"
    found = []
    scanned = 0
    base = folder.rstrip("/\\")
    for dirpath, dirnames, filenames in os.walk(folder):
        depth = dirpath[len(base):].count(os.sep) if dirpath != folder else 0
        if depth >= max_depth:
            dirnames[:] = []
        scanned += 1
        if scanned > 4000:
            break
        if bat_name in filenames:
            found.append((dirpath, os.path.join(dirpath, bat_name)))
    found.sort(key=lambda t: t[0].count(os.sep))
    return found


def _delete_path(p):
    """Delete a file or folder tree. Returns (ok, locked_path). Retries
    briefly — indexer/antivirus locks on Windows are often transient.
    locked_path names the file that stayed locked, for a useful error."""
    locked = {"path": None}

    def onerr(func, path, exc_info):
        if locked["path"] is None:
            locked["path"] = path
        raise exc_info[1]

    delays = (0.8, 1.2, 1.6, 2.0, 2.5)  # ~8s window: Defender/indexer locks
    for attempt in range(len(delays) + 1):  # on freshly extracted trees are
        locked["path"] = None             # usually released within seconds
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, onerror=onerr)
            else:
                os.remove(p)
            return True, None
        except OSError:
            if attempt < len(delays):
                time.sleep(delays[attempt])
    return False, locked["path"]


def _stop_daemon_via_sibling(target):
    """Stop the Gradle daemon pool via ANOTHER project's wrapper. Needed
    when the target's own wrapper cannot run (e.g. its gradle-wrapper.jar
    is missing, so 'gradlew --stop' itself dies) — daemons are pooled per
    Gradle version, so a sibling copy of the project with the same wrapper
    version stops the same daemons. Returns True when a sibling was used."""
    tv = wrapper_version(target)
    try:
        projects = find_projects(project_scan_parents())
    except Exception:
        return False
    for cand in projects:
        cp = cand.get("path")
        if not cp or os.path.abspath(cp) == os.path.abspath(target):
            continue
        if tv and cand.get("wrapper") != tv:
            continue
        bat = os.path.join(cp, "gradlew.bat" if IS_WINDOWS else "gradlew")
        jar = os.path.join(cp, "gradle", "wrapper", "gradle-wrapper.jar")
        if os.path.isfile(bat) and os.path.isfile(jar):
            _stop_gradle_daemon(cp, bat)
            return True
    return False


def unique_dest(dest_dir, name):
    target = os.path.join(dest_dir, name)
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(name)
    i = 1
    while os.path.exists(os.path.join(dest_dir, "%s (%d)%s" % (stem, i, ext))):
        i += 1
    return os.path.join(dest_dir, "%s (%d)%s" % (stem, i, ext))


def _remove_any(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


_ILLEGAL_NAME_CHARS = '<>:"|?*'


def _decode_zip_name(info):
    """zipfile decodes names without the UTF-8 flag as cp437, which garbles
    Korean names. Recover the raw bytes and retry UTF-8 (some tools store
    UTF-8 bytes without setting the flag), then CP949 (Korean Windows)."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except Exception:
        return name
    for enc in ("utf-8", "cp949"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return name


def _sanitize_name_part(part):
    out = []
    for ch in part:
        if ch in _ILLEGAL_NAME_CHARS or ord(ch) < 32:
            out.append("_")
        else:
            out.append(ch)
    return "".join(out).rstrip(" .")


def unzip_member_relpath(info):
    """Safe relative path parts for a zip member, or None to skip it.
    Accepts '/' and '\\' separators and strips leading roots, drive
    letters and '..' parts, so members stored with absolute paths land
    inside the target folder instead of being silently dropped."""
    name = _decode_zip_name(info).replace("\\", "/")
    parts = []
    for part in name.split("/"):
        if part in ("", ".", ".."):
            continue
        if len(part) == 2 and part[1] == ":" and part[0].isalpha():
            continue  # drive letter piece such as "C:"
        cleaned = _sanitize_name_part(part)
        if cleaned:
            parts.append(cleaned)
    return parts or None


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- plumbing
    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text, ctype="text/html; charset=utf-8", code=200):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, msg, code=400):
        self._send_json({"ok": False, "error": msg}, code)

    def _auth_ok(self, qs):
        given = self.headers.get("X-Token") or (qs.get("token", [""])[0])
        return given == TOKEN

    def _body_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # -- GET
    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)
        if route == "/" or route == "/index.html":
            self._send_text(WEB_HTML)
            return
        if not route.startswith("/api/"):
            self._error("not found", 404)
            return
        if not self._auth_ok(qs):
            self._error("bad token", 401)
            return
        try:
            self.handle_api_get(route, qs)
        except Exception as e:
            self._error(str(e), 500)

    def handle_api_get(self, route, qs):
        if route == "/api/ping":
            self._send_json({"ok": True, "name": socket.gethostname(),
                             "roots": ROOTS, "time": time.time(),
                             "agentVersion": AGENT_VERSION,
                             "uploadDir": CFG.get("upload_dir") or "",
                             "debugKeySha1": debug_key_sha1()})
        elif route == "/api/disk":
            path = check_path(qs.get("path", [""])[0])
            if not path or not os.path.exists(path):
                self._error("path not found or not allowed")
                return
            usage = shutil.disk_usage(path)
            self._send_json({"ok": True, "total": usage.total, "used": usage.used,
                             "free": usage.free,
                             "percent": round(usage.used * 100 / usage.total) if usage.total else 0})
        elif route == "/api/roots":
            self._send_json({"ok": True, "roots": ROOTS})
        elif route == "/api/list":
            path = check_path(qs.get("path", [""])[0])
            if not path or not os.path.isdir(path):
                self._error("folder not found or not allowed")
                return
            parent = os.path.dirname(path)
            self._send_json({"ok": True, "path": path,
                             "parent": parent if check_path(parent) else None,
                             "items": list_dir(path)})
        elif route == "/api/projects":
            parents = project_scan_parents()
            projects = find_projects(parents)
            kdata = load_keys()
            kbyid = {k.get("id"): k.get("name", "") for k in kdata.get("keys", [])}
            wf = CFG.get("work_folders", {})
            for p in projects:
                p["appId"] = parse_app_id(p["path"])
                p["version"] = project_version(p["path"])
                p["keyName"] = kbyid.get(kdata.get("links", {}).get(p["appId"], ""), "")
                p["workFolder"] = bool(p["appId"] and wf.get(p["appId"]) == p["path"])
            self._send_json({"ok": True, "projects": projects,
                             "workFolders": CFG.get("work_folders", {})})
        elif route == "/api/watch/devices":
            ok, out = run_adb(["devices"], timeout=20)
            devices = []
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 2:
                    devices.append({"serial": parts[0], "state": parts[1]})
            self._send_json({"ok": True, "adb": bool(find_adb()),
                             "devices": devices, "raw": out})
        elif route == "/api/apks":
            project = check_path(qs.get("project", [""])[0])
            if not project or not os.path.isdir(project):
                self._error("project not found or not allowed")
                return
            self._send_json({"ok": True, "apks": find_apks(project)})
        elif route == "/api/build/status":
            self._send_json({"ok": True, **BUILD.status()})
        elif route == "/api/build/log":
            after = int(qs.get("after", ["0"])[0] or 0)
            lines, total = BUILD.log_from(after)
            self._send_json({"ok": True, "lines": lines, "total": total,
                             **BUILD.status()})
        elif route == "/api/build/status":
            self._send_json({"ok": True, **BUILD.status()})
        elif route == "/api/drives":
            self._send_json({"ok": True, "drives": list_all_drives()})
        elif route == "/api/results":
            self._send_json({"ok": True, "results": prune_and_list_results()})
        elif route == "/api/keys":
            kdata = load_keys()
            out = []
            for k in kdata.get("keys", []):
                apps = [a for a, kk in kdata.get("links", {}).items()
                        if kk == k.get("id")]
                out.append({"id": k.get("id"), "name": k.get("name", ""),
                            "createdAt": k.get("createdAt", 0), "apps": apps})
            self._send_json({"ok": True, "keys": out})
        elif route == "/api/backup/keysets":
            bdir = CFG.get("backup_dir") or ""
            keysets = []
            if bdir and os.path.isdir(bdir):
                for label in sorted(os.listdir(bdir)):
                    kdir = os.path.join(bdir, label, "keys")
                    if os.path.isdir(kdir):
                        files = [fn for fn in sorted(os.listdir(kdir))
                                 if os.path.isfile(os.path.join(kdir, fn))]
                        if files:
                            keysets.append({"label": label, "dir": kdir,
                                            "files": files})
            self._send_json({"ok": True, "backupDir": bdir,
                             "keysets": keysets})
        elif route == "/api/backup/list":
            bdir = CFG.get("backup_dir") or ""
            zips = []
            if bdir and os.path.isdir(bdir):
                for dirpath, _dn, filenames in os.walk(bdir):
                    for fn in filenames:
                        if fn.lower().endswith(".zip"):
                            full = os.path.join(dirpath, fn)
                            try:
                                st = os.stat(full)
                            except OSError:
                                continue
                            zips.append({"name": fn, "path": full,
                                         "size": st.st_size, "mtime": st.st_mtime})
            zips.sort(key=lambda x: x["mtime"], reverse=True)
            self._send_json({"ok": True, "backupDir": bdir, "zips": zips[:100]})
        elif route == "/api/agent/check_update":
            try:
                with urllib.request.urlopen(UPDATE_MANIFEST_URL, timeout=8) as r:
                    man = json.loads(r.read().decode("utf-8"))
                latest = str(man.get("version", ""))
                self._send_json({"ok": True, "current": AGENT_VERSION,
                                 "latest": latest,
                                 "available": bool(latest) and
                                 _ver_lt(AGENT_VERSION, latest),
                                 "url": str(man.get("url", ""))})
            except Exception as e:
                self._error("업데이트 확인 실패: " + str(e))
        elif route == "/api/download":
            path = check_path(qs.get("path", [""])[0])
            if not path or not os.path.isfile(path):
                self._error("file not found or not allowed", 404)
                return
            size = os.path.getsize(path)
            name = os.path.basename(path)
            from urllib.parse import quote
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + quote(name))
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=1024 * 256)
        elif route == "/api/download_folder":
            # Zip the whole folder on the fly and send it as <name>.zip, so
            # a project folder can be downloaded in one request.
            path = check_path(qs.get("path", [""])[0])
            if not path or not os.path.isdir(path):
                self._error("folder not found or not allowed", 404)
                return
            import tempfile
            from urllib.parse import quote
            fd, tmp = tempfile.mkstemp(prefix="rb_dl_", suffix=".zip")
            os.close(fd)
            try:
                base = os.path.dirname(path)
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                    for dirpath, dirnames, filenames in os.walk(path):
                        dirnames.sort()
                        for fn in sorted(filenames):
                            full = os.path.join(dirpath, fn)
                            try:
                                zf.write(full, os.path.relpath(full, base))
                            except OSError:
                                pass  # locked file: skip it, keep the rest
                size = os.path.getsize(tmp)
                name = os.path.basename(path.rstrip("\\/")) + ".zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition",
                                 "attachment; filename*=UTF-8''" + quote(name))
                self.end_headers()
                with open(tmp, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, length=1024 * 256)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            self._error("not found", 404)

    # -- POST
    def do_POST(self):
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)
        if not route.startswith("/api/"):
            self._error("not found", 404)
            return
        if not self._auth_ok(qs):
            self._error("bad token", 401)
            return
        try:
            self.handle_api_post(route, qs)
        except Exception as e:
            self._error(str(e), 500)

    def handle_api_post(self, route, qs):
        if route == "/api/upload":
            dest_dir = check_path(qs.get("path", [""])[0])
            name = os.path.basename(qs.get("name", ["upload.bin"])[0])
            if not dest_dir or not os.path.isdir(dest_dir) or not name:
                self._error("bad destination")
                return
            if qs.get("overwrite", [""])[0] == "1":
                target = os.path.join(dest_dir, name)
            else:
                target = unique_dest(dest_dir, name)
            length = int(self.headers.get("Content-Length") or 0)
            remain = length
            with open(target, "wb") as out:
                while remain > 0:
                    chunk = self.rfile.read(min(1024 * 256, remain))
                    if not chunk:
                        break
                    out.write(chunk)
                    remain -= len(chunk)
            self._send_json({"ok": True, "path": target})
            return

        if route == "/api/projects/extract_upload":
            # The phone uploads a project zip (raw body); the agent saves it
            # to the inbox, extracts it into the app's work folder (same
            # rules as /api/projects/extract) and keeps the copied zip.
            app_id = qs.get("appId", [""])[0]
            name = os.path.basename(qs.get("name", ["project.zip"])[0]) or "project.zip"
            if not name.lower().endswith(".zip"):
                name += ".zip"
            dest = CFG.get("work_folders", {}).get(app_id)
            if not app_id or not dest:
                self._error("작업 폴더가 지정되지 않았어요")
                return
            dest = _rooted_dest(dest)
            if not dest:
                self._error("작업 폴더에 접근할 수 없어요")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._error("받은 파일이 없어요")
                return
            try:
                os.makedirs(INBOX_DIR, exist_ok=True)
                saved = unique_dest(INBOX_DIR, name)
                remain = length
                with open(saved, "wb") as out:
                    while remain > 0:
                        chunk = self.rfile.read(min(1024 * 256, remain))
                        if not chunk:
                            break
                        out.write(chunk)
                        remain -= len(chunk)
            except Exception as e:
                self._error("업로드 저장 실패: " + str(e))
                return
            if not zipfile.is_zipfile(saved):
                self._error("zip 파일이 아니에요")
                return
            try:
                os.makedirs(dest, exist_ok=True)
                count = 0
                with zipfile.ZipFile(saved) as z:
                    for info in z.infolist():
                        if info.is_dir():
                            continue
                        rel = unzip_member_relpath(info)
                        if not rel:
                            continue
                        target = os.path.join(dest, *rel)
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with z.open(info) as src, open(target, "wb") as out:
                            shutil.copyfileobj(src, out)
                        count += 1
            except Exception as e:
                self._error("풀기 실패: " + str(e))
                return
            backed = ""
            bdir = CFG.get("backup_dir") or ""
            if bdir and os.path.isdir(bdir):
                try:
                    sub = os.path.join(bdir, _label_for(dest, app_id))
                    os.makedirs(sub, exist_ok=True)
                    btarget = unique_dest(sub, os.path.basename(saved))
                    shutil.copy2(saved, btarget)
                    backed = btarget
                except OSError:
                    pass
            _note_extract(dest, saved, backed)
            _ensure_scan_parent(dest)
            self._send_json({"ok": True, "dest": dest, "files": count,
                             "backup": backed, "saved": saved})
            return

        if route == "/api/projects/extract_new_upload":
            # Phone uploads a project zip for a BRAND-NEW app: saved to the
            # inbox, then extracted under the chosen parent folder (same
            # rules as /api/projects/extract_new).
            parent = check_path(qs.get("parent", [""])[0])
            name = os.path.basename(
                qs.get("name", ["project.zip"])[0]) or "project.zip"
            if not name.lower().endswith(".zip"):
                name += ".zip"
            if not parent or not os.path.isdir(parent):
                self._error("상위 폴더가 없어요")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._error("받은 파일이 없어요")
                return
            try:
                os.makedirs(INBOX_DIR, exist_ok=True)
                saved = unique_dest(INBOX_DIR, name)
                remain = length
                with open(saved, "wb") as out:
                    while remain > 0:
                        chunk = self.rfile.read(min(1024 * 256, remain))
                        if not chunk:
                            break
                        out.write(chunk)
                        remain -= len(chunk)
            except Exception as e:
                self._error("업로드 저장 실패: " + str(e))
                return
            if not zipfile.is_zipfile(saved):
                self._error("zip 파일이 아니에요")
                return
            try:
                dest, count, app_id = _extract_new_project(parent, saved)
            except ValueError as e:
                self._error(str(e))
                return
            except Exception as e:
                self._error("풀기 실패: " + str(e))
                return
            backed = ""
            bdir = CFG.get("backup_dir") or ""
            if bdir and os.path.isdir(bdir):
                try:
                    sub = os.path.join(bdir, _label_for(dest, app_id))
                    os.makedirs(sub, exist_ok=True)
                    btarget = unique_dest(sub, os.path.basename(saved))
                    shutil.copy2(saved, btarget)
                    backed = btarget
                except OSError:
                    pass
            _note_extract(dest, saved, backed)
            self._send_json({"ok": True, "dest": dest, "files": count,
                             "appId": app_id, "saved": saved,
                             "backup": backed})
            return

        if route == "/api/agent/update":
            # Self-update: the phone pushes a new agent.py so the user never
            # has to walk to the PC to replace it (asked 2026-11-18 — going to
            # the PC defeats the point of a remote builder). The file is
            # syntax-checked first, the current one is kept as agent.py.bak,
            # and a detached helper restarts the agent and rolls back if the
            # new one never answers.
            if BUILD.running:
                self._error("빌드 중에는 업데이트할 수 없어요")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2 * 1024 * 1024:
                self._error("파일 크기가 올바르지 않아요")
                return
            raw = self.rfile.read(length)
            try:
                text = raw.decode("utf-8")
                compile(text, "agent.py", "exec")
            except Exception as e:
                self._error("새 agent.py가 올바르지 않아요: " + str(e))
                return
            m = re.search(r'AGENT_VERSION\s*=\s*"([^"]+)"', text)
            if not m:
                self._error("agent.py가 아닌 것 같아요 (AGENT_VERSION 없음)")
                return
            new_version = m.group(1)
            me = os.path.abspath(__file__)
            tmp = me + ".new"
            bak = me + ".bak"
            try:
                with open(tmp, "wb") as f:
                    f.write(raw)
                if os.path.exists(bak):
                    os.remove(bak)
                os.rename(me, bak)
                os.rename(tmp, me)
            except OSError as e:
                try:
                    if not os.path.exists(me) and os.path.exists(bak):
                        os.rename(bak, me)
                except OSError:
                    pass
                self._error("교체 실패: " + str(e))
                return
            helper = os.path.join(BASE_DIR, "_rb_updater.py")
            try:
                with open(helper, "w", encoding="utf-8") as f:
                    f.write(_UPDATER_SRC)
                if IS_WINDOWS:
                    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                    subprocess.Popen([sys.executable, helper], cwd=BASE_DIR,
                                     creationflags=flags, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     close_fds=True)
                else:
                    subprocess.Popen([sys.executable, helper], cwd=BASE_DIR,
                                     start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     close_fds=True)
            except OSError as e:
                self._error("재시작에 실패했어요: " + str(e))
                return
            self._send_json({"ok": True, "updating": True, "version": new_version})
            threading.Timer(0.7, os._exit, args=(0,)).start()
            return

        data = self._body_json()

        if route == "/api/roots/add":
            rawp = str(data.get("path", "")).strip()
            p = os.path.abspath(os.path.expandvars(rawp)) if rawp else ""
            if not p or not os.path.isdir(p):
                self._error("폴더가 없어요")
                return
            if p not in ROOTS:
                ROOTS.append(p)
                CFG["roots"] = list(ROOTS)
                save_config(CFG)
            self._send_json({"ok": True, "roots": ROOTS})
            return

        if route == "/api/results/delete":
            p = check_path(data.get("path", ""))
            if not p or not os.path.isfile(p):
                self._error("파일을 찾을 수 없어요")
                return
            try:
                os.remove(p)
            except OSError as e:
                self._error("삭제 실패: " + str(e))
                return
            save_results([i for i in load_results() if i.get("path") != p])
            self._send_json({"ok": True})
            return

        if route == "/api/keys/register":
            import secrets as _secrets
            name = str(data.get("name", "")).strip()
            props = check_path(data.get("propsPath", ""))
            if not name or not props or not os.path.isfile(props):
                self._error("keystore.properties 파일을 찾을 수 없어요")
                return
            kid = "k" + _secrets.token_hex(4)
            vdir = os.path.join(KEYVAULT_DIR, kid)
            try:
                os.makedirs(vdir, exist_ok=True)
                shutil.copy2(props, os.path.join(vdir, "keystore.properties"))
                files = ["keystore.properties"]
                # Follow storeFile like the backup does (agent 1.1.15):
                # an absolute path outside the project (NotiPop's
                # C:\\Users\\...\\keystore\\*.jks) must still land in
                # the vault, not just the properties file.
                _target = _store_file_target(props, os.path.dirname(props))
                if _target:
                    _base = os.path.basename(_target)
                    if _base not in files:
                        shutil.copy2(_target, os.path.join(vdir, _base))
                        files.append(_base)
                kdata = load_keys()
                kdata["keys"].append({"id": kid, "name": name, "files": files,
                                      "createdAt": time.time()})
                save_keys(kdata)
            except OSError as e:
                self._error("키 등록 실패: " + str(e))
                return
            self._send_json({"ok": True, "id": kid})
            return

        if route == "/api/keys/delete":
            kid = str(data.get("id", ""))
            kdata = load_keys()
            kdata["keys"] = [k for k in kdata["keys"] if k.get("id") != kid]
            kdata["links"] = {a: k for a, k in kdata["links"].items() if k != kid}
            save_keys(kdata)
            vdir = os.path.join(KEYVAULT_DIR, kid)
            if os.path.isdir(vdir):
                _delete_tree_hard(vdir)
            self._send_json({"ok": True})
            return

        if route == "/api/keys/link":
            app_id = str(data.get("appId", ""))
            kid = data.get("keyId")
            if not app_id:
                self._error("appId가 없어요")
                return
            kdata = load_keys()
            if kid:
                kdata["links"][app_id] = str(kid)
            else:
                kdata["links"].pop(app_id, None)
            save_keys(kdata)
            self._send_json({"ok": True})
            return

        if route == "/api/projects/workfolder":
            app_id = str(data.get("appId", ""))
            p = check_path(data.get("path", ""))
            if p is None and data.get("path"):
                cand = os.path.abspath(os.path.expandvars(
                    unquote(str(data.get("path")))))
                if os.path.isdir(cand):
                    if cand not in ROOTS:
                        ROOTS.append(cand)
                        CFG["roots"] = list(ROOTS)
                    p = cand
            if not app_id or not p or not os.path.isdir(p):
                self._error("작업 폴더를 찾을 수 없어요")
                return
            wf = CFG.setdefault("work_folders", {})
            wf[app_id] = p
            save_config(CFG)
            self._send_json({"ok": True})
            return

        if route == "/api/projects/extract":
            app_id = str(data.get("appId", ""))
            zpath = check_path(data.get("zip", ""))
            dest = CFG.get("work_folders", {}).get(app_id)
            if not zpath or not os.path.isfile(zpath) or not dest:
                self._error("zip 파일이나 작업 폴더가 없어요")
                return
            dest = _rooted_dest(dest)
            if not dest:
                self._error("작업 폴더에 접근할 수 없어요")
                return
            try:
                os.makedirs(dest, exist_ok=True)
                count = 0
                with zipfile.ZipFile(zpath) as z:
                    for info in z.infolist():
                        if info.is_dir():
                            continue
                        rel = unzip_member_relpath(info)
                        if not rel:
                            continue
                        target = os.path.join(dest, *rel)
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with z.open(info) as src, open(target, "wb") as out:
                            shutil.copyfileobj(src, out)
                        count += 1
            except Exception as e:
                self._error("풀기 실패: " + str(e))
                return
            backed = ""
            bdir = CFG.get("backup_dir") or ""
            if bdir and os.path.isdir(bdir):
                try:
                    sub = os.path.join(bdir, _label_for(dest, app_id))
                    os.makedirs(sub, exist_ok=True)
                    target = unique_dest(sub, os.path.basename(zpath))
                    shutil.copy2(zpath, target)
                    backed = target
                except OSError:
                    pass
            _note_extract(dest, zpath, backed)
            _ensure_scan_parent(dest)
            self._send_json({"ok": True, "dest": dest, "files": count,
                             "backup": backed})
            return

        if route == "/api/projects/extract_new":
            parent = check_path(data.get("parent", ""))
            zpath = check_path(data.get("zip", ""))
            if not parent or not os.path.isdir(parent) or \
                    not zpath or not os.path.isfile(zpath):
                self._error("상위 폴더나 zip 파일이 없어요")
                return
            try:
                dest, count, app_id = _extract_new_project(parent, zpath)
            except ValueError as e:
                self._error(str(e))
                return
            except Exception as e:
                self._error("풀기 실패: " + str(e))
                return
            backed = ""
            bdir = CFG.get("backup_dir") or ""
            if bdir and os.path.isdir(bdir):
                try:
                    sub = os.path.join(bdir, _label_for(dest, app_id))
                    os.makedirs(sub, exist_ok=True)
                    target = unique_dest(sub, os.path.basename(zpath))
                    shutil.copy2(zpath, target)
                    backed = target
                except OSError:
                    pass
            _note_extract(dest, zpath, backed)
            self._send_json({"ok": True, "dest": dest, "files": count,
                             "appId": app_id, "backup": backed})
            return

        if route == "/api/projects/stale":
            app_id = str(data.get("appId", ""))
            wf = CFG.get("work_folders", {}).get(app_id, "")
            out = []
            for p in find_projects(project_scan_parents()):
                if not app_id or parse_app_id(p["path"]) != app_id:
                    continue
                if wf and os.path.abspath(p["path"]) == os.path.abspath(wf):
                    continue
                out.append({"path": p["path"], "name": p["name"],
                            "size": dir_size(p["path"])})
            self._send_json({"ok": True, "stale": out})
            return

        if route == "/api/projects/cleanup":
            mode = str(data.get("mode", "delete"))
            wfset = {os.path.abspath(v)
                     for v in CFG.get("work_folders", {}).values()}
            results = []
            for rawp in data.get("paths", []):
                p = check_path(rawp)
                if not p or not os.path.isdir(p):
                    results.append({"path": rawp, "ok": False,
                                    "error": "폴더를 찾을 수 없어요"})
                    continue
                if os.path.abspath(p) in wfset:
                    results.append({"path": p, "ok": False,
                                    "error": "작업 폴더는 정리할 수 없어요"})
                    continue
                if BUILD.running and BUILD.project and \
                        os.path.abspath(BUILD.project) == os.path.abspath(p):
                    results.append({"path": p, "ok": False,
                                    "error": "빌드 중이라 건너뛰었어요"})
                    continue
                bat = os.path.join(p, "gradlew.bat" if IS_WINDOWS else "gradlew")
                if os.path.isfile(bat):
                    _stop_gradle_daemon(p, bat)
                else:
                    _stop_daemon_via_sibling(p)
                zipped = ""
                if mode == "zip":
                    bdir = CFG.get("backup_dir") or os.path.dirname(p)
                    try:
                        os.makedirs(bdir, exist_ok=True)
                        zname = _output_base_name(p) + \
                            "_backup_" + time.strftime("%Y%m%d") + ".zip"
                        sub = os.path.join(bdir, _backup_label(p))
                        os.makedirs(sub, exist_ok=True)
                        zpath = unique_dest(sub, zname)
                        zip_project_backup(p, zpath)
                        zipped = zpath
                        _backup_keys(p, bdir)
                    except Exception as e:
                        results.append({"path": p, "ok": False,
                                        "error": "zip 실패: " + str(e)})
                        continue
                ok, locked = _delete_tree_hard(p)
                results.append({"path": p, "ok": ok, "zip": zipped,
                                "error": "" if ok else
                                "사용 중인 파일이 있어요: " + str(locked)})
            self._send_json({"ok": True, "results": results})
            return

        if route == "/api/backup/config":
            p = check_path(data.get("path", ""))
            if not p:
                self._error("허용된 드라이브 안의 폴더만 지정할 수 있어요")
                return
            try:
                os.makedirs(p, exist_ok=True)
            except OSError as e:
                self._error("폴더를 만들 수 없어요: " + str(e))
                return
            CFG["backup_dir"] = p
            save_config(CFG)
            self._send_json({"ok": True, "backupDir": p})
            return

        if route == "/api/upload/config":
            p = check_path(data.get("path", ""))
            if not p:
                p = _rooted_dest(str(data.get("path", "")))
            if not p:
                self._error("폴더를 찾을 수 없어요")
                return
            try:
                os.makedirs(p, exist_ok=True)
            except OSError as e:
                self._error("폴더를 만들 수 없어요: " + str(e))
                return
            CFG["upload_dir"] = p
            save_config(CFG)
            self._send_json({"ok": True, "uploadDir": p})
            return

        if route == "/api/upload/clear":
            CFG["upload_dir"] = ""
            save_config(CFG)
            self._send_json({"ok": True, "uploadDir": ""})
            return

        if route == "/api/backup/restore_keys":
            app_id = str(data.get("appId", ""))
            kdir = str(data.get("keysDir", ""))
            bdir = CFG.get("backup_dir") or ""
            project = CFG.get("work_folders", {}).get(app_id)
            if project:
                project = _rooted_dest(project)
            ok_dir = False
            if bdir and kdir and os.path.basename(kdir.rstrip("/\\")) == "keys":
                try:
                    ok_dir = os.path.commonpath(
                        [os.path.abspath(kdir), os.path.abspath(bdir)]) == \
                        os.path.abspath(bdir) and os.path.isdir(kdir)
                except ValueError:
                    ok_dir = False
            if not app_id or not project or not os.path.isdir(project or "") or not ok_dir:
                self._error("복원할 키나 프로젝트를 찾을 수 없어요")
                return
            try:
                result = restore_keyset(kdir, app_id, project)
            except OSError as e:
                self._error("키 복원 실패: " + str(e))
                return
            self._send_json(result)
            return

        if route == "/api/backup/run":
            project = check_path(data.get("project", ""))
            bdir = CFG.get("backup_dir") or ""
            if not project or not os.path.isdir(project) or not bdir:
                self._error("프로젝트나 백업 폴더가 없어요")
                return
            try:
                sub = os.path.join(bdir, _backup_label(project))
                os.makedirs(sub, exist_ok=True)
                ver = project_version(project)
                zname = _output_base_name(project) + \
                    (("_" + ver) if ver else "") + "_" + \
                    time.strftime("%Y%m%d-%H%M") + ".zip"
                zpath = unique_dest(sub, zname)
                n = zip_project_backup(project, zpath)
            except Exception as e:
                self._error("백업 실패: " + str(e))
                return
            keys = _backup_keys(project, bdir)
            self._send_json({"ok": True, "path": zpath, "files": n,
                             "keys": keys,
                             "size": os.path.getsize(zpath)})
            return

        if route == "/api/agent/update_remote":
            if BUILD.running:
                self._error("빌드 중에는 업데이트할 수 없어요")
                return
            try:
                with urllib.request.urlopen(UPDATE_MANIFEST_URL, timeout=8) as r:
                    man = json.loads(r.read().decode("utf-8"))
                url = str(man.get("url", ""))
                latest = str(man.get("version", ""))
                if not url or not latest or not _ver_lt(AGENT_VERSION, latest):
                    self._error("새 버전이 없어요")
                    return
                with urllib.request.urlopen(url, timeout=30) as r:
                    raw = r.read()
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError("파일이 너무 커요")
                text = raw.decode("utf-8")
                compile(text, "agent.py", "exec")
                m = re.search(r'AGENT_VERSION\s*=\s*"([^"]+)"', text)
                if not m or m.group(1) != latest:
                    raise ValueError("버전이 맞지 않아요")
            except Exception as e:
                self._error("업데이트 실패: " + str(e))
                return
            me = os.path.abspath(__file__)
            tmp = me + ".new"
            bak = me + ".bak"
            try:
                with open(tmp, "wb") as f:
                    f.write(raw)
                if os.path.exists(bak):
                    os.remove(bak)
                os.rename(me, bak)
                os.rename(tmp, me)
            except OSError as e:
                try:
                    if not os.path.exists(me) and os.path.exists(bak):
                        os.rename(bak, me)
                except OSError:
                    pass
                self._error("교체 실패: " + str(e))
                return
            helper = os.path.join(BASE_DIR, "_rb_updater.py")
            try:
                with open(helper, "w", encoding="utf-8") as f:
                    f.write(_UPDATER_SRC)
                if IS_WINDOWS:
                    flags = 0x00000008 | 0x00000200
                    subprocess.Popen([sys.executable, helper], cwd=BASE_DIR,
                                     creationflags=flags, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, close_fds=True)
                else:
                    subprocess.Popen([sys.executable, helper], cwd=BASE_DIR,
                                     start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, close_fds=True)
            except OSError as e:
                self._error("재시작에 실패했어요: " + str(e))
                return
            self._send_json({"ok": True, "updating": True, "version": latest})
            threading.Timer(0.7, os._exit, args=(0,)).start()
            return

        if route == "/api/mkdir":
            parent = check_path(data.get("path", ""))
            name = os.path.basename(str(data.get("name", "")).strip())
            if not parent or not name:
                self._error("bad folder name")
                return
            target = os.path.join(parent, name)
            os.makedirs(target, exist_ok=False)
            self._send_json({"ok": True, "path": target})
        elif route == "/api/rename":
            src = check_path(data.get("path", ""))
            name = os.path.basename(str(data.get("newName", "")).strip())
            if not src or not name or not os.path.exists(src):
                self._error("bad rename request")
                return
            target = os.path.join(os.path.dirname(src), name)
            if os.path.exists(target):
                self._error("a file with that name already exists")
                return
            os.rename(src, target)
            resp = {"ok": True, "path": target}
            paired = _rename_paired_mapping(src, name)
            if paired:
                resp["mappingRenamed"] = paired
            self._send_json(resp)
        elif route == "/api/delete":
            paths = data.get("paths", [])
            done, errors = [], []
            for raw in paths:
                p = check_path(raw)
                if not p or not os.path.exists(p) or p in ROOTS:
                    continue
                is_dir = os.path.isdir(p)
                if is_dir and not BUILD.running:
                    # The usual holder is the project's own Gradle daemon: it
                    # runs WITH the project folder as its working directory and
                    # locks .gradle/build files, so the folder cannot be
                    # deleted until it exits (WinError 32, user report
                    # 2026-11-18). Stop it BEFORE deleting — afterwards the
                    # wrapper file itself may already be gone. Skipped while a
                    # build runs (stopping the daemon would kill that build).
                    for proj_dir, wbat in _find_wrappers(p)[:3]:
                        _stop_gradle_daemon(proj_dir, wbat)
                target = p
                if is_dir:
                    # Rename FIRST, delete second. A plain rmtree deletes
                    # everything it can and only stops at the locked file,
                    # leaving a half-emptied folder behind (2026-11-18: a
                    # failed delete silently removed app/build.gradle.kts
                    # from a project folder before failing). Renaming a
                    # folder a process holds open (a daemon's working
                    # directory) fails on Windows BEFORE anything is
                    # deleted; if the rename succeeds, whatever survives
                    # the delete stays together in the renamed folder,
                    # visible and recoverable.
                    renamed = p + ".rbdel"
                    n = 1
                    while os.path.exists(renamed):
                        n += 1
                        renamed = p + ".rbdel" + str(n)
                    renamed_ok = False
                    for delay in (0, 0.8, 1.2, 1.6, 2.0):
                        if delay:
                            time.sleep(delay)
                        try:
                            os.rename(p, renamed)
                            renamed_ok = True
                            break
                        except OSError:
                            pass
                    if renamed_ok:
                        target = renamed
                    else:
                        errors.append("삭제 실패: %s — 폴더가 사용 중이라 삭제하지 않았어요. 파일은 그대로 뒀어요. Android Studio에서 열려 있으면 닫고 다시 해보세요."
                                      % (os.path.basename(p) or p))
                        continue
                ok, locked = _delete_path(target)
                if not ok and not BUILD.running:
                    # Own --stop may have been impossible (broken wrapper) or
                    # the daemon may belong to a sibling copy: stop the pool
                    # through a sibling project and try once more.
                    if _stop_daemon_via_sibling(target):
                        ok, locked = _delete_path(target)
                if ok:
                    done.append(p)
                elif target != p:
                    errors.append("삭제 실패: %s — 일부 파일이 사용 중이라 '%s' 폴더에 남겨뒀어요. 잠시 뒤 그 폴더를 다시 삭제해 보세요."
                                  % (os.path.basename(p) or p, target))
                else:
                    errors.append("삭제 실패: %s — '%s'을(를) 다른 프로그램이 사용 중이에요. Android Studio에서 이 폴더가 열려 있으면 닫고 다시 해보세요."
                                  % (os.path.basename(p) or p, locked or p))
            self._send_json({"ok": True, "deleted": done, "errors": errors})
        elif route == "/api/paste":
            dest = check_path(data.get("dest", ""))
            mode = data.get("mode", "copy")
            items = data.get("items", [])
            overwrite = bool(data.get("overwrite", False))
            if not dest or not os.path.isdir(dest):
                self._error("bad destination")
                return
            # Overwrite is confirm-first (asked 2026-11-20: pasting silently
            # renamed to "name (1)" — the user wants to be asked). Without
            # overwrite=true, if any target already exists, paste NOTHING and
            # report the conflicting names so the caller can ask and retry.
            if not overwrite:
                conflicts = []
                for raw in items:
                    src = check_path(raw)
                    if not src or not os.path.exists(src):
                        continue
                    if os.path.isdir(src) and os.path.commonpath([os.path.abspath(dest), src]) == src:
                        continue
                    if os.path.lexists(os.path.join(dest, os.path.basename(src))):
                        conflicts.append(os.path.basename(src))
                if conflicts:
                    self._send_json({"ok": False, "error": "conflict",
                                     "conflict": True, "conflicts": conflicts}, 409)
                    return
            done, errors = [], []
            for raw in items:
                src = check_path(raw)
                if not src or not os.path.exists(src):
                    errors.append(str(raw))
                    continue
                if os.path.isdir(src) and os.path.commonpath([os.path.abspath(dest), src]) == src:
                    errors.append(src + " (cannot paste a folder into itself)")
                    continue
                if overwrite:
                    target = os.path.join(dest, os.path.basename(src))
                    if os.path.abspath(src) == os.path.abspath(target):
                        errors.append(src + " (same location)")
                        continue
                    try:
                        _remove_any(target)
                    except Exception as e:
                        errors.append(src + ": " + str(e))
                        continue
                else:
                    target = unique_dest(dest, os.path.basename(src))
                try:
                    if mode == "move":
                        shutil.move(src, target)
                    elif os.path.isdir(src):
                        shutil.copytree(src, target)
                    else:
                        shutil.copy2(src, target)
                    done.append(target)
                except Exception as e:
                    errors.append(src + ": " + str(e))
            self._send_json({"ok": True, "done": done, "errors": errors})
        elif route == "/api/unzip":
            src = check_path(data.get("path", ""))
            if not src or not os.path.isfile(src) or not src.lower().endswith(".zip"):
                self._error("zip file not found")
                return
            parent = os.path.dirname(src)
            # Sanitize the folder name taken from the zip file name: a stem
            # ending in a space or dot (e.g. "name .zip") makes Windows
            # reject every path under the target folder (WinError 267).
            stem = _sanitize_name_part(os.path.splitext(os.path.basename(src))[0]) or "extracted"
            target_dir = unique_dest(parent, stem)
            try:
                os.makedirs(target_dir, exist_ok=True)
            except OSError:
                target_dir = unique_dest(parent, stem + "_extracted")
                os.makedirs(target_dir, exist_ok=True)
            try:
                zf = zipfile.ZipFile(src)
            except Exception as e:
                self._error("zip 파일을 열 수 없어요: " + str(e))
                return
            files_done = 0
            dirs_done = 0
            errors = []
            with zf as z:
                for info in z.infolist():
                    rel = unzip_member_relpath(info)
                    if rel is None:
                        continue
                    dest = os.path.join(target_dir, *rel)
                    if info.is_dir() or info.filename.replace("\\", "/").endswith("/"):
                        # Directory entries are best-effort only: file
                        # extraction creates parent folders itself, so a
                        # failed directory entry must not fail the unzip.
                        try:
                            os.makedirs(dest, exist_ok=True)
                            dirs_done += 1
                        except Exception:
                            pass
                        continue
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with z.open(info) as fin, open(dest, "wb") as fout:
                            shutil.copyfileobj(fin, fout, 1024 * 256)
                        files_done += 1
                    except Exception as e:
                        errors.append(info.filename + ": " + str(e))
            if files_done == 0:
                if errors:
                    self._error("압축 풀기 실패: " + errors[0])
                else:
                    self._error("풀린 파일이 없어요. ZIP 안에 파일이 들어 있지 않은 것 같아요.")
                return
            self._send_json({"ok": True, "path": target_dir, "files": files_done,
                             "dirs": dirs_done, "errors": errors[:3]})
        elif route == "/api/zip":
            dest = check_path(data.get("dest", ""))
            items = data.get("items", [])
            overwrite = bool(data.get("overwrite", False))
            raw_name = str(data.get("name", "") or "").strip()
            base = os.path.basename(raw_name.replace("\\", "/"))
            if base.lower().endswith(".zip"):
                base = base[:-4]
            base = _sanitize_name_part(base) or "archive"
            if not dest or not os.path.isdir(dest):
                self._error("bad destination")
                return
            target = os.path.join(dest, base + ".zip")
            # Confirm-first, like paste: an existing target asks first and
            # is never silently renamed (asked 2026-11-20).
            if os.path.lexists(target) and not overwrite:
                self._send_json({"ok": False, "error": "conflict",
                                 "conflict": True, "conflicts": [base + ".zip"]}, 409)
                return
            sources, errors = [], []
            for raw in items:
                src = check_path(raw)
                if not src or not os.path.exists(src):
                    errors.append(str(raw))
                    continue
                if os.path.abspath(src) == os.path.abspath(target):
                    errors.append(src + " (the zip itself)")
                    continue
                sources.append(src)
            if not sources:
                self._error("압축할 파일이 없어요" + (": " + errors[0] if errors else ""))
                return
            if overwrite and os.path.lexists(target):
                try:
                    _remove_any(target)
                except Exception as e:
                    self._error("기존 파일을 지울 수 없어요: " + str(e))
                    return
            files_done = 0
            renamed = []
            used_roots = set()
            target_abs = os.path.abspath(target)
            try:
                zf = zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, allowZip64=True)
            except Exception as e:
                self._error("압축 파일을 만들 수 없어요: " + str(e))
                return
            with zf as z:
                for src in sources:
                    root_name = os.path.basename(src)
                    if root_name in used_roots:
                        n = 2
                        while ("%s (%d)" % (root_name, n)) in used_roots:
                            n += 1
                        renamed.append(root_name + " -> %s (%d)" % (root_name, n))
                        root_name = "%s (%d)" % (root_name, n)
                    used_roots.add(root_name)
                    if os.path.isdir(src):
                        for dirpath, dirnames, filenames in os.walk(src):
                            dirnames.sort()
                            rel_dir = os.path.relpath(dirpath, src)
                            arc_dir = root_name if rel_dir == "." else root_name + "/" + rel_dir.replace(os.sep, "/")
                            # Directory entries keep empty folders alive.
                            try:
                                z.writestr(zipfile.ZipInfo(arc_dir + "/"), "")
                            except Exception:
                                pass
                            for fn in sorted(filenames):
                                fpath = os.path.join(dirpath, fn)
                                if os.path.abspath(fpath) == target_abs:
                                    continue
                                try:
                                    z.write(fpath, arc_dir + "/" + fn)
                                    files_done += 1
                                except Exception as e:
                                    errors.append(fpath + ": " + str(e))
                    else:
                        try:
                            z.write(src, root_name)
                            files_done += 1
                        except Exception as e:
                            errors.append(src + ": " + str(e))
            if files_done == 0:
                try:
                    _remove_any(target)
                except Exception:
                    pass
                self._error("압축 실패: " + (errors[0] if errors else "넣을 파일이 없어요"))
                return
            self._send_json({"ok": True, "path": target, "files": files_done,
                             "renamed": renamed, "errors": errors[:3]})
        elif route == "/api/collect":
            project = check_path(data.get("project", ""))
            if not project or not os.path.isdir(project):
                self._error("project not found or not allowed")
                return
            if data.get("mode") == "list":
                self._send_json({"ok": True, "sets": collect_sets(project),
                                 "dest": os.path.join(project, COLLECT_DIR)})
                return
            kind = str(data.get("kind", ""))
            if kind not in ("debug", "release", "bundle"):
                self._error("kind not allowed: " + kind)
                return
            try:
                res = run_collect(project, kind)
            except Exception as e:
                self._error("복사 실패: " + str(e))
                return
            if res.get("ok"):
                try:
                    for f in res.get("files", []):
                        register_result(project,
                                        os.path.join(res["dest"], f["name"]),
                                        kind, project_version(project),
                                        parse_app_id(project), res["dest"])
                except Exception:
                    pass
                self._send_json(res)
            else:
                self._send_json(res, 404)
        elif route == "/api/build":
            project = check_path(data.get("project", ""))
            task = str(data.get("task", "assembleDebug")).strip()
            if not project or not os.path.isdir(project):
                self._error("project not found or not allowed")
                return
            if not TASK_RE.match(task) or ("assemble" not in task and "bundle" not in task and task not in ("clean", ":app:clean", ":wear:clean")):
                self._error("task not allowed: " + task)
                return
            with BUILD.lock:
                if BUILD.running:
                    self._error("a build is already running", 409)
                    return
            force = bool(data.get("force"))
            if not force:
                chk = wrapper_check(project)
                if chk["ok"] is False:
                    self._send_json({"ok": False, "error": "wrapper_too_old",
                                     "wrapper": chk["wrapper"],
                                     "required": chk["required"],
                                     "agp": chk["agp"]}, 409)
                    return
            BUILD.reset(project, task)
            try:
                _aid = parse_app_id(project)
                if _aid and ("Release" in task or "bundle" in task.lower()):
                    _line = copy_linked_key(project, _aid)
                    if _line:
                        BUILD.append(_line)
            except Exception:
                pass
            t = threading.Thread(target=run_build, args=(project, task, force), daemon=True)
            t.start()
            self._send_json({"ok": True, "started": True})
        elif route == "/api/fix_wrapper":
            project = check_path(data.get("project", ""))
            if not project or not os.path.isdir(project):
                self._error("project not found or not allowed")
                return
            ok, msg = fix_wrapper(project)
            if ok:
                self._send_json({"ok": True, "message": msg})
            else:
                self._error(msg)
        elif route == "/api/build/stop":
            BUILD.stop_requested = True
            _kill_tree(BUILD.proc)
            if BUILD.running:
                BUILD.append("[agent] build stop requested by user — 프로세스 트리를 종료해요")
            self._send_json({"ok": True})
        elif route == "/api/watch/pair":
            host = str(data.get("host", "")).strip()
            code = str(data.get("code", "")).strip()
            try:
                port = int(data.get("port", 0))
            except (TypeError, ValueError):
                port = 0
            if not HOST_RE.match(host) or not (0 < port < 65536) or not code.isdigit():
                self._error("host/port/code invalid")
                return
            ok, out = run_adb(["pair", "%s:%d" % (host, port), code], timeout=45)
            self._send_json({"ok": True, "success": ok and "success" in out.lower(),
                             "output": out})
        elif route == "/api/watch/connect":
            host = str(data.get("host", "")).strip()
            try:
                port = int(data.get("port", 0))
            except (TypeError, ValueError):
                port = 0
            if not HOST_RE.match(host) or not (0 < port < 65536):
                self._error("host/port invalid")
                return
            ok, out = run_adb(["connect", "%s:%d" % (host, port)], timeout=45)
            self._send_json({"ok": True,
                             "success": "connected" in out.lower() and "cannot" not in out.lower() and "failed" not in out.lower(),
                             "output": out})
        elif route == "/api/watch/install":
            apk = check_path(str(data.get("apk", "")))
            serial = str(data.get("serial", "")).strip()
            if not apk or not os.path.isfile(apk) or not apk.lower().endswith(".apk"):
                self._error("apk not found")
                return
            args = []
            if serial:
                if not SERIAL_RE.match(serial):
                    self._error("serial invalid")
                    return
                args += ["-s", serial]
            ok, out = run_adb(args + ["install", "-r", apk], timeout=300)
            self._send_json({"ok": True, "success": "success" in out.lower(),
                             "output": out})
        else:
            self._error("not found", 404)


WEB_HTML = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RemoteBuilder</title>
<style>
*{box-sizing:border-box}
body{font-family:sans-serif;margin:0;background:#f4f4f4;color:#111}
header{position:sticky;top:0;z-index:5;background:#111;color:#fff;padding:12px 14px}
header .ttl{font-size:20px;font-weight:700}
header .conn{color:#bbb;font-size:12.5px;margin-left:6px}
.tabs{display:flex;background:#fff;border-bottom:1px solid #ddd}
.tabs button{flex:1;padding:12px 4px;font-size:16px;border:0;background:#fff;color:#666;border-bottom:3px solid transparent}
.tabs button.on{color:#111;font-weight:700;border-bottom:3px solid #111}
.subbar{display:flex;align-items:center;gap:8px;background:#fff;padding:10px 12px;border-bottom:1px solid #e3e3e3}
.subbar .loc{flex:1;font-size:15px;font-weight:600;word-break:break-all}
.pill{border:1.5px solid #999;border-radius:9px;padding:5px 10px;font-size:14.5px;color:#222;white-space:nowrap;background:#fff}
.drives{display:flex;gap:7px;flex-wrap:wrap;background:#fff;padding:9px 12px;border-bottom:1px solid #e3e3e3}
.chip{padding:9px 16px;font-size:15.5px;border:1.5px solid #bbb;border-radius:999px;background:#fff;color:#111}
.chip.on{background:#111;color:#fff;border-color:#111;font-weight:700}
.favs{display:none;gap:7px;flex-wrap:wrap;background:#fffbe9;padding:9px 12px;border-bottom:1px solid #e3e3e3}
.fav{width:46px;height:40px;padding:0;font-size:19px;line-height:40px;text-align:center;border:1.5px solid #d9b23a;border-radius:10px;background:#fff;color:#e39e2d}
.tools{display:flex;flex-wrap:wrap;gap:6px;padding:9px 10px;background:#fff;border-bottom:1px solid #e3e3e3}
button.act{padding:10px 12px;font-size:15px;border:1px solid #ccc;border-radius:9px;background:#fff;color:#111;margin:0}
button.act.dark{background:#111;color:#fff;border-color:#111}
button.act.red{background:#c0392b;color:#fff;border-color:#c0392b}
button.big{width:100%;padding:15px;font-size:17px;border:0;border-radius:11px;background:#111;color:#fff;margin:8px 0}
main{padding-bottom:120px}
#filelist,#projlist,#apklist{background:#fff}
.row{display:flex;align-items:center;gap:11px;padding:13px 14px;border-bottom:1px solid #e7e7e7;background:#fff}
.row .ic{font-size:33px;line-height:1;width:40px;text-align:center;flex:none}
.row .mid{flex:1;min-width:0}
.row .nm{font-size:17.5px;font-weight:700;word-break:break-all}
.row .sub{color:#8a8a8a;font-size:14px;margin-top:2px}
.row .dt{color:#8a8a8a;font-size:14.5px;white-space:nowrap;flex:none}
.chk{width:24px;height:24px;flex:none}
.card{border-bottom:1px solid #e7e7e7;padding:13px 14px;background:#fff}
.card .nm{font-size:17.5px;font-weight:700}
.card .sub{color:#8a8a8a;font-size:13.5px;word-break:break-all;margin:3px 0 8px}
#bar{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #ddd;padding:9px;display:none;flex-wrap:wrap;gap:6px;box-shadow:0 -2px 10px rgba(0,0,0,.08)}
pre{background:#111;color:#cfe;padding:10px;border-radius:10px;white-space:pre-wrap;word-break:break-all;font-size:12.5px;max-height:62vh;overflow:auto}
.donebar{position:sticky;top:52px;z-index:6;background:#e9f9e9;border-bottom:2px solid #39a339;padding:10px 12px;display:none;gap:8px;align-items:center;flex-wrap:wrap;font-size:16px}
.small{color:#888;font-size:13.5px}
.pad{padding:10px 12px}
</style></head><body>
<header><span class="ttl">리모트빌더</span><span class="conn" id="conn"></span></header>
<div id="donebar" class="donebar"></div>
<div class="tabs">
<button id="tFiles" class="on" onclick="showTab('files')">파일</button>
<button id="tProj" onclick="showTab('proj')">프로젝트·빌드</button>
<button id="tLog" onclick="showTab('log')">빌드 로그</button>
</div>
<main>
<section id="tab-files">
<div class="subbar"><div class="loc" id="path">메인 저장소</div><div class="pill" id="disk">◐ - % 사용중</div></div>
<div class="favs" id="favs"></div>
<div class="tools">
<button class="act" onclick="goUp()">⬆ 상위 폴더</button>
<button class="act" onclick="showRoots()">🏠 시작 폴더</button>
<button class="act" onclick="newFolder()">＋ 새 폴더</button>
<button class="act" onclick="pickUpload()">⬆ 업로드</button>
<button class="act" id="favbtn" onclick="toggleFav()">☆ 즐겨찾기</button>
<input type="file" id="up" style="display:none" onchange="doUpload()">
</div>
<div id="filelist"></div>
</section>
<section id="tab-proj" style="display:none">
<div class="pad small" id="keyline"></div>
<div class="pad"><input type="file" id="agentfile" style="display:none" onchange="doAgentUpdate()"><button class="act" onclick="document.getElementById('agentfile').click()">🔄 에이전트 업데이트 (agent.py 선택)</button> <span class="small" id="agentupd"></span></div>
<div class="pad"><button class="big" onclick="loadProjects()">🔍 프로젝트 찾기</button></div>
<div id="projlist"></div>
<div id="apklist"></div>
</section>
<section id="tab-log" style="display:none">
<div class="pad">
<div id="bstatus" class="small"></div>
<label class="small"><input type="checkbox" id="erronly" onchange="renderLog()"> 에러만 보기</label>
<button class="act red" onclick="stopBuild()">빌드 중지</button>
<pre id="log"></pre>
</div>
</section>
</main>
<div id="bar"></div>
<script>
let token = localStorage.getItem('rb_token') || '';
let cur = '', roots = [], selected = new Set(), clip = null, lastTab='files';
let logLines = [], logTotal = 0, curProject = '';
async function api(path, opts={}){
  opts.headers = Object.assign({'X-Token': token, 'Content-Type':'application/json'}, opts.headers||{});
  const r = await fetch(path, opts);
  const j = await r.json().catch(()=>({ok:false,error:'서버 응답 오류'}));
  if(!j.ok){ const e = new Error(j.error || ('HTTP '+r.status)); e.data = j; throw e; }
  return j;
}
function needToken(){
  if(token) return false;
  const t = prompt('PC 에이전트 토큰을 입력하세요 (PC 화면에 표시됨)');
  if(t){ token = t.trim(); localStorage.setItem('rb_token', token); return false; }
  return true;
}
function showTab(t){
  lastTab = t;
  for(const x of ['files','proj','log']) document.getElementById('tab-'+x).style.display = x===t?'':'none';
  document.getElementById('tFiles').className = t==='files'?'on':'';
  document.getElementById('tProj').className = t==='proj'?'on':'';
  document.getElementById('tLog').className = t==='log'?'on':'';
  if(t==='log') pollLog();
}
async function init(){
  if(needToken()) return;
  try{
    const p = await api('/api/ping');
    document.getElementById('conn').textContent = p.name;
    if(p.debugKeySha1){ const kl = document.getElementById('keyline'); if(kl) kl.textContent = '이 PC 디버그 키 SHA-1: ' + p.debugKeySha1 + ' (Google Cloud OAuth 등록 확인용)'; }
    roots = p.roots;
    let start = roots[0];
    const last = localStorage.getItem('rb_last');
    if(last){ try{ await api('/api/list?path=' + encodeURIComponent(last)); start = last; }catch(e){} }
    await openDir(start);
  }catch(e){ document.getElementById('conn').textContent = '연결 실패: ' + e.message;
    if(confirm('토큰을 지우고 다시 입력할까요?')){ localStorage.removeItem('rb_token'); location.reload(); } }
}
function getFavs(){ try{ return JSON.parse(localStorage.getItem('rb_favs') || '[]'); }catch(e){ return []; } }
function setFavs(f){ localStorage.setItem('rb_favs', JSON.stringify(f)); renderFavs(); }
function toggleFav(){
  if(!cur) return;
  let f = getFavs();
  if(f.includes(cur)) f = f.filter(x=>x!==cur); else f.push(cur);
  setFavs(f); renderFavs();
}
function renderFavs(){
  const el = document.getElementById('favs'); if(!el) return;
  const f = getFavs();
  el.style.display = f.length ? 'flex' : 'none';
  el.innerHTML = '';
  for(const p of f){
    const b = document.createElement('button'); b.className = 'fav';
    b.textContent = '★';
    b.title = p;
    b.onclick = ()=>openDir(p);
    b.oncontextmenu = (e)=>{ e.preventDefault(); if(confirm('즐겨찾기에서 뺄까요?\n' + p)){ setFavs(getFavs().filter(x=>x!==p)); } };
    el.append(b);
  }
  const fb = document.getElementById('favbtn');
  if(fb) fb.textContent = (cur && f.includes(cur)) ? '★ 즐겨찾기 해제' : '☆ 즐겨찾기';
}
function fmtElapsed(sec){ sec = Math.max(0, Math.floor(sec)); const m = Math.floor(sec/60), s = sec % 60; return m + ':' + String(s).padStart(2,'0'); }
function fmtDate(ts){
  const d = new Date(ts*1000);
  return d.getFullYear() + '. ' + (d.getMonth()+1) + '. ' + d.getDate() + '.';
}
async function loadDisk(path){
  try{
    const j = await api('/api/disk?path=' + encodeURIComponent(path));
    document.getElementById('disk').textContent = '◐ ' + j.percent + '% 사용중';
  }catch(e){ document.getElementById('disk').textContent = '◐ - % 사용중'; }
}
async function openDir(path){
  try{
    const j = await api('/api/list?path=' + encodeURIComponent(path));
    cur = j.path; selected.clear(); renderBar();
    localStorage.setItem('rb_last', cur); renderFavs();
    document.getElementById('path').textContent = cur;
    loadDisk(cur);
    const el = document.getElementById('filelist'); el.innerHTML = '';
    for(const k in dirMap) delete dirMap[k];
    for(const it of j.items){ dirMap[it.path] = it.dir;
      const row = document.createElement('div'); row.className='row';
      const cb = document.createElement('input'); cb.type='checkbox'; cb.className='chk';
      cb.onchange = ()=>{ cb.checked?selected.add(it.path):selected.delete(it.path); renderBar(); };
      const ic = document.createElement('div'); ic.className='ic'; ic.textContent = it.dir?'📁':'📄';
      const mid = document.createElement('div'); mid.className='mid';
      const nm = document.createElement('div'); nm.className='nm'; nm.textContent = it.name;
      nm.onclick = ()=>{ if(it.dir) openDir(it.path); };
      const sub = document.createElement('div'); sub.className='sub';
      sub.textContent = it.dir ? ((it.count>=0)? it.count + '개 항목' : '') : fmt(it.size);
      mid.append(nm, sub);
      const dt = document.createElement('div'); dt.className='dt'; dt.textContent = fmtDate(it.mtime);
      row.append(cb, ic, mid, dt); el.append(row);
    }
    window._parent = j.parent;
  }catch(e){
    if(roots.length && path !== roots[0]){ openDir(roots[0]); }
    else alert(e.message);
  }
}
function fmt(n){ if(n<1024) return n+' B'; if(n<1048576) return (n/1024).toFixed(1)+' KB'; if(n<1073741824) return (n/1048576).toFixed(1)+' MB'; return (n/1073741824).toFixed(1)+' GB'; }
function goUp(){ if(window._parent) openDir(window._parent); }
function showRoots(){
  const el = document.getElementById('filelist'); el.innerHTML='';
  document.getElementById('path').textContent = '시작 폴더 선택';
  for(const r of roots){
    const row=document.createElement('div'); row.className='row';
    const ic=document.createElement('div'); ic.className='ic'; ic.textContent='💽';
    const mid=document.createElement('div'); mid.className='mid';
    const nm=document.createElement('div'); nm.className='nm'; nm.textContent=r;
    nm.onclick=()=>openDir(r); mid.append(nm); row.append(ic, mid); el.append(row);
  }
}
function renderBar(){
  const bar = document.getElementById('bar');
  let html = '';
  if(clip) html += '<button class="act dark" onclick="paste()">📋 여기에 붙여넣기 ('+clip.items.length+')</button><button class="act" onclick="clip=null;renderBar()">취소</button>';
  if(selected.size){
    html += '<button class="act" onclick="setClip(\'copy\')">복사</button><button class="act" onclick="setClip(\'move\')">이동</button><button class="act" onclick="zipSel()">압축</button>';
    if(selected.size===1){
      const p=[...selected][0];
      html += '<button class="act" onclick="renameOne()">이름변경</button>';
      if(p.toLowerCase().endsWith('.zip')) html += '<button class="act dark" onclick="unzipOne()">ZIP 풀기</button>';
      html += '<button class="act" onclick="downloadOne()">다운로드</button>';
    }
    html += '<button class="act red" onclick="deleteSel()">삭제</button>';
  }
  bar.innerHTML = html;
  bar.style.display = html ? 'flex' : 'none';
}
function setClip(mode){ clip = {mode, items:[...selected]}; selected.clear(); renderBar(); alert((mode==='copy'?'복사':'이동')+'할 폴더로 가서 붙여넣기를 누르세요'); document.querySelectorAll('#filelist .chk').forEach(c=>c.checked=false); }
async function paste(ow){ if(!clip) return; try{ const j = await api('/api/paste',{method:'POST',body:JSON.stringify({dest:cur, mode:clip.mode, items:clip.items, overwrite:!!ow})}); if(j.errors && j.errors.length) alert('일부 실패:\n'+j.errors.join('\n')); clip=null; openDir(cur);}catch(e){ if(e.data && e.data.conflict){ if(confirm('같은 이름의 파일이 이미 있어요:\n'+(e.data.conflicts||[]).join('\n')+'\n\n덮어쓸까요?')) paste(true); } else alert(e.message); } }
async function deleteSel(){ if(!confirm(selected.size+'개를 삭제할까요? 되돌릴 수 없어요')) return; try{ await api('/api/delete',{method:'POST',body:JSON.stringify({paths:[...selected]})}); openDir(cur);}catch(e){alert(e.message);} }
async function renameOne(){ const p=[...selected][0]; const old=p.split(/[\\/]/).pop(); const nn=prompt('새 이름', old); if(!nn||nn===old) return; try{ await api('/api/rename',{method:'POST',body:JSON.stringify({path:p,newName:nn})}); openDir(cur);}catch(e){alert(e.message);} }
async function unzipOne(){ const p=[...selected][0]; try{ const j=await api('/api/unzip',{method:'POST',body:JSON.stringify({path:p})}); alert('풀림: '+j.path+' ('+(j.files||0)+'개 파일)'); openDir(j.path||cur);}catch(e){alert(e.message);} }
async function zipSel(ow, nm){ const items=[...selected]; if(!items.length) return; if(nm===undefined){ const one = items.length===1 ? items[0].split(/[\\/]/).pop().replace(/\.[^.]+$/,'') : 'archive'; nm = prompt('압축 파일 이름', one); if(!nm) return; } try{ const j=await api('/api/zip',{method:'POST',body:JSON.stringify({dest:cur, name:nm, items:items, overwrite:!!ow})}); let msg='압축 완료: '+(j.files||0)+'개 파일'; if(j.renamed && j.renamed.length) msg+='\n이름이 겹쳐서 바꿈: '+j.renamed.join(', '); if(j.errors && j.errors.length) msg+='\n일부 실패: '+j.errors.join('\n'); alert(msg); selected.clear(); openDir(cur); }catch(e){ if(e.data && e.data.conflict){ if(confirm('같은 이름의 파일이 이미 있어요:\n'+(e.data.conflicts||[]).join('\n')+'\n\n덮어쓸까요?')) zipSel(true, nm); } else alert(e.message); } }
const dirMap = {};
function downloadOne(){ const p=[...selected][0]; const r = dirMap[p] ? '/api/download_folder' : '/api/download'; location.href=r+'?token='+encodeURIComponent(token)+'&path='+encodeURIComponent(p); }
async function newFolder(){ const nn=prompt('새 폴더 이름'); if(!nn) return; try{ await api('/api/mkdir',{method:'POST',body:JSON.stringify({path:cur,name:nn})}); openDir(cur);}catch(e){alert(e.message);} }
function pickUpload(){ document.getElementById('up').click(); }
async function doUpload(){
  const f = document.getElementById('up').files[0]; if(!f) return;
  try{
    const r = await fetch('/api/upload?path='+encodeURIComponent(cur)+'&name='+encodeURIComponent(f.name), {method:'POST', headers:{'X-Token':token}, body:f});
    const j = await r.json(); if(!j.ok) throw new Error(j.error||'upload failed');
    alert('업로드 완료'); openDir(cur);
  }catch(e){ alert(e.message); }
}
async function loadProjects(){
  const el = document.getElementById('projlist');
  el.innerHTML='<p class="small pad">⏳ 프로젝트 찾는 중... 드라이브를 스캔하고 있어요.</p>';
  try{
    const j = await api('/api/projects');
    el.innerHTML='';
    if(!j.projects.length){ el.innerHTML='<p class="small pad">프로젝트를 못 찾았어요. config.json의 roots/project_parents에 프로젝트 상위 폴더가 있는지 확인하세요.</p>'; return; }
    for(const p of j.projects){
      const card=document.createElement('div'); card.className='card';
      const nm=document.createElement('div'); nm.className='nm'; nm.textContent='🛠 '+p.name;
      const sub=document.createElement('div'); sub.className='sub'; sub.textContent=p.path;
      card.append(nm, sub);
      if(p.wrapperOk === false){ const w=document.createElement('div'); w.className='sub'; w.style.color='#c0392b'; w.textContent='⚠ 래퍼 '+(p.wrapper||'?')+' — AGP '+(p.agp||'?')+'는 '+(p.required||'?')+' 이상 필요 (빌드할 때 자동 수정 가능)'; card.append(w); }
      const acts=document.createElement('div');
      const mk=(label,task)=>{ const b=document.createElement('button'); b.className='act'; b.textContent=label; b.onclick=()=>startBuild(p.path, task); acts.append(b); };
      mk('▶ app 빌드', ':app:assembleDebug'); mk('▶ wear 빌드', ':wear:assembleDebug'); mk('▶ 전체 빌드', 'assembleDebug');
      mk('▶ app 릴리스', ':app:assembleRelease'); mk('▶ wear 릴리스', ':wear:assembleRelease'); mk('▶ 전체 릴리스', 'assembleRelease'); mk('▶ AAB (배포용)', 'bundleRelease');
      const ab=document.createElement('button'); ab.className='act'; ab.textContent='APK/AAB 목록'; ab.onclick=()=>loadApks(p.path); acts.append(ab);
      const cb=document.createElement('button'); cb.className='act'; cb.textContent='📁 필요파일 복사'; cb.onclick=()=>collectOutputs(p.path); acts.append(cb);
      card.append(acts); el.append(card);
    }
  }catch(e){ el.innerHTML=''; alert(e.message); }
}
async function collectOutputs(project){
  try{
    const j = await api('/api/collect',{method:'POST',body:JSON.stringify({project, mode:'list'})});
    if(!j.sets.length){ alert('복사할 빌드 산출물이 없어요. 먼저 빌드하세요.'); return; }
    const sel = prompt('어떤 세트를 복사할까요?\n' + j.sets.map((s,i)=> (i+1)+'. '+s.label+' ('+s.count+'개 파일)').join('\n'), '1');
    if(!sel) return;
    const s = j.sets[parseInt(sel,10)-1];
    if(!s){ alert('번호를 잘못 골랐어요.'); return; }
    const r = await api('/api/collect',{method:'POST',body:JSON.stringify({project, kind:s.kind})});
    alert('복사 완료: ' + r.files.length + '개\n' + r.files.map(f=>f.name).join('\n') + '\n\n위치: ' + r.dest + (r.missing && r.missing.length ? '\n\n빠진 것: ' + r.missing.join(', ') : ''));
  }catch(e){ alert(e.message); }
}
async function doAgentUpdate(){
  const inp = document.getElementById('agentfile');
  const f = inp.files[0]; inp.value = '';
  if(!f) return;
  if(!confirm('선택한 파일로 에이전트를 교체하고 재시작할까요?\n' + f.name)) return;
  const st = document.getElementById('agentupd');
  st.textContent = '업로드 중…';
  try{
    const r = await fetch('/api/agent/update', {method:'POST', headers:{'X-Token': token}, body: f});
    const j = await r.json().catch(()=>({ok:false,error:'응답 오류'}));
    if(!j.ok) throw new Error(j.error || ('HTTP ' + r.status));
    st.textContent = '재시작 중… (버전 ' + j.version + ')';
    for(let i=0;i<20;i++){
      await new Promise(res=>setTimeout(res,1500));
      try{ const p = await api('/api/ping'); if(p.agentVersion === j.version){ st.textContent = '업데이트 완료: 에이전트 ' + p.agentVersion; return; } }catch(e){}
    }
    st.textContent = '새 버전 응답이 없어요. 에이전트 상태를 확인하세요.';
  }catch(e){ st.textContent = '실패: ' + e.message; }
}
async function startBuild(project, task, force){
  try{ await api('/api/build',{method:'POST',body:JSON.stringify({project, task, force: !!force})}); curProject=project; logLines=[]; logTotal=0; showTab('log'); pollLog(); }
  catch(e){
    if(e.data && e.data.error==='wrapper_too_old'){
      if(confirm('래퍼가 '+e.data.wrapper+'인데 이 프로젝트(AGP '+e.data.agp+')는 '+e.data.required+' 이상이 필요해요.\n자동으로 고치고 빌드할까요?')){
        try{ const f = await api('/api/fix_wrapper',{method:'POST',body:JSON.stringify({project})}); alert(f.message); startBuild(project, task, true); }
        catch(e2){ alert(e2.message); }
      } else if(confirm('고치지 않고 그대로 빌드할까요? 버전 오류로 실패할 가능성이 높아요.')){
        startBuild(project, task, true);
      }
      return;
    }
    alert(e.message);
  }
}
async function stopBuild(){ try{ await api('/api/build/stop',{method:'POST',body:'{}'}); }catch(e){ alert(e.message); } }
async function pollLog(){
  try{
    const j = await api('/api/build/log?after='+logTotal);
    if(j.lines.length){ logLines = logLines.concat(j.lines); logTotal = j.total; renderLog(); }
    document.getElementById('bstatus').textContent = (j.running ? '빌드 중… ' + (j.started ? fmtElapsed(Date.now()/1000 - j.started) + ' 경과  ' : '') : (j.exitCode===null?'대기 중':'끝남 exitCode='+j.exitCode)) + '  ' + (j.project||'') + '  ' + (j.task||'');
    if(!j.running && j.exitCode===0 && curProject) loadApks(curProject, true);
  }catch(e){}
  if(lastTab==='log') setTimeout(pollLog, 1200);
}
function renderLog(){
  const err = document.getElementById('erronly').checked;
  let lines = logLines;
  if(err) lines = lines.filter(l=>/error|FAILED|Exception|e: file/i.test(l));
  const pre = document.getElementById('log'); pre.textContent = lines.join('\n');
  pre.scrollTop = pre.scrollHeight;
}
async function watchInstall(apk){
  try{
    let target = '';
    const dv = await api('/api/watch/devices');
    if(!dv.adb){ alert('PC에서 adb를 못 찾았어요. Android SDK platform-tools가 설치돼 있어야 해요'); return; }
    const dev = dv.devices.find(x=>x.state==='device');
    if(dev) target = dev.serial;
    if(!target){
      const host = prompt('워치 IP 주소 (워치 무선 디버깅 화면에 표시)', localStorage.getItem('rb_watch_host') || '');
      if(!host) return;
      const port = prompt('연결 포트 (무선 디버깅 화면 IP:포트에서 포트 부분)', localStorage.getItem('rb_watch_port') || '');
      if(!port) return;
      let c = await api('/api/watch/connect', {method:'POST', body: JSON.stringify({host: host.trim(), port: parseInt(port)})});
      if(!c.success){
        if(!confirm('연결이 안 됐어요. 페어링부터 할까요?\n' + c.output)) return;
        const pp = prompt('페어링 포트 (워치 페어링 화면의 포트)');
        if(!pp) return;
        const code = prompt('페어링 코드 6자리');
        if(!code) return;
        const pr = await api('/api/watch/pair', {method:'POST', body: JSON.stringify({host: host.trim(), port: parseInt(pp), code: code.trim()})});
        if(!pr.success){ alert('페어링 실패\n' + pr.output); return; }
        c = await api('/api/watch/connect', {method:'POST', body: JSON.stringify({host: host.trim(), port: parseInt(port)})});
        if(!c.success){ alert('연결 실패\n' + c.output); return; }
      }
      localStorage.setItem('rb_watch_host', host.trim());
      localStorage.setItem('rb_watch_port', port);
      target = host.trim() + ':' + port;
    }
    const r = await api('/api/watch/install', {method:'POST', body: JSON.stringify({serial: target, apk})});
    alert(r.success ? '⌚ 워치 설치 완료!' : '설치 실패\n' + r.output);
  }catch(e){ alert(e.message); }
}
async function loadApks(project, quiet){
  try{
    const j = await api('/api/apks?project='+encodeURIComponent(project));
    const el = document.getElementById('apklist');
    if(lastTab==='log'){ showTab('proj'); }
    el.innerHTML = '<p class="small pad">APK (최근순)</p>';
    if(!j.apks.length){ el.innerHTML += '<p class="small pad">아직 APK/AAB가 없어요</p>'; return; }
    for(const a of j.apks){
      const row=document.createElement('div'); row.className='row';
      const ic=document.createElement('div'); ic.className='ic'; ic.textContent='📦';
      const mid=document.createElement('div'); mid.className='mid';
      const nm=document.createElement('div'); nm.className='nm'; nm.textContent=a.name;
      const sub=document.createElement('div'); sub.className='sub'; sub.textContent=fmt(a.size);
      mid.append(nm, sub);
      const b=document.createElement('button'); b.className='act dark'; b.textContent='받기';
      b.onclick=()=>{ location.href='/api/download?token='+encodeURIComponent(token)+'&path='+encodeURIComponent(a.path); };
      const wb=document.createElement('button'); wb.className='act'; wb.textContent='⌚ 워치 설치';
      wb.onclick=()=>watchInstall(a.path);
      row.append(ic, mid, wb, b); el.append(row);
    }
  }catch(e){ if(!quiet) alert(e.message); }
}
let watchWasRunning = false;
async function watchBuild(){
  if(!token) return;
  try{
    const s = await api('/api/build/status');
    const tab = document.getElementById('tLog');
    if(s.running){
      watchWasRunning = true;
      tab.textContent = '빌드 로그 🔨';
      document.title = '🔨 빌드 중…';
    } else {
      tab.textContent = '빌드 로그';
      document.title = 'RemoteBuilder';
      if(watchWasRunning && s.exitCode !== null && s.exitCode !== undefined){
        watchWasRunning = false;
        if(navigator.vibrate) navigator.vibrate(200);
        const bar = document.getElementById('donebar');
        bar.innerHTML = '';
        const msg = document.createElement('span');
        msg.textContent = s.exitCode === 0 ? '✔ 빌드 완료! ' : '✖ 빌드 실패 (exitCode=' + s.exitCode + ') ';
        const b1 = document.createElement('button'); b1.className = 'act dark';
        b1.textContent = s.exitCode === 0 ? 'APK 목록 보기' : '로그 보기';
        b1.onclick = ()=>{ bar.style.display = 'none'; if(s.exitCode === 0){ showTab('proj'); if(curProject) loadApks(curProject, true); } else showTab('log'); };
        const b2 = document.createElement('button'); b2.className = 'act'; b2.textContent = '닫기';
        b2.onclick = ()=>{ bar.style.display = 'none'; };
        bar.append(msg, b1, b2);
        bar.style.display = 'flex';
      }
    }
  }catch(e){}
}
setInterval(watchBuild, 3000);
init();
</script></body></html>
"""


def local_addresses():
    addrs = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            ip = info[4][0]
            if ip not in addrs and not ip.startswith("127."):
                addrs.append(ip)
    except Exception:
        pass
    return addrs


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("=" * 56)
    print(" RemoteBuilder PC Agent")
    print("=" * 56)
    print(" Token (enter this on the phone):  " + TOKEN)
    print(" Allowed folders (roots):")
    for r in ROOTS:
        print("   - " + r)
    print("")
    print(" Open on the phone browser / app:")
    for ip in local_addresses():
        kind = "Tailscale (outside OK)" if ip.startswith("100.") else "Home Wi-Fi"
        print("   http://%s:%d/   <- %s" % (ip, PORT, kind))
    print("   http://127.0.0.1:%d/   <- on this PC" % PORT)
    print("")
    print(" Outside the home: install Tailscale on PC and phone,")
    print(" sign in with the same account, and use the 100.x address.")
    print(" Do NOT port-forward this port on your router.")
    print(" Stop: Ctrl+C")
    print("=" * 56)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
