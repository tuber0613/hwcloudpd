"""Tests for cloud/local stat reconciliation, targeted album deep scan, daemon races, and observability."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest

from hwcloudpd.cli import main as cli_main
from hwcloudpd.client import HttpResponse
from hwcloudpd.daemon import DELTA_ALERT_CONSECUTIVE_RUNS, SyncDaemon
from hwcloudpd.models import AuthExpiredError, ConfigError, SyncConfig
from hwcloudpd.notifier import Notifier
from hwcloudpd.sync import SyncEngine

from test_review_fixes import _cfg, _setup
from test_sync_and_daemon import _make_jpeg_bytes, _ts_ms


class StatReconciliationAndDeepScanTests(unittest.TestCase):
    def test_fast_incremental_skips_unchanged_albums_and_scans_shared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                orig_req = server.request

                def with_shared(method, url, headers, body=None, **kw):
                    if url.endswith("/album/queryAlbumInfo"):
                        return HttpResponse(
                            200,
                            {},
                            [],
                            json.dumps(
                                {
                                    "code": 0,
                                    "ownAlbumList": server.albums,
                                    "shareAlbumList": [
                                        {"albumId": "share-1", "albumName": "共享", "ownerId": "999"}
                                    ],
                                }
                            ).encode("utf-8"),
                        )
                    return orig_req(method, url, headers, body, **kw)

                server.request = with_shared  # type: ignore[method-assign]
                for idx, aid in enumerate(
                    ["default-album-1", "default-album-2", "default-album-200-dji", "default-album-200-wb"]
                ):
                    server.add_media(
                        unique_id=f"u_{idx}",
                        album_id=aid,
                        file_name=f"P_{idx}.jpg",
                        file_type="1",
                        create_time_ms=_ts_ms(2026, 11, 10 + idx),
                        content=_make_jpeg_bytes(f"p{idx}".encode()),
                    )
                server.add_media(
                    unique_id="u_shared",
                    album_id="share-1",
                    file_name="SH.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2026, 11, 15),
                    content=_make_jpeg_bytes(b"shared"),
                )

                cfg = _cfg(photos_dir, cfg_dir, until_found=50, page_size=100)
                first = SyncEngine(cfg, client, store).run_once(force_full_scan=True)
                self.assertEqual(first.downloaded, 5)
                self.assertEqual(first.delta, 0)

                # Steady-state incremental scan must poll ONLY TIMELINE + shared album (skipping 4 unchanged own albums).
                server.simple_file_calls.clear()
                second = SyncEngine(cfg, client, store).run_once(force_full_scan=False, trigger="cron")
                self.assertEqual(second.downloaded, 0)
                self.assertEqual(second.delta, 0)
                self.assertEqual(second.trigger, "cron")
                called_albums = [c.get("albumId") for c in server.simple_file_calls]
                self.assertEqual(called_albums, [None, "share-1"])

                # Fallback safety: if galleryAlbumStatInfo fails, stats_loaded=False so albums are NOT skipped.
                def fail_album_stats(method, url, headers, body=None, **kw):
                    if url.endswith("/album/galleryAlbumStatInfo"):
                        return HttpResponse(200, {}, [], json.dumps({"code": -1}).encode("utf-8"))
                    return with_shared(method, url, headers, body, **kw)

                server.request = fail_album_stats  # type: ignore[method-assign]
                server.simple_file_calls.clear()
                third = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(third.downloaded, 0)
                fallback_albums = {c.get("albumId") for c in server.simple_file_calls}
                self.assertIn("default-album-1", fallback_albums)
                self.assertIn("default-album-2", fallback_albums)
                self.assertIn(None, fallback_albums)
            finally:
                store.close()

    def test_burst_non_cover_frames_excluded_from_local_cover_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                server.add_media(
                    unique_id="burst_cov",
                    album_id="default-album-1",
                    file_name="B0.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2026, 11, 12),
                    content=_make_jpeg_bytes(b"b0"),
                    is_cover=1,
                )
                for n in (1, 2):
                    uid = f"burst_m{n}"
                    blob = _make_jpeg_bytes(f"bm{n}".encode())
                    server.blobs[uid] = blob
                    server._meta_map[uid] = {
                        "uniqueId": uid,
                        "albumId": "default-album-1",
                        "fileName": f"B{n}.jpg",
                        "fileSize": len(blob),
                        "fileType": "1",
                        "sha256": hashlib.sha256(blob).hexdigest(),
                        "createTime": _ts_ms(2026, 11, 12),
                    }
                server.bursts["burst_cov"] = [
                    {"albumId": "default-album-1", "uniqueId": "burst_cov", "fileType": "1", "createTime": _ts_ms(2026, 11, 12)},
                    {"albumId": "default-album-1", "uniqueId": "burst_m1", "fileType": "1", "createTime": _ts_ms(2026, 11, 12)},
                    {"albumId": "default-album-1", "uniqueId": "burst_m2", "fileType": "1", "createTime": _ts_ms(2026, 11, 12)},
                ]

                cfg = _cfg(photos_dir, cfg_dir, until_found=50)
                rep = SyncEngine(cfg, client, store).run_once(force_full_scan=True)
                self.assertEqual(rep.downloaded, 3)
                # 3 rows in synced_media, but only 1 cover matching cloud galleryStatInfo!
                self.assertEqual(store.total_records(), 3)
                self.assertEqual(store.count_active_covers_by_album(size_variant="original"), {"default-album-1": 1})
                self.assertEqual(rep.cloud_total, 1)
                self.assertEqual(rep.local_covers, 1)
                self.assertEqual(rep.delta, 0)
                self.assertEqual(rep.stat_drift_albums, [])
            finally:
                store.close()

    def test_targeted_deep_scan_catches_backdated_late_upload_in_single_album(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                # Seed 6 items in default-album-1 and 6 items in default-album-2 (newest first)
                for i in range(6):
                    server.add_media(
                        unique_id=f"cam_{i}",
                        album_id="default-album-1",
                        file_name=f"CAM_{i}.jpg",
                        file_type="1",
                        create_time_ms=_ts_ms(2026, 11, 20 - i),
                        content=_make_jpeg_bytes(f"cam_{i}".encode()),
                    )
                    server.add_media(
                        unique_id=f"shot_{i}",
                        album_id="default-album-2",
                        file_name=f"SHOT_{i}.jpg",
                        file_type="1",
                        create_time_ms=_ts_ms(2026, 11, 19 - i),
                        content=_make_jpeg_bytes(f"shot_{i}".encode()),
                    )

                cfg = _cfg(photos_dir, cfg_dir, until_found=2, page_size=2)
                first = SyncEngine(cfg, client, store).run_once(force_full_scan=True)
                self.assertEqual(first.downloaded, 12)
                self.assertEqual(first.delta, 0)

                # Late-upload a backdated 2020 photo at the tail of default-album-1 (past until_found=2!).
                server.add_media(
                    unique_id="backdated_2020",
                    album_id="default-album-1",
                    file_name="OLD_2020.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2020, 5, 1),
                    content=_make_jpeg_bytes(b"old_2020"),
                )

                server.simple_file_calls.clear()
                inc = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(inc.downloaded, 1)
                self.assertIsNotNone(store.get_record("backdated_2020"))
                self.assertEqual(inc.stat_drift_albums, ["default-album-1"])
                self.assertEqual(inc.cloud_total, 13)
                self.assertEqual(inc.local_covers, 13)
                self.assertEqual(inc.delta, 0)
                # default-album-2 (unchanged) must NOT have been queried at all!
                queried_albums = [c.get("albumId") for c in server.simple_file_calls]
                self.assertNotIn("default-album-2", queried_albums)
            finally:
                store.close()

    def test_head_new_photo_resolves_delta_in_phase1_without_deep_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                for i in range(6):
                    server.add_media(
                        unique_id=f"cam_{i}",
                        album_id="default-album-1",
                        file_name=f"CAM_{i}.jpg",
                        file_type="1",
                        create_time_ms=_ts_ms(2026, 11, 20 - i),
                        content=_make_jpeg_bytes(f"cam_{i}".encode()),
                    )
                cfg = _cfg(photos_dir, cfg_dir, until_found=2, page_size=2)
                SyncEngine(cfg, client, store).run_once(force_full_scan=True)

                # Insert a brand-new photo at the head of default-album-1 (newest create_time)
                blob = _make_jpeg_bytes(b"head_new")
                server.items_by_album["default-album-1"].insert(
                    0,
                    {
                        "albumId": "default-album-1",
                        "uniqueId": "head_new",
                        "fileType": "1",
                        "createTime": _ts_ms(2026, 11, 25),
                        "isCover": 0,
                        "isFav": 0,
                        "recycleTime": "",
                        "uid": "80086000000000001",
                        "fileName": "",
                    },
                )
                server.blobs["head_new"] = blob
                server._meta_map["head_new"] = {
                    "uniqueId": "head_new",
                    "albumId": "default-album-1",
                    "fileName": "HEAD_NEW.jpg",
                    "fileSize": len(blob),
                    "fileType": "1",
                    "sha256": hashlib.sha256(blob).hexdigest(),
                    "createTime": _ts_ms(2026, 11, 25),
                }

                server.simple_file_calls.clear()
                inc = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(inc.downloaded, 1)
                self.assertEqual(inc.delta, 0)
                # Resolved in phase 1 -> targeted deep scan MUST NOT trigger!
                self.assertEqual(inc.stat_drift_albums, [])
            finally:
                store.close()

    def test_targeted_deep_scan_cooldown_prevents_repeated_noop_deep_scans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                for i in range(4):
                    server.add_media(
                        unique_id=f"c_{i}",
                        album_id="default-album-1",
                        file_name=f"C_{i}.jpg",
                        file_type="1",
                        create_time_ms=_ts_ms(2026, 11, 20 - i),
                        content=_make_jpeg_bytes(f"c_{i}".encode()),
                    )
                cfg = _cfg(photos_dir, cfg_dir, until_found=2, page_size=2)
                SyncEngine(cfg, client, store).run_once(force_full_scan=True)

                # Inflate galleryAlbumStatInfo count for default-album-1 by +1 (phantom count)
                orig = server.request
                bump = {"extra": 1}

                def inflated_stats(method, url, headers, body=None, **kw):
                    resp = orig(method, url, headers, body, **kw)
                    if url.endswith("/album/galleryAlbumStatInfo"):
                        data = json.loads(resp.body.decode("utf-8"))
                        for st in data.get("albumStatInfoList") or []:
                            if st["albumId"] == "default-album-1":
                                st["imgNum"] += bump["extra"]
                        return HttpResponse(200, {}, [], json.dumps(data).encode("utf-8"))
                    return resp

                server.request = inflated_stats  # type: ignore[method-assign]
                rep1 = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(rep1.stat_drift_albums, ["default-album-1"])
                self.assertEqual(rep1.downloaded, 0)

                # Same phantom count on next run -> cooldown avoids useless full-album re-scan
                rep2 = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(rep2.stat_drift_albums, [])

                # Real new backdated upload increments count again -> deep scan triggers immediately!
                server.add_media(
                    unique_id="late_real",
                    album_id="default-album-1",
                    file_name="LATE.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2019, 1, 1),
                    content=_make_jpeg_bytes(b"late_real"),
                )
                rep3 = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(rep3.stat_drift_albums, ["default-album-1"])
                self.assertEqual(rep3.downloaded, 1)
            finally:
                store.close()

    def test_observability_warnings_on_delta_and_newer_cloud_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, _, server, client, store = _setup(tmp)
            try:
                server.add_media(
                    unique_id="base_1",
                    album_id="default-album-1",
                    file_name="BASE.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2026, 11, 10),
                    content=_make_jpeg_bytes(b"base"),
                )
                cfg = _cfg(photos_dir, cfg_dir, until_found=50)
                SyncEngine(cfg, client, store).run_once(force_full_scan=True)

                # Inflate galleryStatInfo total by +2 AND inject a newer cloud timestamp whose
                # download is deferred so downloaded=0 while cloud_latest > local_latest.
                server.add_media(
                    unique_id="deferred_new",
                    album_id="default-album-1",
                    file_name="DEF.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2026, 11, 25),
                    content=_make_jpeg_bytes(b"def"),
                )
                store.record_failure("deferred_new", "transient")
                orig = server.request

                def inflated_global(method, url, headers, body=None, **kw):
                    resp = orig(method, url, headers, body, **kw)
                    if url.endswith("/album/galleryStatInfo"):
                        data = json.loads(resp.body.decode("utf-8"))
                        data["photoNum"] += 2
                        data["totalNum"] += 2
                        return HttpResponse(200, {}, [], json.dumps(data).encode("utf-8"))
                    return resp

                server.request = inflated_global  # type: ignore[method-assign]
                with self.assertLogs("hwcloudpd.sync", level="WARNING") as cm:
                    rep = SyncEngine(cfg, client, store).run_once(force_full_scan=False)
                self.assertEqual(rep.downloaded, 0)
                self.assertGreater(rep.delta or 0, 0)
                self.assertGreater(rep.cloud_latest_create_time_ms, rep.local_latest_create_time_ms)
                joined = "\n".join(cm.output)
                self.assertIn("Cloud/local cover count mismatch", joined)
                self.assertIn("Cloud latest media create_time_ms", joined)
            finally:
                store.close()


class DaemonSchedulingRaceAndDriftTests(unittest.TestCase):
    def test_validate_rejects_simultaneous_cron_and_watch_interval(self) -> None:
        with self.assertRaises(ConfigError):
            SyncConfig(cron="0 */3 * * *", watch_interval=1800).validate()
        with tempfile.TemporaryDirectory() as tmp:
            rc = cli_main(
                ["--config-dir", tmp, "--cron", "0 */3 * * *", "--watch-with-interval", "1800"]
            )
            self.assertEqual(rc, 2)

    def test_routine_silent_relogin_does_not_hijack_cron_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, mgr, server, client, store = _setup(tmp)
            try:
                class OkAuth:
                    has_credentials = True
                    can_attempt_login = True

                    def __init__(self) -> None:
                        self.calls = 0

                    def login(self, *, interactive: bool = False):
                        self.calls += 1
                        server.auth_valid = True
                        return mgr.ensure_session()

                auth = OkAuth()
                daemon = SyncDaemon(
                    _cfg(photos_dir, cfg_dir, cron="0 */3 * * *"),
                    mgr,
                    client,
                    store,
                    Notifier(),
                    authenticator=auth,  # type: ignore[arg-type]
                )

                async def scenario() -> None:
                    # Simulate already authenticated daemon waiting for a future cron tick.
                    self.assertTrue(await daemon.keepalive_step())
                    daemon._next_scheduled_sync_at = time.time() + 7200.0
                    daemon._immediate_sync_event.clear()

                    # Session expires routinely while idle; keepalive silently relogs in.
                    server.auth_valid = False
                    self.assertTrue(await daemon.keepalive_step())
                    self.assertEqual(auth.calls, 1)
                    self.assertEqual(daemon._relogin_count, 1)
                    # Must NOT arm immediate sync when no sync was interrupted and cron hasn't elapsed!
                    self.assertFalse(daemon._immediate_sync_event.is_set())

                    health = json.loads((cfg_dir / "health.json").read_text(encoding="utf-8"))
                    self.assertEqual(health["relogin_count"], 1)

                    # Now simulate a missed cron window -> relogin MUST arm immediate sync.
                    daemon._next_scheduled_sync_at = time.time() - 60.0
                    server.auth_valid = False
                    self.assertTrue(await daemon.keepalive_step())
                    self.assertEqual(auth.calls, 2)
                    self.assertEqual(daemon._relogin_count, 2)
                    self.assertTrue(daemon._immediate_sync_event.is_set())
                    self.assertEqual(daemon._immediate_sync_trigger, "relogin_recovery")

                asyncio.run(scenario())
            finally:
                store.close()

    def test_keepalive_skips_concurrent_heartbeat_during_sync_but_refreshes_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, mgr, server, client, store = _setup(tmp)
            try:
                daemon = SyncDaemon(
                    _cfg(photos_dir, cfg_dir, cron="0 */3 * * *"),
                    mgr,
                    client,
                    store,
                    Notifier(),
                )

                async def scenario() -> None:
                    self.assertTrue(await daemon.keepalive_step())
                    before_hb = server.heartbeat_count
                    old_health_ts = json.loads(
                        (cfg_dir / "health.json").read_text(encoding="utf-8")
                    )["updated_at"]
                    await asyncio.sleep(0.02)

                    async with daemon._sync_lock:
                        self.assertTrue(await daemon.keepalive_step())

                    # Heartbeat API was NOT called concurrently while sync held _sync_lock
                    self.assertEqual(server.heartbeat_count, before_hb)
                    # health.json updated_at WAS refreshed so Docker HEALTHCHECK stays healthy
                    new_health_ts = json.loads(
                        (cfg_dir / "health.json").read_text(encoding="utf-8")
                    )["updated_at"]
                    self.assertGreater(new_health_ts, old_health_ts)

                asyncio.run(scenario())
            finally:
                store.close()

    def test_concurrent_relogin_coroutines_are_serialized_and_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, mgr, server, client, store = _setup(tmp)
            try:
                class SlowAuth:
                    has_credentials = True
                    can_attempt_login = True

                    def __init__(self) -> None:
                        self.calls = 0

                    def login(self, *, interactive: bool = False):
                        self.calls += 1
                        time.sleep(0.08)
                        server.auth_valid = True
                        return mgr.ensure_session()

                auth = SlowAuth()
                daemon = SyncDaemon(
                    _cfg(photos_dir, cfg_dir, cron="0 */3 * * *"),
                    mgr,
                    client,
                    store,
                    Notifier(),
                    authenticator=auth,  # type: ignore[arg-type]
                )
                daemon._ever_authenticated = True
                daemon._sync_interrupted_by_auth = True
                server.auth_valid = False

                async def scenario() -> tuple[bool, bool]:
                    r1, r2 = await asyncio.gather(
                        daemon._try_silent_auto_relogin(),
                        daemon._try_silent_auto_relogin(),
                    )
                    return r1, r2

                res = asyncio.run(scenario())
                self.assertEqual(res, (True, True))
                self.assertEqual(auth.calls, 1)
                self.assertEqual(daemon._relogin_count, 1)
                self.assertTrue(daemon._immediate_sync_event.is_set())
            finally:
                store.close()

    def test_persistent_cloud_local_delta_exposes_health_and_sends_webhook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, mgr, server, client, store = _setup(tmp)
            try:
                server.add_media(
                    unique_id="p1",
                    album_id="default-album-1",
                    file_name="P1.jpg",
                    file_type="1",
                    create_time_ms=_ts_ms(2026, 11, 10),
                    content=_make_jpeg_bytes(b"p1"),
                )
                alerts: list[str] = []
                notifier = Notifier(
                    webhook_url="https://example.com/hook",
                    sender=lambda u, b, h: alerts.append(b.decode("utf-8")),
                )
                daemon = SyncDaemon(
                    _cfg(photos_dir, cfg_dir, cron="0 */3 * * *", until_found=50),
                    mgr,
                    client,
                    store,
                    notifier,
                )

                # Initial full scan syncs p1 cleanly
                asyncio.run(daemon.execute_sync_once(trigger="startup"))
                alerts.clear()

                # Now simulate persistent unexplained cloud_total > local_covers (+2) with downloaded=0
                orig = server.request
                phantom = {"extra": 2}

                def phantom_global(method, url, headers, body=None, **kw):
                    resp = orig(method, url, headers, body, **kw)
                    if url.endswith("/album/galleryStatInfo"):
                        data = json.loads(resp.body.decode("utf-8"))
                        data["photoNum"] += phantom["extra"]
                        data["totalNum"] += phantom["extra"]
                        return HttpResponse(200, {}, [], json.dumps(data).encode("utf-8"))
                    return resp

                server.request = phantom_global  # type: ignore[method-assign]

                async def scenario() -> None:
                    # Run 1: delta detected, exposed in health.json, not yet consecutive >= 2
                    r1 = await daemon.execute_sync_once(trigger="cron")
                    assert r1 is not None
                    self.assertEqual(r1.delta, 2)
                    self.assertEqual(r1.cloud_total, 3)
                    self.assertEqual(r1.local_covers, 1)
                    self.assertEqual(r1.trigger, "cron")
                    self.assertEqual(alerts, [])
                    health1 = json.loads((cfg_dir / "health.json").read_text(encoding="utf-8"))
                    self.assertEqual(health1["cloud_local_delta"], 2)
                    self.assertEqual(health1["delta"], 2)
                    self.assertEqual(health1["cloud_total"], 3)
                    self.assertEqual(health1["local_covers"], 1)
                    self.assertEqual(health1["trigger"], "cron")
                    self.assertEqual(health1["cloud_latest_create_time_ms"], _ts_ms(2026, 11, 10))
                    self.assertEqual(health1["local_latest_create_time_ms"], _ts_ms(2026, 11, 10))
                    self.assertEqual(health1["stat_drift_albums"], [])
                    self.assertEqual(health1["relogin_count"], 0)

                    # Run 2 (consecutive >= DELTA_ALERT_CONSECUTIVE_RUNS): fires sync_drift webhook
                    for _ in range(DELTA_ALERT_CONSECUTIVE_RUNS - 1):
                        await daemon.execute_sync_once(trigger="cron")
                    self.assertEqual(len(alerts), 1)
                    self.assertIn("sync_drift", alerts[0])
                    self.assertIn("cloud_local_delta=2", alerts[0])

                    # Once delta resolves, consecutive counter resets cleanly
                    phantom["extra"] = 0
                    r3 = await daemon.execute_sync_once(trigger="cron")
                    assert r3 is not None
                    self.assertEqual(r3.delta, 0)
                    health3 = json.loads((cfg_dir / "health.json").read_text(encoding="utf-8"))
                    self.assertEqual(health3["cloud_local_delta"], 0)
                    self.assertEqual(health3["consecutive_delta_runs"], 0)

                asyncio.run(scenario())
            finally:
                store.close()

    def test_sync_interrupted_by_auth_expiry_triggers_relogin_recovery_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir, photos_dir, mgr, server, client, store = _setup(tmp)
            try:
                class RecoverAuth:
                    has_credentials = True
                    can_attempt_login = True

                    def __init__(self) -> None:
                        self.calls = 0

                    def login(self, *, interactive: bool = False):
                        self.calls += 1
                        server.auth_valid = True
                        return mgr.ensure_session()

                class FailOnceEngine:
                    runs: list[str] = []

                    def run_once(self, *, force_full_scan: bool = False, trigger: str = "oneshot"):
                        self.runs.append(trigger)
                        if len(self.runs) == 1:
                            raise AuthExpiredError("token rotated mid-sync")
                        from hwcloudpd.models import SyncReport

                        return SyncReport(trigger=trigger)

                    def request_stop(self) -> None:
                        pass

                FailOnceEngine.runs = []
                auth = RecoverAuth()
                daemon = SyncDaemon(
                    _cfg(photos_dir, cfg_dir, cron="0 */3 * * *", run_on_startup=True),
                    mgr,
                    client,
                    store,
                    Notifier(),
                    authenticator=auth,  # type: ignore[arg-type]
                    engine_factory=FailOnceEngine,  # type: ignore[arg-type]
                )

                async def scenario() -> None:
                    daemon._auth_valid = True
                    daemon._ever_authenticated = True
                    daemon._auth_ready_event.set()
                    task = asyncio.create_task(daemon.scheduler_loop())
                    for _ in range(50):
                        if len(FailOnceEngine.runs) >= 2:
                            break
                        await asyncio.sleep(0.01)
                    daemon.request_stop()
                    await task

                asyncio.run(scenario())
                self.assertEqual(auth.calls, 1)
                self.assertEqual(FailOnceEngine.runs, ["startup", "relogin_recovery"])
                health = json.loads((cfg_dir / "health.json").read_text(encoding="utf-8"))
                self.assertEqual(health["trigger"], "relogin_recovery")
                self.assertEqual(health["relogin_count"], 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
