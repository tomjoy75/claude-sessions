import argparse
import contextlib
import fcntl
import glob
import io
import json
import multiprocessing
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid as uuid_mod
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import cs  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
SECRET = "FIXTURE_SECRET_TOKEN"
ORPHAN_PID, STALE_PID = 4242, 7777


def read_json(path):
    with open(path) as fh:
        return json.load(fh)


def write_json(path, data):
    with open(path, "w") as fh:
        json.dump(data, fh)


def load(*parts):
    with open(os.path.join(FIX, *parts)) as fh:
        return fh.read()


class FakeHerdr:
    """Remplace cs.run_herdr : sert les fixtures et journalise chaque appel."""

    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def __call__(self, session, *args):
        self.calls.append((session,) + args)
        if tuple(args[:2]) not in cs.READ_ONLY:
            raise AssertionError("call is not read-only: %r" % (args,))
        if session in self.fail:
            raise cs.HerdrError("server unreachable")
        if args[:2] == ("session", "list"):
            return load("session_list.txt")
        if args[:2] == ("agent", "list"):
            return load("herdr", session, "agent_list.json")
        pane = args[args.index("--pane") + 1]
        return load("herdr", session, "process_info_%s.json" % pane.replace(":", "_"))


class FakeEnvTest(unittest.TestCase):
    """Faux Herdr, faux /proc, faux ~/.claude et XDG_STATE_HOME temporaire."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.proc = os.path.join(self.tmp, "proc")
        self.claude = os.path.join(self.tmp, "claude")
        shutil.copytree(os.path.join(FIX, "claude"), self.claude)
        self.uuids = self._build_proc()
        # Transcripts pour toutes les sessions sauf une, pour tester « historique non ».
        self.missing_uuid = sorted(self.uuids)[0]
        for u in sorted(self.uuids)[1:]:
            d = os.path.join(self.claude, "projects", "-home-user-repo-x")
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, u + ".jsonl"), "w").close()
        self.herdr = FakeHerdr()
        for patch in (mock.patch.object(cs, "PROC", self.proc),
                      mock.patch.object(cs, "CLAUDE_DIR", self.claude),
                      mock.patch.object(cs, "run_herdr", self.herdr),
                      mock.patch.dict(os.environ, {"HERDR_SESSION": "beta", "HERDR_PANE_ID": "w5J:p1",
                                                   "XDG_STATE_HOME": os.path.join(self.tmp, "state")})):
            patch.start()
            self.addCleanup(patch.stop)

    def _proc(self, pid, comm, ppid, start, pss=None, swap=0):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(d)
        # Le champ 22 (starttime) est le 20e après la parenthèse fermante.
        rest = ["S", str(ppid)] + ["0"] * 17 + [str(start)] + ["0"] * 5
        with open(os.path.join(d, "stat"), "w") as fh:
            fh.write("%d (%s) %s\n" % (pid, comm, " ".join(rest)))
        if pss is not None:
            with open(os.path.join(d, "smaps_rollup"), "w") as fh:
                fh.write("Rss: 9 kB\nPss: %d kB\nSwap: 1 kB\nSwapPss: %d kB\n" % (pss, swap))

    def _build_proc(self):
        """Faux /proc cohérent avec les fixtures : chaque claude = 100 Mio PSS + 10 Mio swap,
        chaque enfant MCP = 20 Mio PSS + 5 Mio swap."""
        os.makedirs(self.proc)
        with open(os.path.join(self.proc, "meminfo"), "w") as fh:
            fh.write("MemTotal: 32000000 kB\nMemAvailable: 8000000 kB\n"
                     "SwapTotal: 24000000 kB\nSwapFree: 7000000 kB\n")
        uuids = set()
        for path in glob.glob(os.path.join(FIX, "herdr", "*", "process_info_*.json")):
            info = read_json(path)["result"]["process_info"]
            procs = info["foreground_processes"]
            root = next((p["pid"] for p in procs if p["name"] in ("claude", "codex")), None)
            for p in procs:
                if p["pid"] == root:
                    self._proc(p["pid"], p["name"], info["shell_pid"], 5000 + p["pid"], 102400, 10240)
                else:
                    self._proc(p["pid"], p["name"], root, 1, 20480, 5120)
        for path in glob.glob(os.path.join(self.claude, "sessions", "*.json")):
            uuids.add(read_json(path)["sessionId"])
        # Processus claude hors Herdr, avec ses métadonnées.
        self._proc(ORPHAN_PID, "claude", 1, 99, 51200, 0)
        write_json(os.path.join(self.claude, "sessions", "%d.json" % ORPHAN_PID), {"pid": ORPHAN_PID, "sessionId": "00000000-0000-4000-8000-000000000099",
                   "procStart": "99", "status": "idle", "entrypoint": "sdk-cli", "cwd": "/tmp/x"})
        # Fichier de session périmé : pid mort.
        write_json(os.path.join(self.claude, "sessions", "%d.json" % STALE_PID), {"pid": STALE_PID, "sessionId": "dead", "procStart": "1", "status": "busy"})
        return uuids

    def collect(self, envs=None):
        """Vue (agents, orphelins, arrêtés, avertissements) de l'inventaire."""
        inv = cs.collect(envs)
        return (inv["agents"], inv["orphans"],
                [x["name"] for x in inv["sessions"] if x["status"] != "running"], inv["warnings"])

    def by_pane(self, agents):
        return {(a["herdr_session"], a["pane_id"]): a for a in agents}

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cs.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def write_transcript(self, uuid, lines):
        path = glob.glob(os.path.join(self.claude, "projects", "*", uuid + ".jsonl"))[0]
        with open(path, "w") as fh:
            for line in lines:
                fh.write(compact(line) + "\n")
        return path


class InventoryTest(FakeEnvTest):
    # ---------------------------------------------------------------- tests

    def test_sessions_parsed_and_stopped_never_queried(self):
        agents, _, stopped, warnings = self.collect()
        self.assertEqual(stopped, ["stopped"])
        self.assertEqual(warnings, [])
        self.assertFalse([c for c in self.herdr.calls if c[0] == "stopped"])
        self.assertEqual({a["herdr_session"] for a in agents}, {"alpha", "beta"})
        self.assertEqual(len(agents), 9)

    def test_only_read_only_calls(self):
        self.collect()
        for call in self.herdr.calls:
            self.assertIn(tuple(call[1:3]), cs.READ_ONLY)
            # jamais `herdr --session X` sans sous-commande
            self.assertGreaterEqual(len(call), 3)

    def test_activity_and_flags_on_real_shapes(self):
        a = self.by_pane(self.collect()[0])
        self.assertEqual(a["beta", "w59:p1"]["claude_status"], "shell")
        self.assertEqual(a["beta", "w59:p1"]["activity"], "busy")  # Herdr idle, Claude shell
        self.assertEqual(a["beta", "w5J:p1"]["activity"], "busy")
        self.assertTrue(a["beta", "w5J:p1"]["current"])
        self.assertEqual(a["beta", "w5B:p1"]["activity"], "unsupported")
        for key in [("beta", "w53:p1"), ("beta", "w4T:p1"), ("beta", "w59:p7"), ("alpha", "w1:p1")]:
            self.assertEqual(a[key]["activity"], "idle", key)
            self.assertEqual(a[key]["problems"], [], key)

    def test_uuid_comes_from_herdr_not_argv(self):
        a = self.by_pane(self.collect()[0])
        w53 = a["beta", "w53:p1"]
        self.assertEqual(w53["argv"][1:], ["--resume"])  # pas d'UUID dans l'argv
        self.assertRegex(w53["uuid"], cs.UUID_RE)
        self.assertEqual(a["beta", "w4T:p1"]["argv"], ["claude"])

    def test_argv_kept_in_memory_for_later_replay(self):
        a = self.by_pane(self.collect()[0])
        self.assertIn("--mcp-config", a["beta", "w59:p7"]["argv"])

    def test_tree_memory_sums_root_and_children(self):
        a = self.by_pane(self.collect()[0])
        # w4W:p1 : claude + 1 enfant node
        self.assertEqual(a["beta", "w4W:p1"]["mem"], (102400 + 20480, 10240 + 5120))
        # w59:p7 : claude seul
        self.assertEqual(a["beta", "w59:p7"]["mem"], (102400, 10240))

    def test_unreadable_memory_is_unknown_not_zero(self):
        pid = self.by_pane(self.collect()[0])["beta", "w59:p7"]["pid"]
        os.remove(os.path.join(self.proc, str(pid), "smaps_rollup"))
        self.assertIsNone(self.by_pane(self.collect()[0])["beta", "w59:p7"]["mem"])

    def test_missing_transcript_reported(self):
        agents = self.collect()[0]
        missing = [a for a in agents if a["uuid"] == self.missing_uuid]
        self.assertEqual(len(missing), 1)
        self.assertFalse(missing[0]["transcript"])
        self.assertEqual(sum(1 for a in agents if a["agent"] == "claude" and a["transcript"]), 7)

    def test_fail_closed_missing_metadata(self):
        pid = self.by_pane(self.collect()[0])["beta", "w4W:p1"]["pid"]
        os.remove(os.path.join(self.claude, "sessions", "%d.json" % pid))
        a = self.by_pane(self.collect()[0])["beta", "w4W:p1"]
        self.assertEqual(a["activity"], "unknown")
        self.assertIn("Claude metadata missing", a["problems"])

    def test_fail_closed_proc_start_mismatch(self):
        """Fichier de session d'un pid réutilisé : ignoré, donc état inconnu."""
        pid = self.by_pane(self.collect()[0])["beta", "w4W:p1"]["pid"]
        path = os.path.join(self.claude, "sessions", "%d.json" % pid)
        data = read_json(path)
        data["procStart"] = "123"
        write_json(path, data)
        self.assertEqual(self.by_pane(self.collect()[0])["beta", "w4W:p1"]["activity"], "unknown")

    def test_fail_closed_uuid_mismatch(self):
        pid = self.by_pane(self.collect()[0])["beta", "w4W:p1"]["pid"]
        path = os.path.join(self.claude, "sessions", "%d.json" % pid)
        data = read_json(path)
        data["sessionId"] = "00000000-0000-4000-8000-0000000000ff"
        write_json(path, data)
        a = self.by_pane(self.collect()[0])["beta", "w4W:p1"]
        self.assertEqual(a["activity"], "unknown")
        self.assertIn("UUID Herdr ≠ UUID Claude", a["problems"])

    def test_fail_closed_process_info_error(self):
        real = self.herdr.__call__

        def flaky(session, *args):
            if args[:2] == ("pane", "process-info"):
                raise cs.HerdrError("timeout")
            return real(session, *args)

        with mock.patch.object(cs, "run_herdr", flaky):
            agents, orphans, _, _ = self.collect()
        self.assertTrue(all(a["activity"] in ("unknown", "unsupported") for a in agents))
        # Les claude de ces panes restent rattachés à Herdr via leur UUID.
        self.assertEqual([o["pid"] for o in orphans], [ORPHAN_PID])

    def test_fail_closed_several_claude_processes(self):
        info = json.loads(load("herdr", "beta", "process_info_w59_p7.json"))
        procs = info["result"]["process_info"]["foreground_processes"]
        procs.append(dict(procs[0], pid=procs[0]["pid"] + 1))
        real = self.herdr.__call__

        def doubled(session, *args):
            if "w59:p7" in args:
                return json.dumps(info)
            return real(session, *args)

        with mock.patch.object(cs, "run_herdr", doubled):
            a = self.by_pane(self.collect()[0])["beta", "w59:p7"]
        self.assertEqual(a["activity"], "unknown")
        self.assertIsNone(a["pid"])

    def test_unreachable_session_warns_and_continues(self):
        self.herdr.fail = {"alpha"}
        agents, _, _, warnings = self.collect()
        self.assertEqual({a["herdr_session"] for a in agents}, {"beta"})
        self.assertEqual(len(warnings), 1)

    def test_orphans_reported_stale_ignored(self):
        _, orphans, _, _ = self.collect()
        self.assertEqual([o["pid"] for o in orphans], [ORPHAN_PID])
        self.assertEqual(orphans[0]["entrypoint"], "sdk-cli")
        self.assertEqual(orphans[0]["mem"], (51200, 0))

    def test_list_output_hides_secrets_and_marks_current(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cs.main(["list"]), 0)
        text = out.getvalue()
        self.assertIn("environments, skipped: stopped", err.getvalue())
        self.assertNotIn("stopped", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("--mcp-config", text)
        self.assertIn("w5J:p1*", text)
        self.assertIn("Claude processes outside Herdr (1", text)
        for col in ("RAM (PSS)", "SWAP (SwapPss)", "PSS+SWAP"):
            self.assertIn(col, text)

    def test_status_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cs.main(["status"]), 0)
        text = out.getvalue()
        self.assertNotIn(SECRET, text)
        self.assertIn("7.6 GiB available", text)
        self.assertIn("16.2 GiB used", text)
        self.assertIn("not a RAM gain", text)
        self.assertIn("codex (beta w5B:p1)", text)
        # 8 claude : inactives = toutes sauf w59:p1 (shell) et w5J:p1 (working)
        self.assertIn("Claude sessions in Herdr: 8 (idle 6, busy 2, unknown 0)", text)

    def test_herdr_error_gives_exit_1(self):
        err = io.StringIO()
        with mock.patch.object(cs, "run_herdr", side_effect=cs.HerdrError("absent")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(cs.main(["list"]), 1)
        self.assertIn("absent", err.getvalue())


    # ---------------------------------------------------------------- 1 bis

    def test_session_times_from_transcript(self):
        a = self.by_pane(self.collect()[0])["beta", "w4W:p1"]
        path = self.write_transcript(a["uuid"], TRANSCRIPT)
        sub = os.path.join(os.path.splitext(path)[0], "subagents")
        os.makedirs(sub)
        t = self.by_pane(self.collect()[0])["beta", "w4W:p1"]["times"]
        self.assertEqual(t["created"], cs.parse_ts("2026-01-01T00:00:00Z"))
        self.assertEqual(t["last_human"], cs.parse_ts("2026-01-02T00:00:00Z"))
        # Métadonnées sans horodatage écrites à l'instant : ignorées, pas de mtime.
        self.assertEqual(t["last_activity"], cs.parse_ts("2026-01-07T00:00:00Z"))
        with open(os.path.join(sub, "agent-1.jsonl"), "w") as fh:
            fh.write(compact({"type": "assistant", "timestamp": "2026-01-09T00:00:00Z"}) + "\n")
        t = self.by_pane(self.collect()[0])["beta", "w4W:p1"]["times"]
        self.assertEqual(t["last_activity"], cs.parse_ts("2026-01-09T00:00:00Z"))

    def test_times_unavailable_not_invented(self):
        agents = self.collect()[0]
        a = self.by_pane(agents)["beta", "w4W:p1"]  # transcript vide
        self.assertIsNone(a["times"]["created"])
        self.assertIsNone(a["times"]["last_human"])
        self.assertIsNone(a["times"]["last_activity"])  # fichier présent mais sans horodatage
        missing = [x for x in agents if x["uuid"] == self.missing_uuid][0]
        self.assertEqual(missing["times"], {"created": None, "last_human": None, "last_activity": None})
        code, out, _ = self.run_main("list", "--json")
        data = json.loads(out)
        w4w = [x for x in data["agents"] if x["pane_id"] == "w4W:p1"][0]
        self.assertIsNone(w4w["times"]["last_human"])

    def test_env_filter_shows_only_that_env(self):
        agents, orphans, _, _ = self.collect(["alpha"])
        self.assertEqual({a["herdr_session"] for a in agents}, {"alpha"})
        self.assertIsNone(orphans)  # sans lien avec un environnement

    def test_env_filter_unknown_is_usage_error(self):
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()) as err:
            cs.main(["list", "--env", "nope"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("alpha", err.getvalue())

    def test_sort_ram_and_human_via_cli(self):
        code, out, _ = self.run_main("list", "--json", "--sort", "ram")
        pss = [a["memory"]["pss_kb"] for a in json.loads(out)["agents"]]
        known = [p for p in pss if p is not None]
        self.assertEqual(known, sorted(known, reverse=True))
        self.assertEqual(pss[len(known):], [None] * (len(pss) - len(known)))
        a = self.by_pane(self.collect()[0])["beta", "w4W:p1"]
        self.write_transcript(a["uuid"], TRANSCRIPT)
        code, out, _ = self.run_main("list", "--json", "--sort", "human")
        self.assertEqual(json.loads(out)["agents"][0]["pane_id"], "w4W:p1")

    def test_env_summary(self):
        self.herdr.fail = {"empty"}
        rows = {r["name"]: r for r in cs.env_summary(cs.collect())}
        self.assertEqual(rows["alpha"]["claude_sessions"], 2)
        self.assertEqual((rows["beta"]["claude_sessions"], rows["beta"]["active"],
                          rows["beta"]["inactive"], rows["beta"]["unknown"]), (6, 2, 4, 0))
        self.assertEqual(rows["beta"]["memory"]["unmeasured"], 0)
        for name in ("stopped", "empty"):  # arrêté, injoignable : indisponible, pas 0
            self.assertIsNone(rows[name]["claude_sessions"], name)
            self.assertIsNone(rows[name]["memory"], name)
        code, out, err = self.run_main("env")
        self.assertIn("unreachable", out)
        self.assertIn("warning", err)

    def test_env_with_zero_sessions_is_zero(self):
        rows = {r["name"]: r for r in cs.env_summary(cs.collect())}
        self.assertEqual(rows["empty"]["claude_sessions"], 0)
        self.assertEqual(rows["empty"]["memory"]["pss_kb"], 0)

    def test_json_outputs_are_pure_and_safe(self):
        for cmd in ("list", "status", "env"):
            code, out, err = self.run_main(cmd, "--json")
            self.assertEqual(code, 0)
            data = json.loads(out)  # stdout = JSON seul, notes sur stderr
            self.assertEqual(data["cs_version"], cs.__version__)
            self.assertNotIn(SECRET, out)
            self.assertNotIn("argv", out)
        code, out, _ = self.run_main("status", "--json")
        data = json.loads(out)
        self.assertEqual(data["system"]["mem_available_kb"], 8000000)
        self.assertEqual(data["by_activity"], {"inactive": 6, "active": 2, "unknown": 0})

    def test_ctrl_c_exit_130(self):
        with mock.patch.object(cs, "collect", side_effect=KeyboardInterrupt):
            code, out, err = self.run_main("list")
        self.assertEqual(code, 130)
        self.assertEqual(out, "")
        self.assertIn("interrupted", err)


def compact(obj):
    """Format des transcripts Claude : JSON compact, sans espaces."""
    return json.dumps(obj, separators=(",", ":"))


TRANSCRIPT = [
    {"type": "system", "timestamp": "2026-01-01T00:00:00Z"},
    {"type": "user", "timestamp": "2026-01-02T00:00:00Z", "origin": {"kind": "human"},
     "message": {"content": "bonjour"}},
    {"type": "assistant", "timestamp": "2026-01-02T00:00:05Z", "message": {"content": "x" * 300}},
    # Rien de ce qui suit n'est une interaction humaine :
    {"type": "user", "timestamp": "2026-01-03T00:00:00Z", "origin": {"kind": "human"}, "isSidechain": True},
    {"type": "user", "timestamp": "2026-01-04T00:00:00Z", "origin": {"kind": "peer"}},
    {"type": "user", "timestamp": "2026-01-05T00:00:00Z", "origin": {"kind": "task-notification"}},
    {"type": "user", "timestamp": "2026-01-06T00:00:00Z", "isMeta": True,
     "message": {"content": '"origin":{"kind":"human"}'}},  # marqueur cité, échappé en JSON
    {"type": "assistant", "timestamp": "2026-01-07T00:00:00Z", "message": {"content": "y" * 300}},
    # Métadonnées sans horodatage de premier niveau, comme Claude en écrit en fin de fichier.
    {"type": "file-history-snapshot", "snapshot": {"timestamp": "2026-02-01T00:00:00Z"}},
    {"type": "cost-state"},
]


class UnitTest(unittest.TestCase):
    def test_last_human_across_chunk_boundaries(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            for line in TRANSCRIPT:
                fh.write(compact(line) + "\n")
        self.addCleanup(os.remove, fh.name)
        expected = cs.parse_ts("2026-01-02T00:00:00Z")
        for chunk in (7, 64, 100, 1 << 20):  # lignes plus longues que le bloc comprises
            self.assertEqual(cs.last_human_timestamp(fh.name, chunk=chunk), expected, chunk)

    def test_last_entry_ignores_untimestamped_tail(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            for line in TRANSCRIPT:
                fh.write(compact(line) + "\n")
        self.addCleanup(os.remove, fh.name)
        for chunk in (7, 64, 1 << 20):
            self.assertEqual(cs.last_entry_timestamp(fh.name, chunk=chunk),
                             cs.parse_ts("2026-01-07T00:00:00Z"), chunk)

    def test_last_human_none_without_marker(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write(compact({"type": "user", "timestamp": "2026-01-02T00:00:00Z",
                              "message": {"content": "ancien format"}}) + "\n")
        self.addCleanup(os.remove, fh.name)
        self.assertIsNone(cs.last_human_timestamp(fh.name))

    def test_sort_keys_put_unknown_last(self):
        items = [{"mem": None, "times": {"last_human": None}},
                 {"mem": (10, 50), "times": {"last_human": 300}},
                 {"mem": (30, 0), "times": {"last_human": 100}}]
        order = lambda key: [items.index(i) for i in sorted(items, key=cs.SORTS[key])]  # noqa: E731
        self.assertEqual(order("ram"), [2, 1, 0])
        self.assertEqual(order("swap"), [1, 2, 0])
        self.assertEqual(order("total"), [1, 2, 0])
        self.assertEqual(order("human"), [2, 1, 0])

    def test_total_partial_and_unavailable(self):
        self.assertEqual(cs.total([]), {"pss_kb": 0, "swap_kb": 0, "total_kb": 0, "unmeasured": 0})
        self.assertEqual(cs.total([{"mem": None}])["pss_kb"], None)
        self.assertEqual(cs.total([{"mem": (5, 1)}, {"mem": None}]),
                         {"pss_kb": 5, "swap_kb": 1, "total_kb": 6, "unmeasured": 1})

    def test_cli_conventions(self):
        for argv in (["--version"], ["-V"], ["--help"], ["list", "--help"],
                     ["status", "--help"], ["env", "--help"], ["pin", "--help"], ["unpin", "--help"]):
            out = io.StringIO()
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stdout(out):
                cs.main(argv)
            self.assertEqual(ctx.exception.code, 0, argv)
            if "--help" in argv:
                self.assertIn("examples", out.getvalue(), argv)
            else:
                self.assertEqual(out.getvalue().strip(), "cs " + cs.__version__)
        for argv in (["--nope"], ["list", "--sort", "nope"], ["nope"]):
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
                cs.main(argv)
            self.assertEqual(ctx.exception.code, 2, argv)

    def test_activity_table(self):
        cases = [
            ("idle", "idle", [], "idle"),
            ("done", "idle", [], "idle"),
            ("idle", "shell", [], "busy"),
            ("idle", "busy", [], "busy"),
            ("working", "idle", [], "busy"),
            ("blocked", None, [], "busy"),
            ("idle", None, [], "unknown"),
            ("unknown", "idle", [], "unknown"),
            ("idle", "nouveau-statut", [], "unknown"),
            ("idle", "idle", ["x"], "unknown"),
        ]
        for herdr, claude, problems, expected in cases:
            self.assertEqual(cs.activity(herdr, claude, problems), expected, (herdr, claude, problems))

    def test_run_herdr_refuses_write_commands_before_spawning(self):
        with mock.patch.object(cs.subprocess, "run") as run:
            for args in (("agent", "prompt", "w1:p1", "/exit"), ("agent", "start", "x"),
                         ("pane", "report-metadata", "w1:p1"), ()):
                with self.assertRaises(cs.HerdrError):
                    cs.run_herdr("beta", *args)
            run.assert_not_called()

    def test_herdr_sessions_parses_text(self):
        with mock.patch.object(cs, "run_herdr", return_value=load("session_list.txt")):
            self.assertEqual(cs.herdr_sessions(), [
                {"name": "alpha", "status": "running"}, {"name": "stopped", "status": "stopped"},
                {"name": "empty", "status": "running"}, {"name": "beta", "status": "running"}])

    def test_zsh_completion_knows_every_subcommand_and_parses(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "completion", "_cs")
        text = open(path).read()
        sub = next(a for a in cs.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        for name in sub.choices:
            self.assertIn("'%s:" % name, text, name)
        if shutil.which("zsh"):
            self.assertEqual(subprocess.run(["zsh", "-n", path]).returncode, 0)



# ====================================================================== registre

def _concurrent_pin(state_home, uuid, barrier):
    """Processus fils : lecture-modification-écriture lente sous registry_update."""
    os.environ["XDG_STATE_HOME"] = state_home
    barrier.wait()
    with cs.registry_update() as reg:
        snapshot = dict(reg["sessions"])
        time.sleep(0.05)  # élargit la fenêtre de course
        snapshot[uuid] = {"pinned": True}
        reg["sessions"] = snapshot


class RegistryTest(FakeEnvTest):
    """Réutilise le faux environnement d'InventoryTest ; registre dans un XDG_STATE_HOME temporaire."""

    def state(self):
        return os.path.join(self.tmp, "state", "cs")

    def reg_file(self):
        return os.path.join(self.state(), "sessions.json")

    def registry(self):
        return read_json(self.reg_file())

    def agent(self, pane):
        return self.by_pane(self.collect()[0])[pane]

    def test_pin_persists_and_is_visible_everywhere(self):
        uuid = self.agent(("beta", "w4W:p1"))["uuid"]
        code, out, _ = self.run_main("pin", "beta:w4W:p1")
        self.assertEqual(code, 0)
        self.assertIn("pinned: beta:w4W:p1", out)
        rec = self.registry()["sessions"][uuid]
        self.assertTrue(rec["pinned"])
        self.assertEqual(self.registry()["format"], 1)
        self.assertEqual(rec["location"], {"herdr_session": "beta", "workspace_id": "w4W",
                                           "tab_id": "w4W:t1", "pane_id": "w4W:p1",
                                           "terminal_id": rec["location"]["terminal_id"],
                                           "cwd": rec["location"]["cwd"]})
        self.assertEqual(rec["argv"][0], "claude")
        # Nouvelle exécution : relit le fichier.
        self.assertTrue(self.agent(("beta", "w4W:p1"))["pinned"])
        self.assertFalse(self.agent(("beta", "w4T:p1"))["pinned"])
        _, out, _ = self.run_main("list")
        self.assertIn("pinned", [l for l in out.splitlines() if "w4W:p1" in l][0])
        rows = {r["name"]: r for r in cs.env_summary(cs.collect())}
        self.assertEqual(rows["beta"]["protected"], 1)
        self.assertEqual(rows["alpha"]["protected"], 0)
        data = json.loads(self.run_main("status", "--json")[1])
        self.assertEqual(data["registry"]["pinned"], 1)
        self.assertLess(data["totals"]["inactive_unpinned"]["pss_kb"], data["totals"]["inactive"]["pss_kb"])

    def test_persistence_seen_by_another_process(self):
        uuid = self.agent(("beta", "w4W:p1"))["uuid"]
        self.run_main("pin", uuid)
        code = ("import sys; sys.path.insert(0, %r); import cs; "
                "print(cs.load_registry()['sessions'][%r]['pinned'])" % (ROOT, uuid))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=dict(os.environ, XDG_STATE_HOME=os.path.join(self.tmp, "state")))
        self.assertEqual(out.stdout.strip(), "True", out.stderr)

    def test_permissions(self):
        os.makedirs(self.state(), mode=0o755)
        os.chmod(self.state(), 0o755)
        self.run_main("pin", "beta:w4W:p1")
        self.assertEqual(stat.S_IMODE(os.stat(self.state()).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.reg_file()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state(), "sessions.lock")).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(self.state()) if f.endswith(".tmp")], [])
        os.chmod(self.reg_file(), 0o644)
        args_file = os.path.join(self.state(), "args", "00000000-0000-4000-8000-0000000000aa", "settings-1.json")
        os.makedirs(os.path.dirname(args_file), mode=0o755)
        open(args_file, "w").close()
        os.chmod(args_file, 0o644)
        _, _, err = self.run_main("list")
        self.assertIn("permissions too open", err)
        for path, mode in ((self.reg_file(), 0o600), (args_file, 0o600), (os.path.dirname(args_file), 0o700)):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode, path)  # rétablies, pas seulement signalées

    def test_registry_symlink_or_foreign_owner_is_refused(self):
        self.run_main("pin", "beta:w4W:p1")
        real = self.reg_file() + ".real"
        os.rename(self.reg_file(), real)
        os.symlink(real, self.reg_file())
        code, out, err = self.run_main("pin", "beta:w4T:p1")
        self.assertEqual(code, cs.EXIT_ERROR)
        self.assertIn("nothing was read or changed", err)
        self.assertTrue(os.path.islink(self.reg_file()))
        with self.assertRaises(cs.RegistryError):
            cs.load_registry()  # toute lecture, pas seulement l'inventaire
        os.unlink(self.reg_file())
        os.rename(real, self.reg_file())
        with mock.patch.object(cs.os, "getuid", lambda: 4242):
            code, out, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, cs.EXIT_ERROR)
        self.assertIn("unexpected type or", err)

    def test_state_or_args_symlink_refused_before_any_side_effect(self):
        elsewhere = os.path.join(self.tmp, "ailleurs")
        os.makedirs(elsewhere, mode=0o755)
        os.chmod(elsewhere, 0o755)
        os.makedirs(os.path.dirname(self.state()), exist_ok=True)
        os.symlink(elsewhere, self.state())
        code, out, err = self.run_main("pin", "beta:w4W:p1")
        self.assertEqual(code, cs.EXIT_ERROR)
        with self.assertRaises(cs.RegistryError):
            with cs.registry_update():
                pass
        with self.assertRaises(cs.RegistryError):
            with cs.op_lock("00000000-0000-4000-8000-0000000000aa"):
                pass
        self.assertEqual(os.listdir(elsewhere), [])  # ni verrou ni registre créés
        self.assertEqual(stat.S_IMODE(os.stat(elsewhere).st_mode), 0o755)  # ni chmod
        os.unlink(self.state())
        self.run_main("pin", "beta:w4W:p1")
        victim = os.path.join(elsewhere, "00000000-0000-4000-8000-0000000000aa")
        os.makedirs(victim)
        os.symlink(elsewhere, os.path.join(self.state(), "args"))
        with mock.patch.object(cs.os, "walk", side_effect=AssertionError("link target walked")):
            with self.assertRaises(cs.RegistryError):
                cs.load_registry()
        with mock.patch.object(cs, "load_registry", lambda: {"sessions": {}}):  # seule la garde de sweep protège
            self.assertEqual(cs.sweep_private_files({"blind": False, "agents": []}, {"sessions": {}}), [])
        self.assertTrue(os.path.isdir(victim))  # rien supprimé hors de cs

    def test_unreadable_proc_fails_closed_without_traceback(self):
        with mock.patch.object(cs, "PROC", os.path.join(self.tmp, "absent")):
            code, out, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, cs.EXIT_ERROR)
        self.assertIn("cannot read system state", err)
        self.assertNotIn("Traceback", err)

    def test_xdg_state_home(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "relatif", "HOME": "/home/x"}):
            self.assertEqual(cs.state_dir(), "/home/x/.local/state/cs")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/srv/state"}):
            self.assertEqual(cs.registry_path(), "/srv/state/cs/sessions.json")

    def test_concurrent_writers_lose_nothing(self):
        ctx = multiprocessing.get_context("fork")
        uuids = ["00000000-0000-4000-8000-0000000001%02d" % i for i in range(8)]
        barrier = ctx.Barrier(len(uuids))
        procs = [ctx.Process(target=_concurrent_pin, args=(os.path.join(self.tmp, "state"), u, barrier))
                 for u in uuids]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(sorted(self.registry()["sessions"]), uuids)

    def test_lock_timeout(self):
        os.makedirs(self.state(), mode=0o700)
        fd = os.open(os.path.join(self.state(), "sessions.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(cs, "LOCK_TIMEOUT", 0.2):
            code, _, err = self.run_main("pin", "beta:w4W:p1")
        self.assertEqual(code, 1)
        self.assertIn("locked", err)
        self.assertFalse(os.path.exists(self.reg_file()))

    def test_pid_change_and_pane_move_keep_protection(self):
        a = self.agent(("beta", "w4W:p1"))
        self.run_main("pin", "beta:w4W:p1")
        # Le processus claude redémarre avec un autre PID et la session change de pane.
        new_pid = a["pid"] + 5
        self._proc(new_pid, "claude", 1, 5000 + new_pid, 102400, 10240)
        meta_dir = os.path.join(self.claude, "sessions")
        meta = read_json(os.path.join(meta_dir, "%d.json" % a["pid"]))
        os.remove(os.path.join(meta_dir, "%d.json" % a["pid"]))
        write_json(os.path.join(meta_dir, "%d.json" % new_pid), dict(meta, pid=new_pid, procStart=str(5000 + new_pid)))
        info = json.loads(load("herdr", "beta", "process_info_w4W_p1.json"))
        info["result"]["process_info"]["foreground_processes"][0]["pid"] = new_pid
        agents = json.loads(load("herdr", "beta", "agent_list.json"))
        for ag in agents["result"]["agents"]:
            if ag["pane_id"] == "w4W:p1":
                ag["pane_id"], ag["tab_id"], ag["workspace_id"] = "w9:p2", "w9:t1", "w9"
        real = self.herdr.__call__

        def moved(session, *args):
            if session == "beta" and args[:2] == ("agent", "list"):
                return json.dumps(agents)
            if "w9:p2" in args:
                return json.dumps(info)
            return real(session, *args)

        with mock.patch.object(cs, "run_herdr", moved):
            b = self.by_pane(self.collect()[0])[("beta", "w9:p2")]
        self.assertEqual((b["uuid"], b["pid"], b["pinned"]), (a["uuid"], new_pid, True))
        self.assertEqual(b["activity"], "idle")

    def test_corrupted_registry_never_overwritten(self):
        os.makedirs(self.state(), mode=0o700)
        bad = [b"{ not json " + SECRET.encode(),
               json.dumps({"format": 99, "sessions": {}}).encode(),
               json.dumps({"format": 1, "sessions": []}).encode(),
               json.dumps({"format": 1, "sessions": {SECRET: {"pinned": True}}}).encode(),
               json.dumps({"format": 1, "sessions": {"00000000-0000-4000-8000-000000000003":
                                                     {"pinned": "yes", "argv": [SECRET]}}}).encode(),
               b"\xff\xfe" + SECRET.encode()]
        for raw in bad:
            with open(self.reg_file(), "wb") as fh:
                fh.write(raw)
            code, out, err = self.run_main("pin", "beta:w4W:p1")
            self.assertEqual(code, 1, raw)
            self.assertIn("was not modified", err)
            self.assertNotIn(SECRET, out + err)
            with open(self.reg_file(), "rb") as fh:
                self.assertEqual(fh.read(), raw)
            # Les commandes consultatives continuent, protections inconnues.
            code, out, err = self.run_main("list")
            self.assertEqual(code, 0)
            self.assertIn("?", [l for l in out.splitlines() if "w4W:p1" in l][0])
            self.assertNotIn(SECRET, out + err)
            data = json.loads(self.run_main("status", "--json")[1])
            self.assertIsNone(data["registry"])
            self.assertIsNotNone(data["registry_error"])
            env = {r["name"]: r for r in json.loads(self.run_main("env", "--json")[1])["environments"]}
            self.assertIsNone(env["beta"]["protected"])

    def test_future_format_is_named(self):
        os.makedirs(self.state(), mode=0o700)
        write_json(self.reg_file(), {"format": 2, "sessions": {}})
        _, _, err = self.run_main("pin", "beta:w4W:p1")
        self.assertIn("format 2 is newer", err)

    def test_secrets_stored_but_never_shown(self):
        self.run_main("pin", "beta:w59:p7")
        with open(self.reg_file()) as fh:
            self.assertIn(SECRET, fh.read())  # nécessaire à une reprise fidèle
        for argv in (["list"], ["list", "--json"], ["status"], ["status", "--json"], ["env"],
                     ["env", "--json"], ["pin", "beta:w59:p7"], ["unpin", "beta:w59:p7"]):
            code, out, err = self.run_main(*argv)
            self.assertNotIn(SECRET, out + err, argv)

    def test_selection_forms(self):
        a = self.agent(("beta", "w4W:p1"))
        inv = cs.collect()
        self.assertEqual(cs.resolve(a["uuid"], inv), a["uuid"])
        self.assertEqual(cs.resolve(a["uuid"].upper(), inv), a["uuid"])
        self.assertEqual(cs.resolve("beta:w4W:p1", inv), a["uuid"])
        self.assertEqual(cs.resolve("w4W:p1", inv), a["uuid"])
        # Les UUID des fixtures partagent leur début : un préfixe court est ambigu.
        with self.assertRaises(cs.UsageError) as ctx:
            cs.resolve("0000", inv)
        self.assertIn("ambigu", str(ctx.exception))
        self.assertIn("beta:w4W:p1", str(ctx.exception))
        for ref in ("000", "unknown", "beta:w5B:p1", "alpha:w4W:p1"):  # trop court, absent, codex, mauvais env
            with self.assertRaises(cs.UsageError):
                cs.resolve(ref, inv)

    def test_prefix_needs_four_characters(self):
        uuid = "abcdef00-0000-4000-8000-000000000000"
        self.seed({uuid: {"state": "sleeping", "pinned": False, "location": {}}})
        inv = cs.collect()
        with self.assertRaises(cs.UsageError):
            cs.resolve("abc", inv)  # unique, mais trop court pour être volontaire
        self.assertEqual(cs.resolve("abcd", inv), uuid)

    def test_bare_pane_ambiguous_across_envs(self):
        agents = json.loads(load("herdr", "alpha", "agent_list.json"))
        agents["result"]["agents"][0]["pane_id"] = "w4W:p1"  # même pane dans alpha et beta
        info = load("herdr", "alpha", "process_info_w1_p1.json")
        real = self.herdr.__call__

        def dup(session, *args):
            if session == "alpha" and args[:2] == ("agent", "list"):
                return json.dumps(agents)
            if session == "alpha" and "w4W:p1" in args:
                return info
            return real(session, *args)

        with mock.patch.object(cs, "run_herdr", dup):
            inv = cs.collect()
            with self.assertRaises(cs.UsageError) as ctx:
                cs.resolve("w4W:p1", inv)
            self.assertIn("alpha:w4W:p1", str(ctx.exception))
            self.assertIsNotNone(cs.resolve("alpha:w4W:p1", inv))

    def test_cli_selection_all_or_nothing(self):
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
            cs.main(["pin", "beta:w4W:p1", "unknown"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertFalse(os.path.exists(self.reg_file()))

    def test_pin_idempotent_and_unpin_removes_entry(self):
        self.run_main("pin", "beta:w4W:p1")
        _, out, _ = self.run_main("pin", "beta:w4W:p1")
        self.assertIn("already pinned", out)
        _, out, _ = self.run_main("unpin", "beta:w4W:p1")
        self.assertIn("unpinned", out)
        self.assertEqual(self.registry()["sessions"], {})
        _, out, _ = self.run_main("unpin", "beta:w4W:p1")
        self.assertIn("was not pinned", out)

    def seed(self, sessions):
        os.makedirs(self.state(), mode=0o700, exist_ok=True)
        write_json(self.reg_file(), {"format": 1, "sessions": sessions})
        os.chmod(self.reg_file(), 0o600)

    def test_persistent_states_in_list_env_status(self):
        sleeping = "00000000-0000-4000-8000-0000000000aa"
        absent = "00000000-0000-4000-8000-0000000000bb"
        loc = {"herdr_session": "beta", "workspace_id": "w7", "tab_id": "w7:t1", "pane_id": "w7:p1",
               "terminal_id": "term_x", "cwd": "/home/user/repo/x"}
        self.seed({sleeping: {"state": "sleeping", "pinned": False, "location": loc, "argv": [SECRET], "title": "dodo"},
                   absent: {"pinned": True, "location": dict(loc, herdr_session="stopped"), "title": "partie"}})
        code, out, _ = self.run_main("list")
        self.assertIn("Recorded sessions not open (2)", out)
        self.assertIn("sleeping", out)
        self.assertIn("absent", out)
        self.assertNotIn(SECRET, out)
        data = json.loads(self.run_main("list", "--json")[1])
        self.assertEqual({o["uuid"]: (o["lifecycle"], o["pinned"]) for o in data["offline"]},
                         {sleeping: ("sleeping", False), absent: ("absent", True)})
        self.assertTrue(all(a["lifecycle"] == "open" for a in data["agents"]))
        env = {r["name"]: r for r in cs.env_summary(cs.collect())}
        self.assertEqual((env["beta"]["sleeping"], env["beta"]["protected"]), (1, 0))
        self.assertEqual((env["stopped"]["sleeping"], env["stopped"]["protected"]), (0, 1))
        self.assertIsNone(env["stopped"]["claude_sessions"])
        st = json.loads(self.run_main("status", "--json")[1])["registry"]
        self.assertEqual(st, {"pinned": 1, "sleeping": 1, "exit_pending": 0, "absent": 1, "unknown": 0})
        # Filtre : la session en veille suit son environnement d'origine.
        self.assertEqual([o["uuid"] for o in cs.collect(["beta"])["offline"]], [sleeping])

    def test_unreachable_env_makes_absence_unknown(self):
        uuid = self.agent(("beta", "w4W:p1"))["uuid"]
        self.seed({uuid: {"pinned": True, "location": {"herdr_session": "beta"}}})
        self.herdr.fail = {"beta"}  # la session tourne peut-être encore, on ne le voit pas
        inv = cs.collect()
        self.assertEqual([o["lifecycle"] for o in inv["offline"]], ["unknown"])
        self.assertTrue(any("uncertain" in w for w in inv["warnings"]))
        st = json.loads(self.run_main("status", "--json")[1])["registry"]
        self.assertEqual((st["absent"], st["unknown"]), (0, 1))
        self.herdr.fail = set()
        self.run_main("unpin", uuid)
        self.seed({"00000000-0000-4000-8000-0000000000bb": {"pinned": True, "location": {}}})
        self.assertEqual([o["lifecycle"] for o in cs.collect()["offline"]], ["absent"])

    def test_registry_says_sleeping_but_session_is_open(self):
        uuid = self.agent(("beta", "w4W:p1"))["uuid"]
        self.seed({uuid: {"state": "sleeping", "pinned": False, "location": {}}})
        a = self.agent(("beta", "w4W:p1"))
        self.assertEqual(a["activity"], "unknown")  # fail-closed
        self.assertIn("registry: sleeping while the session is open", a["problems"])
        self.assertEqual(cs.collect()["offline"], [])

    def test_pin_sleeping_entry_keeps_its_location(self):
        uuid = "00000000-0000-4000-8000-0000000000aa"
        loc = {"herdr_session": "beta", "pane_id": "w7:p1"}
        self.seed({uuid: {"state": "sleeping", "pinned": False, "location": loc, "argv": ["claude", "-x"]}})
        self.run_main("pin", uuid)
        rec = self.registry()["sessions"][uuid]
        self.assertEqual((rec["pinned"], rec["location"], rec["argv"]), (True, loc, ["claude", "-x"]))
        self.run_main("unpin", uuid)
        self.assertEqual(self.registry()["sessions"][uuid]["state"], "sleeping")  # entrée gardée



# ====================================================================== sleep / wake (3A)

EMPTY_SCREEN = ("previous answer\n" + "─" * 40 + " session-name ─\n❯ \n" + "─" * 40 +
                "\n  -- INSERT -- ⏵⏵ auto mode on\n")
DRAFT_SCREEN = EMPTY_SCREEN.replace("❯ \n", "❯ unsent draft\n")


class FakeWorld:
    """Herdr simulé à états : /exit et `agent start` modifient le faux monde (agents,
    panes, faux /proc, métadonnées Claude). Journalise chaque appel, modifiant ou non."""

    def __init__(self, test):
        self.t, self.calls, self.writes, self.fail, self.fail_writes = test, [], [], set(), None
        self.agents = {s: json.loads(load("herdr", s, "agent_list.json"))["result"]["agents"]
                       for s in ("alpha", "beta", "empty")}
        self.pinfo, self.screens, self.plain = {}, {}, {}
        for path in glob.glob(os.path.join(FIX, "herdr", "*", "process_info_*.json")):
            info = read_json(path)["result"]["process_info"]
            self.pinfo[(os.path.basename(os.path.dirname(path)), info["pane_id"])] = info
        self.on_prompt, self.on_start, self.next_pid = self.exit_ok, self.start_ok, 9000

    def __call__(self, session, *args, write=False, timeout=30):
        self.calls.append((session,) + args)
        self.timeouts = getattr(self, "timeouts", []) + [timeout]
        if tuple(args[:2]) not in (cs.WRITE if write else cs.READ_ONLY):
            raise AssertionError("appel interdit : %r write=%r" % (args, write))
        if write:
            self.writes.append((session,) + args)
            if self.fail_writes:
                raise cs.HerdrError(self.fail_writes)
            if args[:2] == ("agent", "prompt"):
                self.on_prompt(session, args[2], args[3])
                return ""
            if any(a.get("name") == args[2] for a in self.agents[session]):
                raise cs.HerdrError("herdr agent start: agent_name_taken")  # comportement réel (essai 2)
            self.start_name = args[2]
            self.on_start(session, args[args.index("--pane") + 1], list(args[args.index("--") + 1:]))
            return "{}"
        if session in self.fail:
            raise cs.HerdrError("server unreachable")
        if args[:2] == ("session", "list"):
            return load("session_list.txt")
        if args[:2] == ("agent", "list"):
            return json.dumps({"result": {"agents": self.agents[session]}})
        if args[:2] == ("pane", "read"):
            assert args[3:] == ("--source", "visible", "--ansi"), args
            return self.screens.get((session, args[2]), EMPTY_SCREEN)
        pane = args[3] if args[:2] == ("pane", "process-info") else args[2]
        if args[:2] == ("pane", "process-info"):
            if (session, pane) not in self.pinfo:
                raise cs.HerdrError("pane introuvable")
            return json.dumps({"result": {"process_info": self.pinfo[(session, pane)]}})
        found = self.agent(session, pane) or self.plain.get((session, pane))
        if not found:
            raise cs.HerdrError("pane introuvable")
        return json.dumps({"result": {"pane": found}})

    def agent(self, session, pane):
        return next((a for a in self.agents.get(session, []) if a["pane_id"] == pane), None)

    def exit_ok(self, session, pane, text):
        assert text == "/exit"
        a = self.agent(session, pane)
        self.agents[session].remove(a)
        info = self.pinfo[(session, pane)]
        claude = next(p for p in info["foreground_processes"] if p["name"] == "claude")
        for p in info["foreground_processes"]:
            shutil.rmtree(os.path.join(self.t.proc, str(p["pid"])), ignore_errors=True)
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(self.t.claude, "sessions", "%d.json" % claude["pid"]))
        self.pinfo[(session, pane)] = {"pane_id": pane, "shell_pid": info["shell_pid"],
                                       "foreground_processes": [{"name": "zsh", "pid": info["shell_pid"],
                                                                 "argv": ["zsh"], "cwd": claude["cwd"]}]}
        self.plain[(session, pane)] = {"pane_id": pane, "cwd": a["cwd"], "terminal_id": a["terminal_id"],
                                       "tab_id": a["tab_id"], "workspace_id": a["workspace_id"]}

    def start_ok(self, session, pane, args, uuid=None, cwd=None, argv0="claude", proc_args=None):
        uuid = uuid or args[args.index("--resume") + 1]
        plain, info = self.plain.pop((session, pane)), self.pinfo[(session, pane)]
        cwd = cwd or plain["cwd"]
        self.next_pid += 10
        pid = self.next_pid
        self.t._proc(pid, "claude", info["shell_pid"], 5000 + pid, 102400, 10240)
        with open(os.path.join(self.t.proc, str(pid), "cmdline"), "wb") as fh:
            fh.write(b"\0".join(a.encode() for a in ["claude"] + args) + b"\0")
        write_json(os.path.join(self.t.claude, "sessions", "%d.json" % pid),
                   {"pid": pid, "sessionId": uuid, "procStart": str(5000 + pid), "status": "idle", "cwd": cwd})
        self.pinfo[(session, pane)] = {"pane_id": pane, "shell_pid": info["shell_pid"], "foreground_processes": [
            {"name": "claude", "pid": pid, "argv": [argv0] + (args if proc_args is None else proc_args),
             "cwd": cwd}]}
        self.agents[session].append({
            "agent": "claude", "agent_session": {"value": uuid}, "agent_status": "idle", "cwd": cwd,
            "foreground_cwd": cwd, "pane_id": pane, "tab_id": plain["tab_id"],
            "workspace_id": plain["workspace_id"], "terminal_id": plain["terminal_id"],
            "terminal_title_stripped": "repris", "name": getattr(self, "start_name", None)})


def starting_claude(test, uuid, pid=9500):
    test._proc(pid, "claude", 1, 77, 1000, 0)
    with open(os.path.join(test.proc, str(pid), "cmdline"), "wb") as fh:
        fh.write(b"claude\0--resume\0" + uuid.encode() + b"\0")


class SleepWakeTest(FakeEnvTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self)
        # Le fichier --settings de w59:p7 doit exister : illisible, il rendrait le mode d'édition indéterminable.
        self.settings_file = os.path.join(self.tmp, "settings.json")
        write_json(self.settings_file, {})
        argv = self.world.pinfo[("beta", "w59:p7")]["foreground_processes"][0]["argv"]
        argv[argv.index("/home/user/settings.json")] = self.settings_file
        old = time.time() - 3600  # transcripts calmes
        for path in glob.glob(os.path.join(self.claude, "projects", "*", "*.jsonl")):
            os.utime(path, (old, old))
        for patch in (mock.patch.object(cs, "run_herdr", self.world),
                      mock.patch.object(cs, "pause", lambda s: None),
                      mock.patch.object(cs, "EXIT_TIMEOUT", 0.05),
                      mock.patch.object(cs, "VERIFY_TIMEOUT", 0.05)):
            patch.start()
            self.addCleanup(patch.stop)

    def uuid(self, pane):
        return self.world.agent("beta", pane)["agent_session"]["value"]

    def reg(self):
        path = os.path.join(self.tmp, "state", "cs", "sessions.json")
        return read_json(path)["sessions"] if os.path.exists(path) else {}

    def reasons(self, pane, session="beta"):
        inv = cs.collect()
        a = self.by_pane(inv["agents"])[(session, pane)]
        return cs.sleep_reasons(a, inv, cs.load_registry())

    # ---------------------------------------------------------------- menu interactif

    def menu(self, answers, *extra):
        """Pilote `cs menu` avec les réponses données ; renvoie (code, sortie, questions)."""
        answers, asked = iter(answers), []
        def fake_input(prompt):
            asked.append(prompt)
            return next(answers)  # StopIteration : le menu a posé une question de trop
        with mock.patch("builtins.input", fake_input), mock.patch.object(sys.stdin, "isatty", lambda: True), \
                mock.patch.object(sys.stdout, "isatty", lambda: True, create=True), \
                mock.patch.object(cs, "interactive", lambda: True):
            code, out, err = self.run_main("menu", "--simple", *extra)
        return code, out + err, asked

    def menu_number(self, out, where):
        line = next(l for l in out.splitlines() if " %s " % where in l)
        return line.split()[0]

    def test_parse_numbers(self):
        self.assertEqual(cs.parse_numbers("1 3 5-7", 9), [1, 3, 5, 6, 7])
        self.assertEqual(cs.parse_numbers("2,2 1-2", 3), [2, 1])
        self.assertEqual(cs.parse_numbers("4-4", 4), [4])
        for bad in ("", "  ", "0", "10", "3-1", "a", "1-", "-2", "2-10", "1 x"):
            self.assertIsNone(cs.parse_numbers(bad, 9), bad)

    def test_menu_sleeps_only_selected_after_confirmation(self):
        code, out, _ = self.menu(["q"])
        n, uuid = self.menu_number(out, "beta:w4W:p1"), self.uuid("w4W:p1")
        code, out, asked = self.menu(["s", n, "y", "q"])
        self.assertEqual(code, 0)
        self.assertIn("[y/N]", asked[2])  # confirmation de cs sleep, non contournée
        self.assertEqual([u for u, r in self.reg().items() if r.get("state") == "sleeping"], [uuid])
        self.assertIsNone(self.world.agent("beta", "w4W:p1"))
        self.assertIsNotNone(self.world.agent("beta", "w4T:p1"))  # voisine intacte
        # La session en veille figure en fin de menu et se réveille par son numéro.
        code, out, _ = self.menu(["q"])
        line = [l for l in out.splitlines() if "beta:w4W:p1" in l][0]
        self.assertIn("sleeping", line)
        code, out, asked = self.menu(["w", line.split()[0], "y", "q"])
        self.assertIn("woken", out)
        self.assertEqual(self.reg(), {})

    def test_menu_multiple_selection_sleeps_exactly_those(self):
        code, out, _ = self.menu(["q"])
        picked = {self.uuid(p) for p in ("w4T:p1", "w4W:p1")}
        code, out, _ = self.menu(["s", "%s %s" % (self.menu_number(out, "beta:w4T:p1"),
                                                   self.menu_number(out, "beta:w4W:p1")), "y", "q"])
        self.assertEqual({u for u, r in self.reg().items() if r.get("state") == "sleeping"}, picked)

    def test_menu_refused_session_and_declined_confirmation_change_nothing(self):
        code, out, _ = self.menu(["q"])
        current, idle = self.menu_number(out, "beta:w5J:p1"), self.menu_number(out, "beta:w4W:p1")
        code, out, _ = self.menu(["s", current, "q"])  # refusée : pas de question, rien d'écrit
        self.assertIn("session running cs", out)
        code, out, _ = self.menu(["s", idle, "n", "q"])  # confirmation refusée
        self.assertEqual(self.world.writes, [])
        self.assertEqual(self.reg(), {})

    def test_menu_invalid_input_changes_nothing(self):
        code, out, asked = self.menu(["x", "s", "0", "w", "", "p", "1-99", "u", "abc", "r", "q"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Unknown action"), 1)
        self.assertEqual(out.count("No valid selection"), 4)
        shown = out.count("Memory: RAM")
        out2 = self.menu(["x", "s", "0", "w", "", "p", "1-99", "u", "abc", "q"])[1]
        self.assertEqual(shown, out2.count("Memory: RAM") + 1)  # r réaffiche la liste
        self.assertEqual(self.world.writes, [])
        self.assertEqual(self.reg(), {})

    def test_menu_pin_and_unpin_with_confirmation(self):
        code, out, _ = self.menu(["q"])
        n = self.menu_number(out, "beta:w4W:p1")
        self.menu(["p", n, "n", "q"])
        self.assertEqual(self.reg(), {})
        self.menu(["p", n, "y", "q"])
        self.assertTrue(self.reg()[self.uuid("w4W:p1")]["pinned"])
        code, out, _ = self.menu(["q"])
        self.assertIn("pinned", [l for l in out.splitlines() if "beta:w4W:p1" in l][0])
        self.menu(["u", n, "y", "q"])
        self.assertEqual(self.reg(), {})
        self.assertEqual(self.world.writes, [])  # l'épinglage n'agit jamais sur Herdr

    def test_menu_env_filter_and_eof(self):
        code, out, _ = self.menu(["q"], "--env", "alpha")
        self.assertNotIn("beta:", out)
        def eof(prompt):
            raise EOFError
        with mock.patch("builtins.input", eof), mock.patch.object(cs, "interactive", lambda: True):
            self.assertEqual(self.run_main("menu")[0], 0)

    # ---------------------------------------------------------------- interface plein écran

    def tui_rows(self):
        return {r["where"]: r for r in cs.tui_rows(cs.collect(), cs.load_registry())}

    def test_tui_rows_keep_activity_protection_admissibility_apart(self):
        self.run_main("pin", "beta:w4T:p1")
        rows = self.tui_rows()
        idle, pinned, busy, current = (rows["beta:" + p] for p in ("w4W:p1", "w4T:p1", "w59:p1", "w5J:p1"))
        self.assertEqual((idle["activity"], idle["pinned"], idle["reasons"], idle["display"]),
                         ("idle", False, [], ("ok", "Idle")))
        self.assertEqual((pinned["activity"], pinned["pinned"], pinned["display"]), ("idle", True, ("pinned", "Pinned")))
        self.assertIn("pinned", pinned["reasons"])
        self.assertEqual((busy["activity"], busy["display"]), ("busy", ("busy", "Busy")))
        self.assertIn("session running cs", current["reasons"])
        self.world.screens[("beta", "w4W:p1")] = DRAFT_SCREEN  # inactive mais non admissible
        r = self.tui_rows()["beta:w4W:p1"]
        self.assertEqual((r["activity"], r["pinned"], r["display"]), ("idle", False, ("refused", "Not eligible")))

    def test_tui_columns_adapt_to_width(self):
        names = lambda w: [n for n, _, _ in cs.tui_columns(w)]
        self.assertIn("TOTAL", names(200))
        self.assertIn("PROJECT", names(200))
        self.assertNotIn("PROJECT", names(120))
        self.assertIn("TOTAL", names(120))
        self.assertEqual(names(80), ["", "SESSION", "STATE", "TITLE", "LAST MSG", "RAM", "SWAP"])
        for w in (80, 100, 120, 160, 250):
            cols = cs.tui_columns(w)
            self.assertLessEqual(sum(c[1] for c in cols) + len(cols) - 1, w - 1, w)

    def test_tui_keys_navigation_selection_and_actions(self):
        K = cs.curses
        rows = self.tui_rows()
        st = cs.TuiState(["alpha", "beta"])
        st.set_rows(list(rows.values()))
        where = lambda: st.visible()[st.cursor]["where"]
        st.cursor = [r["where"] for r in st.visible()].index("beta:w5J:p1")
        cs.tui_key(st, ord(" "))  # non admissible : pas de coche, raison affichée
        self.assertEqual(st.selected, set())
        self.assertIn("session running cs", st.message)
        st.cursor = [r["where"] for r in st.visible()].index("beta:w4W:p1")
        cs.tui_key(st, ord(" "))
        self.assertEqual(st.selected, {rows["beta:w4W:p1"]["uuid"]})
        cs.tui_key(st, K.KEY_UP)
        self.assertEqual(where(), "beta:w4W:p1")
        self.assertIsNone(cs.tui_key(st, 10))  # Entrée : barre d'action
        self.assertEqual([c[0] for c in st.choices], ["Sleep (1)", "Cancel"])
        self.assertIsNone(cs.tui_key(st, 27))  # Échap ferme la barre, garde la sélection
        self.assertIsNone(st.choices)
        self.assertEqual(len(st.selected), 1)
        cs.tui_key(st, 10)
        decision = cs.tui_key(st, 10)
        self.assertEqual((decision[0], decision[1], [r["where"] for r in decision[2]]), ("run", "sleep", ["beta:w4W:p1"]))
        cs.tui_key(st, 10); cs.tui_key(st, K.KEY_RIGHT)
        self.assertIsNone(cs.tui_key(st, 10))  # « Annuler »
        self.assertEqual(cs.tui_key(st, ord("p"))[1], "pin")
        cs.tui_key(st, ord("e"))
        self.assertEqual(st.env, "alpha")
        self.assertTrue(all(r["env"] == "alpha" for r in st.visible()))
        cs.tui_key(st, ord("E")); cs.tui_key(st, ord("E"))
        self.assertEqual(st.env, "beta")
        self.assertEqual(cs.tui_key(st, ord("r")), ("refresh",))
        st.selected = {"x"}
        self.assertIsNone(cs.tui_key(st, 27))  # Échap vide d'abord la sélection
        self.assertEqual(cs.tui_key(st, 27), ("quit",))
        self.assertEqual(cs.tui_key(st, ord("q")), ("quit",))

    def test_tui_guards_enter_unpin_and_stale_selection(self):
        self.run_main("pin", "beta:w4T:p1")
        st = cs.TuiState([])
        st.set_rows(cs.tui_rows(cs.collect(), cs.load_registry()))
        index = lambda w: [r["where"] for r in st.visible()].index(w)
        st.cursor = index("beta:w5J:p1")  # non admissible, rien de coché
        self.assertIsNone(cs.tui_key(st, 10))
        self.assertIsNone(st.choices)
        self.assertIn("nothing to confirm", st.message)
        st.cursor = index("beta:w4T:p1")
        self.assertEqual(cs.tui_key(st, ord("p"))[1], "unpin")
        st.cursor = index("beta:w4W:p1")
        cs.tui_key(st, ord(" "))
        self.world.screens[("beta", "w4W:p1")] = DRAFT_SCREEN  # devenue non admissible entre deux écrans
        st.set_rows(cs.tui_rows(cs.collect(), cs.load_registry()))
        self.assertEqual(st.selected, set())

    def test_tui_mixed_selection_offers_separate_actions(self):
        self.run_main("sleep", "beta:w4W:p1", "--yes")
        st = cs.TuiState([])
        st.set_rows(cs.tui_rows(cs.collect(), cs.load_registry()))
        st.selected = {r["uuid"] for r in st.visible() if not r["reasons"]}
        cs.tui_key(st, 10)
        self.assertEqual([c[1] for c in st.choices], ["sleep", "wake", None])
        self.assertTrue(all(r["action"] == c[1] for c in st.choices[:2] for r in c[2]))

    def test_tui_draw_fits_every_width(self):
        class Screen:
            def __init__(self, h, w):
                self.h, self.w, self.lines = h, w, {}
            def getmaxyx(self):
                return self.h, self.w
            def erase(self):
                self.lines = {}
            def refresh(self):
                pass
            def addnstr(self, y, x, text, n, attr=0):
                assert 0 <= y < self.h and x + min(len(text), n) <= self.w - 1, (y, x, text, n)
                old = self.lines.get(y, "").ljust(x)
                self.lines[y] = old[:x] + text[:n] + old[x + len(text[:n]):]  # écrase, comme curses
        st = cs.TuiState(["alpha", "beta"])
        st.set_rows(cs.tui_rows(cs.collect(), cs.load_registry()))
        mem = {"MemAvailable": 8 << 20, "SwapTotal": 16 << 20, "SwapFree": 4 << 20}
        for h, w in ((15, 80), (40, 120), (50, 220), (15, 300)):
            scr = Screen(h, w)
            st.cursor = len(st.visible()) - 1  # défilement jusqu'en bas
            cs.tui_draw(scr, st, mem, {})
            text = "\n".join(scr.lines.values())
            self.assertIn("LAST MSG", text)
            self.assertEqual("TOTAL" in scr.lines[1], w >= 120, w)
            self.assertIn("▶", text)  # la ligne courante reste visible
            self.assertIn("beta", scr.lines[0])  # l'indicateur mémoire ne masque pas les environnements
        st.choices = [("Sleep (1)", "sleep", []), ("Cancel", None, [])]
        cs.tui_draw(Screen(20, 100), st, mem, {})

    def test_tui_runs_action_through_direct_command(self):
        uuid, calls = self.uuid("w4W:p1"), []
        def fake_wrapper(fn, st, mem):  # 1er écran : veille de w4W:p1 ; 2e : quitter
            calls.append(1)
            if len(calls) > 1:
                return ("quit",)
            return ("run", "sleep", [r for r in st.visible() if r["where"] == "beta:w4W:p1"])
        answers, asked = iter(["y", ""]), []
        def fake_input(prompt):
            asked.append(prompt)
            return next(answers)
        with mock.patch.object(cs.curses, "wrapper", fake_wrapper), mock.patch.object(cs, "tui_possible", lambda: True), \
                mock.patch.object(cs, "interactive", lambda: True), mock.patch.object(sys.stdin, "isatty", lambda: True), \
                mock.patch("builtins.input", fake_input):
            code, out, err = self.run_main("menu")
        self.assertEqual(code, 0)
        self.assertIn("Put to sleep", asked[0])  # confirmation non contournée
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_tui_falls_back_to_numbered_menu(self):
        def broken(*a):
            raise cs.curses.error("setupterm")
        with mock.patch.object(cs.curses, "wrapper", broken), mock.patch.object(cs, "tui_possible", lambda: True), \
                mock.patch.object(cs, "interactive", lambda: True), mock.patch("builtins.input", lambda p: "q"):
            code, out, err = self.run_main("menu")
        self.assertEqual(code, 0)
        self.assertIn("numbered menu", err)
        self.assertIn("#", out)
        with mock.patch.object(cs, "tui_possible", lambda: False), mock.patch.object(cs, "interactive", lambda: True), \
                mock.patch("builtins.input", lambda p: "q"):
            self.assertIn("#", self.run_main("menu")[1])

    def test_bare_cs_lists_without_terminal(self):
        with mock.patch.object(cs, "interactive", lambda: False):
            code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("Agents in Herdr", out)
        with mock.patch.object(cs, "interactive", lambda: False), self.assertRaises(SystemExit):
            self.run_main("menu")

    # ---------------------------------------------------------------- éligibilité

    def test_eligible_session_has_no_reason(self):
        self.assertEqual(self.reasons("w4W:p1"), [])
        self.assertEqual(self.reasons("w59:p7"), [])  # argv avec --settings et --mcp-config

    def test_refusal_reasons(self):
        self.assertIn("session running cs", self.reasons("w5J:p1"))
        self.assertIn("activity: busy", self.reasons("w59:p1"))  # Claude « shell »
        self.world.screens[("beta", "w4W:p1")] = DRAFT_SCREEN
        self.assertEqual(self.reasons("w4W:p1"), ["text being typed in the prompt box"])
        self.world.screens[("beta", "w4W:p1")] = "screen without a prompt box"
        self.assertEqual(self.reasons("w4W:p1"), ["prompt box unreadable"])
        self.world.screens.clear()
        self.run_main("pin", "beta:w4W:p1")
        self.assertEqual(self.reasons("w4W:p1"), ["pinned"])

    def test_refusal_late_child_and_recent_transcript(self):
        a = self.world.agent("beta", "w4W:p1")
        pid = self.by_pane(cs.collect()["agents"])[("beta", "w4W:p1")]["pid"]
        tck = os.sysconf("SC_CLK_TCK")
        self._proc(8888, "vite", pid, 5000 + pid + 120 * tck, 1000, 0)
        self.assertIn("child process started after the session: vite", self.reasons("w4W:p1"))
        shutil.rmtree(os.path.join(self.proc, "8888"))
        path = glob.glob(os.path.join(self.claude, "projects", "*", a["agent_session"]["value"] + ".jsonl"))[0]
        sub = os.path.join(os.path.splitext(path)[0], "subagents")
        os.makedirs(sub)
        open(os.path.join(sub, "agent-1.jsonl"), "w").close()  # sous-agent actif
        self.assertTrue(any(r.startswith("transcript modified") for r in self.reasons("w4W:p1")))

    def test_refusal_duplicate_uuid(self):
        twin = dict(self.world.agent("beta", "w4W:p1"), pane_id="w4W:p2")
        self.world.agents["beta"].append(twin)
        self.world.pinfo[("beta", "w4W:p2")] = self.world.pinfo[("beta", "w4W:p1")]
        self.assertIn("UUID open in several panes", self.reasons("w4W:p1"))

    def test_refusal_process_shape(self):
        info = self.world.pinfo[("beta", "w4W:p1")]
        claude = info["foreground_processes"][0]
        info["shell_pid"] = claude["pid"]  # exec claude : le shell, c'est claude
        self.assertIn("claude is the pane's shell: /exit would close the pane", self.reasons("w4W:p1"))
        info["shell_pid"] = 1
        self.assertIn("claude was not started directly by the pane's shell", self.reasons("w4W:p1"))

    def test_refusal_cwd_and_argv(self):
        self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"][0]["cwd"] = "/ailleurs"
        self.assertIn("working directory differs between Herdr and the process", self.reasons("w4W:p1"))
        self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"][0].update(
            cwd=self.world.agent("beta", "w4W:p1")["cwd"], argv=["claude", "fais ceci"])
        self.assertIn("unsupported launch argument: positional argument", self.reasons("w4W:p1"))

    def test_current_session_by_ancestry(self):
        pid = self.by_pane(cs.collect()["agents"])[("beta", "w4W:p1")]["pid"]
        with mock.patch.object(cs, "own_ancestors", lambda procs: {pid}), \
                mock.patch.dict(os.environ, {"HERDR_SESSION": "", "HERDR_PANE_ID": ""}):
            self.assertIn("session running cs", self.reasons("w4W:p1"))

    # ---------------------------------------------------------------- mise en veille

    def test_dry_run_changes_nothing(self):
        code, out, err = self.run_main("sleep", "--env", "beta", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.world.writes, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "cs", "sessions.json")))
        self.assertIn("eligible: beta:w4W:p1", out)
        self.assertIn("session running cs", out)
        self.assertIn("Dry run: nothing done", out)

    def test_sleep_success(self):
        uuid = self.uuid("w4W:p1")
        seen = {}
        real = self.world.exit_ok

        def check_then_exit(session, pane, text):
            seen["state"] = self.reg()[uuid]["state"]  # registre écrit AVANT /exit
            real(session, pane, text)

        self.world.on_prompt = check_then_exit
        code, out, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seen["state"], "exit-pending")
        self.assertEqual(self.world.writes, [("beta", "agent", "prompt", "w4W:p1", "/exit")])
        rec = self.reg()[uuid]
        self.assertEqual(rec["state"], "sleeping")
        self.assertEqual(rec["location"]["pane_id"], "w4W:p1")
        self.assertEqual(rec["argv"][0], "claude")
        self.assertIn("OK   beta:w4W:p1", out)
        self.assertIn("System measurements (observed)", out)
        self.assertIn("Estimated freed (1 session(s))", out)
        self.assertIn("sleeping", self.run_main("list")[1])
        # Nouvelle exécution : pas de seconde fermeture.
        code, out, _ = self.run_main("sleep", uuid, "--yes")
        self.assertIn("already sleeping", out)
        self.assertEqual(len(self.world.writes), 1)

    def test_sleep_timeout_keeps_pending_and_never_kills(self):
        uuid = self.uuid("w4W:p1")
        self.world.on_prompt = lambda *a: None  # /exit ignoré
        code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("exit not confirmed: claude process still alive", out)
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
        self.assertEqual([w[1:3] for w in self.world.writes], [("agent", "prompt")])  # aucune autre action
        # Relance immédiate : la sortie peut être encore en cours (hooks lents), pas de second /exit.
        code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("exit may still be in progress: state kept", out)
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
        self.assertEqual(len(self.world.writes), 1)
        # Après le délai de grâce : session toujours vivante, l'état est effacé.
        with mock.patch.object(cs, "EXIT_GRACE_SECONDS", 0):
            code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--dry-run")
            self.assertIn("reconciliation (simulated)", out)
            self.assertEqual(self.reg()[uuid]["state"], "exit-pending")  # dry-run : intact
            self.assertEqual(cs.reconcile(cs.collect(), False),
                             ["%s: exit did not happen, session still open: state cleared" % uuid[:8]])
        self.assertNotIn(uuid, self.reg())
        self.assertEqual(len(self.world.writes), 1)

    def test_exit_done_but_herdr_still_lists_agent(self):
        uuid = self.uuid("w4W:p1")
        real = self.world.exit_ok

        def exit_stale_herdr_then_crash(session, pane, text):
            stale = json.loads(json.dumps(self.world.agent(session, pane)))
            real(session, pane, text)
            self.world.agents[session].append(stale)  # Herdr détecte la sortie en retard
            raise KeyboardInterrupt

        self.world.on_prompt = exit_stale_herdr_then_crash
        self.assertEqual(self.run_main("sleep", "beta:w4W:p1", "--yes")[0], 130)
        for grace in (300, 0):  # même hors délai de grâce : le processus mort fait foi
            with mock.patch.object(cs, "EXIT_GRACE_SECONDS", grace):
                cs.reconcile(cs.collect(), False)
            self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
            self.assertEqual(self.reg()[uuid]["argv"][0], "claude")  # infos de reprise conservées
        self.world.agents["beta"].remove(self.world.agent("beta", "w4W:p1"))  # Herdr à jour
        self.assertEqual(cs.reconcile(cs.collect(), False),
                         ["%s: exit confirmed afterwards: sleeping" % uuid[:8]])
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")
        self.assertEqual(len(self.world.writes), 1)

    def test_exit_done_but_registry_not_updated(self):
        uuid = self.uuid("w4W:p1")
        real = self.world.exit_ok

        def exit_then_crash(session, pane, text):
            real(session, pane, text)
            raise KeyboardInterrupt  # cs interrompu juste après la fermeture

        self.world.on_prompt = exit_then_crash
        code, _, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 130)
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
        with cs.op_lock(uuid):  # le verrou a bien été relâché
            pass
        code, out, _ = self.run_main("sleep", uuid, "--yes")
        self.assertIn("exit confirmed afterwards: sleeping", out)
        self.assertIn("already sleeping", out)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")
        self.assertEqual(len(self.world.writes), 1)  # aucun second /exit

    def test_exit_pending_without_recorded_process_is_kept(self):
        uuid = "00000000-0000-4000-8000-0000000000aa"  # aucune session ouverte avec cet UUID
        with cs.registry_update() as reg:
            reg["sessions"][uuid] = {"state": "exit-pending", "argv": ["claude"], "pinned": False}
        self.assertEqual(cs.reconcile(cs.collect(), False),
                         ["%s: exit uncertain: recorded process unknown" % uuid[:8]])
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")

    def test_exit_send_failure_keeps_pending(self):
        uuid = self.uuid("w59:p7")
        self.world.fail_writes = "failure with " + SECRET
        code, out, err = self.run_main("sleep", "beta:w59:p7", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn(SECRET, json.dumps(self.reg()[uuid].get("last_error")))

    def test_state_change_between_selection_and_execution(self):
        def become_busy(prompt):
            self.world.agent("beta", "w4W:p1")["agent_status"] = "working"
            return "y"

        with mock.patch("builtins.input", become_busy), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("sleep", "beta:w4W:p1")
        self.assertEqual(code, 1)
        self.assertIn("refused at the last check", out)
        self.assertEqual(self.world.writes, [])
        self.assertEqual(self.reg(), {})

    def test_concurrent_operation_on_same_uuid(self):
        uuid = self.uuid("w4W:p1")
        with cs.op_lock(uuid):
            code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("is already operating", out)
        self.assertEqual(self.world.writes, [])

    def test_confirmation(self):
        with mock.patch.object(sys.stdin, "isatty", lambda: False), self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            cs.main(["sleep", "beta:w4W:p1"])
        self.assertEqual(ctx.exception.code, 2)
        with mock.patch("builtins.input", lambda p: "n"), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("sleep", "beta:w4W:p1")
        self.assertIn("Cancelled", out)
        self.assertEqual(self.world.writes, [])

    def test_env_sleep_skips_ineligible(self):
        self.run_main("pin", "beta:w53:p1")
        code, out, _ = self.run_main("sleep", "--env", "beta", "--yes")
        self.assertEqual(code, 0, out)
        closed = sorted(w[3] for w in self.world.writes)
        self.assertEqual(closed, ["w4T:p1", "w4W:p1", "w59:p7"])
        self.assertIn("pinned", out)

    # ---------------------------------------------------------------- réveil

    def sleep(self, pane):
        code, out, err = self.run_main("sleep", "beta:" + pane, "--yes")
        self.assertEqual(code, 0, out + err)
        return self.reg()

    def test_wake_roundtrip_and_args(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 0, out + err)
        start = self.world.writes[-1]
        self.assertEqual(start[:9], ("beta", "agent", "start", cs.fallback_agent_name(uuid), "--kind", "claude",
                                     "--pane", "w59:p7", "--timeout"))
        args = list(start[start.index("--") + 1:])
        self.assertEqual(args[-2:], ["--resume", uuid])
        # Le JSON passe par un fichier privé : ni Herdr (donc l'historique du shell) ni la
        # ligne de commande du processus ne voient le secret.
        self.assertFalse(any(SECRET in str(w) for w in self.world.writes))
        path = args[args.index("--mcp-config") + 1]
        self.assertEqual(path, os.path.join(cs.args_root(), uuid, "mcp-config-1.json"))
        with open(path) as fh:
            self.assertEqual(fh.read(), '{"mcpServers":{"example":{"command":"x","env":{"API_TOKEN":"%s"}}}}' % SECRET)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        for d in (os.path.dirname(path), cs.args_root(), cs.state_dir()):
            self.assertEqual(os.stat(d).st_mode & 0o777, 0o700, d)
        self.assertNotIn(SECRET, out + err)
        self.assertIn("1 JSON argument(s) passed through a private file", out)
        self.assertNotIn(uuid, self.reg())  # non épinglée : entrée retirée après vérification
        self.assertIn("woken in beta:w59:p7", out)
        self.assertIn("Footprint observed after wake", out)
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("already open", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)

    def settle(self, pane, uuid):
        """Session réveillée devenue calme et connue de Herdr comme les autres."""
        self.world.agent("beta", pane).update(revision=1, state_change_seq=1)
        for t in glob.glob(os.path.join(self.claude, "projects", "*", uuid + ".jsonl")):
            os.utime(t, (time.time() - 600,) * 2)

    def test_free_text_options_are_announced_on_wake(self):
        u = "00000000-0000-4000-8000-0000000000aa"
        self.assertEqual(cs.typed_value_options(["claude", "--append-system-prompt", "x", "--agents={}",
                                                  "--settings", "{}"], u), ["--agents", "--append-system-prompt"])
        self.assertEqual(cs.typed_value_options(["claude"], u), [])

    def test_measure_failure_after_action_does_not_deny_it(self):
        real, calls = cs.meminfo, []
        def flaky():
            calls.append(1)
            if len(calls) > 1:
                raise OSError(5, "Input/output error")
            return real()
        with mock.patch.object(cs, "meminfo", flaky):
            code, out, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("sleeping", out)
        self.assertIn("System measurements unavailable", out)
        self.assertNotIn("nothing was done", err)

    def test_private_args_forms(self):
        u = "00000000-0000-4000-8000-0000000000aa"
        root = os.path.join(cs.args_root(), u)
        args, files = cs.private_args(["--settings", '{"a":1}', "--mcp-config", "/x.json", ' {"b":2}',
                                       "--mcp-config={\"c\":3}", "--settings=/y.json", "-n", "{nom}",
                                       "--resume", u], u)
        self.assertEqual(args, ["--settings", root + "/settings-1.json", "--mcp-config", "/x.json",
                                root + "/mcp-config-2.json", "--mcp-config=" + root + "/mcp-config-3.json",
                                "--settings=/y.json", "-n", "{nom}", "--resume", u])
        self.assertEqual(list(files.values()), ['{"a":1}', ' {"b":2}', '{"c":3}'])  # octets exacts
        self.assertEqual(cs.private_args(args, u), (args, {}))  # cycle suivant : chemins rejoués
        self.assertEqual(cs.cited_private_files(args), list(files))

    def test_second_cycle_replays_private_path_without_rewriting(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        self.run_main("wake", uuid, "--yes")
        path = os.path.join(cs.args_root(), uuid, "mcp-config-1.json")
        old = time.time() - 600
        os.utime(path, (old, old))
        self.settle("w59:p7", uuid)
        self.sleep("w59:p7")  # l'argv enregistré cite maintenant le chemin
        self.assertIn(path, self.reg()[uuid]["argv"])
        code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 0, out + err)
        start = self.world.writes[-1]
        self.assertIn(path, start)
        self.assertEqual(os.stat(path).st_mtime, old)  # pas réécrit
        # Permissions élargies entre deux cycles : rétablies au réveil suivant.
        self.settle("w59:p7", uuid)
        self.sleep("w59:p7")
        os.chmod(path, 0o644)
        os.chmod(os.path.dirname(path), 0o755)
        self.assertEqual(self.run_main("wake", uuid, "--yes")[0], 0)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        self.assertFalse(any(SECRET in str(w) for w in self.world.writes))

    def test_missing_private_file_refuses_wake(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        self.run_main("wake", uuid, "--yes")
        self.settle("w59:p7", uuid)
        self.sleep("w59:p7")
        os.unlink(os.path.join(cs.args_root(), uuid, "mcp-config-1.json"))
        starts = sum(w[2] == "start" for w in self.world.writes)
        code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertIn("private cs argument file missing", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), starts)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_private_file_write_failure_launches_nothing(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        os.makedirs(cs.state_dir(), exist_ok=True)
        os.symlink(self.tmp, cs.args_root())  # lien symbolique : refusé avant toute lecture
        code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, cs.EXIT_ERROR)
        self.assertIn("nothing was read or changed", err)
        os.unlink(cs.args_root())
        open(cs.args_root(), "w").close()  # un fichier à la place du dossier : écriture impossible
        os.chmod(cs.args_root(), 0o600)
        with mock.patch.object(cs, "check_private_dir", lambda p: None), \
                mock.patch.object(cs, "secure_state", lambda: []):
            code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertIn("private arguments not written", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_sweep_keeps_files_while_anything_depends_on_them(self):
        inv, reg = cs.collect(), cs.load_registry()
        dead, kept_reg, kept_proc = (str(uuid_mod.UUID(int=i, version=4)) for i in (101, 102, 103))
        for u in (dead, kept_reg, kept_proc):
            os.makedirs(os.path.join(cs.args_root(), u))
            open(os.path.join(cs.args_root(), u, "settings-1.json"), "w").close()
        reg["sessions"][kept_reg] = {"pinned": True}
        with mock.patch.object(cs, "processes_citing", lambda u: [1] if u == kept_proc else []), \
                mock.patch.object(cs, "load_registry", lambda: reg):
            self.assertEqual(cs.sweep_private_files(dict(inv, blind=True), reg), [])  # inventaire incomplet
            self.assertEqual(cs.sweep_private_files(inv, None), [])  # registre illisible
            self.assertEqual(cs.sweep_private_files(inv, reg), [dead])
        self.assertEqual(sorted(os.listdir(cs.args_root())), sorted([kept_reg, kept_proc]))

    def test_wake_reuses_agent_name_and_waits_long_enough(self):
        uuid = self.uuid("w4W:p1")  # agent nommé « name-1 » dans Herdr
        self.sleep("w4W:p1")
        self.run_main("wake", uuid, "--yes")
        self.assertEqual(self.world.writes[-1][3], "name-1")
        start_timeout = self.world.timeouts[self.world.calls.index(self.world.writes[-1])]
        self.assertGreater(start_timeout, int(cs.AGENT_START_TIMEOUT_MS) / 1000)
        uuid = self.uuid("w53:p1")  # sans nom : nom propre à la conversation
        self.sleep("w53:p1")
        self.run_main("wake", uuid, "--yes")
        self.assertEqual(self.world.writes[-1][3], cs.fallback_agent_name(uuid))

    def test_several_wakes_in_one_environment(self):
        """Régression de l'essai 2 : agent_name_taken au second réveil d'un même environnement."""
        uuids = [self.uuid(p) for p in ("w53:p1", "w59:p7", "w4T:p1")]  # trois sessions sans nom
        for pane in ("w53:p1", "w59:p7", "w4T:p1"):
            self.sleep(pane)
        for uuid in uuids:
            code, out, _ = self.run_main("wake", uuid, "--yes")
            self.assertEqual(code, 0, out)
        names = [w[3] for w in self.world.writes if w[2] == "start"]
        self.assertEqual(len(set(names)), 3)
        self.assertEqual(self.reg(), {})

    def test_agent_name_taken_is_refused_before_launch(self):
        uuid = self.uuid("w4W:p1")  # nom d'origine « name-1 »
        self.sleep("w4W:p1")
        self.world.agent("beta", "w53:p1")["name"] = "name-1"  # repris entre-temps par un autre agent
        self.run_main("wake", uuid, "--yes")
        self.assertEqual(self.world.writes[-1][3], cs.fallback_agent_name(uuid))
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        self.world.agent("beta", "w4T:p1")["name"] = cs.fallback_agent_name(uuid)  # nom de repli pris aussi
        code, out, _ = self.run_main("wake", uuid, "--dry-run")
        self.assertIn("no free Herdr agent name in beta", out)
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(sum(w[2] == "start" and w[4] != "name-1" and w[3] != cs.fallback_agent_name(self.uuid("w4W:p1"))
                             for w in self.world.writes if w[2] == "start"), 0)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")  # rien lancé, rien en attente

    def test_wake_replaces_old_resume_options(self):
        for pane in ("w4W:p1", "w53:p1"):
            uuid = self.uuid(pane)
            self.sleep(pane)
            self.run_main("wake", uuid, "--yes")
            args = list(self.world.writes[-1][self.world.writes[-1].index("--") + 1:])
            self.assertEqual(args, ["--resume", uuid], pane)

    def test_wake_pinned_keeps_protection(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self.run_main("pin", uuid)
        self.run_main("wake", uuid, "--yes")
        self.assertEqual((self.reg()[uuid]["pinned"], self.reg()[uuid].get("state")), (True, None))

    def test_wake_dry_run_and_refusals(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        code, out, _ = self.run_main("wake", uuid, "--dry-run")
        self.assertIn("eligible", out)
        plain = self.world.plain[("beta", "w4W:p1")]
        cases = [
            (lambda: plain.update(terminal_id="term_autre"), "different terminal"),
            (lambda: plain.update(cwd="/ailleurs"), "pane directory differs"),
            (lambda: self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"].append(
                {"name": "vim", "pid": 1, "argv": ["vim"]}), "pane not at the shell prompt"),
            (lambda: self.world.plain.pop(("beta", "w4W:p1")), "not found: nothing is recreated automatically"),
            (lambda: self.world.fail.add("alpha"), "Herdr environment unreachable"),
        ]
        for apply, expected in cases:
            world_plain, world_pinfo = dict(self.world.plain), {k: json.loads(json.dumps(v)) for k, v in self.world.pinfo.items()}
            apply()
            code, out, _ = self.run_main("wake", uuid, "--yes")
            self.assertEqual(code, 1, expected)
            self.assertIn(expected, out)
            self.world.plain, self.world.pinfo, self.world.fail = world_plain, world_pinfo, set()
            plain = self.world.plain[("beta", "w4W:p1")]
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)

    def test_wake_state_change_between_selection_and_execution(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")

        def pane_gets_busy(prompt):  # l'utilisateur lance une commande pendant la question
            self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"].append(
                {"name": "vim", "pid": 1, "argv": ["vim"]})
            return "y"

        with mock.patch("builtins.input", pane_gets_busy), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("wake", uuid)
        self.assertEqual(code, 1)
        self.assertIn("refused at the last check: pane not at the shell prompt", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_wake_refused_when_conversation_runs_elsewhere(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self._proc(4343, "claude", 1, 77, 1000, 0)
        write_json(os.path.join(self.claude, "sessions", "4343.json"),
                   {"pid": 4343, "sessionId": uuid, "procStart": "77", "status": "idle"})
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("a claude process already runs this conversation (pid 4343)", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)

    def test_wake_start_failure_then_reconcile(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self.world.fail_writes = "agent_pane_unavailable"
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.world.fail_writes = None
        # Tout de suite : le démarrage peut encore être en cours, aucun relancement.
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("wake uncertain: start may still be in progress", out)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):
            code, out, _ = self.run_main("wake", uuid, "--dry-run")
            self.assertIn("wake did not complete: sleeping again", out)
            code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("reconciliation: %s: wake did not complete" % uuid[:8], out)
        self.assertEqual(code, 0, out)
        self.assertNotIn(uuid, self.reg())

    def test_wake_succeeded_but_verification_failed(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        real = self.world.start_ok
        self.world.on_start = lambda s, p, a: real(s, p, a, cwd="/home/user/autre")
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("wake not verified: different directory", out)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        # Relance : session ouverte mais toujours non conforme, rien n'est relancé.
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("wake not verified: different directory", out)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)
        a = self.by_pane(cs.collect()["agents"])[("beta", "w4W:p1")]
        self.assertEqual(a["activity"], "unknown")  # fail-closed tant que non résolu

    def test_wake_started_with_another_uuid(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        real = self.world.start_ok
        self.world.on_start = lambda s, p, a: real(s, p, a, uuid="00000000-0000-4000-8000-0000000000ee")
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        code, out, _ = self.run_main("wake", uuid, "--yes")  # pane désormais occupé
        self.assertIn("pane busy with a claude agent", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)

    # ---------------------------------------------------------------- revue Codex F1 à F6

    def test_f1_late_start_after_timeout_is_never_relaunched(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")

        def times_out_but_starts(session, pane, args):
            starting_claude(self, uuid)  # le CLI expire, claude démarre quand même
            raise cs.HerdrError("herdr agent start: timed out")

        self.world.on_start = times_out_but_starts
        self.assertEqual(self.run_main("wake", uuid, "--yes")[0], 1)
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):  # même délai écoulé
            code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("wake uncertain: process citing the UUID (pid 9500)", out)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)

    def test_f1_timeout_with_side_effect_confirmed_later(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        real = self.world.start_ok

        def starts_then_errors(session, pane, args):
            real(session, pane, args)
            raise cs.HerdrError("herdr agent start: timed out")

        self.world.on_start = starts_then_errors
        self.assertEqual(self.run_main("wake", uuid, "--yes")[0], 1)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertIn("wake confirmed afterwards", out)
        self.assertIn("already open", out)
        self.assertNotIn(uuid, self.reg())
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)

    def test_f1_absence_needs_every_proof(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self.world.fail_writes = "x"
        self.run_main("wake", uuid, "--yes")
        self.world.fail_writes = None
        rec = cs.load_registry()["sessions"][uuid]
        self.assertEqual(cs.wake_absence_proof(uuid, rec), ["start may still be in progress"])
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):
            self.assertEqual(cs.wake_absence_proof(uuid, rec), [])
            self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"].append({"name": "sh", "pid": 1})
            self.assertEqual(cs.wake_absence_proof(uuid, rec), ["pane not back at the shell prompt"])
            self.world.plain.pop(("beta", "w4W:p1"))
            self.assertEqual(cs.wake_absence_proof(uuid, rec), ["pane cannot be checked"])

    def test_f1_concurrent_relaunch_during_start(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        real, nested = self.world.start_ok, {}

        def start_with_concurrent_cs(session, pane, args):
            with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):  # pire cas : délai déjà écoulé
                nested["result"] = self.run_main("wake", uuid, "--yes")
            real(session, pane, args)

        self.world.on_start = start_with_concurrent_cs
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(nested["result"][0], 1)
        self.assertIn("left as is, another cs is already operating", nested["result"][1])
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 1)

    def test_f2_wake_checks_received_arguments(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        real = self.world.start_ok
        self.world.on_start = lambda s, p, a: real(s, p, a, proc_args=[x for x in a if x != "--strict-mcp-config"])
        code, out, err = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("process arguments differ from the expected ones", out)
        rec = self.reg()[uuid]
        self.assertNotIn(SECRET, out + err + json.dumps(rec["last_error"]))
        self.assertEqual((rec["state"], rec["argv"][0]), ("wake-pending", "claude"))  # reprise conservée

    def test_f2_executable_path_is_a_legitimate_change(self):
        uuid = self.uuid("w59:p7")
        self.sleep("w59:p7")
        real = self.world.start_ok
        self.world.on_start = lambda s, p, a: real(s, p, a, argv0="/home/user/.local/bin/claude")
        self.assertEqual(self.run_main("wake", uuid, "--yes")[0], 0)
        a = {"herdr_session": "beta", "pane_id": "w59:p7", "terminal_id": "term_0007", "cwd": "/x", "argv": None}
        rec = {"location": {"herdr_session": "beta", "pane_id": "w59:p7", "terminal_id": "term_0007", "cwd": "/x"},
               "argv": ["claude"]}
        self.assertEqual(cs.verify_wake(a, rec, uuid), ["process arguments cannot be checked"])
        a["argv"] = ["node", "--resume", uuid]
        self.assertEqual(cs.verify_wake(a, rec, uuid), ["process arguments cannot be checked"])

    def test_f3_secret_in_option_equals_value_is_masked(self):
        uuid = self.uuid("w4W:p1")
        cfg = '{"mcpServers":{"x":{"env":{"API_TOKEN":"%s"}}}}' % SECRET
        self.world.pinfo[("beta", "w4W:p1")]["foreground_processes"][0]["argv"] = ["claude", "--mcp-config=" + cfg]
        self.world.fail_writes = "refus : " + json.dumps(cfg)  # valeur échappée JSON
        code, out, err = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(self.reg()[uuid]["state"], "exit-pending")
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn(SECRET, json.dumps(self.reg()[uuid]["last_error"]))
        self.assertNotIn("SECRET", json.dumps(self.reg()[uuid]["last_error"]))

    def test_f5_change_just_before_exit_aborts(self):
        uuid = self.uuid("w4W:p1")
        cases = [
            (lambda: self.world.agent("beta", "w4W:p1").update(revision=8), "Herdr state changed"),
            (lambda: self.world.agent("beta", "w4W:p1").update(state_change_seq=1293), "Herdr state changed"),
            (lambda: self.world.screens.update({("beta", "w4W:p1"): DRAFT_SCREEN}),
             "text being typed in the prompt box"),
            (lambda: self.world.agent("beta", "w4W:p1").update(agent_status="working"), "Herdr status changed"),
        ]
        real_set_state = cs.set_state
        for change, expected in cases:
            def set_state(u, expected_state, **kw):
                real_set_state(u, expected_state, **kw)
                if kw.get("state") == "exit-pending":
                    change()  # l'utilisateur agit entre le contrôle et l'envoi

            saved = json.loads(json.dumps(self.world.agents))
            with mock.patch.object(cs, "set_state", set_state):
                code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
            self.assertEqual(code, 1, expected)
            self.assertIn("refused at the last check: %s just before /exit" % expected, out)
            self.assertEqual(self.world.writes, [])
            self.assertNotIn(uuid, self.reg())  # rien envoyé : l'entrée créée est retirée
            self.world.agents, self.world.screens = saved, {}

    def test_f5_missing_revision_refuses(self):
        self.world.agent("beta", "w4W:p1").pop("revision")
        code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertIn("Herdr revision unavailable just before /exit", out)
        self.assertEqual(self.world.writes, [])

    def test_f6_terminal_id_absent_or_invalid(self):
        for bad in (None, "", "terminal-3", "term_"):
            agent = self.world.agent("beta", "w4W:p1")
            agent["terminal_id"] = bad
            self.assertIn("missing or invalid terminal id", self.reasons("w4W:p1"), bad)
        agent["terminal_id"] = "term_0004"
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        with cs.registry_update() as reg:
            reg["sessions"][uuid]["location"]["terminal_id"] = None
        self.world.plain[("beta", "w4W:p1")]["terminal_id"] = None
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("recorded terminal id missing or invalid", out)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)

    # ---------------------------------------------------------------- récupération (F8)

    def no_question(self, *argv):
        """Une commande de récupération ne doit jamais proposer d'action."""
        with mock.patch("builtins.input", side_effect=AssertionError("question asked")), \
                mock.patch.object(sys.stdin, "isatty", lambda: True):
            return self.run_main(*argv)

    def test_f8_recovery_commands_never_propose_an_action(self):
        # exit-pending, fermeture effective : cs sleep -> « déjà en veille ».
        uuid = self.uuid_w4w = self.uuid("w4W:p1")
        real = self.world.exit_ok

        def exit_then_crash(session, pane, text):
            real(session, pane, text)
            raise KeyboardInterrupt

        self.world.on_prompt = exit_then_crash
        self.run_main("sleep", "beta:w4W:p1", "--yes")
        code, out, _ = self.no_question("sleep", uuid)
        self.assertIn("already sleeping", out)
        # exit-pending, session restée ouverte au-delà du délai : cs wake -> « déjà ouverte ».
        uuid = self.uuid("w53:p1")
        self.world.on_prompt = lambda *a: None
        self.run_main("sleep", "beta:w53:p1", "--yes")
        with mock.patch.object(cs, "EXIT_GRACE_SECONDS", 0):
            code, out, _ = self.no_question("wake", uuid)
        self.assertIn("already open", out)
        self.assertNotIn(uuid, self.reg())
        # wake-pending confirmé a posteriori : cs wake -> « déjà ouverte ».
        uuid = self.uuid_w4w
        real_start = self.world.start_ok

        def start_then_error(session, pane, args):
            real_start(session, pane, args)
            raise cs.HerdrError("herdr agent start: timed out")

        self.world.on_start = start_then_error
        self.run_main("wake", uuid, "--yes")
        code, out, _ = self.no_question("wake", uuid)
        self.assertIn("already open", out)
        # wake-pending non abouti : cs sleep -> « déjà en veille ».
        uuid = self.uuid("w59:p7")
        self.world.on_prompt = self.world.exit_ok
        self.run_main("sleep", "beta:w59:p7", "--yes")
        self.world.fail_writes = "x"
        self.run_main("wake", uuid, "--yes")
        self.world.fail_writes = None
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):
            code, out, _ = self.no_question("sleep", uuid)
        self.assertIn("already sleeping", out)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_f8_manual_exit_resolves_nonconforming_wake(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        real = self.world.start_ok
        self.world.on_start = lambda s, p, a: real(s, p, a, cwd="/home/user/autre")
        self.run_main("wake", uuid, "--yes")
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.world.exit_ok("beta", "w4W:p1", "/exit")  # l'utilisateur ferme à la main
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):
            code, out, _ = self.no_question("sleep", uuid)
        self.assertIn("already sleeping", out)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_f8_residual_dead_ends_are_kept_not_erased(self):
        """Impasses connues (risque résiduel) : l'entrée reste en attente, forget refuse."""
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self.world.fail_writes = "x"
        self.run_main("wake", uuid, "--yes")
        self.world.fail_writes = None
        self.world.plain.pop(("beta", "w4W:p1"))  # pane disparu après l'échec
        with mock.patch.object(cs, "WAKE_SETTLE_SECONDS", 0):
            self.no_question("wake", uuid)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")
        self.assertEqual(self.run_main("forget", uuid, "--yes")[0], 1)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")

    # ---------------------------------------------------------------- mode vim (essai 0)

    def test_normal_mode_refused_at_check_and_just_before_exit(self):
        write_json(os.path.join(self.claude, "settings.json"), {"editorMode": "vim"})
        normal = SUGGESTION.replace("-- INSERT --", "")
        self.world.screens[("beta", "w4W:p1")] = normal
        code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertIn("vim mode not in insert mode", out)
        self.assertEqual(self.world.writes, [])
        self.world.screens[("beta", "w4W:p1")] = SUGGESTION  # suggestion seule, insertion : admissible
        real_set_state = cs.set_state

        def leaves_insert_mode(u, expected_state, **kw):
            real_set_state(u, expected_state, **kw)
            if kw.get("state") == "exit-pending":
                self.world.screens[("beta", "w4W:p1")] = normal  # Échap entre contrôle et envoi

        with mock.patch.object(cs, "set_state", leaves_insert_mode):
            code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertIn("refused at the last check: vim mode not in insert mode", out)
        self.assertEqual(self.world.writes, [])
        self.world.screens[("beta", "w4W:p1")] = SUGGESTION
        code, out, _ = self.run_main("sleep", "beta:w4W:p1", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.world.writes, [("beta", "agent", "prompt", "w4W:p1", "/exit")])

    def test_without_vim_no_insert_marker_needed(self):
        self.world.screens[("beta", "w4W:p1")] = SUGGESTION.replace("-- INSERT --", "")
        self.assertEqual(self.reasons("w4W:p1"), [])

    def test_forget(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        self.run_main("pin", uuid)
        transcript = glob.glob(os.path.join(self.claude, "projects", "*", uuid + ".jsonl"))[0]
        before = (os.stat(transcript).st_mtime_ns, len(self.world.writes), len(self.world.calls))
        # Sans terminal ni --yes : refus d'usage, rien de modifié.
        with mock.patch.object(sys.stdin, "isatty", lambda: False), self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            cs.main(["forget", uuid])
        self.assertEqual(ctx.exception.code, 2)
        with mock.patch("builtins.input", lambda p: "n"), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("forget", uuid)
        self.assertIn("cs will no longer be able to wake it", out)
        self.assertIn("the protection against sleep is removed", out)
        self.assertIn("nothing changes in Herdr", out)
        self.assertIn("Cancelled", out)
        self.assertIn(uuid, self.reg())
        with mock.patch("builtins.input", lambda p: "y"), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("forget", uuid)
        self.assertEqual(code, 0, out)
        self.assertIn("forgotten", out)
        self.assertEqual(self.reg(), {})
        self.assertEqual(os.stat(transcript).st_mtime_ns, before[0])  # transcript intact
        self.assertEqual(len(self.world.writes), before[1])  # aucune action Herdr
        self.assertTrue(all(c[1:3] in (("session", "list"), ("agent", "list"), ("pane", "process-info"))
                            for c in self.world.calls[before[2]:]))

    def test_forget_refuses_uncertain_states_and_busy_sessions(self):
        for state, hint in (("exit-pending", "cs sleep"), ("wake-pending", "cs wake")):
            uuid = "00000000-0000-4000-8000-0000000000aa"
            with cs.registry_update() as reg:
                reg["sessions"][uuid] = {"state": state, "argv": ["claude"], "pinned": False}
            code, out, _ = self.run_main("forget", uuid, "--yes")  # --yes ne lève aucun refus
            self.assertEqual(code, 1)
            self.assertIn("uncertain state (%s): run %s" % (cs.SLEEP_STATES[state], hint), out)
            self.assertEqual(self.reg()[uuid]["state"], state)
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")
        with cs.op_lock(uuid):
            code, out, _ = self.run_main("forget", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("refused at the last check: %s: another cs is already operating" % uuid[:8], out)
        self.assertEqual(self.reg()[uuid]["state"], "sleeping")

    def test_forget_rechecks_after_confirmation(self):
        uuid = self.uuid("w4W:p1")
        self.sleep("w4W:p1")

        def wake_starts_meanwhile(prompt):  # un autre cs passe l'entrée en réveil pendant la question
            cs.set_state(uuid, "sleeping", state="wake-pending")
            return "y"

        with mock.patch("builtins.input", wake_starts_meanwhile), mock.patch.object(sys.stdin, "isatty", lambda: True):
            code, out, _ = self.run_main("forget", uuid)
        self.assertEqual(code, 1)
        self.assertIn("refused at the last check", out)
        self.assertEqual(self.reg()[uuid]["state"], "wake-pending")

    def test_yes_never_bypasses_guards(self):
        self.run_main("pin", "beta:w4W:p1")
        self.world.screens[("beta", "w4T:p1")] = DRAFT_SCREEN
        for ref in ("beta:w4W:p1", "beta:w4T:p1", "beta:w5J:p1", "beta:w59:p1"):
            code, out, _ = self.run_main("sleep", ref, "--yes")
            self.assertEqual(code, 1, ref)
            self.assertIn("refused", out)
        self.assertEqual(self.world.writes, [])
        uuid = self.uuid("w53:p1")
        self.sleep("w53:p1")
        self.world.plain[("beta", "w53:p1")]["terminal_id"] = "term_autre"
        code, out, _ = self.run_main("wake", uuid, "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(sum(w[2] == "start" for w in self.world.writes), 0)


class ResumeArgsTest(unittest.TestCase):
    U = "00000000-0000-4000-8000-000000000003"

    def test_accepted_shapes(self):
        cases = [
            (["claude"], []),
            (["/usr/bin/claude", "--resume", "11111111-1111-4111-8111-111111111111"], []),
            (["claude", "--resume"], []),
            (["claude", "-r", "--model", "opus"], ["--model", "opus"]),
            (["claude", "--resume=abc", "-c", "--fork-session", "--session-id", "x"], []),
            (["claude", "-n", "nom", "--settings", "/s.json", "--strict-mcp-config", "--mcp-config",
              '{"a":1}', "b.json", "--verbose"],
             ["-n", "nom", "--settings", "/s.json", "--strict-mcp-config", "--mcp-config", '{"a":1}',
              "b.json", "--verbose"]),
            (["claude", "--model=opus", "--add-dir", "a", "b"], ["--model=opus", "--add-dir", "a", "b"]),
            (["claude", "--append-system-prompt", "-tiret"], ["--append-system-prompt", "-tiret"]),
        ]
        for argv, expected in cases:
            self.assertEqual(cs.resume_args(argv, self.U), expected + ["--resume", self.U], argv)

    def test_refused_shapes(self):
        cases = [(None, "missing"), ([], "missing"), (["node", "cli.js"], "executable"),
                 (["claude", "a prompt"], "positional"), (["claude", "-p"], "-p"),
                 (["claude", "--print"], "--print"), (["claude", "-w", "x"], "-w"),
                 (["claude", "--model"], "missing value"), (["claude", "--mcp-config"], "missing value"),
                 (["claude", "-n", "a\nb"], "control"), (["claude", "--settings", "x\x1b[2J"], "control")]
        for argv, needle in cases:
            with self.assertRaises(cs.ArgvError) as ctx:
                cs.resume_args(argv, self.U)
            self.assertIn(needle, str(ctx.exception), argv)
        with self.assertRaises(cs.ArgvError):
            cs.resume_args(["claude"], "not-a-uuid")

    def test_errors_never_quote_values(self):
        with self.assertRaises(cs.ArgvError) as ctx:
            cs.resume_args(["claude", "--inconnue=" + SECRET], self.U)
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertEqual(cs.mask("error " + SECRET, ["claude", SECRET]), "error <hidden>")
        self.assertNotIn(SECRET, cs.mask("jeton " + SECRET + " refused",
                                         ["claude", "--mcp-config", '{"env":{"T":"%s"}}' % SECRET]))
        self.assertEqual(cs.mask("--mcp-config refused", ["claude", "--mcp-config", "{}"]), "--mcp-config refused")

    def test_f3_mask_canaries(self):
        import shlex
        cfg = '{"env":{"API_TOKEN":"%s"}}' % SECRET
        for argv in (["claude", "--mcp-config=" + cfg], ["claude", "--mcp-config", cfg],
                     ["claude", "--settings=/home/u/%s.json" % SECRET]):
            value = argv[-1].split("=", 1)[-1] if argv[-1].startswith("-") else argv[-1]
            for text in (value, json.dumps(value), shlex.quote(value), value.replace('"', '\\"'),
                         json.dumps({"error": {"message": value}})):
                self.assertNotIn(SECRET, cs.mask("erreur : " + text, argv), (argv, text))
                for part in SECRET.split("_"):
                    self.assertNotIn(part, cs.mask(text, argv))

    def test_f3_write_errors_are_structured(self):
        cmd = ("s", "agent", "start", "claude", "--", "--mcp-config=" + SECRET)
        replies = [
            (subprocess.CompletedProcess([], 1, "", json.dumps(
                {"error": {"code": "invalid_agent_argument", "message": "cannot encode " + SECRET}})),
             "herdr agent start: invalid_agent_argument"),
            (subprocess.CompletedProcess([], 1, "", "panic: " + SECRET),
             "herdr agent start: error without a usable code (exit status 1, details hidden)"),
            (subprocess.CompletedProcess([], 1, json.dumps({"error": {"code": "Bad Code " + SECRET}}), ""),
             "herdr agent start: error without a usable code (exit status 1, details hidden)"),
            (subprocess.TimeoutExpired(["herdr", "--mcp-config=" + SECRET], 90), "herdr agent start: timed out"),
        ]
        for reply, expected in replies:
            effect = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}
            with mock.patch.object(cs.subprocess, "run", **effect), self.assertRaises(cs.HerdrError) as ctx:
                cs.run_herdr(*cmd, write=True)
            self.assertEqual(str(ctx.exception), expected)

    def test_prompt_box(self):
        self.assertTrue(cs.prompt_box_empty(EMPTY_SCREEN))
        self.assertFalse(cs.prompt_box_empty(DRAFT_SCREEN))
        self.assertIsNone(cs.prompt_box_empty("rien"))
        self.assertIsNone(cs.prompt_box_empty(EMPTY_SCREEN.replace("❯", ">")))
        multi = EMPTY_SCREEN.replace("❯ \n", "❯ ligne 1\n  ligne 2\n")
        self.assertFalse(cs.prompt_box_empty(multi))

    def test_write_commands_need_explicit_flag(self):
        with mock.patch.object(cs.subprocess, "run") as run:
            for args in (("agent", "prompt", "p", "/exit"), ("agent", "start", "claude")):
                with self.assertRaises(cs.HerdrError):
                    cs.run_herdr("s", *args)
            for args in (("pane", "report-metadata", "p"), ("pane", "close", "p"), ("agent", "list")):
                with self.assertRaises(cs.HerdrError):
                    cs.run_herdr("s", *args, write=True)
            run.assert_not_called()
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            cs.run_herdr("s", "agent", "start", "claude", write=True, timeout=90)
            self.assertEqual(run.call_args.kwargs["timeout"], 90)
            cs.run_herdr("s", "agent", "list")
            self.assertEqual(run.call_args.kwargs["timeout"], 30)


# ====================================================================== rendu ANSI et mode vim (essai 0)

SUGGESTION = load("screens", "suggestion.ansi")  # rendu réel anonymisé, pane étroit, mode insertion
SUGGESTED = "❯\xa0\x1b[0m\x1b[2mligne 2\x1b[0m"


def with_box(line, screen=SUGGESTION):
    assert screen.count(SUGGESTED) == 1
    return screen.replace(SUGGESTED, line)


class ScreenTest(unittest.TestCase):
    def test_real_suggestion_in_narrow_pane_counts_as_empty(self):
        self.assertTrue(cs.prompt_box_empty(SUGGESTION))
        self.assertTrue(cs.vim_insert(SUGGESTION))

    def test_typed_text_and_mixtures(self):
        cases = {
            "❯\xa0\x1b[0mline 2\x1b[0m": False,  # brouillon réel
            "❯\xa0\x1b[0mmy draft\x1b[2m suggested rest\x1b[0m": False,  # brouillon + suggestion
            "❯\xa0\x1b[0m\x1b[2mligne\x1b[22m 2\x1b[0m": False,  # SGR 22 met fin à l'atténuation
            "❯\xa0\x1b[0m\x1b[2mligne\x1b[0m 2": False,  # SGR 0 aussi
            "❯\xa0\x1b[0m\x1b[2mligne\x1b[m 2": False,  # SGR vide aussi
            "❯\xa0\x1b[0m\x1b[38;2;2;2;2mligne 2\x1b[0m": False,  # « 2 » d'une couleur, pas un attribut
            "❯\xa0\x1b[0m\x1b[38;5;2mligne 2\x1b[0m": False,
            "❯\xa0\x1b[0m\x1b[32mligne 2\x1b[0m": False,  # couleurs simples contenant un 2
            "❯\xa0\x1b[0m\x1b[92;42mligne 2\x1b[0m": False,
            "❯\xa0\x1b[0m\x1b[38;2;153;153;153mligne 2\x1b[0m": False,  # gris par couleur seulement
            "❯\xa0\x1b[0m\x1b[1;2;38;2;9;9;9mligne 2\x1b[0m": True,  # atténué parmi d'autres attributs
            "❯\xa0": True,  # zone vide
            "❯": True,
        }
        for line, expected in cases.items():
            self.assertIs(cs.prompt_box_empty(with_box(line)), expected, repr(line))

    def test_ambiguous_or_incomplete_ansi_refused(self):
        # Suggestion non refermée sur sa ligne : l'atténuation s'arrête au SGR 0 de la règle basse.
        self.assertTrue(cs.prompt_box_empty(with_box("❯\xa0\x1b[2mligne 2")))
        for line in ("❯\xa0\x1b[2",  # séquence tronquée
                     "❯\xa0\x1b[38;2;1mligne 2",  # couleur étendue incomplète
                     "❯\xa0\x1b[38mligne 2",
                     "❯\xa0\x1b[Kligne 2",  # échappement non SGR
                     "❯\xa0\x1b]8;;http://x\x07ligne 2",
                     "❯\xa0\x1b[2mligne\r 2"):  # retour chariot au milieu d'une ligne
            self.assertIsNone(cs.prompt_box_empty(with_box(line)), repr(line))

    def test_faint_scope_must_start_inside_the_box(self):
        top = SUGGESTION.index("─\x1b[0m\n❯")
        leaked = SUGGESTION[:top] + "─\x1b[2m\n" + SUGGESTION[top + len("─\x1b[0m\n"):]  # atténué posé sur la règle haute
        self.assertIsNone(cs.prompt_box_empty(with_box("❯\xa0ligne 2", leaked)))
        multi = with_box("❯\xa0\x1b[0m\x1b[2mligne 1\x1b[0m\n  \x1b[2mligne 2\x1b[0m")
        self.assertIsNone(cs.prompt_box_empty(multi))  # suggestion sur plusieurs lignes : ambigu
        self.assertFalse(cs.prompt_box_empty(with_box("❯\xa0\x1b[0mligne 1\n  ligne 2")))

    def test_box_delimitation(self):
        self.assertIsNone(cs.prompt_box_empty(SUGGESTION.replace("─", "=")))
        self.assertIsNone(cs.prompt_box_empty(with_box("\x1b[2mligne 2")))  # pas d'invite ❯
        self.assertIsNone(cs.prompt_box_empty("Search prompts · everywhere\n  ↑ 12 more\n"))  # recherche observée

    def test_insert_marker_only_in_footer(self):
        normal = SUGGESTION.replace("-- INSERT --", "")
        self.assertFalse(cs.vim_insert(normal))
        self.assertFalse(cs.vim_insert(with_box("❯\xa0\x1b[0m-- INSERT --", normal)))  # tapé dans la zone
        self.assertFalse(cs.vim_insert("rien"))


class VimModeTest(FakeEnvTest):
    def settings(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))

    def test_sources(self):
        cwd = os.path.join(self.tmp, "projet", "sous")
        os.makedirs(cwd)
        self.assertIs(cs.vim_mode(cwd, ["claude"]), False)
        local = os.path.join(self.tmp, "projet", ".claude", "settings.local.json")
        self.settings(local, {"editorMode": "vim"})
        self.assertIs(cs.vim_mode(cwd, ["claude"]), True)  # réglage de projet dans un parent
        os.remove(local)
        self.assertIs(cs.vim_mode(cwd, ["claude", "--settings", '{"editorMode":"vim"}']), True)
        self.assertIs(cs.vim_mode(cwd, ["claude", '--settings={"editorMode":"normal"}']), False)
        self.assertIsNone(cs.vim_mode(cwd, ["claude", "--settings", "/absent/settings.json"]))
        self.settings(os.path.join(self.claude, "settings.json"), "{ illisible")
        self.assertIsNone(cs.vim_mode(cwd, ["claude"]))
        self.settings(os.path.join(self.claude, "settings.json"), {"editorMode": "vim"})
        self.assertIs(cs.vim_mode(cwd, ["claude"]), True)
        with mock.patch.object(cs, "CLAUDE_DIR", os.path.join(self.tmp, "vide", ".claude")):
            self.assertIs(cs.vim_mode(cwd, ["claude"]), False)
            self.settings(os.path.join(self.tmp, "vide", ".claude.json"), {"editorMode": "vim"})
            self.assertIs(cs.vim_mode(cwd, ["claude"]), True)  # ~/.claude.json
        with mock.patch.object(cs, "MANAGED_SETTINGS", local):
            self.settings(local, {"editorMode": "vim"})
            with mock.patch.object(cs, "CLAUDE_DIR", os.path.join(self.tmp, "vide2", ".claude")):
                self.assertIs(cs.vim_mode("/", ["claude"]), True)  # réglage géré

    def test_screen_reasons(self):
        a = {"cwd": self.tmp, "argv": ["claude"]}
        normal = SUGGESTION.replace("-- INSERT --", "")
        self.assertEqual(cs.screen_reasons(a, normal), [])  # sans vim : pas d'exigence de mode
        self.settings(os.path.join(self.claude, "settings.json"), {"editorMode": "vim"})
        self.assertEqual(cs.screen_reasons(a, SUGGESTION), [])
        self.assertEqual(cs.screen_reasons(a, normal),
                         ["vim mode not in insert mode: /exit would be read as vim commands"])
        self.assertEqual(cs.screen_reasons(a, with_box("❯\xa0\x1b[0mligne 2")),
                         ["text being typed in the prompt box"])
        self.settings(os.path.join(self.claude, "settings.json"), "{")
        self.assertEqual(cs.screen_reasons(a, SUGGESTION),
                         ["editor mode cannot be determined (unreadable Claude setting)"])


if __name__ == "__main__":
    unittest.main()
