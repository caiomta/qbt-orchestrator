#!/usr/bin/env python3
"""Unit tests for bin/qbt-orchestrator."""

from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse


ORCHESTRATOR_PATH = str(Path(__file__).resolve().parent.parent / "bin" / "qbt-orchestrator")


def load_orchestrator_module():
    loader = importlib.machinery.SourceFileLoader("qbt_orchestrator_mod", ORCHESTRATOR_PATH)
    spec = importlib.util.spec_from_loader("qbt_orchestrator_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qbt_orchestrator_mod"] = mod
    loader.exec_module(mod)
    return mod


qbt = load_orchestrator_module()
GIB = qbt.GIB
MIB = qbt.MIB


def make_config(tmp: Path) -> dict:
    staging = tmp / "staging"
    mount = tmp / "mnt"
    staging.mkdir(parents=True, exist_ok=True)
    mount.mkdir(parents=True, exist_ok=True)
    return {
        "qbt_url": "http://127.0.0.1:5002",
        "staging_dir": str(staging),
        "mount_dir": str(mount),
        "mount_script": str(tmp / "mount-torrents"),
        "laptop_host": "198.51.100.10",
        "laptop_port": 2022,
        "laptop_user": "testuser",
        "laptop_remote_dir": "/home/testuser/Torrents",
        "ssh_key_path": "/home/testuser/.ssh/id_ed25519_sftp_torrents",
        "known_hosts_path": "/home/testuser/.ssh/known_hosts",
        "disk_pause_threshold_gib": 10.0,
        "disk_resume_threshold_gib": 15.0,
        "staging_safety_reserve_gib": 12.0,
        "knapsack_unit_mib": 16,
        "recheck_cooldown_sec": 600,
        "tags": {
            "intake": "auto",
            "single": "auto-single",
            "batch": "auto-batch",
            "too_big": "too-big",
            "seed": "seed-laptop",
        },
    }


class FakeQbtClient:
    """In-memory mock of QbtClient recording ordered mutations."""

    def __init__(self, torrents: list[dict] | None = None, files_by_hash: dict[str, list[dict]] | None = None, dry_run: bool = False):
        self.torrents: list[dict] = torrents or []
        self.files_by_hash: dict[str, list[dict]] = files_by_hash or {}
        self.dry_run = dry_run
        self.calls: list[tuple] = []

    def _by_hash(self, h: str) -> dict | None:
        for t in self.torrents:
            if t["hash"] == h:
                return t
        return None

    def get_torrents(self) -> list[dict]:
        return [dict(t) for t in self.torrents]

    def get_files(self, torrent_hash: str) -> list[dict]:
        return [dict(f) for f in self.files_by_hash.get(torrent_hash, [])]

    def stop_torrents(self, hashes: list[str]) -> None:
        self.calls.append(("stop", list(hashes)))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                t["state"] = "stoppedUP" if t.get("progress", 0.0) >= 1.0 else "stoppedDL"

    def start_torrents(self, hashes: list[str]) -> None:
        self.calls.append(("start", list(hashes)))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                t["state"] = "uploading" if t.get("progress", 0.0) >= 1.0 else "downloading"

    def add_tags(self, hashes: list[str], tags: list[str]) -> None:
        self.calls.append(("add_tags", list(hashes), list(tags)))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                cur = qbt.parse_tags(t)
                cur.update(tags)
                t["tags"] = ", ".join(sorted(cur))

    def remove_tags(self, hashes: list[str], tags: list[str]) -> None:
        self.calls.append(("remove_tags", list(hashes), list(tags)))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                cur = qbt.parse_tags(t) - set(tags)
                t["tags"] = ", ".join(sorted(cur))

    def swap_tag(self, torrent_hash: str, old_tag: str, new_tag: str) -> None:
        self.add_tags([torrent_hash], [new_tag])
        self.remove_tags([torrent_hash], [old_tag])

    def set_auto_management(self, hashes: list[str], enable: bool) -> None:
        self.calls.append(("set_auto_management", list(hashes), enable))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                t["auto_tmm"] = enable

    def set_location(self, hashes: list[str], location: str) -> None:
        self.calls.append(("set_location", list(hashes), location))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                t["save_path"] = location

    def set_file_prio(self, torrent_hash: str, file_ids: list[int], priority: int) -> None:
        if not file_ids:
            return
        self.calls.append(("set_file_prio", torrent_hash, list(file_ids), priority))
        if self.dry_run:
            return
        id_set = set(file_ids)
        for f in self.files_by_hash.get(torrent_hash, []):
            if f["index"] in id_set:
                f["priority"] = priority

    def recheck_torrents(self, hashes: list[str]) -> None:
        self.calls.append(("recheck", list(hashes)))
        if self.dry_run:
            return
        for h in hashes:
            t = self._by_hash(h)
            if t:
                t["state"] = "checkingUP" if t.get("progress", 0.0) >= 1.0 else "checkingDL"


class WebApiHttpTests(unittest.TestCase):
    """Test real HTTP QbtClient against a local mock HTTP server."""

    def _run_server_test(self, version_str: str):
        recorded: list[tuple[str, str, dict, dict]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                recorded.append(("GET", parsed.path, dict(self.headers), {}))
                if parsed.path == "/api/v2/app/webapiVersion":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(version_str.encode())
                elif parsed.path == "/api/v2/torrents/info":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"[]")
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode()
                form = urllib.parse.parse_qs(body)
                recorded.append(("POST", self.path, dict(self.headers), form))
                if self.path == "/api/v2/auth/login":
                    self.send_response(200)
                    self.send_header("Set-Cookie", "SID=testcookie; Path=/")
                    self.end_headers()
                    if form.get("password") == ["secret"]:
                        self.wfile.write(b"Ok.")
                    else:
                        self.wfile.write(b"Fails.")
                else:
                    if "SID=testcookie" not in self.headers.get("Cookie", ""):
                        self.send_response(403)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}"
            client = qbt.QbtClient(url, timeout=3.0)
            client.login("testuser", "secret")
            ver = client.detect_api_version()
            client.stop_torrents(["h1"])
            client.start_torrents(["h1"])
            client.set_file_prio("h1", list(range(205)), 1)
            return ver, recorded, url
        finally:
            server.shutdown()
            server.server_close()

    def test_webapi_211_stop_start_csrf_and_chunked_prio(self):
        ver, recorded, url = self._run_server_test("2.11.4")
        self.assertEqual(ver, (2, 11))
        paths = [item[1] for item in recorded]
        self.assertIn("/api/v2/torrents/stop", paths)
        self.assertIn("/api/v2/torrents/start", paths)
        self.assertNotIn("/api/v2/torrents/pause", paths)
        # CSRF headers sent on requests
        for _, _, headers, _ in recorded:
            self.assertEqual(headers.get("Referer"), url)
            self.assertEqual(headers.get("Origin"), url)
        # 205 file IDs -> 2 chunked filePrio POSTs (200 + 5)
        prio_posts = [item for item in recorded if item[1] == "/api/v2/torrents/filePrio"]
        self.assertEqual(len(prio_posts), 2)
        self.assertEqual(len(prio_posts[0][3]["id"][0].split("|")), 200)
        self.assertEqual(len(prio_posts[1][3]["id"][0].split("|")), 5)

    def test_webapi_legacy_pause_resume(self):
        ver, recorded, _ = self._run_server_test("2.9.3")
        self.assertEqual(ver, (2, 9))
        paths = [item[1] for item in recorded]
        self.assertIn("/api/v2/torrents/pause", paths)
        self.assertIn("/api/v2/torrents/resume", paths)


class DiskGuardAndBudgetTests(unittest.TestCase):
    """Test disk guard hysteresis, sparse-file accounting, and self-deadlock avoidance."""

    def test_disk_guard_hysteresis_and_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            store = qbt.StateStore(tmp / "state.json")
            store.load()
            logger = qbt.configure_logging()

            torrents = [
                {"hash": "s1", "tags": "auto-single", "state": "downloading", "progress": 0.4},
                {"hash": "b1", "tags": "auto-batch", "state": "stalledDL", "progress": 0.2},
                {"hash": "s_manual", "tags": "auto-single", "state": "stoppedDL", "progress": 0.3},
                {"hash": "s_moving", "tags": "auto-single", "state": "moving", "progress": 1.0},
                {"hash": "untagged", "tags": "", "state": "downloading", "progress": 0.5},
                {"hash": "seed1", "tags": "seed-laptop", "state": "uploading", "progress": 1.0},
            ]
            files = {"b1": [{"index": 0, "name": "f0", "size": 100, "progress": 0.2, "priority": 1}]}
            store.data["batches"]["b1"] = {
                "name": "b1",
                "wanted_indices": [0],
                "delivered_indices": [],
                "active_batch_indices": [0],
                "phase": "downloading",
            }
            client = FakeQbtClient(torrents, files)

            # 1) Drop below 10 GiB -> pauses only s1 and b1 (never moving, untagged, manual, seed)
            qbt.run_disk_guard(cfg, store, client.get_torrents(), client, int(9.5 * GIB), logger)
            self.assertTrue(store.data["disk_paused"])
            self.assertEqual(set(store.data["disk_paused_hashes"]), {"s1", "b1"})
            self.assertEqual(client.calls[-1], ("stop", ["s1", "b1"]))

            # 2) At 12 GiB -> hysteresis keeps paused!
            client.calls.clear()
            qbt.run_disk_guard(cfg, store, client.get_torrents(), client, int(12.0 * GIB), logger)
            self.assertTrue(store.data["disk_paused"])
            self.assertEqual(client.calls, [])

            # 3) At 15.1 GiB -> resumes ONLY s1 and b1 (never s_manual)
            qbt.run_disk_guard(cfg, store, client.get_torrents(), client, int(15.1 * GIB), logger)
            self.assertFalse(store.data["disk_paused"])
            self.assertEqual(store.data["disk_paused_hashes"], [])
            self.assertEqual(client.calls[-1], ("start", ["s1", "b1"]))

    def test_sparse_budget_and_queued_single_no_self_deadlock(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = Path(cfg["staging_dir"])

            # Create sparse file with .!qB extension (AddExtensionToIncompleteFiles=true)
            sparse_qb = staging / "active.bin.!qB"
            with open(sparse_qb, "wb") as fh:
                fh.seek(10 * MIB - 1)
                fh.write(b"\x01")
            alloc_qb = qbt.file_allocated_bytes(str(staging), "active.bin")
            self.assertGreater(alloc_qb, 0)
            self.assertLess(alloc_qb, 10 * MIB)

            store = qbt.StateStore(tmp / "state.json")
            store.load()
            store.data["queued_single_hashes"] = ["q_single"]

            torrents = [
                {
                    "hash": "act_single",
                    "tags": "auto-single",
                    "save_path": str(staging) + "/",
                    "state": "downloading",
                    "progress": 0.1,
                },
                {
                    "hash": "q_single",
                    "tags": "auto-single",
                    "save_path": str(staging),
                    "state": "stoppedDL",
                    "progress": 0.0,
                },
            ]
            files = {
                "act_single": [{"index": 0, "name": "active.bin", "size": 5 * GIB, "progress": 0.1, "priority": 1}],
                "q_single": [{"index": 0, "name": "queued.bin", "size": 8 * GIB, "progress": 0.0, "priority": 1}],
            }
            client = FakeQbtClient(torrents, files)

            with mock.patch.object(qbt, "get_root_free_bytes", return_value=26 * GIB):
                budget = qbt.compute_budget(cfg, store.data, torrents, client, {})

            # Free 26 GiB, safety 12 GiB, active committed = 5 GiB - alloc_qb (queued NOT counted!)
            expected_committed = 5 * GIB - alloc_qb
            self.assertEqual(budget.committed_remaining_bytes, expected_committed)
            self.assertEqual(budget.available_budget_bytes, 26 * GIB - 12 * GIB - expected_committed)


class KnapsackAndTriageTests(unittest.TestCase):
    """Test knapsack batch selection, edge cases, and auto triage."""

    def test_knapsack_exact_and_rounding_boundary_and_ffd_fallback(self):
        # 1) Exact fit prefers 6 GiB + 4 GiB = 10 GiB over greedy 7 GiB + 2 GiB = 9 GiB
        cands = [(0, 7 * GIB), (1, 6 * GIB), (2, 4 * GIB), (3, 2 * GIB), (4, 0)]
        picked = qbt.select_batch(cands, 10 * GIB, unit_mib=16)
        self.assertEqual(set(picked), {1, 2, 4})

        # 2) Rounding boundary: 16.5 MiB item with 17 MiB budget (unit=16 MiB -> cap=1, ceil(16.5/16)=2)
        # FFD rescues the exact-byte fit!
        boundary = [(0, int(16.5 * MIB))]
        picked_boundary = qbt.select_batch(boundary, 17 * MIB, unit_mib=16)
        self.assertEqual(picked_boundary, [0])

        # 3) >500 items falls back to FFD and never exceeds budget
        many = [(i, (i % 10 + 1) * 10 * MIB) for i in range(600)]
        budget = 500 * MIB
        picked_many = qbt.select_batch(many, budget, unit_mib=16)
        total = sum(many[i][1] for i in picked_many)
        self.assertLessEqual(total, budget)
        self.assertGreater(total, 0)

    def test_triage_classifications_and_allocation_wait(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = cfg["staging_dir"]
            store = qbt.StateStore(tmp / "state.json")
            store.load()
            logger = qbt.configure_logging()

            torrents = [
                # too-big: single wanted file 35 GiB > max_theoretical (30 GiB)
                {"hash": "tb", "name": "TooBig", "tags": "auto", "save_path": staging, "state": "stoppedDL", "total_size": 35 * GIB, "auto_tmm": False},
                # auto-single with deselected optional 35 GiB file -> wanted is only 5 GiB -> auto-single!
                {"hash": "sg", "name": "SelectiveSingle", "tags": "auto", "save_path": "/wrong/path", "state": "stoppedDL", "total_size": 40 * GIB, "auto_tmm": True},
                # auto-batch: 3 x 15 GiB = 45 GiB > 30 GiB, each <= 30 GiB
                {"hash": "bt", "name": "BatchGame", "tags": "auto", "save_path": staging, "state": "stoppedDL", "total_size": 45 * GIB, "auto_tmm": False},
                # waiting metadata -> skipped
                {"hash": "md", "name": "Meta", "tags": "auto", "save_path": staging, "state": "metaDL", "total_size": 0, "auto_tmm": False},
            ]
            files = {
                "tb": [{"index": 0, "name": "huge.iso", "size": 35 * GIB, "progress": 0.0, "priority": 1}],
                "sg": [
                    {"index": 0, "name": "main.bin", "size": 5 * GIB, "progress": 0.0, "priority": 1},
                    {"index": 1, "name": "optional_huge.bin", "size": 35 * GIB, "progress": 0.0, "priority": 0},
                ],
                "bt": [
                    {"index": 0, "name": "BatchGame/f0.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                    {"index": 1, "name": "BatchGame/f1.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                    {"index": 2, "name": "BatchGame/f2.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                ],
                "md": [],
            }
            client = FakeQbtClient(torrents, files)
            # 42 GiB free - 12 GiB reserve = 30 GiB budget
            budget = qbt.BudgetInfo(
                free_bytes=42 * GIB,
                staging_usage_bytes=0,
                safety_reserve_bytes=12 * GIB,
                committed_remaining_bytes=0,
                max_theoretical_staging_bytes=30 * GIB,
                available_budget_bytes=30 * GIB,
            )

            qbt.run_triage(cfg, store, client.get_torrents(), client, budget, {}, logger)
            by_h = {t["hash"]: t for t in client.torrents}
            self.assertEqual(qbt.parse_tags(by_h["tb"]), {"too-big"})
            self.assertEqual(qbt.parse_tags(by_h["sg"]), {"auto-single"})
            self.assertFalse(by_h["sg"]["auto_tmm"])
            self.assertEqual(by_h["sg"]["save_path"], staging)
            self.assertEqual(by_h["sg"]["state"], "downloading")
            self.assertEqual(qbt.parse_tags(by_h["bt"]), {"auto-batch"})
            self.assertEqual(qbt.parse_tags(by_h["md"]), {"auto"})

            # Remaining budget after sg (5 GiB) is 25 GiB -> bt selects 1 file (15 GiB, since 2 x 15 = 30 > 25)
            qbt.run_allocation(cfg, store, client.get_torrents(), client, budget, {}, logger)
            self.assertEqual(store.data["batches"]["bt"]["phase"], "downloading")
            self.assertEqual(len(store.data["batches"]["bt"]["active_batch_indices"]), 1)

            # Check addTags happens before removeTags in swap_tag
            add_idx = next(i for i, c in enumerate(client.calls) if c[0] == "add_tags" and c[1] == ["bt"])
            rem_idx = next(i for i, c in enumerate(client.calls) if c[0] == "remove_tags" and c[1] == ["bt"])
            self.assertLess(add_idx, rem_idx)


class BatchDrainAndSeedLifecycleTests(unittest.TestCase):
    """Test auto-batch rclone drain, partial interruption recovery, .parts handling, and seed-laptop."""

    def test_batch_drain_interrupted_recovery_and_parts_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = Path(cfg["staging_dir"])
            mount = Path(cfg["mount_dir"])
            logger = qbt.configure_logging()

            # Two files in batch + sibling torrent .parts file in staging
            game_dir = staging / "Game"
            game_dir.mkdir(parents=True)
            (game_dir / "a.bin").write_bytes(b"aaaa")
            (game_dir / "b.bin").write_bytes(b"bbbbbb")
            (staging / ".bt_full.parts").write_bytes(b"parts")
            (staging / ".other_torrent.parts").write_bytes(b"keepme")

            store = qbt.StateStore(tmp / "state.json")
            store.load()
            store.data["batches"]["bt_full"] = {
                "name": "Game",
                "wanted_indices": [0, 1],
                "delivered_indices": [],
                "active_batch_indices": [0, 1],
                "phase": "downloading",
            }
            torrents = [{
                "hash": "bt_full",
                "infohash_v1": "bt_full",
                "name": "Game",
                "tags": "auto-batch",
                "save_path": str(staging),
                "state": "uploading",
                "progress": 1.0,
                "auto_tmm": False,
            }]
            files = {
                "bt_full": [
                    {"index": 0, "name": "Game/a.bin", "size": 4, "progress": 1.0, "priority": 1},
                    {"index": 1, "name": "Game/b.bin", "size": 6, "progress": 1.0, "priority": 1},
                ]
            }
            client = FakeQbtClient(torrents, files)

            # 1) .!qB safety check defers draining if .!qB still present
            qb_temp = game_dir / "a.bin.!qB"
            qb_temp.write_bytes(b"tmp")
            drained, err = qbt.drain_batch_torrents(cfg, store, client.get_torrents(), client, {}, logger)
            self.assertFalse(drained)
            self.assertFalse(err)
            self.assertEqual(store.data["batches"]["bt_full"]["phase"], "downloading")
            qb_temp.unlink()

            # 2) Simulate partial transfer interrupted by laptop disconnect (a.bin moved, b.bin failed)
            def fake_rclone_partial(config, rel_names, _logger):
                self.assertIn("Game/a.bin", rel_names)
                self.assertIn("Game/b.bin", rel_names)
                (mount / "Game").mkdir(parents=True, exist_ok=True)
                (mount / "Game/a.bin").write_bytes((staging / "Game/a.bin").read_bytes())
                (staging / "Game/a.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 1, "", "connection reset")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_partial), \
                 mock.patch.object(qbt, "probe_laptop", return_value=False):
                with self.assertRaises(qbt.LaptopDisconnectedDuringOp):
                    qbt.drain_batch_torrents(cfg, store, client.get_torrents(), client, {}, logger)

            self.assertEqual(store.data["batches"]["bt_full"]["phase"], "draining")

            # 3) Next online cycle resumes draining and ONLY passes remaining b.bin to rclone!
            def fake_rclone_finish(config, rel_names, _logger):
                self.assertEqual(rel_names, ["Game/b.bin"])
                (mount / "Game/b.bin").write_bytes((staging / "Game/b.bin").read_bytes())
                (staging / "Game/b.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 0, "", "")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_finish):
                drained, err = qbt.drain_batch_torrents(cfg, store, client.get_torrents(), client, {}, logger)

            self.assertTrue(drained)
            self.assertFalse(err)
            self.assertNotIn("bt_full", store.data["batches"])
            self.assertEqual(qbt.parse_tags(client.torrents[0]), {"seed-laptop"})
            self.assertEqual(client.torrents[0]["save_path"], str(mount))
            self.assertFalse((staging / ".bt_full.parts").exists())
            self.assertTrue((staging / ".other_torrent.parts").exists())
            self.assertFalse(game_dir.exists())
            self.assertIn(("recheck", ["bt_full"]), client.calls)

    def test_selective_batch_preserves_parts_file(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = Path(cfg["staging_dir"])
            mount = Path(cfg["mount_dir"])
            logger = qbt.configure_logging()

            parts_file = staging / ".bt_sel.parts"
            parts_file.write_bytes(b"boundary-pieces")
            store = qbt.StateStore(tmp / "state.json")
            store.load()
            store.data["batches"]["bt_sel"] = {
                "name": "SelGame",
                "wanted_indices": [0],
                "delivered_indices": [0],
                "active_batch_indices": [],
                "phase": "finalizing",
            }
            torrents = [{
                "hash": "bt_sel",
                "name": "SelGame",
                "tags": "auto-batch",
                "save_path": str(staging),
                "state": "stoppedUP",
                "progress": 1.0,
                "auto_tmm": False,
            }]
            files = {
                "bt_sel": [
                    {"index": 0, "name": "SelGame/main.bin", "size": 10, "progress": 1.0, "priority": 1},
                    {"index": 1, "name": "SelGame/opt.bin", "size": 10, "progress": 0.0, "priority": 0},
                ]
            }
            client = FakeQbtClient(torrents, files)
            drained, err = qbt.drain_batch_torrents(cfg, store, client.get_torrents(), client, {}, logger)
            self.assertFalse(err)
            # .parts preserved for selective torrent!
            self.assertTrue(parts_file.exists())
            self.assertIn(("set_file_prio", "bt_sel", [0], 1), client.calls)
            self.assertIn(("set_file_prio", "bt_sel", [1], 0), client.calls)
            self.assertEqual(qbt.parse_tags(client.torrents[0]), {"seed-laptop"})

    def test_rclone_command_forbids_exclude_and_uses_no_shell_sftp(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            logger = qbt.configure_logging()
            captured_cmds: list[list[str]] = []

            def fake_subproc(cmd, **kwargs):
                captured_cmds.append(cmd)
                # Confirm temp file exists during invocation
                idx = cmd.index("--files-from-raw")
                content = Path(cmd[idx + 1]).read_text(encoding="utf-8")
                self.assertEqual(content, "a.bin\nb #2.bin\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(qbt.subprocess, "run", side_effect=fake_subproc):
                qbt.run_rclone_move(cfg, ["a.bin", "b #2.bin"], logger)

            cmd = captured_cmds[0]
            self.assertIn("--files-from-raw", cmd)
            self.assertIn("--ignore-times", cmd)
            self.assertNotIn("--exclude", cmd)
            dest = cmd[3]
            self.assertIn("shell_type=none", dest)
            self.assertIn("disable_hashcheck=true", dest)
            self.assertIn("md5sum_command=none", dest)
            self.assertIn("sha1sum_command=none", dest)
            self.assertIn("chunk_size=255k", dest)

    def test_auto_single_drain_via_rclone_interrupted_recovery_and_selective_parts(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = Path(cfg["staging_dir"])
            mount = Path(cfg["mount_dir"])
            logger = qbt.configure_logging()

            # 1) Full auto-single with .!qB check, interrupted move, budget/disk-guard exclusion, and resume
            sg_dir = staging / "SingleGame"
            sg_dir.mkdir(parents=True)
            (sg_dir / "a.bin").write_bytes(b"aaaa")
            (sg_dir / "b.bin").write_bytes(b"bbbbbb")
            (staging / ".sg_full.parts").write_bytes(b"parts")
            (staging / ".other_single.parts").write_bytes(b"keepme")

            store = qbt.StateStore(tmp / "state.json")
            store.load()
            torrents = [{
                "hash": "sg_full",
                "infohash_v1": "sg_full",
                "name": "SingleGame",
                "tags": "auto-single",
                "save_path": str(staging),
                "state": "uploading",
                "progress": 1.0,
                "auto_tmm": True,
            }]
            files = {
                "sg_full": [
                    {"index": 0, "name": "SingleGame/a.bin", "size": 4, "progress": 1.0, "priority": 1},
                    {"index": 1, "name": "SingleGame/b.bin", "size": 6, "progress": 1.0, "priority": 1},
                ]
            }
            client = FakeQbtClient(torrents, files)

            # .!qB present defers drain without adding to single_drains
            qb_temp = sg_dir / "a.bin.!qB"
            qb_temp.write_bytes(b"tmp")
            drained, err = qbt.drain_single_torrents(cfg, store, client.get_torrents(), client, {}, logger)
            self.assertFalse(drained)
            self.assertFalse(err)
            self.assertNotIn("sg_full", store.data["single_drains"])
            qb_temp.unlink()

            # Mid-move disconnect leaves sg_full in single_drains and raises LaptopDisconnectedDuringOp
            def fake_rclone_partial(config, rel_names, _logger):
                self.assertEqual(rel_names, ["SingleGame/a.bin", "SingleGame/b.bin"])
                (mount / "SingleGame").mkdir(parents=True, exist_ok=True)
                (mount / "SingleGame/a.bin").write_bytes((staging / "SingleGame/a.bin").read_bytes())
                (staging / "SingleGame/a.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 1, "", "connection reset")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_partial), \
                 mock.patch.object(qbt, "probe_laptop", return_value=False):
                with self.assertRaises(qbt.LaptopDisconnectedDuringOp):
                    qbt.drain_single_torrents(cfg, store, client.get_torrents(), client, {}, logger)

            self.assertIn("sg_full", store.data["single_drains"])
            self.assertEqual(store.data["single_drains"]["sg_full"]["wanted_indices"], [0, 1])

            # Excluded from committed_remaining_bytes and disk-guard resume even if progress drops < 1.0
            client.torrents[0]["progress"] = 0.5
            client.torrents[0]["state"] = "stoppedDL"
            client.files_by_hash["sg_full"][1]["progress"] = 0.5
            store.data["disk_paused"] = True
            store.data["disk_paused_hashes"] = ["sg_full"]
            with mock.patch.object(qbt, "get_root_free_bytes", return_value=26 * GIB):
                budget = qbt.compute_budget(cfg, store.data, client.get_torrents(), client, {})
            self.assertEqual(budget.committed_remaining_bytes, 0)
            client.calls.clear()
            qbt.run_disk_guard(cfg, store, client.get_torrents(), client, int(16.0 * GIB), logger)
            self.assertNotIn(("start", ["sg_full"]), client.calls)
            client.torrents[0]["progress"] = 1.0
            client.files_by_hash["sg_full"][1]["progress"] = 1.0

            # Next online cycle moves only remaining b.bin, cleans .parts + empty dir, disables auto_tmm, swaps tag
            def fake_rclone_finish(config, rel_names, _logger):
                self.assertEqual(rel_names, ["SingleGame/b.bin"])
                (mount / "SingleGame/b.bin").write_bytes((staging / "SingleGame/b.bin").read_bytes())
                (staging / "SingleGame/b.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 0, "", "")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_finish):
                drained, err = qbt.drain_single_torrents(cfg, store, client.get_torrents(), client, {}, logger)

            self.assertTrue(drained)
            self.assertFalse(err)
            self.assertNotIn("sg_full", store.data["single_drains"])
            self.assertEqual(qbt.parse_tags(client.torrents[0]), {"seed-laptop"})
            self.assertFalse(client.torrents[0]["auto_tmm"])
            self.assertEqual(client.torrents[0]["save_path"], str(mount))
            self.assertIn(("set_location", ["sg_full"], str(mount)), client.calls)
            self.assertFalse((staging / ".sg_full.parts").exists())
            self.assertTrue((staging / ".other_single.parts").exists())
            self.assertFalse(sg_dir.exists())

            # 2) Selective auto-single preserves its .<hash>.parts file
            sel_dir = staging / "SelSingle"
            sel_dir.mkdir(parents=True)
            (sel_dir / "main.bin").write_bytes(b"12345")
            sel_parts = staging / ".sg_sel.parts"
            sel_parts.write_bytes(b"boundary")
            sel_torrents = [{
                "hash": "sg_sel",
                "name": "SelSingle",
                "tags": "auto-single",
                "save_path": str(staging),
                "state": "stoppedUP",
                "progress": 1.0,
                "auto_tmm": False,
            }]
            sel_files = {
                "sg_sel": [
                    {"index": 0, "name": "SelSingle/main.bin", "size": 5, "progress": 1.0, "priority": 1},
                    {"index": 1, "name": "SelSingle/opt.bin", "size": 10, "progress": 0.0, "priority": 0},
                ]
            }
            sel_client = FakeQbtClient(sel_torrents, sel_files)

            def fake_rclone_sel(config, rel_names, _logger):
                self.assertEqual(rel_names, ["SelSingle/main.bin"])
                (mount / "SelSingle").mkdir(parents=True, exist_ok=True)
                (mount / "SelSingle/main.bin").write_bytes((staging / "SelSingle/main.bin").read_bytes())
                (staging / "SelSingle/main.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 0, "", "")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_sel):
                drained, err = qbt.drain_single_torrents(cfg, store, sel_client.get_torrents(), sel_client, {}, logger)

            self.assertTrue(drained)
            self.assertFalse(err)
            self.assertTrue(sel_parts.exists())
            self.assertEqual(qbt.parse_tags(sel_client.torrents[0]), {"seed-laptop"})

            # 3) Already-relocated auto-single with verified files deletes duplicate staging files and promotes
            dup_dir = staging / "RelocOk"
            dup_dir.mkdir(parents=True)
            (dup_dir / "ok.bin").write_bytes(b"hello")
            (staging / ".sg_reloc.parts").write_bytes(b"parts")
            (mount / "RelocOk").mkdir(parents=True, exist_ok=True)
            (mount / "RelocOk/ok.bin").write_bytes(b"hello")
            reloc_client = FakeQbtClient(
                [{
                    "hash": "sg_reloc",
                    "name": "RelocOk",
                    "tags": "auto-single",
                    "save_path": str(mount),
                    "state": "uploading",
                    "progress": 1.0,
                    "auto_tmm": False,
                }],
                {"sg_reloc": [{"index": 0, "name": "RelocOk/ok.bin", "size": 5, "progress": 1.0, "priority": 1}]},
            )
            drained, err = qbt.drain_single_torrents(cfg, store, reloc_client.get_torrents(), reloc_client, {}, logger)
            self.assertFalse(drained)
            self.assertFalse(err)
            self.assertFalse((dup_dir / "ok.bin").exists())
            self.assertFalse(dup_dir.exists())
            self.assertFalse((staging / ".sg_reloc.parts").exists())
            self.assertEqual(qbt.parse_tags(reloc_client.torrents[0]), {"seed-laptop"})

            # 4) Already-relocated auto-single with truncated file on mount repairs from staging + cleans stale .!qB
            rep_dir = staging / "RepairGame"
            rep_dir.mkdir(parents=True)
            (rep_dir / "corrupt.bin").write_bytes(b"0123456789")
            (rep_dir / "good.bin").write_bytes(b"abcd")
            (staging / ".sg_rep.parts").write_bytes(b"parts")
            (mount / "RepairGame").mkdir(parents=True, exist_ok=True)
            (mount / "RepairGame/corrupt.bin").write_bytes(b"012")
            stale_qb = mount / "RepairGame/corrupt.bin.!qB"
            stale_qb.write_bytes(b"stale")
            (mount / "RepairGame/good.bin").write_bytes(b"abcd")
            rep_client = FakeQbtClient(
                [{
                    "hash": "sg_rep",
                    "name": "RepairGame",
                    "tags": "auto-single",
                    "save_path": str(mount),
                    "state": "error",
                    "progress": 0.6,
                    "auto_tmm": False,
                }],
                {
                    "sg_rep": [
                        {"index": 0, "name": "RepairGame/corrupt.bin", "size": 10, "progress": 0.3, "priority": 1},
                        {"index": 1, "name": "RepairGame/good.bin", "size": 4, "progress": 1.0, "priority": 1},
                    ]
                },
            )

            def fake_rclone_repair(config, rel_names, _logger):
                self.assertEqual(rel_names, ["RepairGame/corrupt.bin"])
                (mount / "RepairGame/corrupt.bin").write_bytes((staging / "RepairGame/corrupt.bin").read_bytes())
                (staging / "RepairGame/corrupt.bin").unlink()
                return subprocess.CompletedProcess(["rclone"], 0, "", "")

            with mock.patch.object(qbt, "run_rclone_move", side_effect=fake_rclone_repair):
                drained, err = qbt.drain_single_torrents(cfg, store, rep_client.get_torrents(), rep_client, {}, logger)

            self.assertTrue(drained)
            self.assertFalse(err)
            self.assertEqual((mount / "RepairGame/corrupt.bin").read_bytes(), b"0123456789")
            self.assertFalse(stale_qb.exists())
            self.assertFalse((rep_dir / "good.bin").exists())
            self.assertFalse(rep_dir.exists())
            self.assertFalse((staging / ".sg_rep.parts").exists())
            self.assertIn(("recheck", ["sg_rep"]), rep_client.calls)
            self.assertIn("sg_rep", store.data["recheck_cooldowns"])

    def test_seed_laptop_recovery_cooldown_and_gc(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            mount = Path(cfg["mount_dir"])
            (mount / "ok.iso").write_bytes(b"123")
            logger = qbt.configure_logging()

            store = qbt.StateStore(tmp / "state.json")
            store.load()
            store.data["batches"]["deleted_h"] = {"phase": "selecting"}
            store.data["recheck_cooldowns"]["deleted_h"] = 100.0

            torrents = [
                {"hash": "s_err", "tags": "seed-laptop", "state": "error", "progress": 0.9},
                {"hash": "s_miss", "tags": "seed-laptop", "state": "missingFiles", "progress": 0.5},
                {"hash": "s_up", "tags": "seed-laptop", "state": "stoppedUP", "progress": 1.0},
                {"hash": "s_chk", "tags": "seed-laptop", "state": "checkingUP", "progress": 0.5},
            ]
            files = {
                "s_err": [{"index": 0, "name": "ok.iso", "size": 3, "progress": 0.9, "priority": 1}],
                "s_miss": [{"index": 0, "name": "deleted_on_laptop.iso", "size": 3, "progress": 0.5, "priority": 1}],
                "s_up": [{"index": 0, "name": "ok.iso", "size": 3, "progress": 1.0, "priority": 1}],
                "s_chk": [{"index": 0, "name": "ok.iso", "size": 3, "progress": 0.5, "priority": 1}],
            }
            client = FakeQbtClient(torrents, files)

            store.garbage_collect({t["hash"]: t for t in torrents}, cfg["tags"])
            self.assertNotIn("deleted_h", store.data["batches"])
            self.assertNotIn("deleted_h", store.data["recheck_cooldowns"])

            with mock.patch.object(qbt.time, "time", return_value=1000.0):
                qbt.manage_seed_torrents(cfg, store, client.get_torrents(), client, {}, logger)

            # s_err rechecked, s_miss skipped (missing on disk), s_chk ignored, s_up started
            self.assertIn(("recheck", ["s_err"]), client.calls)
            self.assertNotIn(("recheck", ["s_miss"]), client.calls)
            self.assertIn(("start", ["s_up"]), client.calls)

            # Within 10-min cooldown, second error does NOT recheck again
            client.calls.clear()
            client.torrents[0]["state"] = "error"
            with mock.patch.object(qbt.time, "time", return_value=1200.0):
                qbt.manage_seed_torrents(cfg, store, client.get_torrents(), client, {}, logger)
            self.assertNotIn(("recheck", ["s_err"]), client.calls)


class CliAndLockTests(unittest.TestCase):
    """Test silent exit 0 conditions, auth failure exit 1, and lock-free --on-disconnect."""

    def test_busy_lock_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "test.lock"
            fd = qbt.acquire_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                self.assertIsNone(qbt.acquire_lock(lock_path))
                with mock.patch.object(qbt, "acquire_lock", return_value=None):
                    rc = qbt.main(["--config", str(Path(td) / "missing.json")])
                self.assertEqual(rc, 0)
            finally:
                os.close(fd)

    def test_stopped_qbt_exits_zero_before_credentials_and_on_disconnect_works(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            # Pick an unused localhost port
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]
            sock.close()

            cfg["qbt_url"] = f"http://127.0.0.1:{unused_port}"
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            cred_path = tmp / "credentials.json"
            cred_path.write_text('{"username": "testuser", "password": ""}', encoding="utf-8")

            with mock.patch.object(qbt, "default_lock_path", return_value=tmp / "l.lock"):
                rc_main = qbt.main(["--config", str(cfg_path), "--credentials", str(cred_path), "--state", str(tmp / "state.json")])
                rc_disc = qbt.main(["--on-disconnect", "--config", str(cfg_path), "--credentials", str(cred_path)])
            self.assertEqual(rc_main, 0)
            self.assertEqual(rc_disc, 0)

    def test_offline_laptop_and_on_disconnect_lock_free(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            cred_path = tmp / "credentials.json"
            cred_path.write_text('{"username": "testuser", "password": "pw"}', encoding="utf-8")

            fake_client = FakeQbtClient([
                {"hash": "sd1", "tags": "seed-laptop", "state": "uploading", "progress": 1.0},
                {"hash": "man1", "tags": "", "state": "uploading", "progress": 1.0},
            ])
            fake_client.login = lambda u, p: None
            fake_client.detect_api_version = lambda: (2, 11)

            with mock.patch.object(qbt, "check_qbt_reachable"), \
                 mock.patch.object(qbt, "QbtClient", return_value=fake_client), \
                 mock.patch.object(qbt, "probe_laptop", return_value=False), \
                 mock.patch.object(qbt, "default_lock_path", return_value=tmp / "l.lock"):
                rc = qbt.main(["--config", str(cfg_path), "--credentials", str(cred_path), "--state", str(tmp / "state.json")])
                self.assertEqual(rc, 0)
                self.assertEqual(fake_client.torrents[0]["state"], "stoppedUP")
                self.assertEqual(fake_client.torrents[1]["state"], "uploading")

                # Test --on-disconnect even while flock is held
                fd = qbt.acquire_lock(tmp / "l.lock")
                self.assertIsNotNone(fd)
                try:
                    fake_client.torrents[0]["state"] = "uploading"
                    rc2 = qbt.main(["--on-disconnect", "--config", str(cfg_path), "--credentials", str(cred_path)])
                    self.assertEqual(rc2, 0)
                    self.assertEqual(fake_client.torrents[0]["state"], "stoppedUP")
                finally:
                    os.close(fd)

    def test_bad_credentials_exits_one_and_dry_run_skips_state_write(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            cred_path = tmp / "credentials.json"
            cred_path.write_text('{"username": "testuser", "password": ""}', encoding="utf-8")
            state_path = tmp / "state.json"

            with mock.patch.object(qbt, "check_qbt_reachable"), \
                 mock.patch.object(qbt, "default_lock_path", return_value=tmp / "l.lock"):
                rc = qbt.main(["--config", str(cfg_path), "--credentials", str(cred_path), "--state", str(state_path)])
            self.assertEqual(rc, 1)

            # Test --dry-run does not persist state.json
            store = qbt.StateStore(state_path, dry_run=True)
            store.load()
            store.data["disk_paused"] = True
            store.save()
            self.assertFalse(state_path.exists())

    def test_run_cycle_promotes_auto_to_batch_and_allocates_in_same_cycle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            staging = cfg["staging_dir"]
            store = qbt.StateStore(tmp / "state.json")
            store.load()
            logger = qbt.configure_logging()

            torrents = [{
                "hash": "new_bt",
                "name": "BigPack",
                "tags": "auto",
                "save_path": staging,
                "state": "stoppedDL",
                "total_size": 45 * GIB,
                "progress": 0.0,
                "auto_tmm": False,
            }]
            files = {
                "new_bt": [
                    {"index": 0, "name": "BigPack/1.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                    {"index": 1, "name": "BigPack/2.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                    {"index": 2, "name": "BigPack/3.bin", "size": 15 * GIB, "progress": 0.0, "priority": 1},
                ]
            }
            client = FakeQbtClient(torrents, files)

            with mock.patch.object(qbt, "get_root_free_bytes", return_value=42 * GIB), \
                 mock.patch.object(qbt, "probe_laptop", return_value=False):
                rc = qbt.run_cycle(cfg, store, client, logger)

            self.assertEqual(rc, 0)
            self.assertEqual(qbt.parse_tags(client.torrents[0]), {"auto-batch"})
            self.assertEqual(store.data["batches"]["new_bt"]["phase"], "downloading")
            self.assertEqual(len(store.data["batches"]["new_bt"]["active_batch_indices"]), 2)
            self.assertEqual(client.torrents[0]["state"], "downloading")

    def test_is_mounted_and_ensure_mounted_busy_sshfs_resilience(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = make_config(tmp)
            mount_dir = cfg["mount_dir"]

            # Confirm configure_logging closes existing handlers instead of leaking sockets
            logger = qbt.configure_logging()
            dummy_handler = mock.Mock(spec=logging.Handler)
            logger.addHandler(dummy_handler)
            qbt.configure_logging()
            dummy_handler.close.assert_called_once()

            # 1) is_mounted runs mountpoint -q then timeout 15 ls -1 mount_dir
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(qbt.subprocess, "run", side_effect=fake_run):
                self.assertTrue(qbt.is_mounted(mount_dir))
            self.assertEqual(
                calls,
                [
                    ["mountpoint", "-q", mount_dir],
                    ["timeout", "15", "ls", "-1", mount_dir],
                ],
            )

            # 2) ensure_mounted returns True when mount-torrents reports "Already mounted"
            with mock.patch.object(qbt, "is_mounted", return_value=False), \
                 mock.patch.object(
                     qbt.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["mount-torrents"], 0, "Already mounted at mnt.\n", ""),
                 ):
                self.assertTrue(qbt.ensure_mounted(cfg, False, logger))

            # 3) TimeoutExpired raises LaptopDisconnectedDuringOp when laptop offline, returns False when online
            with mock.patch.object(qbt, "is_mounted", return_value=False), \
                 mock.patch.object(
                     qbt.subprocess,
                     "run",
                     side_effect=subprocess.TimeoutExpired(["mount-torrents"], 35),
                 ), \
                 mock.patch.object(qbt, "probe_laptop", return_value=False):
                with self.assertRaises(qbt.LaptopDisconnectedDuringOp):
                    qbt.ensure_mounted(cfg, False, logger)

            with mock.patch.object(qbt, "is_mounted", return_value=False), \
                 mock.patch.object(
                     qbt.subprocess,
                     "run",
                     side_effect=subprocess.TimeoutExpired(["mount-torrents"], 35),
                 ), \
                 mock.patch.object(qbt, "probe_laptop", return_value=True):
                self.assertFalse(qbt.ensure_mounted(cfg, False, logger))


if __name__ == "__main__":
    logging.raiseExceptions = True
    unittest.main()
