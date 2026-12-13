"""cs — put Claude Code sessions running in Herdr to sleep, and resume them.

Inventory (`list`, `status`, `env`), registry and pinning (`pin`, `unpin`, `forget`),
sleep through /exit and wake through `herdr agent start` (`sleep`, `wake`).
The only Herdr calls that change anything are `agent prompt` (/exit) and `agent start`.
"""
import argparse
import contextlib
import curses
import datetime
import fcntl
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

__version__ = "0.1.0"

HERDR = "herdr"
PROC = "/proc"
CLAUDE_DIR = os.path.expanduser("~/.claude")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
HUMAN_MARK = b'"origin":{"kind":"human"}'

READ_ONLY = {("session", "list"), ("agent", "list"), ("pane", "process-info"), ("pane", "get"),
             ("pane", "read")}
# Seules commandes modifiantes, et seulement avec write=True : /exit et la reprise.
WRITE = {("agent", "prompt"), ("agent", "start")}

HERDR_IDLE, HERDR_ACTIVE = {"idle", "done"}, {"working", "blocked"}
CLAUDE_IDLE, CLAUDE_ACTIVE = {"idle"}, {"busy", "shell"}
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130


class HerdrError(RuntimeError):
    pass


class UsageError(ValueError):
    pass


# ------------------------------------------------------------------ Herdr

def run_herdr(session, *args, write=False, timeout=30):
    """Seul point d'appel au binaire herdr. Refuse toute commande hors allowlist ; une
    commande modifiante exige write=True. Liste d'arguments, jamais de shell."""
    if tuple(args[:2]) not in (WRITE if write else READ_ONLY):
        raise HerdrError("Herdr command not allowed: %s" % " ".join(args[:2]))
    cmd = [HERDR] + (["--session", session] if session else []) + list(args)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        # Le texte d'une TimeoutExpired cite la ligne de commande, donc les arguments.
        if write:
            raise HerdrError("herdr %s: %s" % (" ".join(args[:2]), "timed out"
                             if isinstance(exc, subprocess.TimeoutExpired) else "binary unreachable"))
        raise HerdrError(str(exc))
    if out.returncode:
        if write:  # jamais le texte brut : seulement le code d'erreur Herdr, s'il est exploitable
            raise HerdrError("herdr %s: %s" % (" ".join(args[:2]), herdr_error_code(out)))
        raise HerdrError(out.stderr.strip() or "exit status %d" % out.returncode)
    return out.stdout


def herdr_error_code(out):
    """Code d'erreur Herdr ({"error":{"code":...}}), sans le message qui peut citer des arguments."""
    for text in (out.stderr, out.stdout):
        try:
            code = json.loads(text)["error"]["code"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z_]{2,63}", code):
            return code
    return "error without a usable code (exit status %d, details hidden)" % out.returncode


def herdr_json(session, *args):
    try:
        return json.loads(run_herdr(session, *args))["result"]
    except (ValueError, KeyError, TypeError) as exc:
        raise HerdrError("unreadable response for %s: %s" % (" ".join(args), exc))


def herdr_sessions():
    """[{name, status}] depuis la sortie texte de `herdr session list`."""
    out = []
    for line in run_herdr(None, "session", "list").splitlines():
        tok = line.split()
        if len(tok) < 2 or tok[:2] == ["name", "status"]:
            continue
        out.append({"name": tok[0], "status": tok[1]})
    return out


# ------------------------------------------------------------------ /proc

def proc_table():
    """{pid: {ppid, comm, start}} ; start = champ 22 de /proc/<pid>/stat."""
    procs = {}
    for name in os.listdir(PROC):
        if not name.isdigit():
            continue
        try:
            with open("%s/%s/stat" % (PROC, name)) as fh:
                raw = fh.read()
        except OSError:
            continue
        head, _, rest = raw.rpartition(")")
        fields = rest.split()
        if len(fields) < 20:
            continue
        procs[int(name)] = {"ppid": int(fields[1]),
                            "comm": head.partition("(")[2], "start": fields[19]}
    return procs


def proc_mem(pid):
    """(Pss, SwapPss) en kB depuis smaps_rollup, ou None si illisible."""
    pss = swap = None
    try:
        with open("%s/%d/smaps_rollup" % (PROC, pid)) as fh:
            for line in fh:
                key, _, val = line.partition(":")
                if key == "Pss":
                    pss = int(val.split()[0])
                elif key == "SwapPss":
                    swap = int(val.split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return None if pss is None else (pss, swap or 0)


def tree_mem(root, children):
    """Somme (Pss, SwapPss) de l'arbre de `root` ; None si la racine est illisible."""
    first = proc_mem(root)
    if first is None:
        return None
    pss, swap = first
    stack = list(children.get(root, ()))
    while stack:
        pid = stack.pop()
        stack.extend(children.get(pid, ()))
        mem = proc_mem(pid)
        if mem:  # un enfant disparu entre-temps ne compte pas
            pss, swap = pss + mem[0], swap + mem[1]
    return pss, swap


def meminfo():
    out = {}
    with open(PROC + "/meminfo") as fh:
        for line in fh:
            key, _, val = line.partition(":")
            out[key] = int(val.split()[0])
    return out


# ------------------------------------------------------------------ Claude

def claude_meta(procs):
    """{pid: métadonnées} pour les seuls fichiers ~/.claude/sessions dont le
    processus vit encore (même pid, comm claude, même procStart)."""
    meta = {}
    for path in glob.glob(CLAUDE_DIR + "/sessions/*.json"):
        try:
            with open(path) as fh:
                data = json.load(fh)
            pid = int(data["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        proc = procs.get(pid)
        if proc and proc["comm"] == "claude" and str(data.get("procStart")) == proc["start"]:
            meta[pid] = data
    return meta


def transcript_path(uuid):
    """Transcript principal d'une session, le plus récent si plusieurs ; None sinon."""
    if not uuid or not UUID_RE.match(uuid):
        return None
    found = glob.glob("%s/projects/*/%s.jsonl" % (CLAUDE_DIR, uuid))
    return max(found, key=os.path.getmtime) if found else None


def parse_ts(value):
    """Horodatage ISO 8601 du transcript -> epoch, ou None."""
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def first_timestamp(path, max_lines=500):
    with open(path, "rb") as fh:
        for _, line in zip(range(max_lines), fh):
            try:
                ts = parse_ts(json.loads(line).get("timestamp"))
            except (ValueError, AttributeError):
                continue
            if ts:
                return ts
    return None


def human_timestamp(line):
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if (d.get("type") == "user" and (d.get("origin") or {}).get("kind") == "human"
            and not d.get("isSidechain")):
        return parse_ts(d.get("timestamp"))
    return None


def entry_timestamp(line):
    try:
        return parse_ts(json.loads(line).get("timestamp"))
    except (ValueError, AttributeError):
        return None


def last_match(path, mark, extract, chunk=1 << 20):
    """Lit le fichier à rebours ; renvoie extract(ligne) pour la dernière ligne
    contenant `mark` dont extract ne renvoie pas None."""
    with open(path, "rb") as fh:
        end = fh.seek(0, os.SEEK_END)
        tail = b""  # début de ligne incomplet, à recoller au bloc précédent
        while end > 0:
            start = max(0, end - chunk)
            fh.seek(start)
            buf = fh.read(end - start) + tail
            end = start
            if start > 0:
                cut = buf.find(b"\n")
                if cut < 0:
                    tail = buf
                    continue
                tail, buf = buf[:cut], buf[cut + 1:]
            pos = len(buf)
            while True:
                i = buf.rfind(mark, 0, pos)
                if i < 0:
                    break
                line_start = buf.rfind(b"\n", 0, i) + 1
                line_end = buf.find(b"\n", i)
                value = extract(buf[line_start:line_end if line_end >= 0 else len(buf)])
                if value is not None:
                    return value
                pos = line_start
    return None


def last_human_timestamp(path, chunk=1 << 20):
    """Dernier message humain (origin.kind == human)."""
    return last_match(path, HUMAN_MARK, human_timestamp, chunk)


def last_entry_timestamp(path, chunk=1 << 20):
    """Dernière entrée horodatée. Le mtime ne convient pas : Claude réécrit des
    métadonnées sans horodatage (cost-state, atis-latch…) dans des sessions inactives."""
    return last_match(path, b'"timestamp":"', entry_timestamp, chunk)


def session_times(path):
    """{created, last_human, last_activity} en epoch ; None quand non fiable."""
    times = {"created": None, "last_human": None, "last_activity": None}
    if not path:
        return times
    try:
        times["created"] = first_timestamp(path)
        times["last_human"] = last_human_timestamp(path)
        sub = os.path.join(os.path.splitext(path)[0], "subagents", "*.jsonl")
        stamps = [last_entry_timestamp(p) for p in [path] + glob.glob(sub)]
        times["last_activity"] = max((t for t in stamps if t), default=None)
    except OSError:
        pass
    return times


def activity(herdr_status, claude_status, problems):
    """Fail-closed : seul un double signal « idle » concorde donne « inactif »."""
    if problems:
        return "unknown"
    if herdr_status in HERDR_IDLE and claude_status in CLAUDE_IDLE:
        return "idle"
    if herdr_status in HERDR_ACTIVE or claude_status in CLAUDE_ACTIVE:
        return "busy"
    return "unknown"


# ------------------------------------------------------------------ registre

REGISTRY_FORMAT = 1
SLEEP_STATES = {"sleeping": "sleeping", "exit-pending": "exit pending",
                "wake-pending": "wake pending"}
LOCATION_KEYS = ("herdr_session", "workspace_id", "tab_id", "pane_id", "terminal_id", "cwd")
LOCK_TIMEOUT = 10.0


class RegistryError(RuntimeError):
    pass


def state_dir():
    base = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(base):  # XDG : une valeur relative est ignorée
        base = os.path.expanduser("~/.local/state")
    return os.path.join(base, "cs")


def registry_path():
    return os.path.join(state_dir(), "sessions.json")


def registry_problem(data):
    """Raison d'invalidité d'un registre, sans jamais citer son contenu ; None s'il est valide."""
    if not isinstance(data, dict):
        return "the root is not an object"
    fmt = data.get("format")
    if fmt != REGISTRY_FORMAT:
        if isinstance(fmt, int) and fmt > REGISTRY_FORMAT:
            return "format %d is newer than this version of cs supports (%d)" % (fmt, REGISTRY_FORMAT)
        return "missing or unknown format"
    if not isinstance(data.get("sessions"), dict):
        return "missing or invalid 'sessions' field"
    for uuid, rec in data["sessions"].items():
        if not UUID_RE.match(uuid):
            return "session key that is not a UUID"
        if (not isinstance(rec, dict) or not isinstance(rec.get("pinned", False), bool)
                or rec.get("state") not in [None, *SLEEP_STATES]
                or not isinstance(rec.get("location", {}), dict)
                or ("argv" in rec and not (isinstance(rec["argv"], list)
                                           and all(isinstance(x, str) for x in rec["argv"])))):
            return "invalid entry %s" % uuid
    return None


def load_registry():
    """Registre validé, vide s'il n'existe pas. Illisible ou invalide : RegistryError,
    et il ne sera jamais réécrit."""
    path = registry_path()
    secure_state()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"format": REGISTRY_FORMAT, "sessions": {}}
    except json.JSONDecodeError as exc:
        reason = "invalid JSON at line %d column %d" % (exc.lineno, exc.colno)
    except UnicodeDecodeError:
        reason = "invalid encoding"
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
    else:
        reason = registry_problem(data)
        if reason is None:
            return data
    raise RegistryError("unreadable registry (%s): %s. It was not modified; "
                        "fix it or move it away." % (path, reason))


def check_private_dir(path):
    """Refuse (RegistryError) un dossier existant qui n'est pas un vrai dossier de
    l'utilisateur : lien symbolique, autre type ou autre propriétaire. Avant tout effet."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RegistryError("%s is not a private directory of the user (symlink, unexpected type or "
                            "owner): nothing was read or changed" % path)


def secure_state():
    """Le registre et les fichiers d'arguments contiennent les arguments de lancement :
    lien symbolique, type inattendu ou autre propriétaire -> RegistryError (rien n'est lu
    ni écrit) ; droits trop ouverts -> rétablis (0700 / 0600) et signalés."""
    out = []
    check_private_dir(state_dir())
    check_private_dir(args_root())  # avant os.walk : ne jamais parcourir la cible d'un lien symbolique
    paths = [(state_dir(), True), (registry_path(), False), (args_root(), True)]
    if os.path.isdir(args_root()):
        for dp, dn, fn in os.walk(args_root()):
            paths += [(dp, True)] + [(os.path.join(dp, f), False) for f in fn]
            paths += [(os.path.join(dp, d), True) for d in dn if os.path.islink(os.path.join(dp, d))]
    for path, is_dir in paths:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if (not (stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode))
                or st.st_uid != os.getuid()):
            raise RegistryError("%s is not a private %s of the user (symlink, unexpected type or "
                                "owner): nothing was read or changed" % (
                                    path, "directory" if is_dir else "file"))
        expected = 0o700 if is_dir else 0o600
        if st.st_mode & 0o077:
            os.chmod(path, expected)
            out.append("permissions too open on %s (%03o): restored to %03o" % (
                path, st.st_mode & 0o777, expected))
    return out


def write_atomic(path, data):
    """Registre : JSON dans un fichier 0600 écrit atomiquement."""
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def write_text_atomic(path, text):
    """Fichier temporaire 0600 dans le même répertoire, fsync, puis os.replace."""
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cs.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    dfd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@contextlib.contextmanager
def registry_update():
    """Verrou exclusif, relecture, modification par l'appelant, écriture atomique.
    Une exception dans le bloc annule l'écriture."""
    directory = state_dir()
    check_private_dir(directory)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    fd = os.open(os.path.join(directory, "sessions.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise RegistryError("registry locked by another cs for %d s" % LOCK_TIMEOUT)
                time.sleep(0.05)
        data = load_registry()  # illisible : exception, rien n'est écrit
        yield data
        problem = registry_problem(data)
        if problem:
            raise RegistryError("write refused, invalid registry: %s" % problem)
        write_atomic(registry_path(), data)
    finally:
        os.close(fd)  # libère le verrou


def now_iso():
    return iso(time.time())


def snapshot(agent):
    """Ce qu'il faudra pour une reprise fidèle. L'argv n'est stocké que dans le registre (0600)."""
    return {"location": {k: agent[k] for k in LOCATION_KEYS}, "argv": agent["argv"],
            "title": agent["title"], "agent_name": agent.get("agent_name"), "snapshot_at": now_iso()}


def apply_registry(agents, registry):
    """Protection et incohérences registre/réalité sur les agents vivants."""
    for a in agents:
        a["lifecycle"] = "open"
        if a["agent"] != "claude":
            a["pinned"] = False
            continue
        if registry is None:
            a["pinned"] = None  # registre illisible : protection inconnue
            continue
        rec = registry["sessions"].get(a["uuid"]) or {}
        a["pinned"] = bool(rec.get("pinned"))
        if rec.get("state") == "wake-pending":
            a["problems"].append("registry: wake not verified")
        elif rec.get("state") in SLEEP_STATES:
            a["problems"].append("registry: %s while the session is open" % SLEEP_STATES[rec["state"]])
        a["activity"] = activity(a["herdr_status"], a["claude_status"], a["problems"])


def offline_entries(registry, agents, blind):
    """Sessions enregistrées qui ne tournent dans aucun pane Herdr visible. `blind` : un
    environnement en marche est injoignable, l'absence n'est donc pas établie."""
    if registry is None:
        return None
    live = {a["uuid"] for a in agents}
    out = []
    for uuid, rec in sorted(registry["sessions"].items()):
        if uuid in live:
            continue
        path = transcript_path(uuid)
        out.append({"uuid": uuid, "state": rec.get("state"), "pinned": bool(rec.get("pinned")),
                    "lifecycle": SLEEP_STATES.get(rec.get("state"), "unknown" if blind else "absent"),
                    "location": rec.get("location") or {}, "title": rec.get("title") or "",
                    "snapshot_at": rec.get("snapshot_at"), "transcript": path is not None,
                    "times": session_times(path)})
    return out


# ------------------------------------------------------------------ inventaire

def build_agent(session, agent, procs, children, meta, here):
    uuid = (agent.get("agent_session") or {}).get("value")
    e = {
        "herdr_session": session, "pane_id": agent.get("pane_id"),
        "tab_id": agent.get("tab_id"), "workspace_id": agent.get("workspace_id"),
        "terminal_id": agent.get("terminal_id"), "agent": agent.get("agent"),
        "title": agent.get("terminal_title_stripped") or "", "uuid": uuid,
        "cwd": agent.get("cwd"), "herdr_status": agent.get("agent_status"),
        "claude_status": None, "pid": None, "argv": None, "mem": None,
        "transcript": None, "times": session_times(None),
        "current": (session, agent.get("pane_id")) == here, "problems": [],
        "foreground_cwd": agent.get("foreground_cwd"), "shell_pid": None, "proc_cwd": None,
        "agent_name": agent.get("name"),
        "revision": agent.get("revision"), "state_change_seq": agent.get("state_change_seq"),
        "ppid": None, "proc_start": None,
    }
    if e["agent"] != "claude":
        e["activity"] = "unsupported"
        return e
    problems = e["problems"]
    try:
        info = herdr_json(session, "pane", "process-info", "--pane", e["pane_id"])["process_info"]
        found = [p for p in info.get("foreground_processes") or [] if p.get("name") == "claude"]
    except (HerdrError, KeyError, TypeError, AttributeError):
        found = None
        problems.append("process-info unavailable")
    if found is not None and len(found) != 1:
        problems.append("no claude process" if not found else "several claude processes")
    elif found:
        e["pid"], e["argv"] = found[0].get("pid"), found[0].get("argv")
        e["proc_cwd"], e["shell_pid"] = found[0].get("cwd"), info.get("shell_pid")
        if e["pid"] in procs:
            e["ppid"], e["proc_start"] = procs[e["pid"]]["ppid"], procs[e["pid"]]["start"]
        data = meta.get(e["pid"])
        if not data:
            problems.append("Claude metadata missing")
        else:
            e["claude_status"] = data.get("status")
            if data.get("sessionId") != uuid:
                problems.append("UUID Herdr ≠ UUID Claude")
        if e["pid"] in procs:
            e["mem"] = tree_mem(e["pid"], children)
    if not uuid or not UUID_RE.match(uuid):
        problems.append("missing or invalid UUID")
    else:
        path = transcript_path(uuid)
        e["transcript"] = path is not None
        e["times"] = session_times(path)
    e["activity"] = activity(e["herdr_status"], e["claude_status"], problems)
    return e


def collect(envs=None):
    """Inventaire. `envs` restreint l'affichage aux environnements nommés (UsageError si
    inconnu) ; tous restent interrogés, sinon une session déplacée paraîtrait absente.

    -> {sessions, agents, orphans (None si filtré), offline (None si registre illisible),
        registry_error, warnings}
    """
    sessions = herdr_sessions()
    if envs:
        unknown = sorted(set(envs) - {s["name"] for s in sessions})
        if unknown:
            raise UsageError("unknown Herdr environment: %s (available: %s)" % (
                ", ".join(unknown), ", ".join(s["name"] for s in sessions)))
    procs = proc_table()
    children = {}
    for pid, proc in procs.items():
        children.setdefault(proc["ppid"], []).append(pid)
    meta = claude_meta(procs)
    here = (os.environ.get("HERDR_SESSION"), os.environ.get("HERDR_PANE_ID"))
    agents, warnings = [], []
    for sess in sessions:
        sess["reachable"] = False
        if sess["status"] != "running":
            continue
        try:
            listed = herdr_json(sess["name"], "agent", "list")["agents"]
        except (HerdrError, KeyError, TypeError) as exc:
            warnings.append("environment %s unreachable: %s" % (sess["name"], exc))
            continue
        sess["reachable"] = True
        for agent in listed:
            agents.append(build_agent(sess["name"], agent, procs, children, meta, here))
    ancestors = own_ancestors(procs)
    seen = {}
    for a in agents:
        if a["uuid"]:
            seen.setdefault(a["uuid"], []).append(a)
        if a["pid"] in ancestors:
            a["current"] = True  # cs tourne dans cette session, quel que soit l'environnement
    for same in seen.values():
        if len(same) > 1:
            for a in same:
                a["problems"].append("UUID open in several panes")
                a["activity"] = activity(a["herdr_status"], a["claude_status"], a["problems"])
    registry, registry_error = None, None
    try:
        warnings += secure_state()
        registry = load_registry()
    except RegistryError as exc:
        registry_error = str(exc)
    apply_registry(agents, registry)
    blind = any(x["status"] == "running" and not x["reachable"] for x in sessions)
    offline = offline_entries(registry, agents, blind)
    if blind and offline:
        warnings.append("environment unreachable: the state of recorded sessions that are not open is uncertain")
    orphans = find_orphans(procs, children, meta, agents)
    if envs:
        sessions = [s for s in sessions if s["name"] in envs]
        agents = [a for a in agents if a["herdr_session"] in envs]
        if offline is not None:
            offline = [o for o in offline if o["location"].get("herdr_session") in envs]
        orphans = None  # sans lien avec un environnement
    return {"sessions": sessions, "agents": agents, "orphans": orphans, "offline": offline,
            "registry_error": registry_error, "warnings": warnings, "blind": blind,
            "procs": procs, "children": children, "meta": meta}


def own_ancestors(procs):
    out, pid = set(), os.getpid()
    while pid in procs and pid not in out:
        out.add(pid)
        pid = procs[pid]["ppid"]
    return out


def find_orphans(procs, children, meta, agents):
    in_herdr = {a["pid"] for a in agents if a["pid"]}
    herdr_uuids = {a["uuid"] for a in agents if a["uuid"]}
    orphans = []
    for pid, proc in sorted(procs.items()):
        data = meta.get(pid, {})
        # Un pane dont process-info a échoué ne rend pas son claude « hors Herdr ».
        if proc["comm"] != "claude" or pid in in_herdr or data.get("sessionId") in herdr_uuids:
            continue
        orphans.append({"pid": pid, "uuid": data.get("sessionId"),
                        "entrypoint": data.get("entrypoint"),
                        "claude_status": data.get("status"), "cwd": data.get("cwd"),
                        "mem": tree_mem(pid, children)})
    return orphans


# ------------------------------------------------------------------ tris et agrégats

def _desc(value):
    """Clé de tri décroissant, inconnues en dernier."""
    return (value is None, -(value or 0))


SORTS = {
    "ram": lambda a: _desc(a["mem"] and a["mem"][0]),
    "swap": lambda a: _desc(a["mem"] and a["mem"][1]),
    "total": lambda a: _desc(a["mem"] and a["mem"][0] + a["mem"][1]),
    # Les moins récemment utilisées d'abord, les dates inconnues en dernier.
    "human": lambda a: (a["times"]["last_human"] is None, a["times"]["last_human"] or 0),
}


def total(items):
    """{pss_kb, swap_kb, total_kb, unmeasured} ; None si rien n'a pu être mesuré."""
    measured = [i["mem"] for i in items if i["mem"]]
    unmeasured = len(items) - len(measured)
    if items and not measured:
        return {"pss_kb": None, "swap_kb": None, "total_kb": None, "unmeasured": unmeasured}
    pss, swap = sum(m[0] for m in measured), sum(m[1] for m in measured)
    return {"pss_kb": pss, "swap_kb": swap, "total_kb": pss + swap, "unmeasured": unmeasured}


def env_summary(inv):
    rows = []
    for sess in inv["sessions"]:
        row = {"name": sess["name"], "status": sess["status"], "reachable": sess["reachable"],
               "claude_sessions": None, "active": None, "inactive": None, "unknown": None,
               "memory": None, "sleeping": None, "protected": None}
        offline = None if inv["offline"] is None else [
            o for o in inv["offline"] if o["location"].get("herdr_session") == sess["name"]]
        if offline is not None:
            row["sleeping"] = sum(o["state"] == "sleeping" for o in offline)
            if sess["reachable"] or sess["status"] != "running":
                live = [a for a in inv["agents"] if a["herdr_session"] == sess["name"]]
                row["protected"] = sum(bool(x["pinned"]) for x in live + offline)
        if sess["reachable"]:
            claude = [a for a in inv["agents"]
                      if a["herdr_session"] == sess["name"] and a["agent"] == "claude"]
            row.update(claude_sessions=len(claude),
                       active=sum(a["activity"] == "busy" for a in claude),
                       inactive=sum(a["activity"] == "idle" for a in claude),
                       unknown=sum(a["activity"] == "unknown" for a in claude),
                       memory=total(claude))
        rows.append(row)
    return rows


# ------------------------------------------------------------------ JSON

def iso(epoch):
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat(timespec="seconds")


def mem_json(mem):
    if mem is None:
        return {"pss_kb": None, "swap_kb": None, "total_kb": None}
    return {"pss_kb": mem[0], "swap_kb": mem[1], "total_kb": mem[0] + mem[1]}


def agent_json(a):
    """Vue publique d'un agent : jamais l'argv (arguments MCP potentiellement sensibles)."""
    keys = ("herdr_session", "pane_id", "tab_id", "workspace_id", "terminal_id", "agent", "title",
            "uuid", "cwd", "lifecycle", "herdr_status", "claude_status", "activity", "pinned",
            "problems", "pid", "current", "transcript")
    out = {k: a[k] for k in keys}
    out["memory"] = mem_json(a["mem"])
    out["times"] = {k: iso(v) for k, v in a["times"].items()}
    return out


def offline_json(o):
    """Vue publique d'une session enregistrée hors ligne : jamais l'argv."""
    out = {k: o[k] for k in ("uuid", "lifecycle", "state", "pinned", "title", "snapshot_at", "transcript")}
    out["location"] = {k: o["location"].get(k) for k in LOCATION_KEYS}
    out["times"] = {k: iso(v) for k, v in o["times"].items()}
    return out


def orphan_json(o):
    out = {k: o[k] for k in ("pid", "uuid", "entrypoint", "claude_status", "cwd")}
    out["memory"] = mem_json(o["mem"])
    return out


def emit_json(payload):
    payload = dict({"cs_version": __version__,
                    "generated_at": iso(datetime.datetime.now().timestamp())}, **payload)
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


# ------------------------------------------------------------------ texte

def mib(kb):
    return "?" if kb is None else "%d MiB" % (kb // 1024)


def gib(kb):
    return "?" if kb is None else "%.1f GiB" % (kb / 1048576)


def mem_cols(mem):
    if mem is None:
        return ["?", "?", "?"]
    return [mib(mem[0]), mib(mem[1]), mib(mem[0] + mem[1])]


def age(epoch, now):
    if epoch is None:
        return "?"
    s = max(0, now - epoch)
    if s < 3600:
        return "%d min" % (s // 60)
    if s < 48 * 3600:
        return "%d h" % (s // 3600)
    return "%d d" % (s // 86400)


def table(headers, rows, right=()):
    widths = [max(len(str(r[i])) for r in [headers] + rows) for i in range(len(headers))]
    for row in [headers] + rows:
        cells = [str(c).rjust(w) if i in right else str(c).ljust(w)
                 for i, (c, w) in enumerate(zip(row, widths))]
        print("  ".join(cells).rstrip())


def short(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n - 1] + "…"


def note(msg):
    print("cs: %s" % msg, file=sys.stderr)


def print_notes(inv):
    stopped = [s["name"] for s in inv["sessions"] if s["status"] != "running"]
    if stopped:
        note("stopped Herdr environments, skipped: %s" % ", ".join(stopped))
    for w in inv["warnings"]:
        note("warning: %s" % w)
    if inv["registry_error"]:
        note("warning: %s Pins and sleeping states shown as '?'." % inv["registry_error"])


def protection(pinned):
    return "?" if pinned is None else "pinned" if pinned else ""


def total_text(t):
    text = "%s / %s / %s" % (gib(t["pss_kb"]), gib(t["swap_kb"]), gib(t["total_kb"]))
    return text + (" (+%d not measured)" % t["unmeasured"] if t["unmeasured"] and t["pss_kb"] is not None else "")


# ------------------------------------------------------------------ commandes

def cmd_list(args):
    inv = collect(args.env)
    agents = inv["agents"]
    if args.sort:
        agents = sorted(agents, key=SORTS[args.sort])
    offline = inv["offline"]
    if offline is not None and args.sort == "human":
        offline = sorted(offline, key=SORTS["human"])
    if args.json:
        emit_json({"sort": args.sort, "env_filter": args.env, "registry": registry_path(),
                   "registry_error": inv["registry_error"],
                   "sessions": inv["sessions"], "warnings": inv["warnings"],
                   "agents": [agent_json(a) for a in agents],
                   "offline": None if offline is None else [offline_json(o) for o in offline],
                   "orphans": None if inv["orphans"] is None else [orphan_json(o) for o in inv["orphans"]]})
        return EXIT_OK
    print_notes(inv)
    now = datetime.datetime.now().timestamp()
    rows = []
    for a in agents:
        t = a["times"]
        hist = "-" if a["agent"] != "claude" else "yes" if a["transcript"] else "no"
        rows.append([a["herdr_session"], a["pane_id"] + ("*" if a["current"] else ""),
                     a["agent"], a["herdr_status"] or "?", a["claude_status"] or "-",
                     a["activity"], protection(a["pinned"])] + mem_cols(a["mem"]) +
                    [hist, age(t["created"], now), age(t["last_human"], now),
                     age(t["last_activity"], now), short(a["title"], 28), "; ".join(a["problems"])])
    print("Agents in Herdr (%d, all kinds%s)" % (
        len(agents), ", sorted by %s" % args.sort if args.sort else ""))
    table(["ENV", "PANE", "AGENT", "HERDR", "CLAUDE", "ACTIVITY", "PROTECTION", "RAM (PSS)",
           "SWAP (SwapPss)", "PSS+SWAP", "HISTORY", "CREATED", "HUMAN", "TECHNICAL",
           "TITLE", "NOTES"], rows, right=(7, 8, 9, 11, 12, 13))
    print("Ages: CREATED = start of the conversation, HUMAN = last human message,"
          " TECHNICAL = last timestamped entry of the transcript or sub-agents. ? = unavailable.")
    if any(a["current"] for a in agents):
        print("* session running cs")
    if offline is None:
        print("\nRecorded sessions not open: unknown (unreadable registry).")
    elif offline:
        print("\nRecorded sessions not open (%d)" % len(offline))
        table(["STATE", "PROTECTION", "ENV", "PANE", "UUID", "HISTORY", "HUMAN", "TITLE"],
              [[o["lifecycle"], protection(o["pinned"]), o["location"].get("herdr_session") or "?",
                o["location"].get("pane_id") or "?", o["uuid"][:8],
                "yes" if o["transcript"] else "no", age(o["times"]["last_human"], now),
                short(o["title"], 28)] for o in offline], right=(6,))
    if inv["orphans"] is None:
        print("\nClaude processes outside Herdr: not shown with --env.")
    else:
        print("\nClaude processes outside Herdr (%d, reported only)" % len(inv["orphans"]))
        if inv["orphans"]:
            table(["PID", "TYPE", "CLAUDE", "RAM (PSS)", "SWAP (SwapPss)", "PSS+SWAP", "UUID", "CWD"],
                  [[o["pid"], o["entrypoint"] or "?", o["claude_status"] or "?"] + mem_cols(o["mem"]) +
                   [(o["uuid"] or "?")[:8], o["cwd"] or "?"] for o in inv["orphans"]],
                  right=(3, 4, 5))
    return EXIT_OK


def cmd_status(args):
    inv = collect()
    m = meminfo()
    claude = [a for a in inv["agents"] if a["agent"] == "claude"]
    by = {k: [a for a in claude if a["activity"] == k] for k in ("idle", "busy", "unknown")}
    unpinned = [a for a in by["idle"] if a["pinned"] is False]
    totals = {"inactive": total(by["idle"]),
              "inactive_unpinned": None if inv["offline"] is None else total(unpinned),
              "all": total(claude), "orphans": total(inv["orphans"])}
    unsupported = [a for a in inv["agents"] if a["agent"] != "claude"]
    offline = inv["offline"]
    persisted = None if offline is None else {
        "pinned": sum(bool(x["pinned"]) for x in claude + offline),
        "sleeping": sum(o["state"] == "sleeping" for o in offline),
        "exit_pending": sum(o["state"] == "exit-pending" for o in offline),
        "absent": sum(o["lifecycle"] == "absent" for o in offline),
        "unknown": sum(o["lifecycle"] == "unknown" for o in offline)}
    if args.json:
        emit_json({"system": {"mem_total_kb": m["MemTotal"], "mem_available_kb": m["MemAvailable"],
                              "swap_total_kb": m["SwapTotal"],
                              "swap_used_kb": m["SwapTotal"] - m["SwapFree"]},
                   "claude_sessions": len(claude),
                   "by_activity": {"inactive": len(by["idle"]), "active": len(by["busy"]),
                                   "unknown": len(by["unknown"])},
                   "orphans": len(inv["orphans"]), "totals": totals, "registry": persisted,
                   "registry_error": inv["registry_error"],
                   "unsupported": [{"agent": a["agent"], "herdr_session": a["herdr_session"],
                                    "pane_id": a["pane_id"]} for a in unsupported],
                   "warnings": inv["warnings"]})
        return EXIT_OK
    print_notes(inv)
    print("System memory")
    print("  RAM : %s available of %s" % (gib(m["MemAvailable"]), gib(m["MemTotal"])))
    print("  Swap: %s used of %s" % (gib(m["SwapTotal"] - m["SwapFree"]), gib(m["SwapTotal"])))
    print("\nClaude sessions in Herdr: %d (idle %d, busy %d, unknown %d)" % (
        len(claude), len(by["idle"]), len(by["busy"]), len(by["unknown"])))
    if persisted is None:
        print("Unreadable registry: pins and sleeping states unknown.")
    else:
        print("Registry: pinned %d, sleeping %d, exit pending %d, absent %d, unknown state %d" % (
            persisted["pinned"], persisted["sleeping"], persisted["exit_pending"], persisted["absent"],
            persisted["unknown"]))
    rows = []
    unknown_row = {"pss_kb": None, "swap_kb": None, "total_kb": None, "unmeasured": 0}
    for label, t in (("idle", totals["inactive"]),
                     ("idle, not pinned", totals["inactive_unpinned"] or unknown_row),
                     ("all", totals["all"]),
                     ("outside Herdr (%d)" % len(inv["orphans"]), totals["orphans"])):
        rows.append([label, gib(t["pss_kb"]), gib(t["swap_kb"]), gib(t["total_kb"]),
                     t["unmeasured"] or ""])
    table(["", "RAM (PSS)", "SWAP (SwapPss)", "PSS+SWAP", "NOT MEASURED"], rows, right=(1, 2, 3, 4))
    if unsupported:
        print("Unsupported agents: %s" % ", ".join(
            "%s (%s %s)" % (a["agent"], a["herdr_session"], a["pane_id"]) for a in unsupported))
    print("\nClosing a session frees at most its PSS in RAM, immediately.")
    print("The SwapPss part frees swap space, not RAM. PSS+SWAP is not a RAM gain.")
    print("'idle, not pinned' does not mean eligible: cs sleep runs the safety checks.")
    return EXIT_OK




def cmd_env(args):
    inv = collect()
    rows = env_summary(inv)
    if args.json:
        emit_json({"environments": rows, "registry_error": inv["registry_error"],
                   "warnings": inv["warnings"]})
        return EXIT_OK
    for w in inv["warnings"]:
        note("warning: %s" % w)
    if inv["registry_error"]:
        note("warning: %s" % inv["registry_error"])
    show = lambda v: "?" if v is None else v  # noqa: E731
    table(["ENV", "STATE", "CLAUDE", "BUSY", "IDLE", "UNKNOWN", "SLEEPING", "PINNED",
           "RAM (PSS)", "SWAP (SwapPss)", "PSS+SWAP", "NOT MEASURED"],
          [[r["name"], "running" if r["reachable"] else
            "unreachable" if r["status"] == "running" else r["status"],
            show(r["claude_sessions"]), show(r["active"]), show(r["inactive"]), show(r["unknown"]),
            show(r["sleeping"]), show(r["protected"])] +
           ([gib(r["memory"]["pss_kb"]), gib(r["memory"]["swap_kb"]), gib(r["memory"]["total_kb"]),
             r["memory"]["unmeasured"] or ""] if r["memory"] else ["?", "?", "?", ""])
           for r in rows], right=tuple(range(2, 12)))
    print("? = unavailable (environment stopped or unreachable, or unreadable registry).")
    return EXIT_OK


# ------------------------------------------------------------------ arguments de lancement

# Options de `claude` connues (claude --help, 2.1.x). Tout le reste est refusé : un
# argument positionnel serait un prompt initial, renvoyé à chaque reprise.
ARG_VALUE = {"-n", "--name", "--settings", "--model", "--permission-mode", "--fallback-model",
             "--append-system-prompt", "--append-system-prompt-file", "--system-prompt",
             "--system-prompt-file", "--agent", "--agents", "--setting-sources", "--plugin-dir",
             "--effort", "--autocompact", "--debug-file"}
ARG_VARIADIC = {"--mcp-config", "--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools",
                "--disallowed-tools", "--tools", "--betas"}
ARG_BOOL = {"--strict-mcp-config", "--dangerously-skip-permissions",
            "--allow-dangerously-skip-permissions", "--verbose", "--ide", "--chrome", "--no-chrome",
            "--brief", "--bare", "--restricted", "--safe-mode", "--disable-slash-commands",
            "--exclude-dynamic-system-prompt-sections", "--ax-screen-reader", "--allow-account-switch"}
ARG_DROP_OPTIONAL = {"-r", "--resume"}  # valeur facultative
ARG_DROP_BOOL = {"-c", "--continue", "--fork-session"}
ARG_DROP_VALUE = {"--session-id"}


class ArgvError(ValueError):
    pass


def resume_args(argv, uuid):
    """Arguments de reprise : ceux d'origine moins les options de reprise, plus --resume UUID.
    ArgvError (sans jamais citer une valeur) si l'argv n'est pas rejouable avec certitude."""
    if not UUID_RE.match(uuid or ""):
        raise ArgvError("invalid UUID")
    if not (isinstance(argv, list) and argv and all(isinstance(x, str) for x in argv)):
        raise ArgvError("missing or invalid launch arguments")
    if os.path.basename(argv[0]) != "claude":
        raise ArgvError("unexpected launch executable")
    if any(ord(c) < 32 or ord(c) == 127 for tok in argv for c in tok):
        raise ArgvError("control character in an argument")
    out, i = [], 1
    while i < len(argv):
        tok = argv[i]
        name, eq = (tok.partition("=")[0], "=" in tok) if tok.startswith("--") else (tok, False)
        if name in ARG_DROP_BOOL and not eq:
            i += 1
        elif name in ARG_DROP_OPTIONAL:
            i += 1
            if not eq and i < len(argv) and not argv[i].startswith("-"):
                i += 1
        elif name in ARG_DROP_VALUE:
            i += 1 if eq else 2
        elif name in ARG_BOOL and not eq:
            out.append(tok)
            i += 1
        elif name in ARG_VALUE or name in ARG_VARIADIC:
            if eq:
                out.append(tok)
                i += 1
                continue
            j = i + 1
            if name in ARG_VALUE:
                j = min(i + 2, len(argv))
            else:
                while j < len(argv) and not argv[j].startswith("-"):
                    j += 1
            if j == i + 1:
                raise ArgvError("missing value for %s" % name)
            out += argv[i:j]
            i = j
        else:
            raise ArgvError("unsupported launch argument: %s" % (
                name if name.startswith("-") else "positional argument"))
    return out + ["--resume", uuid]


PRIVATE_JSON_OPTS = ("--mcp-config", "--settings")  # acceptent un chemin à la place du JSON


def args_root():
    return os.path.join(state_dir(), "args")


def private_args(args, uuid):
    """(arguments, {chemin: contenu}) : chaque valeur JSON en ligne de --mcp-config ou
    --settings devient le chemin d'un fichier privé, pour qu'aucune n'atteigne l'historique du
    shell ni /proc/PID/cmdline. Le contenu est la valeur exacte ; le nom ne dépend que de la
    position. Une valeur qui est déjà un chemin (cycle suivant) reste telle quelle."""
    out, files, current = [], {}, None

    def stash(option, value):
        if not value.lstrip().startswith("{"):
            return value
        path = os.path.join(args_root(), uuid, "%s-%d.json" % (option[2:], len(files) + 1))
        files[path] = value
        return path

    for tok in args:
        if tok.startswith("-"):
            name, eq, value = tok.partition("=")
            current = name if name in PRIVATE_JSON_OPTS and not eq else None
            out.append(name + "=" + stash(name, value) if eq and name in PRIVATE_JSON_OPTS else tok)
            continue
        out.append(stash(current, tok) if current else tok)  # resume_args exclut les positionnels
    return out, files


FREE_TEXT_OPTS = ("--append-system-prompt", "--system-prompt", "--agents")


def typed_value_options(argv, uuid):
    """Options à texte libre (secret possible) qui restent tapées dans le shell au réveil."""
    try:
        args = resume_args(argv, uuid)
    except ArgvError:
        return []
    return sorted({t.partition("=")[0] for t in args if t.partition("=")[0] in FREE_TEXT_OPTS})


def cited_private_files(args):
    """Chemins de fichiers privés de cs cités par des arguments."""
    root = args_root() + os.sep
    values = [t.partition("=")[2] if t.startswith("-") else t for t in args]
    return [v for v in values if v.startswith(root)]


def private_dir(path):
    """Crée les dossiers 0700 jusqu'à `path` ; refuse un lien symbolique ou un dossier d'un
    autre propriétaire (OSError)."""
    current = state_dir()
    for part in [None] + os.path.relpath(path, current).split(os.sep):
        if part:
            current = os.path.join(current, part)
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(current)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError("%s is not a private cs directory" % current)
        os.chmod(current, 0o700)


def write_private_files(files):
    """Écrit (ou laisse, si identiques) les fichiers d'arguments privés, en 0600."""
    for path, text in files.items():
        private_dir(os.path.dirname(path))
        try:
            with open(path, encoding="utf-8") as fh:
                if fh.read() == text:
                    continue  # droits rétablis par l'appelant
        except FileNotFoundError:
            pass
        write_text_atomic(path, text)


def sweep_private_files(inv, registry):
    """Supprime args/<uuid>/ quand plus rien n'en dépend : aucune entrée de registre, aucun
    processus qui cite l'UUID, inventaire complet. Dans le doute, on garde."""
    removed = []
    if registry is None or inv["blind"] or not os.path.isdir(args_root()):
        return removed
    try:
        check_private_dir(args_root())  # un lien symbolique mènerait rmtree hors de cs
    except RegistryError:
        return removed
    live = {a["uuid"] for a in inv["agents"]}
    for uuid in sorted(os.listdir(args_root())):
        if not UUID_RE.match(uuid) or uuid in live:
            continue
        try:
            with op_lock(uuid):
                if uuid in load_registry()["sessions"] or processes_citing(uuid):
                    continue
                shutil.rmtree(os.path.join(args_root(), uuid))
                removed.append(uuid)
        except (OperationBusy, OSError, RegistryError):
            continue
    return removed


def mask(text, argv):
    """Retire d'un message toute valeur d'argument, entière ou par fragment : un secret
    peut n'être qu'une partie d'un argument JSON (une erreur Herdr pourrait le citer)."""
    pieces = set()
    for tok in (argv or [])[1:]:
        if tok.startswith("-"):
            if "=" not in tok:
                continue
            tok = tok.split("=", 1)[1]  # --option=valeur : seule la valeur est sensible
        pieces.add(tok)
        # Fragments alphanumériques : ils survivent à tout échappement (JSON, shell).
        pieces.update(re.findall(r"[A-Za-z0-9]{4,}", tok))
    for piece in sorted((p for p in pieces if len(p) >= 4), key=len, reverse=True):
        text = text.replace(piece, "<hidden>")
    return text


# ------------------------------------------------------------------ gardes

LATE_CHILD_SECONDS = 60   # enfant lancé après la session : travail de fond probable
QUIET_SECONDS = 60        # transcript et sous-agents sans écriture depuis au moins ce délai
EXIT_TIMEOUT = 30.0       # attente du retour au shell après /exit
VERIFY_TIMEOUT = 15.0     # attente de la session reprise
POLL = 0.5
AGENT_START_TIMEOUT_MS = "60000"
WAKE_SETTLE_SECONDS = int(AGENT_START_TIMEOUT_MS) / 1000 + 60  # au-delà du délai donné à Herdr
EXIT_GRACE_SECONDS = 300  # un /exit plus ancien sans effet est tenu pour non abouti
TERMINAL_RE = re.compile(r"term_[0-9a-f]+\Z")  # forme observée sous Herdr 0.7.5
AGENT_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")  # contrainte de herdr agent start
RULE = "─" * 20  # une règle de la zone de saisie ; celle du haut peut finir par le nom de session
SHELLS = {"bash", "zsh", "sh", "dash", "fish"}


def pause(seconds):
    time.sleep(seconds)


SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
ESC_OTHER_RE = re.compile(r"\x1b(?!\[[0-9;]*m)")  # tout échappement autre qu'un SGR complet


def ansi_lines(screen):
    """[(texte, [atténué par caractère], atténué hérité de la ligne précédente)] d'un rendu
    ANSI, ou None si un échappement n'est pas un SGR complet et compris. L'attribut atténué
    (SGR 2) persiste d'une ligne à l'autre jusqu'à SGR 0, SGR 22 ou un SGR vide ; une
    simple couleur grise ne compte pas."""
    if ESC_OTHER_RE.search(screen or ""):
        return None
    faint, out = False, []
    for raw in (screen or "").split("\n"):
        raw = raw[:-1] if raw.endswith("\r") else raw
        if "\r" in raw:
            return None
        text, flags, pos, inherited = [], [], 0, faint
        for m in list(SGR_RE.finditer(raw)) + [None]:
            seg = raw[pos:m.start() if m else len(raw)]
            text.append(seg)
            flags.extend([faint] * len(seg))
            if m is None:
                break
            pos = m.end()
            codes, i = (m.group(1).split(";") if m.group(1) else ["0"]), 0
            while i < len(codes):
                code = codes[i]
                if code in ("", "0", "22"):
                    faint = False
                elif code == "2":
                    faint = True
                elif code in ("38", "48", "58"):  # couleur étendue : ses paramètres ne sont pas des attributs
                    width = {"5": 2, "2": 4}.get(codes[i + 1] if i + 1 < len(codes) else "")
                    if width is None or i + width >= len(codes):
                        return None
                    i += width
                i += 1
        out.append(("".join(text), flags, inherited))
    return out


def screen_parts(screen):
    """(lignes de la zone de saisie, lignes du pied de page) entre et après les deux
    dernières règles ─, ou None si le rendu est illisible."""
    cells = ansi_lines(screen)
    if cells is None:
        return None
    rules = [i for i, (text, _, _) in enumerate(cells) if text.strip().startswith(RULE)]
    if len(rules) < 2:
        return None
    return cells[rules[-2] + 1:rules[-1]], [text for text, _, _ in cells[rules[-1] + 1:]]


def prompt_box_empty(screen):
    """True si la zone de saisie est vide ou ne contient qu'une suggestion automatique
    (une seule ligne, tout le texte atténué par un SGR 2 posé sur cette ligne), False si
    elle contient du texte saisi, None si elle est introuvable ou ambiguë."""
    parts = screen_parts(screen)
    if parts is None or not parts[0]:
        return None
    box = parts[0]
    first = box[0][0]
    if not first.lstrip().startswith("❯"):
        return None
    if any(inherited for _, _, inherited in box):
        return None  # attribut atténué venu d'avant la zone : portée douteuse
    typed = faint_lines = 0
    for n, (text, flags, _) in enumerate(box):
        start = first.index("❯") + 1 if n == 0 else 0
        marks = [f for ch, f in zip(text[start:], flags[start:]) if not ch.isspace()]
        typed += marks.count(False)
        faint_lines += any(marks)
    if typed:
        return False
    if faint_lines == 0:
        return True
    return True if len(box) == 1 else None  # suggestion sur plusieurs lignes : ambigu


def vim_insert(screen):
    parts = screen_parts(screen)
    return bool(parts) and any(line.strip().startswith("-- INSERT --") for line in parts[1])


MANAGED_SETTINGS = "/etc/claude-code/managed-settings.json"


def vim_mode(cwd, argv):
    """True si le mode vim de Claude Code peut être actif (editorMode « vim » dans un
    réglage lu par Claude), False s'il est exclu, None si un réglage est illisible."""
    paths = [os.path.join(os.path.dirname(CLAUDE_DIR), ".claude.json"),
             os.path.join(CLAUDE_DIR, "settings.json"), MANAGED_SETTINGS]
    d = cwd
    while d:
        paths += [os.path.join(d, ".claude", "settings.json"), os.path.join(d, ".claude", "settings.local.json")]
        d = os.path.dirname(d) if os.path.dirname(d) != d else None
    blobs = []
    for path in paths:
        try:
            with open(path) as fh:
                blobs.append(fh.read())
        except FileNotFoundError:
            continue
        except OSError:
            return None
    toks = list(argv or [])
    for i, tok in enumerate(toks):
        value = tok.split("=", 1)[1] if tok.startswith("--settings=") else \
            (toks[i + 1] if tok == "--settings" and i + 1 < len(toks) else None)
        if value is None:
            continue
        if value.lstrip().startswith("{"):
            blobs.append(value)
            continue
        try:
            with open(os.path.join(cwd or "", os.path.expanduser(value))) as fh:
                blobs.append(fh.read())
        except OSError:
            return None
    for blob in blobs:
        try:
            data = json.loads(blob)
        except ValueError:
            return None
        if isinstance(data, dict) and data.get("editorMode") == "vim":
            return True
    return False


def read_screen(a):
    return run_herdr(a["herdr_session"], "pane", "read", a["pane_id"], "--source", "visible", "--ansi")


def screen_reasons(a, screen):
    """Raisons liées à l'écran : zone de saisie, puis mode vim. Jamais de touche envoyée
    pour changer de mode : un mode normal est un refus."""
    empty = prompt_box_empty(screen)
    if empty is None:
        return ["prompt box unreadable"]
    if not empty:
        return ["text being typed in the prompt box"]
    vim = vim_mode(a.get("cwd"), a.get("argv"))
    if vim is None:
        return ["editor mode cannot be determined (unreadable Claude setting)"]
    if vim and not vim_insert(screen):
        return ["vim mode not in insert mode: /exit would be read as vim commands"]
    return []


def late_children(pid, procs, children):
    """Noms (comm, jamais la ligne de commande) des descendants lancés tardivement."""
    tck = os.sysconf("SC_CLK_TCK") or 100
    root = int(procs[pid]["start"])
    out, stack = [], list(children.get(pid, ()))
    while stack:
        child = stack.pop()
        stack.extend(children.get(child, ()))
        if child in procs and (int(procs[child]["start"]) - root) / tck > LATE_CHILD_SECONDS:
            out.append(procs[child]["comm"])
    return sorted(set(out))


def transcript_age(uuid):
    """Secondes depuis la dernière écriture du transcript ou d'un sous-agent ; None sinon."""
    path = transcript_path(uuid)
    if not path:
        return None
    sub = glob.glob(os.path.join(os.path.splitext(path)[0], "subagents", "*.jsonl"))
    try:
        return time.time() - max(os.path.getmtime(p) for p in [path] + sub)
    except OSError:
        return None


def valid_terminal(terminal_id):
    return isinstance(terminal_id, str) and bool(TERMINAL_RE.match(terminal_id))


def sleep_reasons(a, inv, registry):
    """Toutes les raisons d'interdire la mise en veille ; liste vide = admissible."""
    if a["agent"] != "claude":
        return ["unsupported agent %s" % a["agent"]]
    r = []
    if a["current"]:
        r.append("session running cs")
    if a["pinned"] is None:
        r.append("pin state unknown (unreadable registry)")
    elif a["pinned"]:
        r.append("pinned")
    if a["activity"] != "idle":
        r.append("activity: %s" % a["activity"])
    if not valid_terminal(a["terminal_id"]):
        r.append("missing or invalid terminal id")
    r += a["problems"]
    rec = (registry or {}).get("sessions", {}).get(a["uuid"]) or {}
    if rec.get("state"):
        r.append("operation pending in the registry: %s" % SLEEP_STATES[rec["state"]])
    if not a["transcript"]:
        r.append("no transcript")
    if a["pid"] is None or a["shell_pid"] is None:
        r.append("claude process or pane shell not identified")
    else:
        if a["pid"] == a["shell_pid"]:
            r.append("claude is the pane's shell: /exit would close the pane")
        elif a["ppid"] != a["shell_pid"]:
            r.append("claude was not started directly by the pane's shell")
        if a["pid"] in inv["procs"]:
            late = late_children(a["pid"], inv["procs"], inv["children"])
            if late:
                r.append("child process started after the session: %s" % ", ".join(late))
    if not a["cwd"] or not (a["cwd"] == a["foreground_cwd"] == a["proc_cwd"]):
        r.append("working directory differs between Herdr and the process")
    try:
        resume_args(a["argv"], a["uuid"])
    except ArgvError as exc:
        r.append(str(exc))
    quiet = transcript_age(a["uuid"])
    if quiet is not None and quiet < QUIET_SECONDS:
        r.append("transcript modified %d s ago (minimum %d s)" % (quiet, QUIET_SECONDS))
    if not r:  # lecture d'écran seulement pour une session par ailleurs admissible
        try:
            r += screen_reasons(a, read_screen(a))
        except HerdrError:
            r.append("prompt box unreadable")
    return r


def live_claude_for(uuid, inv):
    """PIDs de processus claude vivants qui portent cette conversation, Herdr ou non."""
    return sorted(pid for pid, data in inv["meta"].items() if data.get("sessionId") == uuid)


def processes_citing(uuid):
    """PIDs (hors cs lui-même) dont la ligne de commande contient l'UUID : un claude en cours
    de démarrage, avant ses métadonnées et sa détection par Herdr, ou un autre cs."""
    found, needle = [], uuid.encode()
    for name in os.listdir(PROC):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            with open(os.path.join(PROC, name, "cmdline"), "rb") as fh:
                if needle in fh.read():
                    found.append(int(name))
        except OSError:
            continue
    return sorted(found)


def wake_absence_proof(uuid, rec):
    """Raisons de NE PAS conclure qu'un réveil n'a rien lancé. Liste vide = absence établie :
    aucun processus ne cite l'UUID, pane revenu nu à l'invite du même terminal, et délai de
    démarrage de Herdr écoulé. Le délai seul ne prouve rien ; il s'ajoute aux deux autres."""
    r, loc = [], rec.get("location") or {}
    cited = processes_citing(uuid)
    if cited:
        r.append("process citing the UUID (pid %s)" % ", ".join(map(str, cited)))
    try:
        st = pane_state(loc.get("herdr_session"), loc.get("pane_id"))
        if st["agent"] or not st["bare_shell"] or st["terminal_id"] != loc.get("terminal_id"):
            r.append("pane not back at the shell prompt")
    except (HerdrError, KeyError, TypeError):
        r.append("pane cannot be checked")
    since = parse_ts(rec.get("wake_requested_at"))
    if since is None or time.time() - since < WAKE_SETTLE_SECONDS:
        r.append("start may still be in progress")
    return r


def pane_state(env, pane):
    """État d'un pane pour le réveil : dict ou HerdrError."""
    info = herdr_json(env, "pane", "get", pane)["pane"]
    proc = herdr_json(env, "pane", "process-info", "--pane", pane)["process_info"]
    fg = proc.get("foreground_processes") or []
    bare = (len(fg) == 1 and fg[0].get("name") in SHELLS and len(fg[0].get("argv") or []) <= 1
            and fg[0].get("pid") == proc.get("shell_pid"))
    return {"terminal_id": info.get("terminal_id"), "cwd": info.get("cwd"),
            "agent": info.get("agent"), "uuid": (info.get("agent_session") or {}).get("value"),
            "bare_shell": bare, "shell_pid": proc.get("shell_pid"), "foreground": fg}


def wake_reasons(uuid, rec, inv):
    r = []
    if rec.get("state") != "sleeping":
        r.append("registry state: %s" % SLEEP_STATES.get(rec.get("state"), "not sleeping"))
    live = [a for a in inv["agents"] if a["uuid"] == uuid]
    if live:
        r.append("already open: %s" % ", ".join("%s:%s" % (a["herdr_session"], a["pane_id"]) for a in live))
    pids = live_claude_for(uuid, inv)
    if pids:
        r.append("a claude process already runs this conversation (pid %s)" % ", ".join(map(str, pids)))
    if inv["blind"]:
        r.append("Herdr environment unreachable: a duplicate cannot be ruled out")
    if not valid_terminal((rec.get("location") or {}).get("terminal_id")):
        r.append("recorded terminal id missing or invalid")
    if not transcript_path(uuid):
        r.append("no transcript")
    try:
        if any(not os.path.isfile(p) for p in cited_private_files(resume_args(rec.get("argv"), uuid))):
            r.append("private cs argument file missing")
    except ArgvError as exc:
        r.append(str(exc))
    loc = rec.get("location") or {}
    env, pane = loc.get("herdr_session"), loc.get("pane_id")
    sess = {s["name"]: s for s in inv["sessions"]}.get(env)
    if not env or not pane:
        r.append("original location unknown")
    elif not sess or not sess["reachable"]:
        r.append("environment %s missing or stopped: nothing is recreated automatically" % env)
    else:
        try:
            st = pane_state(env, pane)
        except (HerdrError, KeyError, TypeError):
            r.append("pane %s:%s not found: nothing is recreated automatically" % (env, pane))
        else:
            if st["terminal_id"] != loc.get("terminal_id"):
                r.append("different terminal (pane reused or Herdr restarted)")
            if st["cwd"] != loc.get("cwd"):
                r.append("pane directory differs from the session's")
            if st["agent"]:
                r.append("pane busy with a %s agent" % st["agent"])
            elif not st["bare_shell"]:
                r.append("pane not at the shell prompt")
        if not wake_agent_name(uuid, rec, inv):
            r.append("no free Herdr agent name in %s" % env)
    return r


def fallback_agent_name(uuid):
    return "cs-" + uuid.replace("-", "")[-29:]


def wake_agent_name(uuid, rec, inv):
    """Nom passé à herdr agent start, qui doit être unique dans l'environnement : le nom
    d'origine s'il est valide et libre, sinon cs- suivi des 29 derniers caractères hexadécimaux de
    l'UUID (limite de 32 caractères de Herdr), propre à la conversation. None si les deux
    sont pris."""
    env = (rec.get("location") or {}).get("herdr_session")
    taken = {a.get("agent_name") for a in inv["agents"] if a["herdr_session"] == env}
    for name in (rec.get("agent_name"), fallback_agent_name(uuid)):
        if name and AGENT_NAME_RE.match(name) and name not in taken:
            return name
    return None


# ------------------------------------------------------------------ verrous d'opération

class OperationBusy(RuntimeError):
    pass


@contextlib.contextmanager
def op_lock(uuid):
    """Verrou non bloquant par session, tenu pendant toute l'opération : un second cs sur la
    même conversation est refusé au lieu de fermer ou rouvrir en double."""
    directory = os.path.join(state_dir(), "ops")
    check_private_dir(state_dir())
    check_private_dir(directory)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(state_dir(), 0o700)
    os.chmod(directory, 0o700)
    fd = os.open(os.path.join(directory, uuid + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationBusy("another cs is already operating on %s" % uuid[:8])
        yield
    finally:
        os.close(fd)


def set_state(uuid, expected, **changes):
    """Transition atomique d'une entrée : refusée si son état n'est plus `expected`.
    state=None efface l'état ; une entrée ni épinglée ni en attente est supprimée."""
    with registry_update() as reg:
        rec = reg["sessions"].get(uuid) or {}
        if rec.get("state") != expected:
            raise OperationBusy("state of %s changed meanwhile (%s)" % (
                uuid[:8], SLEEP_STATES.get(rec.get("state"), "none")))
        rec.update(changes)
        if rec.get("state") is None:
            rec.pop("state", None)
            if not rec.get("pinned"):
                reg["sessions"].pop(uuid, None)
                return
        reg["sessions"][uuid] = rec


# ------------------------------------------------------------------ réconciliation

def reconcile(inv, dry_run):
    """Fait converger les états en attente (interruption, timeout, crash) vers la réalité.
    Ne touche qu'au registre ; une entrée dont l'opération est en cours est laissée."""
    if inv["registry_error"]:
        return []
    registry = load_registry()
    messages = []
    for uuid, rec in sorted(registry["sessions"].items()):
        state = rec.get("state")
        if state not in ("exit-pending", "wake-pending"):
            continue
        live = [a for a in inv["agents"] if a["uuid"] == uuid]
        pids = live_claude_for(uuid, inv)
        if state == "exit-pending":
            # Le processus enregistré fait foi, pas la liste Herdr (détection parfois en retard).
            alive = process_alive(rec["pid"], rec["proc_start"]) if rec.get("pid") and rec.get("proc_start") else None
            since = parse_ts(rec.get("exit_requested_at"))
            if alive is None:
                target, why = "keep", "exit uncertain: recorded process unknown"
            elif alive and (since is None or time.time() - since < EXIT_GRACE_SECONDS):
                target, why = "keep", "exit may still be in progress: state kept"
            elif alive:
                target, why = None, "exit did not happen, session still open: state cleared"
            elif pids:
                target, why = "keep", "another claude process runs this conversation"
            elif live or inv["blind"]:
                target, why = "keep", "process ended but Herdr not up to date yet: state kept"
            else:
                target, why = "sleeping", "exit confirmed afterwards: sleeping"
        else:
            if len(live) == 1 and pids == [live[0]["pid"]]:
                bad = verify_wake(live[0], rec, uuid)
                target, why = ("keep", "wake not verified: %s" % "; ".join(bad)) if bad else \
                    (None, "wake confirmed afterwards")
            elif live or pids or inv["blind"]:
                target, why = "keep", "wake uncertain (duplicate or environment cannot be checked)"
            else:
                doubt = wake_absence_proof(uuid, rec)
                target, why = ("keep", "wake uncertain: %s" % "; ".join(doubt)) if doubt else \
                    ("sleeping", "wake did not complete: sleeping again")
        messages.append("%s: %s" % (uuid[:8], why))
        if dry_run or target == "keep":
            continue
        try:
            with op_lock(uuid):
                set_state(uuid, state, state=target, reconciled_at=now_iso())
        except OperationBusy as exc:
            messages[-1] = "%s: left as is, %s" % (uuid[:8], exc)
    if not dry_run:
        for uuid in sweep_private_files(inv, load_registry()):
            messages.append("%s: private argument files removed (nothing depends on them any more)" % uuid[:8])
    return messages


def verify_location(a, rec):
    """Écarts entre une session ouverte et l'emplacement enregistré."""
    loc, bad = rec.get("location") or {}, []
    for key, label in (("herdr_session", "environment"), ("pane_id", "pane"),
                       ("terminal_id", "terminal"), ("cwd", "directory")):
        if a.get(key) != loc.get(key):
            bad.append("different %s" % label)
    return bad


def verify_wake(a, rec, uuid):
    """verify_location, plus les arguments réellement reçus par le processus : seul le
    chemin de l'exécutable peut légitimement changer. Jamais de valeur dans les messages."""
    bad = verify_location(a, rec)
    actual = a.get("argv")
    try:
        expected = private_args(resume_args(rec.get("argv"), uuid), uuid)[0]
    except ArgvError:
        expected = None
    if not actual or expected is None or os.path.basename(actual[0]) != "claude":
        bad.append("process arguments cannot be checked")
    elif actual[1:] != expected:
        bad.append("process arguments differ from the expected ones")
    return bad


# ------------------------------------------------------------------ mise en veille et réveil

def process_alive(pid, start):
    try:
        with open("%s/%d/stat" % (PROC, pid)) as fh:
            fields = fh.read().rpartition(")")[2].split()
        return fields[19] == start
    except (OSError, IndexError):
        return False


def last_moment_changes(a):
    """Relecture juste avant /exit : agent Herdr inchangé (révision, compteur de changements
    d'état, statut, UUID) et zone de saisie vide. Réduit la fenêtre, sans la supprimer :
    Herdr n'offre pas d'envoi conditionnel à une révision."""
    try:
        agents = herdr_json(a["herdr_session"], "agent", "list").get("agents") or []
        now = next((x for x in agents if x.get("pane_id") == a["pane_id"]), None)
        screen = read_screen(a)
    except HerdrError:
        return ["Herdr unreachable"]
    if now is None or (now.get("agent_session") or {}).get("value") != a["uuid"]:
        return ["session gone from the pane"]
    out = []
    if a["revision"] is None or a["state_change_seq"] is None:
        out.append("Herdr revision unavailable")
    elif (now.get("revision"), now.get("state_change_seq")) != (a["revision"], a["state_change_seq"]):
        out.append("Herdr state changed")
    if now.get("agent_status") != a["herdr_status"]:
        out.append("Herdr status changed")
    out += screen_reasons(a, screen)
    return out


def sleep_one(uuid):
    """-> (ok, message, estimation mémoire). Le registre est écrit avant /exit ; en cas
    d'échec, de timeout ou d'interruption, l'entrée reste en « fermeture en attente »."""
    with op_lock(uuid):
        inv = collect()
        live = [a for a in inv["agents"] if a["uuid"] == uuid]
        registry = load_registry()
        if len(live) != 1:
            return False, "session not found or open several times", None
        a = live[0]
        reasons = sleep_reasons(a, inv, registry)  # revérifié après confirmation
        if reasons:
            return False, "refused at the last check: %s" % "; ".join(reasons), None
        rec = snapshot(a)
        rec.update(proc_cwd=a["proc_cwd"], pid=a["pid"], proc_start=a["proc_start"],
                   shell_pid=a["shell_pid"], mem_at_sleep=mem_json(a["mem"]),
                   state="exit-pending", exit_requested_at=now_iso())
        set_state(uuid, None, **rec)
        env, pane = a["herdr_session"], a["pane_id"]
        changed = last_moment_changes(a)
        if changed:  # rien n'a été envoyé : l'entrée qui vient d'être créée est retirée
            set_state(uuid, "exit-pending", state=None)
            return False, "refused at the last check: %s just before /exit" % "; ".join(changed), None
        try:
            run_herdr(env, "agent", "prompt", pane, "/exit", write=True)
        except HerdrError as exc:
            set_state(uuid, "exit-pending", last_error=mask(str(exc), a["argv"]))
            return False, "sending /exit failed: %s (state kept)" % mask(str(exc), a["argv"]), None
        deadline, why = time.monotonic() + EXIT_TIMEOUT, "timed out"
        while True:
            alive = process_alive(a["pid"], a["proc_start"])
            try:
                st = pane_state(env, pane)
                back = (st["bare_shell"] and st["shell_pid"] == a["shell_pid"]
                        and st["terminal_id"] == a["terminal_id"])
            except (HerdrError, KeyError, TypeError):
                back = False
            if not alive and back:
                set_state(uuid, "exit-pending", state="sleeping", slept_at=now_iso())
                return True, "sleeping (process %d ended, shell back)" % a["pid"], a["mem"]
            why = "claude process still alive" if alive else "pane shell not back"
            if time.monotonic() >= deadline:
                break
            pause(POLL)
        set_state(uuid, "exit-pending", last_error=why)
        return False, "exit not confirmed: %s (state 'exit pending' kept)" % why, None


def wake_one(uuid):
    """-> (ok, message, empreinte observée après réveil). Le registre passe en « réveil en
    attente » avant le lancement et n'est effacé qu'après vérification complète."""
    with op_lock(uuid):
        inv = collect()
        rec = load_registry()["sessions"].get(uuid) or {}
        reasons = wake_reasons(uuid, rec, inv)  # revérifié après confirmation
        if reasons:
            return False, "refused at the last check: %s" % "; ".join(reasons), None
        loc, argv = rec["location"], rec["argv"]
        args, files = private_args(resume_args(argv, uuid), uuid)
        try:
            write_private_files(files)  # avant tout changement d'état : un échec ne lance rien
            for path in cited_private_files(args):  # fichiers d'un cycle précédent : droits rétablis
                private_dir(os.path.dirname(path))
                os.chmod(path, 0o600)
        except OSError as exc:
            return False, "private arguments not written (%s): nothing was started" % (
                exc.strerror or type(exc).__name__), None
        set_state(uuid, "sleeping", state="wake-pending", wake_requested_at=now_iso())
        try:
            name = wake_agent_name(uuid, rec, inv)
            run_herdr(loc["herdr_session"], "agent", "start", name, "--kind", "claude",
                      "--pane", loc["pane_id"], "--timeout", AGENT_START_TIMEOUT_MS, "--", *args,
                      write=True, timeout=int(AGENT_START_TIMEOUT_MS) / 1000 + 30)
        except HerdrError as exc:
            err = mask(str(exc), argv)
            set_state(uuid, "wake-pending", last_error=err)
            return False, "start failed: %s (state 'wake pending' kept)" % err, None
        deadline, bad = time.monotonic() + VERIFY_TIMEOUT, ["session not detected"]
        while True:
            inv = collect()
            live = [a for a in inv["agents"] if a["uuid"] == uuid]
            pids = live_claude_for(uuid, inv)
            if len(live) == 1 and pids == [live[0]["pid"]]:
                bad = verify_wake(live[0], rec, uuid)
                if not bad:
                    set_state(uuid, "wake-pending", state=None, woken_at=now_iso(), last_error=None)
                    return True, "woken in %s:%s (pid %d)" % (
                        loc["herdr_session"], loc["pane_id"], live[0]["pid"]), live[0]["mem"]
            elif len(live) > 1:
                bad = ["UUID open in several panes"]
            if time.monotonic() >= deadline:
                break
            pause(POLL)
        set_state(uuid, "wake-pending", last_error="; ".join(bad))
        return False, "wake not verified: %s (state 'wake pending' kept)" % "; ".join(bad), None


# ------------------------------------------------------------------ commandes sleep / wake / forget

def confirm(question, args):
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise UsageError("cannot confirm without a terminal: run again with --yes")
    return input("%s [y/N] " % question).strip().lower() in ("y", "yes")


def measures_text(before, after, label, estimate, count):
    """Mesures système avant/après, distinctes de l'estimation par processus."""
    lines = ["System measurements (observed)  before       after        change",
             "  RAM available             %10s   %10s   %+.2f GiB" % (
                 gib(before["MemAvailable"]), gib(after["MemAvailable"]),
                 (after["MemAvailable"] - before["MemAvailable"]) / 1048576)]
    used_b, used_a = before["SwapTotal"] - before["SwapFree"], after["SwapTotal"] - after["SwapFree"]
    lines.append("  Swap used                 %10s   %10s   %+.2f GiB" % (
        gib(used_b), gib(used_a), (used_a - used_b) / 1048576))
    lines.append("%s (%d session(s)): RAM (PSS) %s, swap (SwapPss) %s" % (
        label, count, gib(estimate["pss_kb"]), gib(estimate["swap_kb"])))
    lines.append("Observed changes include all system activity; "
                 "the estimate only measures the processes concerned.")
    return "\n".join(lines)


def select_targets(args, inv, wake):
    """UUID demandés : références explicites et/ou --env."""
    uuids = [resolve(r, inv) for r in args.refs or []]
    for env in args.env or []:
        if wake:
            uuids += [o["uuid"] for o in inv["offline"] or []
                      if o["state"] == "sleeping" and o["location"].get("herdr_session") == env]
        else:
            uuids += [a["uuid"] for a in inv["agents"]
                      if a["herdr_session"] == env and a["agent"] == "claude" and a["uuid"]]
    return list(dict.fromkeys(uuids))


def cmd_sleep_wake(args):
    wake = args.cmd == "wake"
    if not args.refs and not args.env:
        raise UsageError("give at least one session or --env NAME")
    inv = collect(args.env)
    if inv["registry_error"]:
        raise RegistryError(inv["registry_error"])
    full = collect() if args.env else inv  # résolution sur tous les environnements
    for msg in reconcile(full, args.dry_run):
        print(("reconciliation (simulated): %s" if args.dry_run else "reconciliation: %s") % msg)
    if not args.dry_run:
        full = collect()
    uuids = select_targets(args, full, wake)
    registry = load_registry()
    eligible, refused, already = [], [], []
    for uuid in uuids:
        live = [a for a in full["agents"] if a["uuid"] == uuid]
        rec = registry["sessions"].get(uuid) or {}
        if wake:
            if live and not rec.get("state"):
                already.append((uuid, "already open"))
                continue
            reasons = wake_reasons(uuid, rec, full)
        else:
            if not live and rec.get("state") == "sleeping":
                already.append((uuid, "already sleeping"))
                continue
            reasons = sleep_reasons(live[0], full, registry) if len(live) == 1 else \
                ["session not found or open several times"]
        (refused if reasons else eligible).append((uuid, reasons))
    verb = "wake" if wake else "sleep"
    for uuid, what in already:
        print("%s: %s" % (what, describe(uuid, full)))
    print("%s: %d eligible, %d refused" % (verb.capitalize(), len(eligible), len(refused)))
    estimate = total([{"mem": None if wake else next(
        (a["mem"] for a in full["agents"] if a["uuid"] == u), None)} for u, _ in eligible])
    if wake:
        regs = [registry["sessions"][u].get("mem_at_sleep") or {} for u, _ in eligible]
        estimate = {"pss_kb": sum(m.get("pss_kb") or 0 for m in regs),
                    "swap_kb": sum(m.get("swap_kb") or 0 for m in regs)}
    for uuid, _ in eligible:
        print("  eligible: %s" % describe(uuid, full))
        if wake:
            n = len(private_args(resume_args(registry["sessions"][uuid]["argv"], uuid), uuid)[1])
            if n:
                print("      %d JSON argument(s) passed through a private file (kept out of the shell history)" % n)
            typed = typed_value_options(registry["sessions"][uuid]["argv"], uuid)
            if typed:
                print("      warning: value(s) of %s typed as is: they will reach "
                      "the shell history" % ", ".join(typed))
    for uuid, reasons in refused:
        print("  refused:  %s" % describe(uuid, full))
        for reason in reasons:
            print("      - %s" % reason)
    if eligible:
        print("Estimate %s: RAM (PSS) %s, swap (SwapPss) %s" % (
            "at sleep time" if wake else "for the processes concerned",
            gib(estimate["pss_kb"]), gib(estimate["swap_kb"])))
    explicit_refusal = bool(args.refs) and bool(refused)
    if args.dry_run:
        print("Dry run: nothing done to Herdr, Claude Code or the registry.")
        return EXIT_OK
    if not eligible:
        return EXIT_ERROR if explicit_refusal else EXIT_OK
    if not confirm("%s %d session(s)?" % ("Wake" if wake else "Put to sleep", len(eligible)), args):
        print("Cancelled: nothing was done.")
        return EXIT_OK
    before = meminfo()
    failures, done = 0, []
    for uuid, _ in eligible:
        try:
            ok, msg, mem = (wake_one if wake else sleep_one)(uuid)
        except (OperationBusy, ArgvError) as exc:
            ok, msg, mem = False, str(exc), None
        print("%s %s: %s" % ("OK  " if ok else "FAIL", describe(uuid, full), msg))
        if ok:
            done.append({"mem": mem})
        else:
            failures += 1
    try:
        after = meminfo()
    except OSError:  # l'action a eu lieu : ne pas laisser croire le contraire
        after = None
    if done and after is None:
        print("\nSystem measurements unavailable after the operation (/proc/meminfo unreadable).")
    elif done:
        print()
        print(measures_text(before, after, "Footprint observed after wake" if wake else
                            "Estimated freed", total(done), len(done)))
    return EXIT_ERROR if failures or explicit_refusal else EXIT_OK


def forget_refusal(uuid, rec):
    """Raison de ne pas oublier une entrée, ou None. Une opération en cours ou un état
    incertain se résout par réconciliation (cs sleep/wake), jamais en effaçant la trace."""
    if rec is None:
        return "not in the registry"
    if rec.get("state") in ("exit-pending", "wake-pending"):
        return ("uncertain state (%s): run cs %s again to reconcile" % (
            SLEEP_STATES[rec["state"]], "sleep" if rec["state"] == "exit-pending" else "wake"))
    return None


def forget_consequences(rec):
    out = []
    if rec.get("state") == "sleeping":
        out.append("cs will no longer be able to wake it (location and launch arguments lost); "
                   "the conversation stays in ~/.claude/projects and can be resumed by hand "
                   "with claude --resume UUID")
    if rec.get("pinned"):
        out.append("the protection against sleep is removed")
    return out or ["no useful information lost"]


def cmd_forget(args):
    inv = collect()
    if inv["registry_error"]:
        raise RegistryError(inv["registry_error"])
    uuids = list(dict.fromkeys(resolve(r, inv) for r in args.refs))
    registry = load_registry()
    targets, refused = [], 0
    for uuid in uuids:
        rec = registry["sessions"].get(uuid)
        why = forget_refusal(uuid, rec)
        if why:
            refused += 1
            print("refused:  %s\n    - %s" % (describe(uuid, inv), why))
            continue
        targets.append(uuid)
        print("to forget: %s" % describe(uuid, inv))
        for line in forget_consequences(rec):
            print("    - %s" % line)
    if targets:
        print("Only the cs registry entry is removed: nothing changes in Herdr, "
              "in Claude processes or in transcripts.")
    if not targets or not confirm("Forget %d entry(ies)?" % len(targets), args):
        if targets:
            print("Cancelled: nothing was changed.")
        return EXIT_ERROR if refused else EXIT_OK
    for uuid in targets:
        try:
            with op_lock(uuid), registry_update() as reg:
                why = forget_refusal(uuid, reg["sessions"].get(uuid))  # revérifié après confirmation
                if not why:
                    del reg["sessions"][uuid]
        except OperationBusy as exc:
            why = str(exc)
        if why:
            refused += 1
            print("refused at the last check: %s: %s" % (uuid[:8], why))
        else:
            print("forgotten: %s" % uuid[:8])
    return EXIT_ERROR if refused else EXIT_OK


# ------------------------------------------------------------------ menu interactif

MENU_ACTIONS = {"s": ("sleep", "put to sleep"), "w": ("wake", "wake"),
                "p": ("pin", "pin"), "u": ("unpin", "unpin")}


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def menu_rows(inv):
    """Sessions Claude ouvertes (plus gourmandes d'abord), puis sessions enregistrées non
    ouvertes (en veille, épinglées…), plus récemment utilisées d'abord."""
    now, rows = time.time(), []
    claude = [a for a in inv["agents"] if a["agent"] == "claude" and a["uuid"]]
    for a in sorted(claude, key=lambda a: -sum(a["mem"] or (0, 0))):
        state = "pinned" if a["pinned"] else a["activity"]
        rows.append({"uuid": a["uuid"], "where": "%s:%s" % (a["herdr_session"], a["pane_id"]),
                     "state": state + (" (cs)" if a["current"] else ""),
                     "project": os.path.basename(a["cwd"] or "") or "?", "title": a["title"],
                     "human": age(a["times"]["last_human"], now),
                     "ram": mib(a["mem"][0]) if a["mem"] else "?", "swap": mib(a["mem"][1]) if a["mem"] else "?"})
    offline = sorted(inv["offline"] or [], key=lambda o: -(o["times"]["last_human"] or 0))
    for o in offline:
        loc = o["location"]
        rows.append({"uuid": o["uuid"], "where": "%s:%s" % (loc.get("herdr_session"), loc.get("pane_id")),
                     "state": o["lifecycle"] + (", pinned" if o["pinned"] else ""),
                     "project": os.path.basename(loc.get("cwd") or "") or "?", "title": o["title"],
                     "human": age(o["times"]["last_human"], now), "ram": "-", "swap": "-"})
    return rows


def parse_numbers(text, count):
    """« 1 3 5-7 » -> [1, 3, 5, 6, 7] ; None si vide ou si un numéro est invalide."""
    out = []
    for tok in text.replace(",", " ").split():
        lo, sep, hi = tok.partition("-")
        if not lo.isdigit() or (sep and not hi.isdigit()):
            return None
        first, last = int(lo), int(hi) if sep else int(lo)
        if not 1 <= first <= last <= count:
            return None
        out += range(first, last + 1)
    return list(dict.fromkeys(out)) or None


def cmd_menu(args):
    if not interactive():
        raise UsageError("the menu needs a terminal; use the subcommands (cs --help)")
    if not getattr(args, "simple", False) and tui_possible():
        try:
            return run_tui(args)
        except TuiUnavailable as exc:
            note("full-screen view unavailable (%s): numbered menu" % exc)
    return numbered_menu(args)


def numbered_menu(args):
    """Menu numéroté : chaque action passe par la commande directe correspondante, donc par
    les mêmes contrôles, le même récapitulatif et la même confirmation."""
    while True:
        inv = collect(args.env)  # --env : seules les sessions de ces environnements sont proposées
        if inv["registry_error"]:
            raise RegistryError(inv["registry_error"])
        rows = menu_rows(inv)
        print()
        table(["#", "SESSION", "STATE", "PROJECT", "TITLE", "HUMAN", "RAM", "SWAP"],
              [[i + 1, r["where"], r["state"], short(r["project"], 20), short(r["title"], 40),
                r["human"], r["ram"], r["swap"]] for i, r in enumerate(rows)], right=(0, 5, 6, 7))
        m = meminfo()
        print("Memory: RAM available %s, swap used %s" % (
            gib(m["MemAvailable"]), gib(m["SwapTotal"] - m["SwapFree"])))
        try:
            choice = input("Action — s sleep, w wake, p pin, u unpin, "
                           "r refresh, q quit: ").strip().lower()
            if choice in ("", "q"):
                return EXIT_OK
            if choice == "r":
                continue
            if choice not in MENU_ACTIONS:
                print("Unknown action: nothing was done.")
                continue
            cmd, label = MENU_ACTIONS[choice]
            nums = parse_numbers(input("Numbers to %s (e.g. 1 3 5-7, empty to cancel): " % label), len(rows))
        except EOFError:
            return EXIT_OK
        if nums is None:
            print("No valid selection: nothing was done.")
            continue
        try:
            run_action(cmd, [rows[i - 1] for i in nums])
        except EOFError:
            return EXIT_OK


def run_action(cmd, rows):
    """Exécute une action du menu par la commande directe : mêmes contrôles, même
    récapitulatif, même confirmation. EOFError remonte à l'appelant."""
    ns = argparse.Namespace(cmd=cmd, refs=[r["uuid"] for r in rows], env=None, dry_run=False, yes=False)
    try:
        if cmd in ("pin", "unpin"):
            print("To %s:" % dict(MENU_ACTIONS.values())[cmd])
            for r in rows:
                print("  %s  %s" % (r["where"], short(r["title"], 50)))
            if not confirm("Confirm?", ns):
                print("Cancelled: nothing was changed.")
                return
            cmd_pin(ns)
        else:
            cmd_sleep_wake(ns)  # récapitulatif, contrôles et confirmation de la commande directe
    except (UsageError, HerdrError, RegistryError, OperationBusy) as exc:
        print("cs: %s" % exc)


# ------------------------------------------------------------------ interface plein écran

TUI_MIN = (80, 15)  # colonnes, lignes
ACTIVITY_LABELS = {"busy": "Busy", "idle": "Idle", "unknown": "Unknown"}
# catégorie d'affichage -> (symbole, libellé par défaut) ; la couleur suit la catégorie
CATEGORIES = {"ok": "○", "busy": "●", "pinned": "◆", "refused": "⊘", "asleep": "◌"}


class TuiUnavailable(Exception):
    pass


def tui_possible():
    cols, lines = shutil.get_terminal_size((0, 0))
    return os.environ.get("TERM", "dumb") not in ("dumb", "") and cols >= TUI_MIN[0] and lines >= TUI_MIN[1]


def tui_rows(inv, registry):
    """Lignes de la TUI. Activité, protection et admissibilité restent trois champs
    distincts ; seul `display` les combine, pour l'affichage."""
    now, rows = time.time(), []
    claude = [a for a in inv["agents"] if a["agent"] == "claude" and a["uuid"]]
    for a in sorted(claude, key=lambda a: -sum(a["mem"] or (0, 0))):
        rows.append({"uuid": a["uuid"], "env": a["herdr_session"], "where": "%s:%s" % (a["herdr_session"], a["pane_id"]),
                     "project": os.path.basename(a["cwd"] or "") or "?", "title": a["title"],
                     "last_msg": age(a["times"]["last_human"], now), "mem": a["mem"], "open": True,
                     "lifecycle": "open", "activity": a["activity"], "pinned": bool(a["pinned"]),
                     "action": "sleep", "reasons": sleep_reasons(a, inv, registry)})
    for o in sorted(inv["offline"] or [], key=lambda o: -(o["times"]["last_human"] or 0)):
        loc = o["location"]
        rows.append({"uuid": o["uuid"], "env": loc.get("herdr_session"),
                     "where": "%s:%s" % (loc.get("herdr_session"), loc.get("pane_id")),
                     "project": os.path.basename(loc.get("cwd") or "") or "?", "title": o["title"],
                     "last_msg": age(o["times"]["last_human"], now), "mem": None, "open": False,
                     "lifecycle": o["lifecycle"], "activity": None, "pinned": o["pinned"], "action": "wake",
                     "reasons": wake_reasons(o["uuid"], registry["sessions"][o["uuid"]], inv)})
    for r in rows:
        r["display"] = row_display(r)
    return rows


def row_display(r):
    """(catégorie, libellé) affichés ; ne modifie aucun des trois champs sources."""
    if not r["open"]:
        label = r["lifecycle"].capitalize()
        return ("asleep" if not r["reasons"] else "refused"), label + (" ◆" if r["pinned"] else "")
    if r["pinned"]:
        return "pinned", "Pinned"
    if r["activity"] != "idle":
        return "busy", ACTIVITY_LABELS.get(r["activity"], "Unknown")
    if r["reasons"]:
        return "refused", "Not eligible"
    return "ok", "Idle"


def tui_columns(width):
    """Colonnes (titre, largeur, alignement à droite) selon la largeur : PROJET puis TOTAL
    disparaissent en premier ; TITRE prend le reste."""
    fixed = [("", 4, False), ("SESSION", 18, False), ("STATE", 16, False), ("PROJECT", 18, False),
             ("TITLE", 0, False), ("LAST MSG", 11, True), ("RAM", 7, True), ("SWAP", 7, True), ("TOTAL", 8, True)]
    for drop in ([], ["PROJECT"], ["PROJECT", "TOTAL"]):
        cols = [c for c in fixed if c[0] not in drop]
        rest = width - 1 - sum(w for _, w, _ in cols) - (len(cols) - 1)
        if rest >= (24 if drop != ["PROJECT", "TOTAL"] else 10):
            return [(n, w or rest, r) for n, w, r in cols]
    return [(n, w or 10, r) for n, w, r in cols]


def row_cells(r, selected):
    mem = r["mem"]
    mark = " [x]" if selected else (" [ ]" if not r["reasons"] else "  · ")  # 1re colonne : curseur ▶
    return {"": mark, "SESSION": r["where"], "STATE": "%s %s" % (CATEGORIES[r["display"][0]], r["display"][1]),
            "PROJECT": r["project"], "TITLE": r["title"], "LAST MSG": r["last_msg"],
            "RAM": mib(mem[0]) if mem else "-", "SWAP": mib(mem[1]) if mem else "-",
            "TOTAL": mib(mem[0] + mem[1]) if mem else "-"}


def fit(text, width, right=False):
    text = short(str(text), width) if width > 0 else ""
    return text.rjust(width) if right else text.ljust(width)


class TuiState:
    def __init__(self, envs):
        self.rows, self.envs, self.env = [], envs, None
        self.cursor, self.top, self.selected = 0, 0, set()
        self.choices, self.choice, self.message = None, 0, ""

    def visible(self):
        return [r for r in self.rows if self.env is None or r["env"] == self.env]

    def set_rows(self, rows):
        self.rows = rows
        keep = {r["uuid"] for r in self.visible() if not r["reasons"]}
        self.selected &= keep  # une session devenue non admissible n'est plus cochée
        self.cursor = min(self.cursor, max(0, len(self.visible()) - 1))


def tui_key(st, key):
    """Applique une touche. Renvoie None (rester), ("quit",), ("refresh",) ou
    ("run", commande, [lignes]). Ne modifie rien hors de `st`."""
    rows = st.visible()
    st.message = ""
    if st.choices is not None:  # barre d'action ouverte
        if key in (curses.KEY_LEFT, curses.KEY_UP):
            st.choice = max(0, st.choice - 1)
        elif key in (curses.KEY_RIGHT, curses.KEY_DOWN, 9):
            st.choice = min(len(st.choices) - 1, st.choice + 1)
        elif key in (10, 13, curses.KEY_ENTER):
            label, cmd, chosen = st.choices[st.choice]
            st.choices = None
            if cmd:
                st.selected -= {r["uuid"] for r in chosen}
                return ("run", cmd, chosen)
        elif key in (27, ord("q")):
            st.choices = None
        return None
    if key in (curses.KEY_UP, ord("k")):
        st.cursor = max(0, st.cursor - 1)
    elif key in (curses.KEY_DOWN, ord("j")):
        st.cursor = min(len(rows) - 1, st.cursor + 1) if rows else 0
    elif key == curses.KEY_PPAGE:
        st.cursor = max(0, st.cursor - 10)
    elif key == curses.KEY_NPAGE:
        st.cursor = min(len(rows) - 1, st.cursor + 10) if rows else 0
    elif key == curses.KEY_HOME:
        st.cursor = 0
    elif key == curses.KEY_END:
        st.cursor = max(0, len(rows) - 1)
    elif key == ord(" ") and rows:
        r = rows[st.cursor]
        if r["reasons"]:
            st.message = "cannot be selected: " + "; ".join(r["reasons"])
        else:
            st.selected ^= {r["uuid"]}
            st.cursor = min(len(rows) - 1, st.cursor + 1)
    elif key in (10, 13, curses.KEY_ENTER) and rows:
        chosen = [r for r in rows if r["uuid"] in st.selected]
        if not chosen:
            r = rows[st.cursor]
            if r["reasons"]:
                st.message = "nothing to confirm: select sessions with Space"
                return None
            chosen = [r]
        sleep = [r for r in chosen if r["action"] == "sleep"]
        wake = [r for r in chosen if r["action"] == "wake"]
        st.choices = ([("Sleep (%d)" % len(sleep), "sleep", sleep)] if sleep else []) + \
                     ([("Wake (%d)" % len(wake), "wake", wake)] if wake else []) + [("Cancel", None, [])]
        st.choice = 0
    elif key == ord("p") and rows:
        r = rows[st.cursor]
        return ("run", "unpin" if r["pinned"] else "pin", [r])
    elif key in (ord("e"), ord("E")) and st.envs:
        ring = [None] + st.envs
        st.env = ring[(ring.index(st.env) + (1 if key == ord("e") else -1)) % len(ring)]
        st.selected, st.cursor, st.top = set(), 0, 0
    elif key == ord("r"):
        return ("refresh",)
    elif key == ord("q"):
        return ("quit",)
    elif key == 27:
        if st.selected:
            st.selected = set()
        else:
            return ("quit",)
    elif key == ord("?"):
        st.message = "Space selects, Enter confirms, p pins/unpins, e/E changes environment"
    return None


def tui_draw(scr, st, mem, colors):
    """Dessine l'état. `colors` : {catégorie: attribut} (vide sans couleur)."""
    height, width = scr.getmaxyx()
    scr.erase()
    put = lambda y, x, text, attr=0: scr.addnstr(y, x, text, max(0, width - 1 - x), attr)
    envs = "  ".join(("[%s]" % e) if e == st.env else e for e in ["all"] + st.envs)
    envs = envs.replace("all", "[all]", 1) if st.env is None else envs
    head = "cs — Claude sessions   Env: %s" % envs
    put(0, 0, head, curses.A_BOLD)
    info = "RAM free %s · swap used %s" % (gib(mem["MemAvailable"]), gib(mem["SwapTotal"] - mem["SwapFree"]))
    if len(head) + 3 + len(info) < width:  # sinon l'indicateur masquerait les environnements
        put(0, width - 1 - len(info), info)
    cols = tui_columns(width)
    line = lambda cells: " ".join(fit(cells[n], w, r) for n, w, r in cols)
    put(1, 0, line({n: n for n, _, _ in cols}), curses.A_UNDERLINE)
    rows = st.visible()
    body = height - 6
    st.top = min(max(st.top, st.cursor - body + 1), st.cursor) if rows else 0
    y, n_open = 2, sum(r["open"] for r in rows)
    for i in range(st.top, min(len(rows), st.top + body)):
        r = rows[i]
        if i == 0 or rows[i - 1]["open"] != r["open"]:
            if y >= 2 + body:
                break
            title = "── Open (%d) " % n_open if r["open"] else "── Sleeping (%d) " % (len(rows) - n_open)
            put(y, 0, title + "─" * max(0, width - 2 - len(title)), curses.A_DIM)
            y += 1
            if y >= 2 + body:
                break
        attr = colors.get(r["display"][0], 0) | (curses.A_REVERSE if i == st.cursor else 0)
        put(y, 0, ("▶" if i == st.cursor else " ") + line(row_cells(r, r["uuid"] in st.selected))[1:], attr)
        y += 1
    if not rows:
        put(3, 2, "No session in this environment.")
    sel = [r for r in rows if r["uuid"] in st.selected]
    ram = sum(r["mem"][0] for r in sel if r["mem"])
    swap = sum(r["mem"][1] for r in sel if r["mem"])
    opened = [r["mem"] for r in rows if r["mem"]]
    put(height - 4, 0, "─" * (width - 1), curses.A_DIM)
    first = lambda *texts: next((t for t in texts if len(t) < width), texts[-1])  # variante qui tient
    selection = "Selected: %d · RAM %s · swap %s · total %s" % (len(sel), mib(ram), mib(swap), mib(ram + swap))
    put(height - 3, 0, first(selection + "      Open: RAM %s · swap %s · total %s" % (
        gib(sum(m[0] for m in opened)), gib(sum(m[1] for m in opened)), gib(sum(m[0] + m[1] for m in opened))),
        selection + "   Open: %s" % gib(sum(m[0] + m[1] for m in opened)), selection))
    if st.choices is not None:
        put(height - 2, 0, "Action: ")
        x = 8
        for i, (label, _, _) in enumerate(st.choices):
            put(height - 2, x, " %s " % label, curses.A_REVERSE if i == st.choice else 0)
            x += len(label) + 3
        put(height - 1, 0, "←→ choose   Enter confirm   Esc cancel")
    else:
        cur, why, attr = rows[st.cursor] if rows else None, st.message, 0
        if not why and cur and cur["reasons"]:
            why, attr = "%s: %s" % (cur["where"], "; ".join(cur["reasons"])), colors.get("refused", 0)
        elif not why and cur:
            why = "%s: eligible for %s" % (cur["where"], "sleep" if cur["open"] else "wake")
        put(height - 2, 0, "↳ " + why, attr)
        put(height - 1, 0, first("↑↓ move  Space select  Enter confirm  p pin  e/E environment  "
                                 "r refresh  ? help  q/Esc quit",
                                 "↑↓ Space select  Enter confirm  p pin  e/E env  r refresh  q quit",
                                 "↑↓ Space Enter p e/E r ? q"), curses.A_DIM)
    scr.refresh()


def tui_loop(scr, st, mem):
    """Boucle curses : renvoie la décision de tui_key qui fait sortir de l'écran."""
    colors = {}
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        for i, (cat, fg) in enumerate((("busy", curses.COLOR_YELLOW), ("pinned", curses.COLOR_MAGENTA),
                                       ("refused", curses.COLOR_RED)), 1):
            curses.init_pair(i, fg, -1)
            colors[cat] = curses.color_pair(i)
        colors["asleep"] = curses.A_DIM
    scr.keypad(True)
    while True:
        tui_draw(scr, st, mem, colors)
        key = scr.getch()
        if key == curses.KEY_RESIZE:
            continue
        decision = tui_key(st, key)
        if decision:
            return decision


def run_tui(args):
    os.environ.setdefault("ESCDELAY", "25")  # Échap immédiat ; lu par initscr
    st = None
    while True:
        print("cs: reading sessions and checking eligibility…", flush=True)
        inv = collect(args.env)
        if inv["registry_error"]:
            raise RegistryError(inv["registry_error"])
        registry = load_registry()
        rows = tui_rows(inv, registry)
        if st is None:
            st = TuiState(sorted({r["env"] for r in rows if r["env"]}))
        st.set_rows(rows)
        try:
            decision = curses.wrapper(tui_loop, st, meminfo())
        except curses.error as exc:
            raise TuiUnavailable(str(exc) or "curses error")
        if decision[0] == "quit":
            return EXIT_OK
        if decision[0] == "run":
            try:
                run_action(decision[1], decision[2])
                input("\nPress Enter to return to the list… ")
            except EOFError:
                return EXIT_OK


def describe(uuid, inv):
    for a in inv["agents"]:
        if a["uuid"] == uuid:
            return "%s:%s %s \"%s\"" % (a["herdr_session"], a["pane_id"], uuid[:8], short(a["title"], 40))
    for o in inv["offline"] or []:
        if o["uuid"] == uuid:
            return "%s (%s, %s:%s) \"%s\"" % (uuid[:8], o["lifecycle"], o["location"].get("herdr_session"),
                                           o["location"].get("pane_id"), short(o["title"], 40))
    return uuid[:8]


def resolve(ref, inv):
    """Une référence -> un UUID, ou UsageError. Formes : UUID complet, préfixe d'UUID
    (au moins 4 caractères), ENV:PANE, ou PANE s'il n'existe que dans un environnement."""
    claude = [a for a in inv["agents"] if a["agent"] == "claude"]
    known = {a["uuid"] for a in claude} | {o["uuid"] for o in inv["offline"] or []}
    known = {u for u in known if u and UUID_RE.match(u)}
    matched = {a["uuid"] for a in claude
               if ref in ("%s:%s" % (a["herdr_session"], a["pane_id"]), a["pane_id"])}
    low = ref.lower()
    matched |= {u for u in known if u == low or (len(low) >= 4 and u.startswith(low))}
    matched = {u for u in matched if u in known}
    if not matched:
        raise UsageError("no Claude session matches '%s'" % ref)
    if len(matched) > 1:
        raise UsageError("'%s' is ambiguous, choose among: %s" % (
            ref, "; ".join(describe(u, inv) for u in sorted(matched))))
    return matched.pop()


def cmd_pin(args):
    inv = collect()
    if inv["registry_error"]:
        raise RegistryError(inv["registry_error"])
    uuids = list(dict.fromkeys(resolve(r, inv) for r in args.refs))  # tout ou rien
    live = {a["uuid"]: a for a in inv["agents"] if a["agent"] == "claude"}
    pin = args.cmd == "pin"
    done = []
    with registry_update() as reg:
        sessions = reg["sessions"]
        for uuid in uuids:
            rec = sessions.get(uuid)
            if pin:
                if rec and rec.get("pinned"):
                    done.append(("already pinned", uuid))
                    continue
                rec = rec or {}
                if uuid in live and rec.get("state") not in SLEEP_STATES:
                    rec.update(snapshot(live[uuid]))  # jamais sur une session en veille
                rec.update(pinned=True, pinned_at=now_iso())
                sessions[uuid] = rec
                done.append(("pinned", uuid))
            else:
                if not rec or not rec.get("pinned"):
                    done.append(("was not pinned", uuid))
                    continue
                rec["pinned"] = False
                rec.pop("pinned_at", None)
                if rec.get("state") not in SLEEP_STATES:
                    del sessions[uuid]  # rien d'autre à garder
                done.append(("unpinned", uuid))
    for what, uuid in done:
        print("%s: %s" % (what, describe(uuid, inv)))
    return EXIT_OK


# ------------------------------------------------------------------ CLI

MAIN_EPILOG = """\
examples:
  cs                          interactive menu (in a terminal; otherwise same as cs list)
  cs list                     every Claude session, its state and its memory
  cs list --sort ram          biggest RAM users first
  cs list --sort human        least recently used first
  cs env                      overview per Herdr environment
  cs status                   system memory and the share used by Claude sessions
  cs sleep --env work --dry-run   what would be put to sleep, and why not the rest
  cs sleep work:w2:p1         cleanly close a session (/exit) to free its memory
  cs wake 3f2a9c1e            resume it in its original pane
  cs pin work:w2:p1           protect a session from ever being put to sleep
  cs unpin 3f2a9c1e           remove that protection (UUID prefix)
  cs list --json | jq .       JSON output for scripts

list, status and env change nothing (except restoring too-open rights on cs state).
pin, unpin and forget only write to the cs registry:
${XDG_STATE_HOME:-~/.local/state}/cs/sessions.json. sleep and wake act on Herdr (/exit,
resume) after confirmation; --dry-run never acts.
Help for one command: cs <command> --help
"""

MENU_EPILOG = """\
What it does:
  Shows open Claude sessions (biggest first), then sleeping sessions, with
  environment:pane, state, title, last human message, RAM and swap. You select sessions
  and pick an action. Each action runs the matching direct command (sleep, wake, pin,
  unpin): same checks, same summary, same confirmation. Nothing changes without
  confirmation. Full-screen view by default; --simple gives a numbered menu.

numbered menu input:
  s then 3 5-7      put sessions 3, 5, 6 and 7 to sleep
  w then 12         wake session 12
  p then 2          pin session 2
  r                 refresh the list;  q or Enter: quit
"""

LIST_EPILOG = """\
What it does:
  Discovers running Herdr environments, lists their agents and, for each Claude
  session, shows its activity (fail-closed: "idle" only if Herdr and Claude both say
  idle), its memory (PSS, SwapPss, sum), whether its transcript exists, and three ages:
  start of the conversation, last human message, last technical activity. Also reports
  Claude processes running outside Herdr.

examples:
  cs list                             full inventory
  cs list --sort total                by RAM + swap footprint, biggest first
  cs list --sort human                sessions forgotten the longest first
  cs list --env default               one environment
  cs list --env default --env list    several environments
  cs list --json --sort ram           sorted JSON, for scripts

The PROTECTION column shows pinned sessions. A section lists recorded sessions that are
no longer running (sleeping, exit pending, absent).
"""

PIN_EPILOG = """\
What it does:
  Pins one or more Claude sessions: a pinned session is never put to sleep, neither
  alone nor with --env. The identity kept is the Claude UUID: the protection survives
  process restarts and pane changes. A snapshot of the location and launch is kept in
  the registry (0600), never displayed. An ambiguous or unknown reference changes
  nothing.

accepted references:
  full UUID or prefix of at least 4 characters      3f2a9c1e
  ENV:PANE                                          work:w2:p1
  PANE alone, if it exists in only one environment  w4:p1

examples:
  cs pin work:w2:p1                       protect the session in this pane
  cs pin 3f2a9c1e default:w1:p1           several sessions at once
  cs list | grep pinned                   see protected sessions
"""

SLEEP_EPILOG = """\
What it does:
  Cleanly closes idle Claude sessions to free their memory, without closing their
  pane: first records what is needed to resume them, sends /exit (never kill), then
  checks that the process is gone and that the pane's shell is back. A session is only
  declared sleeping after that check.

  Refused, with the reason: pinned, busy or unknown state, the session running cs,
  UUID open in several panes, child process started after the session, transcript
  modified less than 60 s ago, text being typed, launch arguments that cannot be
  replayed, claude not started directly by the pane's shell.
  Everything is checked again right before acting, after confirmation. --yes only
  skips the question: a refused session stays refused.

examples:
  cs sleep --env work --dry-run           dry run: eligible sessions and refusal reasons
  cs sleep work:w2:p1                     one session, with confirmation
  cs sleep 3f2a9c1e default:w1:p1         several sessions
  cs sleep --env work                     every eligible session of an environment
  cs sleep --env work --yes               no question (scripts); every check still applies
"""

WAKE_EPILOG = """\
What it does:
  Resumes sleeping sessions in their original pane with their launch arguments,
  replacing previous resume options with --resume UUID. Checks before: no other
  instance of the conversation, same pane, same terminal, same directory, pane at the
  shell prompt. Checks after: UUID, pane, terminal, directory, arguments.
  A pane or environment that is gone is never recreated: the command refuses and
  explains why.

examples:
  cs wake 3f2a9c1e                        resume one session (UUID prefix)
  cs wake --env work --dry-run            what would be resumed, and what blocks
  cs wake --env work                      resume every sleeping session of an environment
  cs list                                 sleeping sessions are listed at the end
"""

FORGET_EPILOG = """\
What it does:
  Removes entries from the cs registry, and nothing else: Herdr, Claude processes and
  transcripts are not touched. Consequences, shown before confirmation: a sleeping
  session can no longer be woken by cs (the conversation can still be resumed by hand
  with claude --resume UUID); a pinned session loses its protection.

  Refused for an "exit pending" or "wake pending" entry: the real state is uncertain;
  cs sleep or cs wake reconciles it first. Also refused while another operation runs on
  the same session. Checked again after confirmation.
  --yes only skips the question, never a refusal.

examples:
  cs forget 3f2a9c1e                      forget a sleeping session (with confirmation)
  cs forget 3f2a9c1e 0451ab12 --yes       no question, for example from a script
"""

UNPIN_EPILOG = """\
What it does:
  Removes the protection. References are the same as for cs pin; a recorded session
  that is no longer running is named by its UUID.

examples:
  cs unpin work:w2:p1
  cs unpin 3f2a9c1e
"""

STATUS_EPILOG = """\
What it does:
  Shows available RAM and used swap, then the share used by Claude sessions (PSS in
  RAM, SwapPss in swap, and their sum), separating idle sessions and, among them,
  those that are not pinned. Also summarizes the registry: pinned, sleeping, exit
  pending, absent.
  Closing a session frees at most its PSS in RAM; the swap part gives back no RAM.

examples:
  cs status
  cs status --json | jq .system
"""

ENV_EPILOG = """\
What it does:
  Discovers Herdr environments automatically (no need to know their names) and
  summarizes each: state, number of Claude sessions, busy / idle / unknown, RAM and
  swap of their agents, sleeping and pinned sessions. For a stopped or unreachable
  environment, live counts show "?", never 0; the SLEEPING and PINNED columns come
  from the registry and stay known.

examples:
  cs env
  cs env --json | jq '.environments[] | {name, claude_sessions}'
"""


def build_parser():
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="cs", formatter_class=fmt, epilog=MAIN_EPILOG,
        description="Inventory, sleep and resume of Claude Code sessions in Herdr.")
    parser.add_argument("-V", "--version", action="version", version="cs " + __version__)
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")

    p = sub.add_parser("menu", help="interactive menu (also: cs with no arguments, in a terminal)",
                       description="Full-screen menu (or numbered with --simple): open and sleeping sessions, "
                                   "sleep, wake, pin.", epilog=MENU_EPILOG, formatter_class=fmt)
    p.add_argument("--env", action="append", metavar="NAME",
                   help="only offer sessions of this environment (repeatable)")
    p.add_argument("--simple", action="store_true",
                   help="numbered menu (type numbers) instead of the full-screen view")
    p.set_defaults(func=cmd_menu)

    p = sub.add_parser("list", help="inventory of sessions, their state and their memory",
                       description="Inventory of Claude sessions in Herdr.",
                       epilog=LIST_EPILOG, formatter_class=fmt)
    p.add_argument("--sort", choices=sorted(SORTS), metavar="KEY",
                   help="ram, swap, total (descending) or human (least recently used first)")
    p.add_argument("--env", action="append", metavar="NAME",
                   help="limit to a Herdr environment (repeatable)")
    p.add_argument("--json", action="store_true", help="JSON output on stdout")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("status", help="system memory and the share used by Claude sessions",
                       description="Memory status.", epilog=STATUS_EPILOG, formatter_class=fmt)
    p.add_argument("--json", action="store_true", help="JSON output on stdout")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("env", help="overview per Herdr environment",
                       description="Summary per Herdr environment.", epilog=ENV_EPILOG,
                       formatter_class=fmt)
    p.add_argument("--json", action="store_true", help="JSON output on stdout")
    p.set_defaults(func=cmd_env)

    for name, helptext, epilog in (("pin", "protect sessions from being put to sleep", PIN_EPILOG),
                                   ("unpin", "remove the protection", UNPIN_EPILOG)):
        p = sub.add_parser(name, help=helptext, description=helptext.capitalize() + ".",
                           epilog=epilog, formatter_class=fmt)
        p.add_argument("refs", nargs="+", metavar="SESSION", help="UUID, UUID prefix, ENV:PANE or PANE")
        p.set_defaults(func=cmd_pin)

    for name, helptext, epilog in (("sleep", "put idle sessions to sleep (/exit)", SLEEP_EPILOG),
                                   ("wake", "resume sleeping sessions", WAKE_EPILOG)):
        p = sub.add_parser(name, help=helptext, description=helptext.capitalize() + ".",
                           epilog=epilog, formatter_class=fmt)
        p.add_argument("refs", nargs="*", metavar="SESSION", help="UUID, UUID prefix, ENV:PANE or PANE")
        p.add_argument("--env", action="append", metavar="NAME",
                       help="every relevant session of an environment (repeatable)")
        p.add_argument("--dry-run", action="store_true",
                       help="show what would be done, change nothing")
        p.add_argument("--yes", action="store_true",
                       help="do not ask for confirmation; every check still applies")
        p.set_defaults(func=cmd_sleep_wake)

    p = sub.add_parser("forget", help="remove entries from the cs registry",
                       description="Remove registry entries.", epilog=FORGET_EPILOG,
                       formatter_class=fmt)
    p.add_argument("refs", nargs="+", metavar="SESSION", help="UUID or UUID prefix")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation; refusals still apply")
    p.set_defaults(func=cmd_forget)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)  # usage invalide : argparse sort avec le code 2
    if not args.cmd:  # `cs` seul : le menu dans un terminal, la liste dans un tube ou un script
        args = parser.parse_args(["menu"] if interactive() else ["list"])
    try:
        return args.func(args)
    except UsageError as exc:
        parser.error(str(exc))
    except (HerdrError, RegistryError, OperationBusy) as exc:
        note(str(exc))
        return EXIT_ERROR
    except OSError as exc:  # /proc ou état illisible : aucune action, jamais de trace brute
        note("cannot read system state (%s%s): nothing was done" % (
            exc.strerror or type(exc).__name__, ", %s" % exc.filename if isinstance(exc.filename, str)
            and exc.filename.startswith((PROC, state_dir())) else ""))
        return EXIT_ERROR
    except KeyboardInterrupt:
        note("interrupted")
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # `cs list | head` : le lecteur a fermé le tube, pas une erreur à signaler.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
