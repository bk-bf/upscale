#!/usr/bin/env python3
"""upscale-ui — one page to drive the upscale pipeline.

Runs on the machine that HOLDS THE LIBRARIES (ubuntuserver). It never upscales
anything: it reads the libraries locally, and drives GPU hosts over ssh.

Two rules shape everything here:

  * Truth is derived, never stored. The pipeline itself keeps no work list -
    it asks "which source has no matching .mkv?" every cycle - and this server
    keeps no job database for the same reason. What is outstanding comes from
    `upscale --list`; what a host is doing comes from that host. A restart of
    this service therefore cannot disagree with reality.

  * Nothing is fabricated when a host is unreachable. An ssh failure is
    reported as an error on that host, not as "idle" - an idle-looking panel
    for a box that is actually grinding is worse than an error.

Stdlib only, so there is nothing to install and nothing to keep up to date.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
DIST = HERE / "web" / "dist"
CONFIG_PATH = Path(os.environ.get("UPSCALE_UI_CONFIG", HERE / "config.json"))

VIDEO_EXT = {".mkv", ".avi", ".mp4", ".m4v", ".ts"}
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


def load_config() -> dict:
    """Read config.json on every use.

    Deliberately not cached: editing the file and reloading the page should be
    enough to add a host, without restarting a service that may be driving a
    24-hour run.
    """
    try:
        return json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        return {"_error": f"{CONFIG_PATH.name}: {e}"}


def run(cmd: list[str], timeout: int = 30, env: dict | None = None) -> tuple[int, str, str]:
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=e)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def ssh_to(host_ssh: str, remote_cmd: str, timeout: int = 30) -> tuple[int, str, str]:
    """`ssh` field may carry options ('-p 48726 root@1.2.3.4'), so split it."""
    return run(SSH + shlex.split(host_ssh) + [remote_cmd], timeout=timeout)


# --------------------------------------------------------------- libraries ---
def libraries(cfg: dict) -> list[dict]:
    root = Path(cfg.get("media_root", "/mnt/media/tv"))
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        n = sum(1 for p in d.rglob("*") if p.suffix.lower() in VIDEO_EXT and ".upscale-originals" not in p.parts)
        arch = d / ".upscale-originals"
        done = sum(1 for p in arch.rglob("*") if p.suffix.lower() in VIDEO_EXT) if arch.is_dir() else 0
        if n or done:
            out.append({"name": d.name, "path": str(d), "files": n, "archived": done,
                        "src_ext": src_ext_for(cfg, d.name)})
    return out


def src_ext_for(cfg: dict, lib_name: str) -> str:
    m = cfg.get("src_ext", {}) or {}
    return m.get(lib_name) or m.get("default") or "avi"


# ------------------------------------------------------------------- queue ---
# The ONLY thing stored on disk: which episodes the user has held back. That is
# intent, and nothing else can derive it. Everything else on this page - what is
# outstanding, what is done, what is running - is still asked for fresh, so the
# stored file can never disagree with the library.
STATE_FILE = HERE / "queue-state.json"
_state_lock = threading.Lock()


def _state() -> dict:
    """What the user has decided. Three things, none of them derivable:

      imports  libraries pulled into the queue, in the order they were added
      held     episodes to skip for now (pause)
      removed  episodes taken out of the queue entirely (delete)

    Episodes themselves are NOT stored. Sonarr renames delivered files, so a
    stored episode list would rot; the numbers above survive a rename because
    they are episode identities, not filenames.
    """
    try:
        s = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("imports", [])
    s.setdefault("held", {})
    s.setdefault("removed", {})
    s.setdefault("assigned", {})     # file path -> host id
    s.setdefault("active", {})       # host id -> scratch, while its queue should run
    return s


def _save_state(s: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE_FILE)          # atomic: a torn state file would lose holds


def _set_for(key: str, lib: str) -> set[int]:
    return {int(n) for n in (_state().get(key, {}).get(lib) or [])}


def held_for(_bucket: str = "*") -> set[str]:
    """Held FILE PATHS. Keyed by path, not episode number: the queue holds
    files now, and two shows both have an episode 3."""
    return set(_state().get("held", {}).get("*") or [])


def removed_for(_bucket: str = "*") -> set[str]:
    return set(_state().get("removed", {}).get("*") or [])


def mutate_set(key: str, paths: list[str], add: bool) -> set[str]:
    with _state_lock:
        s = _state()
        cur = set(s.setdefault(key, {}).get("*") or [])
        cur = (cur | set(paths)) if add else (cur - set(paths))
        s[key]["*"] = sorted(cur)
        _save_state(s)
        return cur


DEVDIR = Path(os.environ.get("UPSCALE_DEVDIR", Path.home() / ".upscale" / "devices"))
UPSCALE_BIN = os.environ.get("UPSCALE_BIN", str(Path.home() / ".local" / "bin" / "upscale"))


def all_hosts(cfg: dict) -> dict:
    """Every device, read from the ONE file per device that defines it.

    This used to merge config.json with a second list of machines onboarded
    through the UI, and neither knew what the CLI was actually running. A
    machine's parity, direction, library and worker path could be stated in
    three places at once and disagree - which is how a finished episode came to
    be displayed as running on a machine that never owned it.

    `upscale device <name> ...` writes these files and is the only writer. This
    reads them and is not one. Nothing here invents an answer the CLI would
    disagree with, because there is only one answer.
    """
    out: dict = {}
    if not DEVDIR.is_dir():
        return out
    for f in sorted(DEVDIR.glob("*.conf")):
        d: dict = {}
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            try:                       # values are written with printf %q
                v = " ".join(shlex.split(v))
            except ValueError:
                v = v.strip("'\"")
            d[k.strip().lower()] = v
        name = d.get("name") or f.stem
        mode = d.get("mode") or "box"
        out[name] = {"ssh": d.get("ssh", ""), "label": name,
                     "episodes": d.get("range", "any"), "order": d.get("order", "forward"),
                     "mode": mode, "push": mode == "box",
                     "worker": d.get("worker") or "upscale-worker",
                     "rwork": d.get("rwork") or "/root/work",
                     "src": d.get("src", ""), "dst": d.get("dst", ""),
                     "ext": d.get("ext", "mkv")}
    return out


def upscale_cmd(*args: str) -> dict:
    """Run the CLI. The UI does not reimplement start/stop, it calls them.

    Every control path in this file used to be a second implementation of
    something the CLI already did - selecting, claiming, killing - and each one
    drifted from the others. The button now does exactly what the command does,
    because it IS the command.
    """
    rc, out, err = run([UPSCALE_BIN, *args], timeout=120)
    ok = rc == 0
    return {"ok": ok, "note": (out or "").strip()[-400:],
            **({} if ok else {"error": ((err or out) or f"exit {rc}").strip()[-400:]})}


def probe_host(ssh_target: str) -> dict:
    """Look before saving. An entry that cannot be reached is worse than no
    entry: it shows up as a broken panel forever and nobody remembers why."""
    script = (
        "echo HOST=$(hostname); "
        "echo WORKER=$( (command -v upscale-worker || ls ~/.local/libexec/upscale-worker) 2>/dev/null | head -1); "
        "echo UPSCALE=$( (command -v upscale || ls ~/.local/bin/upscale) 2>/dev/null | head -1); "
        "echo GPU=$(lspci 2>/dev/null | grep -iE 'vga|3d controller' | head -1 | cut -d: -f3- | sed 's/^ //'); "
        "echo CPUS=$(nproc); "
        "for d in $HOME/upscale-scratch /mnt/scratch/upscale-ep /mnt/scratch /tmp; do "
        "  [ -d \"$d\" ] && echo SCRATCH=$d:$(df -Pk \"$d\" | awk 'NR==2{print int($4/1048576)}'); done"
    )
    rc, out, err = ssh_to(ssh_target, script, timeout=25)
    if rc != 0:
        return {"ok": False, "error": (err or f"ssh exited {rc}").strip()[:400]}
    info, scratch = {}, {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k == "SCRATCH" and ":" in v:
            d, _, free = v.rpartition(":")
            scratch[Path(d).name if d != "/tmp" else "tmp"] = {"path": d, "free_gb": int(free or 0)}
        elif k:
            info[k.lower()] = v.strip()
    return {"ok": True, **info, "scratch": scratch,
            "ready": bool(info.get("worker")),
            "note": "" if info.get("worker") else
                    "upscale-worker not found on that machine - install it there first "
                    "(./install.sh in the upscale repo), or this host cannot run anything."}


def save_host(host_id: str, entry: dict) -> dict:
    with _state_lock:
        st = _state()
        st.setdefault("hosts", {})[host_id] = entry
        _save_state(st)
        return st["hosts"]


def forget_host(host_id: str) -> dict:
    with _state_lock:
        st = _state()
        st.setdefault("hosts", {}).pop(host_id, None)
        _save_state(st)
        return st["hosts"]


def assignments() -> dict:
    return dict(_state().get("assigned") or {})


def assign(paths: list[str], host: str) -> dict:
    """Queue episodes INTO a machine.

    An assignment is a claim, which is what makes two machines safe on one
    queue: a driver only ever runs what is assigned to it, and claims an
    unassigned episode before starting it, so two drivers cannot take the same
    file.
    """
    with _state_lock:
        st = _state()
        a = st.setdefault("assigned", {})
        for p in paths:
            if host:
                a[p] = host
            else:
                a.pop(p, None)
        _save_state(st)
        return dict(a)


def imports() -> list[str]:
    return list(_state().get("imports") or [])


def add_imports(paths: list[str]) -> list[str]:
    with _state_lock:
        s = _state()
        for p in paths:
            if p not in s["imports"]:
                s["imports"].append(p)
        _save_state(s)
        return list(s["imports"])


def drop_imports(paths: list[str]) -> list[str]:
    """Remove entries and forget any hold or deletion attached to them, so a
    re-import does not silently reinstate a decision made who knows when."""
    with _state_lock:
        s = _state()
        keep = set(paths)
        s["imports"] = [p for p in s["imports"] if p not in keep]
        for k in ("held", "removed"):
            s[k]["*"] = sorted(set(s.get(k, {}).get("*") or []) - keep)
        _save_state(s)
        return list(s["imports"])


def count_videos(d: Path, budget: int = 4000) -> int:
    """Video files under d, walking at most `budget` entries.

    Bounded on purpose: this runs for every row of an autocomplete, and an
    unbounded rglob over something like /mnt/media would make each keystroke
    walk the whole library.
    """
    n = seen = 0
    stack = [d]
    while stack and seen < budget:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    seen += 1
                    if seen >= budget:
                        break
                    if e.is_dir(follow_symlinks=False):
                        if e.name.startswith(".") and e.name != ".upscale-originals":
                            continue
                        stack.append(Path(e.path))
                    elif os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                        n += 1
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            continue
    return n


def browse_roots(cfg: dict) -> list[str]:
    r = cfg.get("browse_roots")
    if r:
        return [str(Path(p)) for p in r]
    return [str(Path(cfg.get("media_root", "/mnt/media/tv")).parent)]


def under_roots(cfg: dict, p: Path) -> bool:
    return any(str(p) == r or str(p).startswith(r.rstrip("/") + "/") for r in browse_roots(cfg))


def browse(cfg: dict, q: str) -> dict:
    """Directory completion for the import box — ANY directory, not one root.

    Two modes, chosen by whether the query looks like a path:
      "/mnt/media/an"  -> complete the last segment inside /mnt/media
      "gin"            -> match directory names one level under each root
    A directory with no video files is still listed so it can be walked into;
    it just cannot be imported.
    """
    q = (q or "").strip()
    already = set(imports())
    roots = browse_roots(cfg)
    cands: list[Path] = []
    base_shown = ""

    if q.startswith("/"):
        if q.endswith("/"):
            base, frag = Path(q), ""
        else:
            base, frag = Path(q).parent, Path(q).name.lower()
        base_shown = str(base)
        try:
            cands = sorted((d for d in base.iterdir()
                            if d.is_dir() and not d.name.startswith(".")
                            and d.name.lower().startswith(frag)),
                           key=lambda d: d.name.lower())
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            cands = []
    else:
        low = q.lower()
        for r in roots:
            try:
                cands += [d for d in Path(r).iterdir()
                          if d.is_dir() and not d.name.startswith(".")
                          and (not low or low in d.name.lower())]
            except (PermissionError, FileNotFoundError):
                continue
        cands.sort(key=lambda d: d.name.lower())

    out = []
    for d in cands[:60]:
        n = count_videos(d)
        out.append({"kind": "dir", "name": d.name, "path": str(d), "files": n,
                    "importable": False, "imported": False})

    # Video files in the directory being browsed. These are what actually get
    # imported - a queue entry is one episode, not a folder.
    vids = []
    if q.startswith("/"):
        d = Path(q) if q.endswith("/") else Path(q).parent
        frag = "" if q.endswith("/") else Path(q).name.lower()
        try:
            for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                if (f.is_file() and f.suffix.lower() in VIDEO_EXT
                        and not f.name.startswith(".")
                        and f.name.lower().startswith(frag)):
                    vids.append({"kind": "file", "name": f.name, "path": str(f),
                                 "size": f.stat().st_size,
                                 "importable": under_roots(cfg, f),
                                 "imported": str(f) in already})
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            pass
    return {"results": out + vids[:400], "base": base_shown, "roots": roots}


# A queue entry is a FILE, so the library root has to be inferred from it: the
# worker needs LIB to work out where the output goes and where the original is
# archived. "Season 1"/"Specials" are containers, not the show.
SEASONISH = __import__("re").compile(r"(?i)^(season\b|specials$|s\d+$)")


def library_root(f: Path) -> Path:
    d = f.parent
    return d.parent if SEASONISH.match(d.name) else d


EP_RE = __import__("re").compile(r"[Ss](\d+)[Ee](\d+)")


def ep_num(name: str) -> int | None:
    m = EP_RE.search(name)
    return int(m.group(2)) if m else None


def absolute_numbers(paths: list[str]) -> dict:
    """Continuous episode numbers across seasons, per library.

    `n` was the episode number WITHIN its season, so every season restarted at
    1: seven different rows all displayed as "E9", and sorting by the column
    interleaved all seven seasons. Harmless while one season was imported, a
    real mess at 315 rows.

    A season's offset is the sum of the HIGHEST episode number in each earlier
    season of the same library - taken from episode numbers rather than file
    counts, so a season with a missing file does not shift every number after
    it. Libraries are kept apart so series A and series B cannot collide.
    """
    per: dict = {}
    maxep: dict = {}
    for path in paths:
        pp = Path(path)
        m = EP_RE.search(pp.name)
        if not m:
            continue
        key = (str(library_root(pp)), int(m.group(1)))
        ep = int(m.group(2))
        per[path] = (key, ep)
        if ep > maxep.get(key, 0):
            maxep[key] = ep
    offset = {k: sum(v for k2, v in maxep.items() if k2[0] == k[0] and k2[1] < k[1])
              for k in maxep}
    return {path: offset[key] + ep for path, (key, ep) in per.items()}


def selects(h: dict) -> tuple[str, str]:
    """A host's own selection rule: (episodes, order), same words the CLI uses."""
    return ((h.get("episodes") or "any").lower(), (h.get("order") or "forward").lower())


def device_map(cfg: dict, ns: list[int]) -> dict:
    """Which machine owns each episode number, DERIVED from host config.

    The device column used to be a stored map that had to be populated by hand,
    and `_next_path` refused anything assigned elsewhere - so a stale entry did
    not merely mislabel a row, it stopped the episode being run at all. The rule
    the machines actually follow already lives in their config: a parity and a
    direction. Deriving the column from that means it is right the moment a
    machine is configured, and there is nothing to assign retroactively.

    Where several machines match a parity, forward ones take the front of the
    outstanding work and reverse ones the back; the boundary is the midpoint of
    what is still outstanding, recomputed on every refresh rather than stored.
    """
    hosts = all_hosts(cfg)
    if not hosts or not ns:
        return {}
    lo, hi = min(ns), max(ns)
    mid = (lo + hi) / 2.0
    out = {}
    for n in ns:
        cand = []
        for hid, h in hosts.items():
            eps, order = selects(h)
            if eps == "even" and n % 2 != 0:
                continue
            if eps == "odd" and n % 2 == 0:
                continue
            cand.append((hid, order))
        if not cand:
            continue
        if len(cand) > 1:
            want = "reverse" if n > mid else "forward"
            narrowed = [c for c in cand if c[1] == want]
            # A parity-specific rule beats a catch-all: "even" names this episode,
            # "any" merely fails to exclude it.
            if not narrowed:
                narrowed = [c for c in cand
                            if selects(hosts[c[0]])[0] in ("odd", "even")] or cand
            cand = narrowed
        out[n] = cand[0][0]
    return out


def queue_rows(cfg: dict, host_states: list[dict]) -> dict:
    """One row per imported FILE.

    Status is derived, not stored:
      running  the file's name is what a host says it is working on
      done     the source is gone from its path and sits in the archive - which
               is exactly what this pipeline means by finished
      held     the user paused it
      queued   everything else

    A missing file that is NOT in the archive is reported as `missing` rather
    than quietly dropped: it usually means it was renamed or moved, and hiding
    that would make the queue silently shorter than the user's intent.
    """
    # WHICH EPISODE IS RUNNING IS THE SEQUENCER'S ANSWER, NOT THE WORKER'S.
    #
    # The worker names the episode from its job file, and that file belongs to
    # the PREVIOUS episode until the new one finishes counting frames - minutes,
    # on a long episode. For all of that time the row the user just started read
    # `queued` while the card was demonstrably working on it, and the episode
    # before it read `running`. That is what "I started it three times and it
    # just stays queued" was: the queue was running it every time.
    #
    # The driver launched the thing, so it knows. Where it has an answer, it
    # wins, and the host's live phase is attributed to THAT path.
    driving: dict = {}
    if host_states:
        by_id = {x.get("id"): x for x in host_states}
        for hid, d in list(_drivers.items()):
            if d.is_alive() and d.current and not d.stop_after_current:
                driving[d.current] = by_id.get(hid) or {"id": hid}
    claimed = {x.get("id") for x in driving.values()}

    running = {}
    for h in host_states:
        if h.get("id") in claimed:
            continue                      # already spoken for, by name not guess
        # The fallback name is scraped off a remote command line, so it arrives
        # wrapped in the shell quoting the command was sent with - "...mkv'"
        # never matched any file and the row stayed queued.
        epname = (h.get("episode") or "").strip().strip("'\"")
        if epname and h.get("state") in ("running", "working", "paused", "stopping"):
            running[epname] = h

    held, gone = held_for("*"), removed_for("*")
    assigned = assignments()
    host_labels = {h.get("id", ""): h.get("label", "") for h in host_states}
    rows = []
    _paths = imports()
    absn = absolute_numbers(_paths)
    owner = device_map(cfg, sorted(set(absn.values())))
    for path in _paths:
        p = Path(path)
        n = absn.get(path) or ep_num(p.name)
        if path in gone:
            continue
        # Match on the stem as well as the filename. A PUSH host reports the
        # episode STEM - the server pushed the source in under a fixed name, so
        # what identifies it is the title without its extension - while this
        # lookup used the filename WITH `.mkv`. Nothing ever matched, so the row
        # read `queued` and carried no device while the box was demonstrably
        # upscaling it. p.stem is used rather than splitting the reported name,
        # because a title containing a full stop ("Mr. X") would lose its tail.
        h = driving.get(path) or running.get(p.name) or running.get(p.stem)
        # ASSIGNMENT AND CLAIM ARE ONE THING, not two. A host reports the episode
        # from its job file, and that file still names the PREVIOUS episode until
        # the next one finishes counting frames - so a machine that was killed
        # mid-episode last night goes on claiming it for ever. E09 was finished
        # and archived, yet showed as DELIVERING on the desktop, which had since
        # moved to E28 and never owned E09 in the first place.
        #
        # So a claim only counts from the machine the episode BELONGS to. Where
        # an episode is assigned, that assignment decides; an unassigned episode
        # still trusts whoever claims it, which is what lets a queue adopt work
        # nobody has spoken for.
        _own = assigned.get(path) or owner.get(n or -1, "")
        if h and _own and h.get("id") != _own:
            h = None
        lib = library_root(p)
        arch = lib / ".upscale-originals"
        archived = arch.is_dir() and any(x.name == p.name for x in arch.rglob("*"))
        # A background delivery is a state of its own now that phases overlap:
        # the GPU has moved to the next episode while this one still uploads.
        # Detected here rather than asked of the host, because the .part is
        # arriving on THIS machine - and if it is missed, the episode reads as
        # queued and the queue starts it a second time.
        # A .part is only a delivery IN PROGRESS while it is being written.
        # rsync leaves one behind after a failed or killed transfer as a resume
        # point, and treating that as "delivering" for ever made the episode
        # invisible to the queue: not outstanding, so never picked up, while
        # nothing was actually uploading it.
        part = next((x for x in p.parent.glob(f".{p.stem}*.part*")), None)
        if part and (time.time() - part.stat().st_mtime) > 120:
            part = None
        if h:
            status = "paused" if h.get("state") == "paused" else "running"
        elif part and not archived:
            status = "delivering"
        elif archived:
            # THE ARCHIVE IS THE DEFINITION OF DONE, not the path disappearing.
            # With .mkv sources the delivered file takes the source's own path,
            # so "the file is gone" is never true for them and every finished
            # episode read as still queued.
            status = "done"
        elif not p.exists():
            status = "missing"
        elif path in held:
            status = "held"
        else:
            status = "queued"
        assigned_to = assigned.get(path, "")
        row = {"n": n, "name": p.name, "path": path, "status": status,
               "library": str(lib), "library_name": lib.name,
               "size": p.stat().st_size if p.exists() else 0,
               "assigned": assigned_to,
               # The device column answers "where will this run?", not only
               # "where is it running?" - an assigned episode has an answer long
               # before a GPU touches it.
               "device": ""}   # filled in below, from the derived rule
        if status == "delivering" and not h:
            # A background delivery, measured entirely on this side: the .part
            # arriving here, against the size recorded when it was launched.
            done = part.stat().st_size if part else 0
            total = _deliveries.get(path, 0)
            eta, rate = phase_eta("deliver:" + path, "delivering", done, total)
            row.update({"phase": "delivering",
                        "phase_percent": min(100, int(done * 100 / total)) if total else -1,
                        "phase_done": done, "phase_total": total, "phase_unit": "bytes",
                        "phase_eta_s": eta, "phase_rate": rate})
        if h:
            # The two transfer phases can only be measured HERE: the other end
            # of each is a file on this machine. The worker reports how many
            # bytes it has; the server knows what the total should be.
            pd, pt = h.get("phase_done", 0), h.get("phase_total", 0)
            ph = h.get("phase", "")
            if ph == "delivering":
                # The total is the finished file's size, which only the worker
                # knows; the bytes delivered so far are in the .part, which only
                # this machine can see. Neither side can draw this bar alone.
                if part:
                    pd = part.stat().st_size
                pt = h.get("out_bytes") or pt
            elif ph == "fetching":
                pd, pt = h.get("fetch_bytes", 0), (p.stat().st_size if p.exists() else 0)
            pp = h.get("phase_percent", -1)
            peta, prate = h.get("phase_eta_s", 0), 0.0
            if pt and pd:
                pp = min(100, int(pd * 100 / pt))
                # Derived here for the phases the worker cannot time itself.
                e, r = phase_eta(h.get("id", ""), ph, pd, pt)
                if e:
                    peta, prate = e, r
            row.update({"percent": h.get("percent", 0), "fps": h.get("fps", 0),
                        "eta_s": h.get("eta_s", 0), "phase": ph,
                        "phase_percent": pp, "phase_done": pd, "phase_total": pt,
                        "phase_unit": h.get("phase_unit", ""),
                        "phase_eta_s": peta, "phase_rate": prate,
                        "phase_elapsed_s": h.get("phase_elapsed_s", 0),
                        "elapsed_s": h.get("elapsed_s", 0),
                        "frames_done": h.get("frames_done", 0),
                        "frames_total": h.get("frames_total", 0),
                        "host": h.get("id", "")})
        rows.append(row)
    rows.sort(key=lambda r: (r["library_name"].lower(), r["n"] is None,
                             r["n"] if r["n"] is not None else 0, r["name"]))
    # Derive the device column from what each machine is configured to take.
    for r in rows:
        hid = assigned.get(r["path"]) or owner.get(r.get("n") or -1, "")
        r["assigned"] = assigned.get(r["path"], "")
        r["owner"] = hid
        r["device"] = host_labels.get(hid, "") or hid or ""
    return {"rows": rows,
            "counts": {st: sum(1 for r in rows if r["status"] == st)
                       for st in ("done", "running", "paused", "held", "queued", "missing")}}


def kill_episode(cfg: dict, host: str) -> None:
    """Stop the EPISODE, leaving any queue alone.

    Used when the running episode is held: the machine must move on to the next
    one, not stall. Finished chunks stay in scratch, so releasing the hold later
    resumes the episode rather than restarting it - which is what makes this a
    pause and not a discard.
    """
    h = all_hosts(cfg).get(host)
    if not h:
        return
    # "[r]sync .*upscale" was close enough to a bare rsync pattern to be a
    # hazard: these machines also run the user's own file syncs, and one of
    # those under a path containing "upscale" would have been killed too.
    # Match this host's declared scratch paths instead, like kill_transfers.
    pats = ["[u]pscale-worker", "[r]ealesrgan-ncnn-vulkan"]
    for sp in (h.get("scratch") or {}).values():
        if sp:
            pats.append("[r]sync.*" + str(sp).rstrip("/"))
    ssh_to(h.get("ssh", host),
           " ; ".join("pkill -f " + shlex.quote(x) for x in pats) + " ; true",
           timeout=20)


def kill_gpu(cfg: dict, host: str) -> None:
    """Kill the upscale work on a host, leaving transfers alone.

    Deliberately not rsync: killing deliveries once threw away 443 MB of a
    FINISHED episode's upload because a different episode was being stopped.
    That bandwidth is already spent and separately valuable.
    """
    h = all_hosts(cfg).get(host)
    if not h:
        return
    ssh_to(h.get("ssh", host),
           "pkill -f '[u]pscale-worker process' ; pkill -f '[r]ealesrgan-ncnn-vulkan' ; true",
           timeout=20)


def kill_transfers(cfg: dict, host: str) -> None:
    """Kill fetches and deliveries on a host.

    Safe: both rsyncs run with --partial, so a killed transfer leaves a resume
    point behind. It costs the in-flight buffer, not the bytes already sent.

    Matched on this host's own scratch paths, never a bare "rsync" - the same
    machines run the user's unrelated syncs, and killing those would be a far
    worse surprise than a slow Stop.
    """
    h = all_hosts(cfg).get(host)
    if not h:
        return
    pats = ["[u]pscale-worker deliver", "[u]pscale-worker fetch"]
    for sp in (h.get("scratch") or {}).values():
        if sp:
            pats.append("[r]sync.*" + str(sp).rstrip("/"))
    cmd = " ; ".join("pkill -f " + shlex.quote(x) for x in pats) + " ; true"
    ssh_to(h.get("ssh", host), cmd, timeout=20)


def abort_host(cfg: dict, host: str) -> dict:
    """Stop NOW, not after the episode.

    Order matters: kill the queue first, or it starts the next episode the
    moment the worker dies. Then the worker, then the GPU processes it spawned,
    which do not die with their parent.

    The in-flight episode is discarded, not resumed - but nothing is lost that
    was already earned: finished chunks stay in scratch and a later run skips
    them. Delivery is atomic (upload to a hidden .part, rename only after the
    size matches), so an abort mid-upload cannot leave a half-file in the
    library.
    """
    h = all_hosts(cfg).get(host)
    if not h:
        return {"ok": False, "error": f"unknown host {host!r}"}
    remote = ("pkill -f '[u]pscale (ep|run|once)' ; "
              "pkill -f '[u]pscale-worker' ; "
              "pkill -f '[r]ealesrgan-ncnn-vulkan' ; "
              "pkill -f '[r]sync .*upscale' ; "
              "rm -f ~/.upscale-ep/pause ~/.upscale-ep/stop ~/.upscale-queue/pause ~/.upscale-queue/stop ; "
              "echo aborted")
    rc, out, err = ssh_to(h.get("ssh", host), remote, timeout=25)
    # pkill exits 1 when it matched nothing, which is a normal abort of an idle
    # host, not a failure.
    if rc not in (0, 1) and not out.strip():
        return {"ok": False, "error": (err or f"ssh exited {rc}").strip()[:300]}
    return {"ok": True, "action": "abort", "host": host}


def outstanding(cfg: dict, lib_path: str) -> dict:
    """What the pipeline itself says is left. One source of truth, not two."""
    up = cfg.get("upscale_bin") or "upscale"
    name = Path(lib_path).name
    env = {"SRC_EXT": src_ext_for(cfg, name), "LIB": lib_path,
           "ARCHIVE": f"{lib_path}/.upscale-originals", "REMOTE": "local", "EPISODES": "any"}
    rc, out, err = run([up, "--list"], timeout=120, env=env)
    if rc != 0 and not out.strip():
        return {"error": (err or "upscale --list failed").strip()[:400], "episodes": []}
    eps = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        # `--list` numbers its rows: "  12\t/path/to/file"
        parts = line.split("\t", 1)
        p = parts[1] if len(parts) == 2 else line.split(None, 1)[-1]
        eps.append({"path": p, "name": Path(p).name})
    return {"episodes": eps, "count": len(eps)}


# ------------------------------------------------------------------- hosts ---
def host_status(name: str, h: dict) -> dict:
    """Live state of one GPU host. An unreachable host says so.

    A PUSH host (a rented box with no route home) runs the same worker and
    reports the same JSON, so progress, fps and ETA need nothing special. The
    one thing it cannot know is which episode it is working on: the server
    pushed the source in under a fixed name, so the worker honestly reports
    "src.avi". The real title is in <rwork>/episode, written by whatever pushed
    it, and is read here in the SAME ssh round trip - a second one per poll,
    per host, would be paid on every refresh for one string.
    """
    worker = h.get("worker") or "upscale-worker"
    cmd = f"{shlex.quote(worker)} status --json"
    if h.get("push"):
        rwork = h.get("rwork") or "/root/work"
        cmd += f"; echo '---EPISODE---'; cat {shlex.quote(rwork)}/episode 2>/dev/null || true"
    rc, out, err = ssh_to(h.get("ssh", name), cmd, timeout=15)
    episode_override = ""
    if "---EPISODE---" in out:
        out, _, episode_override = out.partition("---EPISODE---")
        episode_override = episode_override.strip()
    # `id` is the CONFIG key and is what actions are addressed to; the worker
    # also reports a `host`, which is the machine's own hostname. Merging the
    # worker's payload over a dict keyed "host" silently replaced the former
    # with the latter, and every control button then addressed a host that is
    # not in the config.
    base = {"id": name, "label": h.get("label", name)}
    if rc != 0:
        return {**base, "reachable": False, "error": (err or f"ssh exited {rc}").strip()[:300]}
    try:
        data = json.loads(out.strip() or "{}")
    except json.JSONDecodeError:
        return {**base, "reachable": True, "error": "worker did not return JSON", "raw": out[:300]}
    if episode_override:
        data["episode"] = episode_override
    return {**base, "reachable": True, "push": bool(h.get("push")), **data}


def host_running(h: dict, name: str) -> dict:
    """Is a queue actually driving this host, and on what?

    Separate from the worker's own state: the worker reports the EPISODE, this
    reports whether anything will pick up the next one.
    """
    rc, out, _ = ssh_to(h.get("ssh", name),
                        "ps -eo args= | grep -E '[u]pscale (ep|run|once)' | head -3", timeout=15)
    lines = [l.strip() for l in out.splitlines() if l.strip()] if rc == 0 else []
    return {"queue_running": bool(lines), "queue_cmd": lines[0] if lines else ""}


# ----------------------------------------------------------------- actions ---
# ------------------------------------------------------------------ driver ---
# One sequencer per host, so the QUEUE is a queue rather than a fixed list fired
# at a machine and forgotten.
#
# It exists because of what pause has to mean: holding the RUNNING episode has
# to move the machine on to the next one, not stall it. A remote `for` loop
# cannot do that - by the time you want to skip, the loop is already inside the
# episode. So the server starts one episode at a time, watches it, and decides
# what happens next.
#
# The episode itself is still launched detached on the host. If this service
# restarts, the episode keeps going and nothing is lost; only the sequencing
# stops, and pressing Start picks it up again. That is deliberate - a web
# service restarting must never abandon a two-hour render, and must never
# silently start new work either.
# Rate history per (host, phase), for the phases whose progress only this
# machine can see. The worker cannot time an upload it is pushing blind; this
# server watches the .part grow, so the ETA has to be derived here.
_rate_hist: dict[tuple, list] = {}


def phase_eta(host: str, phase: str, done: int, total: int) -> tuple[int, float]:
    """-> (eta_seconds, bytes_per_second). Zero when there is not enough history."""
    if not phase or total <= 0 or done <= 0:
        _rate_hist.pop((host, phase), None)
        return 0, 0.0
    now = time.time()
    hist = _rate_hist.setdefault((host, phase), [])
    if hist and done < hist[-1][1]:
        hist.clear()                      # went backwards: a new file, not progress
    hist.append((now, done))
    del hist[:-40]                        # ~2 min at a 3 s poll
    if len(hist) < 2:
        return 0, 0.0
    dt, dd = now - hist[0][0], done - hist[0][1]
    if dt < 3 or dd <= 0:
        return 0, 0.0
    rate = dd / dt
    return int((total - done) / rate), rate


# path -> size of the finished file, recorded when a background delivery starts.
# The server can see the .part arriving but not what it is aiming at.
_deliveries: dict[str, int] = {}

_drivers: dict[str, "Driver"] = {}
_drivers_lock = threading.Lock()


class Driver(threading.Thread):
    def __init__(self, cfg: dict, host: str, scratch: str):
        super().__init__(daemon=True)
        self.host, self.scratch = host, scratch
        self.stop_after_current = False
        self.current = ""
        # Never blank: the note IS the queue's answer in the UI, and an empty
        # one for the first seconds after Start reads as a button that did
        # nothing at all.
        self.note = "starting"
        self._cfg = cfg
        # ONE TRANSFER AT A TIME, DELIVERIES FIRST.
        #
        # The link is ~1 MB/s in total. A fetch and a delivery running together
        # do not go twice as fast, they each take twice as long - and the one
        # that matters is the delivery, because that is what makes an episode
        # watchable. Transfers are therefore serialised through this queue and
        # ordered by priority, and both are scheduled to run while the GPU is
        # working, which costs nothing because upscaling uses no bandwidth.
        self._xfer: list[dict] = []
        self._xfer_cv = threading.Condition()
        self._xfer_done: set = set()
        self._shutdown = False
        threading.Thread(target=self._xfer_loop, daemon=True).start()

    # --- transfers --------------------------------------------------------
    def _enqueue(self, path: str, phase: str, prio: int):
        with self._xfer_cv:
            if any(x["path"] == path and x["phase"] == phase for x in self._xfer):
                return
            if (path, phase) in self._xfer_done:
                return
            self._xfer.append({"path": path, "phase": phase, "prio": prio})
            self._xfer_cv.notify()

    def _xfer_loop(self):
        while not self._shutdown:
            with self._xfer_cv:
                while not self._xfer and not self._shutdown:
                    self._xfer_cv.wait(timeout=2)
                if self._shutdown:
                    return
                # deliver (0) before fetch (1); ties keep insertion order
                self._xfer.sort(key=lambda x: x["prio"])
                item = self._xfer.pop(0)
            ok = self._launch(item["path"], item["phase"], wait=True)
            with self._xfer_cv:
                self._xfer_done.add((item["path"], item["phase"]))
                if not ok:
                    self.note = f"{item['phase']} failed: {Path(item['path']).name}"
                self._xfer_cv.notify_all()

    def _wait_xfer(self, path: str, phase: str) -> bool:
        """Block until this transfer has had its turn - or until Stop."""
        with self._xfer_cv:
            while ((path, phase) not in self._xfer_done
                   and not self._shutdown and not self.stop_after_current):
                self._xfer_cv.wait(timeout=2)
        return (path, phase) in self._xfer_done

    # --- helpers ----------------------------------------------------------
    def _h(self):
        return all_hosts(load_config()).get(self.host) or {}

    def _next_path(self) -> str:
        """The next episode THIS machine should run, by the rule it is configured with.

        This used to consult a stored assignment map and skip anything owned by
        another machine - so a stale entry did not just mislabel a row, it stopped
        the episode being processed by anyone. Ownership is now derived from the
        host's own config (parity and direction), the same rule the CLI follows,
        so it is correct without anything being assigned by hand. An explicit
        assignment is still honoured where one exists, as a deliberate override.
        """
        cfg = load_config()
        rows = queue_rows(cfg, [])["rows"]           # no host states: pure queue view
        held, gone = held_for(), removed_for()
        for r in rows:
            p = r["path"]
            if r["status"] != "queued" or p in held or p in gone:
                continue
            owner = r.get("assigned") or r.get("owner") or self.host
            if owner != self.host:
                continue
            return p
        return ""

    def _still_queued(self, path: str) -> bool:
        return any(r["path"] == path and r["status"] == "queued"
                   for r in queue_rows(load_config(), [])["rows"])

    def _gpu_busy(self) -> bool:
        """Is the exclusive phase occupied? A fetch or a delivery running
        alongside must not read as the GPU being in use.

        An unreachable host counts as busy so a network blip never starts a
        second episode - but only for a while: see _unreachable_too_long.
        """
        st = host_status(self.host, self._h())
        if not st.get("reachable"):
            self._down = getattr(self, "_down", 0) + 1
            return True
        self._down = 0
        return st.get("phase") in ("counting", "extracting", "verifying",
                                   "upscaling", "encoding", "muxing")

    def _unreachable_too_long(self) -> bool:
        """A machine that has been off for minutes is not a blip.

        Without this the sequencer spins against a powered-down box for ever
        while the page cheerfully reports a running queue - which is worse than
        saying the host is gone, because it looks like work is happening.
        """
        if getattr(self, "_down", 0) < 75:      # ~5 min at a 4 s poll
            return False
        self.note = f"{self.host} unreachable - queue stopped"
        set_active(self.host, None)
        return True

    def run(self):
        # Adopt whatever is already running: this service restarting must not
        # lock the queue until the episode in flight ends.
        adopting = False
        while self._gpu_busy():
            if not adopting:
                adopting = True
                # Otherwise the note sat on "starting" for the rest of an
                # episode already in flight, which reads as a Start that never
                # took - the queue IS running, it is just not its turn yet.
                self.note = "waiting for the episode already running"
            time.sleep(4)
            if self.stop_after_current or self._unreachable_too_long():
                return

        prefetched = ""
        while not self.stop_after_current:
            path = prefetched or self._next_path()
            prefetched = ""
            if not path:
                self.note = "nothing left to run"
                break

            # 1. make sure this episode's source is here. Usually it already
            #    is, prefetched during the previous episode's GPU work, in
            #    which case this returns at once.
            self.current = path
            self.note = f"fetching {Path(path).name}"
            self._enqueue(path, "fetch", 1)
            if not self._wait_xfer(path, "fetch"):
                break

            # 2. ALREADY UPSCALED? Deliver it instead of running the GPU again.
            #    An episode whose output is sitting in scratch has been paid
            #    for; re-processing it wastes hours and, because do_process
            #    returns immediately, looks to the watcher below like an
            #    episode that never started.
            existing = self._out_size(path)
            if existing:
                self.note = f"delivering {Path(path).name} (already upscaled)"
                with _drivers_lock:
                    _deliveries[path] = existing
                self._enqueue(path, "deliver", 0)
                self.current = ""
                continue

            # 3. START THE GPU, then immediately queue the next fetch alongside
            #    it. The transfer is free if it happens while the card works.
            self.note = f"processing {Path(path).name}"
            # Never a second process phase on one machine. Two workers sharing a
            # scratch dir corrupt each other's chunk - seen as
            # "chunk 1 upscaled 1349 of 2000" - and the card cannot do two
            # episodes at once anyway.
            if self._process_running(path):
                self.note = f"a process phase is already running; not starting {Path(path).name}"
                break
            if not self._launch(path, "process"):
                break
            nxt = self._next_path()
            if nxt and nxt != path:
                # Queued, not launched: if a delivery turns up while this is
                # still waiting, the delivery goes first.
                self._enqueue(nxt, "fetch", 1)
                prefetched = nxt

            # 3. wait for the GPU phase only
            started, quiet = False, 0
            for _ in range(40):
                time.sleep(4)
                if self.stop_after_current:
                    return
                if self._gpu_busy():
                    started = True
                    break
                if path in held_for():
                    break
            if not started and path not in held_for():
                self.note = f"{Path(path).name} never started - stopping rather than retrying"
                self._kill_current()
                break
            while started:
                time.sleep(4)
                if self.stop_after_current:
                    return               # the worker is paused; progress is kept
                if path in held_for():
                    self.note = f"skipped {Path(path).name}"
                    self._kill_current()
                    break
                if self._gpu_busy():
                    quiet = 0
                    if self._unreachable_too_long():
                        return
                    continue
                quiet += 1
                if quiet >= 3:
                    break

            # Deliver even when stopping: the work is done, the upload is what
            # makes it real, and it costs the GPU nothing.
            # 4. DELIVER IN THE BACKGROUND and take the next episode now. This
            #    is the whole point: ~25 minutes of upload used to be ~25
            #    minutes of idle GPU, once per episode.
            if path not in held_for():
                total = self._await_output(path)
                if total:
                    with _drivers_lock:
                        _deliveries[path] = total
                    # Priority 0: ahead of any queued fetch. An episode nobody
                    # can watch yet outranks a source nobody needs until the
                    # card is free.
                    self._enqueue(path, "deliver", 0)
                    self.note = f"delivering {Path(path).name} in the background"
                else:
                    self.note = (f"{Path(path).name} produced no output - queue halted "
                                 f"so it cannot loop on it")
                    break
            self.current = ""
        self.current = ""
        if self.stop_after_current:
            self.note = "stopped after the current episode"
        # Let a transfer in flight finish - it is bandwidth already spent - but
        # take nothing new.
        with self._xfer_cv:
            self._xfer.clear()
            self._shutdown = True
            self._xfer_cv.notify_all()
        with _drivers_lock:
            if _drivers.get(self.host) is self:
                _drivers.pop(self.host, None)


def set_active(host: str, scratch: str | None) -> None:
    """Persist that a host's queue SHOULD be running.

    The sequencer is a thread, so it dies with the process. Without this, every
    restart of this service silently stopped the queue and left the machine
    idle with work outstanding - which is indistinguishable, from the outside,
    from the queue being broken.
    """
    with _state_lock:
        st = _state()
        if scratch is None:
            st.setdefault("active", {}).pop(host, None)
        else:
            st.setdefault("active", {})[host] = scratch
        _save_state(st)


def resume_active() -> None:
    """Restart the sequencers that were meant to be running. Called at startup.

    It only re-attaches to work the user already started; it never starts
    anything new, and a host already busy is adopted rather than restarted.
    """
    for host, scratch in (_state().get("active") or {}).items():
        cfg = load_config()
        if host not in all_hosts(cfg):
            continue
        with _drivers_lock:
            if _drivers.get(host) and _drivers[host].is_alive():
                continue
            d = Driver(cfg, host, scratch)
            _drivers[host] = d
            d.start()
        print(f"resumed queue on {host} (scratch {scratch})", flush=True)


def _abandon(d: "Driver") -> None:
    """Tell a sequencer to stop, and stop counting it as one.

    Every blocking wait in the driver re-checks these two flags, so the thread
    unwinds within a poll and launches nothing further; it also refuses to
    evict a successor from the registry on its way out. Nothing here waits for
    it, because a Stop or a Start that blocks on a thread is the unresponsive
    UI this is meant to fix.
    """
    d.stop_after_current = True
    d._shutdown = True                   # ends the transfer loop
    with d._xfer_cv:
        d._xfer.clear()                  # queued transfers never get their turn
        d._xfer_cv.notify_all()          # release anything blocked in _wait_xfer


def start_job(cfg: dict, host: str, scratch: str, paths: list[str] | None = None) -> dict:
    h = all_hosts(cfg).get(host)
    if not h:
        return {"ok": False, "error": f"unknown host {host!r}"}
    if h.get("push"):
        # The Driver runs fetch and deliver ON the host. A push host has no
        # route home, so both would fail there. Until the Driver learns to do
        # those two server-side, this box is driven by `upscale collect` and
        # Start here would only fight it. Say so instead of failing obscurely.
        return {"ok": False, "error": (f"{h.get('label', host)} is a push host: it has no route back "
                                       "to the server, so the queue cannot drive it yet. It is driven "
                                       "by `upscale --profile rental collect` on the server; this panel "
                                       "shows its live progress.")}
    control(cfg, host, "resume")         # clear a pause left by Stop
    if paths:
        assign(paths, host)              # queue this selection into this machine
    with _drivers_lock:
        d = _drivers.get(host)
        # A sequencer that has been told to stop is NOT a running queue, however
        # long it takes to notice. Refusing Start because one of those was still
        # winding down is how Start became a button that did nothing: the reply
        # was "desktop already has a queue running" while the machine sat idle.
        # Abandon it instead - it re-checks stop_after_current within a poll,
        # launches nothing more, and hands ownership over on its way out.
        if d and d.is_alive() and not (d.stop_after_current or d._shutdown):
            return {"ok": False, "error": f"{host} already has a queue running"}
        if d:
            _abandon(d)
        d = Driver(cfg, host, scratch)
        _drivers[host] = d
        d.start()
    set_active(host, scratch)
    # What it will actually take: the explicit selection, or everything queued
    # and not assigned elsewhere. The caller says so in one line, so it has to
    # be a real number rather than left for the UI to guess.
    if paths:
        n = len(paths)
    else:
        a = assignments()
        n = sum(1 for r in queue_rows(cfg, [])["rows"]
                if r["status"] == "queued" and a.get(r["path"], host) == host)
    return {"ok": True, "host": host, "count": n,
            "label": h.get("label", host),
            "work": (h.get("scratch") or {}).get(scratch) or "host default"}


def driver_state(host: str) -> dict:
    d = _drivers.get(host)
    active = host in (_state().get("active") or {})
    if not d or not d.is_alive():
        # A blank here is the UI saying nothing at all - neither running nor
        # stopped - which is indistinguishable from a button that did nothing.
        return {"queue_running": False, "queue_stopping": False,
                "queue_note": (d.note if d and d.note else
                               ("idle - press Start" if active else "stopped"))}
    return {"queue_running": True, "queue_note": d.note,
            "queue_stopping": d.stop_after_current,
            "queue_current": Path(d.current).name if d.current else ""}


def stop_driver(host: str, kill: bool = True) -> dict:
    """Stop NOW. Everything, not just the GPU.

    Three earlier shapes of this all read as a broken button. "Finish the
    episode, then stop" left the queue saying "stopping" for half an hour.
    "Pause the worker" still let the current CHUNK finish - two minutes of GPU
    after the click. And killing only the GPU meant that pressing Stop during a
    fetch or a delivery did visibly nothing at all, because transfers were
    deliberately spared and the transfer queue kept handing out the next one.

    So Stop now takes down the sequencer, the pending transfer queue, the GPU
    work and the transfers in flight. Nothing earned is lost: finished chunks
    stay in scratch, a chunk killed mid-encode fails its frame-count check and
    is redone, and a killed rsync resumes from its .part.
    """
    set_active(host, None)           # stop meaning stop, across restarts too
    cfg = load_config()
    with _drivers_lock:
        d = _drivers.pop(host, None)  # gone from the registry NOW, so the next
    if d:                             # Start builds a fresh one and is not
        _abandon(d)                   # refused by a thread still winding down
    if kill:
        stop_remote(cfg, host)
    return {"ok": True, "note": "stopped"}


def stop_remote(cfg: dict, host: str) -> None:
    """Everything Stop has to say to a machine, in ONE ssh round trip.

    It used to be four - `upscale --stop`, `upscale --pause`, the GPU pkill, the
    transfer pkill - each its own connection, each up to 20 s of timeout, run
    one after another while the click was still in flight. Five seconds of a
    dead toolbar is itself the unresponsive button being complained about, and
    none of the four needs the answer of the one before it.
    """
    h = all_hosts(cfg).get(host)
    if not h:
        return
    up = h.get("upscale") or "upscale"
    pats = ["[u]pscale-worker process", "[r]ealesrgan-ncnn-vulkan",
            "[u]pscale-worker deliver", "[u]pscale-worker fetch"]
    # Matched on this host's own scratch paths, never a bare "rsync": the same
    # machines run the user's unrelated file syncs.
    for sp in (h.get("scratch") or {}).values():
        if sp:
            pats.append("[r]sync.*" + str(sp).rstrip("/"))
    cmd = (f"{shlex.quote(up)} --stop >/dev/null 2>&1 ; "
           f"{shlex.quote(up)} --pause >/dev/null 2>&1 ; "
           + " ; ".join("pkill -f " + shlex.quote(x) for x in pats) + " ; true")
    ssh_to(h.get("ssh", host), cmd, timeout=20)


def control(cfg: dict, host: str, action: str) -> dict:
    h = all_hosts(cfg).get(host)
    if not h:
        return {"ok": False, "error": f"unknown host {host!r}"}
    if action not in ("pause", "resume", "stop"):
        return {"ok": False, "error": f"unknown action {action!r}"}
    up = h.get("upscale") or "upscale"
    rc, out, err = ssh_to(h.get("ssh", host), f"{shlex.quote(up)} --{action}", timeout=20)
    if rc != 0:
        return {"ok": False, "error": (err or f"ssh exited {rc}").strip()[:300]}
    return {"ok": True, "action": action, "host": host, "said": out.strip()}


# ------------------------------------------------------------------ server ---
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet; journald gets the important lines
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _static(self, path: str):
        rel = path.lstrip("/") or "index.html"
        target = (DIST / rel).resolve()
        # never serve outside dist, whatever the path claims
        if not str(target).startswith(str(DIST.resolve())) or not target.is_file():
            target = DIST / "index.html"          # SPA deep links
        if not target.is_file():
            return self._send(503, b"UI not built. Run: cd web && pnpm install && pnpm build\n", "text/plain")
        ctype = {
            ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
            ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
            ".ico": "image/x-icon", ".woff2": "font/woff2",
        }.get(target.suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def do_GET(self):
        cfg = load_config()
        path = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query)
        if path == "/api/libraries":
            return self._json({"libraries": libraries(cfg), "media_root": cfg.get("media_root")})
        if path == "/api/outstanding":
            lib = (q.get("lib") or [""])[0]
            if not lib:
                return self._json({"error": "lib is required"}, 400)
            return self._json(outstanding(cfg, lib))
        if path == "/api/hosts":
            hosts = all_hosts(cfg)
            out = []
            for name, h in hosts.items():
                st = host_status(name, h)
                st.update(driver_state(name))
                st["scratch"] = h.get("scratch", {})
                st["default_scratch"] = h.get("default_scratch")
                out.append(st)
            return self._json({"hosts": out, "ts": int(time.time())})
        if path == "/api/browse":
            return self._json(browse(cfg, (q.get("q") or [""])[0]))
        if path == "/api/queue":
            hosts = all_hosts(cfg)
            states = []
            for name, h in hosts.items():
                st = host_status(name, h)
                st.update(driver_state(name))
                st["scratch"] = h.get("scratch", {})
                st["default_scratch"] = h.get("default_scratch")
                states.append(st)
            qr = queue_rows(cfg, states)
            libs = {}
            for r in qr["rows"]:
                libs.setdefault(r["library"], {"path": r["library"], "name": r["library_name"], "n": 0})
                libs[r["library"]]["n"] += 1
            return self._json({**qr, "libraries": list(libs.values()),
                               "hosts": states, "ts": int(time.time())})
        if path == "/api/health":
            return self._json({"ok": True, "config": str(CONFIG_PATH),
                               "error": cfg.get("_error")})
        return self._static(path)

    def do_POST(self):
        cfg = load_config()
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json({"ok": False, "error": "bad JSON body"}, 400)
        if path == "/api/start":
            # One path: the button runs the same command a shell would.
            return self._json(upscale_cmd("start", (body.get("host") or "").strip()))
        if path == "/api/start-legacy":
            # No path list: the driver re-reads the queue before every episode,
            # so holds and deletions made WHILE it runs are honoured. Handing it
            # a frozen list would make the buttons decorative again.
            return self._json(start_job(cfg, body.get("host", ""), body.get("scratch", ""),
                                        body.get("paths") or []))
        if path == "/api/hosts/probe":
            return self._json(probe_host((body.get("ssh") or "").strip()))
        if path == "/api/hosts/add":
            ssh_t = (body.get("ssh") or "").strip()
            hid = (body.get("id") or "").strip() or ssh_t.split("@")[-1].split()[0]
            if not ssh_t or not hid:
                return self._json({"ok": False, "error": "ssh target is required"}, 400)
            pr = probe_host(ssh_t)
            if not pr.get("ok"):
                return self._json({"ok": False, "error": pr.get("error")}, 400)
            scratch = body.get("scratch") or {k: v["path"] for k, v in (pr.get("scratch") or {}).items()}
            entry = {"ssh": ssh_t,
                     "label": (body.get("label") or "").strip() or f"{pr.get('host', hid)}",
                     "scratch": scratch,
                     "default_scratch": body.get("default_scratch") or next(iter(scratch), ""),
                     "worker": pr.get("worker") or "upscale-worker",
                     "upscale": pr.get("upscale") or "upscale"}
            return self._json({"ok": True, "id": hid, "hosts": save_host(hid, entry),
                               "probe": pr})
        if path == "/api/assign":
            return self._json({"ok": True,
                               "assigned": assign(body.get("paths") or [], body.get("host") or "")})
        if path == "/api/hosts/remove":
            return self._json({"ok": True, "hosts": forget_host((body.get("id") or "").strip())})
        if path == "/api/hold":
            paths = body.get("paths") or []
            hold = bool(body.get("hold", True))
            if not paths:
                return self._json({"ok": False, "error": "paths are required"}, 400)
            held = mutate_set("held", paths, hold)
            skipped = []
            if hold:
                # Holding the episode a machine is ON means "move to the next
                # one", so the episode has to actually stop. The driver would
                # notice within a poll, but a host with no driver would sit there
                # finishing an episode the user just paused.
                #
                # Asking the WORKER which episode it is on is not good enough:
                # its answer comes from a job file belonging to the previous
                # episode until the new one has finished counting frames, and
                # comes back wrapped in shell quotes when it is scraped off a
                # command line. Hold then matched nothing and quietly did not
                # stop the episode the user had just held. The driver knows the
                # path it launched, so ask it first.
                want = set(paths)
                for name, h in all_hosts(cfg).items():
                    d = _drivers.get(name)
                    hit = bool(d and d.is_alive() and d.current in want)
                    if not hit:
                        cur = (host_status(name, h).get("episode") or "").strip().strip("'\"")
                        hit = bool(cur) and any(Path(p).name == cur for p in paths)
                    if hit:
                        kill_episode(cfg, name)
                        skipped.append(name)
            return self._json({"ok": True, "held": sorted(held), "skipped": skipped})
        if path in ("/api/pause", "/api/resume"):
            return self._json(control(cfg, body.get("host", ""), path.rsplit("/", 1)[1]))
        if path == "/api/stop":
            # Same: `upscale stop <device>` is the only way anything stops.
            host = (body.get("host") or "").strip()
            if host:
                return self._json(upscale_cmd("stop", host))
            res = [upscale_cmd("stop", h) for h in all_hosts(cfg)]
            return self._json({"ok": all(r.get("ok") for r in res),
                               "note": "; ".join(r.get("note", "") for r in res)})
        if path == "/api/abort":
            stop_driver(body.get("host", ""), kill=False)   # stop sequencing first
            return self._json(abort_host(cfg, body.get("host", "")))
        if path == "/api/import":
            paths = [str(Path(x)) for x in (body.get("paths") or []) if x]
            good, bad = [], []
            for x in paths:
                px = Path(x)
                if px.is_file() and px.suffix.lower() in VIDEO_EXT and under_roots(cfg, px):
                    good.append(x)
                else:
                    bad.append(x)
            if not good:
                return self._json({"ok": False,
                                   "error": f"no importable video files ({len(bad)} rejected)"}, 400)
            return self._json({"ok": True, "imports": add_imports(good),
                               "added": len(good), "rejected": bad[:5]})
        if path == "/api/unimport":
            return self._json({"ok": True, "imports": drop_imports(body.get("paths") or [])})
        if path == "/api/remove":
            paths = body.get("paths") or []
            if not paths:
                return self._json({"ok": False, "error": "paths are required"}, 400)
            # Delete removes from the QUEUE, never from disk. Nothing in this
            # service deletes media; the source stays exactly where it is.
            drop_imports(paths)
            return self._json({"ok": True, "imports": imports()})
        return self._json({"error": "not found"}, 404)


def main():
    cfg = load_config()
    port = int(os.environ.get("UPSCALE_UI_PORT") or cfg.get("port") or 8790)
    bind = os.environ.get("UPSCALE_UI_BIND") or cfg.get("bind") or "127.0.0.1"
    resume_active()
    srv = ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    print(f"upscale-ui on http://{bind}:{port}  (config: {CONFIG_PATH})", flush=True)
    if cfg.get("_error"):
        print(f"WARNING {cfg['_error']}", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
