"""Regression checks for release point selection and atomic progress reset."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ap_map_overlay.database import MapDatabase, _keep_sidequest_starts


class ReleaseProgressTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="atlas-progress-"))
        self.db = MapDatabase(state_file=Path(directory) / "progress.json")

    def test_task_steps_numeric_lexical_and_region_boundaries(self):
        poi = next(p for p in self.db.pois_by_area[100000] if p.group_id == "sidequest")
        rows = [
            replace(poi, id="task:A:10"), replace(poi, id="task:A:2"),
            replace(poi, id="task:B:z"), replace(poi, id="task:B:a"),
            replace(poi, id="task:A:9", area_id=101000),
            replace(poi, id="task:A:3", group_id="chest"), replace(poi, id="commission:42"),
        ]
        self.assertEqual(_keep_sidequest_starts(rows), [rows[i] for i in (1, 3, 4, 5, 6)])
        self.assertEqual(len(self.db.poi_by_id), 12943)
        self.assertEqual([self.db.stats_summary(area)["group_counts"]["sidequest"]["total"]
                          for area in (None, 100000, 101000, 200000)], [77, 24, 36, 17])

    def test_legacy_route_settings_migrate_independently(self):
        import json

        db = self.db
        filters = db.get_filter_state()
        filters.pop("overlay_bigmap_routes_enabled")
        filters.pop("overlay_minimap_routes_enabled")
        filters["show_routes"] = True
        filters["overlay_bigmap_enabled"] = False
        filters["overlay_minimap_gps_enabled"] = False
        db.state_file.write_text(json.dumps(filters), encoding="utf-8")
        migrated = MapDatabase(state_file=db.state_file)
        self.assertFalse(migrated.overlay_bigmap_routes_enabled)
        self.assertTrue(migrated.overlay_minimap_routes_enabled)
        self.assertFalse(migrated.overlay_minimap_gps_enabled)
        self.assertEqual(migrated.visible_route_ids, db.visible_route_ids)
        migrated.update_filters(overlay_bigmap_routes_enabled=True)
        self.assertTrue(migrated.bigmap_projection_enabled)
        self.assertTrue(migrated.get_visible_routes(100000))
        migrated.update_filters(overlay_bigmap_routes_enabled=False)
        self.assertFalse(migrated.bigmap_projection_enabled)
        self.assertTrue(migrated.get_visible_routes(100000, minimap=True))

    def test_persistent_route_selection_and_minimap(self):
        from math import hypot
        from ap_map_overlay.gps_router import GpsNavigator, compute_preset_minimap_segments

        db = self.db
        aid = 100000
        routes = db.routes_by_area[aid]
        first, second = routes[:2]
        target = first["strokes"][0]["points_native"][0]
        wx, wz = db.areas[aid].projection.pixel_to_world(*target)
        args = (db, aid, wx, wz, 1920, 1080)
        kwargs = dict(mm_px_per_native=1.0, minimap_center=(145.5, 123.5), minimap_scale=1.0)
        db.update_filters(overlay_bigmap_routes_enabled=True, overlay_minimap_routes_enabled=True, visible_route_ids=[first["id"], second["id"], "unknown", first["id"]])
        self.assertEqual([r["id"] for r in db.get_visible_routes(aid)], [first["id"], second["id"]])
        before = compute_preset_minimap_segments(*args, **kwargs)
        self.assertTrue(before)
        for _, x0, y0, x1, y1 in before:
            self.assertLessEqual(hypot(x0 - 145.5, y0 - 123.5), 85.0)
            self.assertLessEqual(hypot(x1 - 145.5, y1 - 123.5), 85.0)
        nav = GpsNavigator(db, None)
        nav.add_waypoint_world(aid, wx, wz)
        nav.update_player_position(aid, wx, wz)
        self.assertEqual(compute_preset_minimap_segments(*args, **kwargs), before)
        db.update_filters(overlay_minimap_routes_enabled=False)
        self.assertEqual(compute_preset_minimap_segments(*args, **kwargs), [])
        reloaded = MapDatabase(state_file=db.state_file)
        self.assertEqual(reloaded.visible_route_ids, sorted([first["id"], second["id"]]))
        self.assertFalse(reloaded.overlay_minimap_routes_enabled)
        self.assertTrue(reloaded.overlay_bigmap_routes_enabled)
        self.assertEqual(len(reloaded.get_visible_routes(aid)), 2)
        reloaded.update_filters(overlay_minimap_routes_enabled=True)
        self.assertEqual(compute_preset_minimap_segments(reloaded, *args[1:], **kwargs), before)
        reloaded.update_filters(overlay_bigmap_routes_enabled=False, overlay_minimap_gps_enabled=False)
        self.assertEqual(reloaded.get_visible_routes(aid), [])
        self.assertEqual(compute_preset_minimap_segments(reloaded, *args[1:], **kwargs), before)
        reloaded.update_filters(overlay_bigmap_routes_enabled=True, visible_route_ids=[])
        self.assertEqual(reloaded.get_visible_routes(aid), [])

    def test_shared_user_route_library_and_round_trip(self):
        from ap_map_overlay.gps_router import GpsNavigator

        db = self.db
        aid = 100000
        doc = {"app": "APbetterMap", "kind": "route", "version": 2, "region": "xysg",
               "name": "自绘巡查", "author": "路线作者", "source": "https://example.com/route",
               "strokes": [{"id": "one", "color": "#38D9F5", "label": "第一段",
                            "points": [[1000, 1000], [1100, 1000], [1100, 1100]]}]}
        initial = db.route_library_version
        aid2, route = db.import_route(doc)
        self.assertEqual(aid2, aid)
        rid = route["id"]
        self.assertGreater(db.route_library_version, initial)
        self.assertNotIn(rid, db.visible_route_ids)
        self.assertEqual(db.export_route(aid, rid)["strokes"], doc["strokes"])
        self.assertEqual(db.export_route(aid, rid)["source"], doc["source"])
        self.assertEqual(len(list(db.user_routes_dir.glob("*.apbroute.json"))), 1)
        db.update_filters(overlay_bigmap_routes_enabled=True, overlay_minimap_routes_enabled=True,
                          overlay_minimap_gps_enabled=False, visible_route_ids=[rid])
        self.assertEqual([r["id"] for r in db.get_visible_routes(aid)], [rid])
        self.assertEqual([r["id"] for r in db.get_visible_routes(aid, minimap=True)], [rid])
        gps = GpsNavigator(db, None)
        gps.load_from_preset_route(aid, route, stroke_index=0)
        self.assertEqual([(p.npx, p.npy) for p in gps.get_snapshot().waypoints],
                         [(1000, 1000), (1100, 1000), (1100, 1100)])
        self.assertEqual(db.visible_route_ids, [rid])
        reloaded = MapDatabase(state_file=db.state_file)
        self.assertEqual(reloaded.export_route(aid, rid), db.export_route(aid, rid))
        self.assertEqual([r["id"] for r in reloaded.get_visible_routes(aid)], [rid])
        _, duplicate = reloaded.import_route(doc)
        self.assertNotEqual(duplicate["id"], rid)
        self.assertNotEqual(duplicate["name"], route["name"])
        self.assertEqual(reloaded.visible_route_ids, [rid])
        with self.assertRaises(ValueError):
            reloaded.import_route({**doc, "strokes": [{"points": [[0, 0], [float("nan"), 1]]}]})
        with self.assertRaises(ValueError):
            reloaded.import_route({**doc, "region": "invalid"})
        self.assertEqual(len(list(reloaded.user_routes_dir.glob("*.apbroute.json"))), 2)
        xll = {**doc, "region": "xll", "name": "夏露露路线",
               "strokes": [{"id": "one", "color": "#38D9F5", "label": "1",
                            "points": [[3172, 3272], [3372, 3472]]}]}
        area, route_xll = reloaded.import_route(xll)
        self.assertEqual(area, 200000)
        self.assertEqual(route_xll["strokes"][0]["points_native"], [[100, 200], [300, 400]])
        self.assertEqual(reloaded.export_route(area, route_xll["id"])["strokes"], xll["strokes"])

    def test_edit_delete_shared_routes_and_reload_gps(self):
        from ap_map_overlay.gps_router import GpsNavigator

        db = self.db
        aid = 100000
        doc = {"kind": "route", "version": 2, "region": "xysg", "name": "路线编辑测试",
               "author": "测试作者", "source": "https://example.com/route",
               "strokes": [{"id": "one", "color": "#38D9F5", "label": "1",
                            "points": [[1000, 1000], [1100, 1100]]}]}
        _, original = db.import_route(doc)
        rid = original["id"]
        db.update_filters(overlay_bigmap_routes_enabled=True, overlay_minimap_routes_enabled=True,
                          visible_route_ids=[rid])
        gps = GpsNavigator(db, None)
        before = gps.load_from_preset_route(aid, original, stroke_index=0)
        new_doc = {**doc, "author": "", "source": "",
                   "strokes": [{"id": "one", "color": "#E5B85C", "label": "1",
                                "points": [[1000, 1000], [1200, 1200]]}]}
        changed = db.edit_route(aid, rid, original["revision"], new_doc)
        self.assertEqual(changed["id"], rid)
        self.assertGreater(changed["revision"], original["revision"])
        self.assertEqual(changed["author"], doc["author"])
        self.assertEqual(changed["source"], doc["source"])
        self.assertEqual(db.visible_route_ids, [rid])
        self.assertEqual(db.get_visible_routes(aid), [changed])
        self.assertEqual(db.get_visible_routes(aid, minimap=True), [changed])
        self.assertEqual(gps.get_snapshot(), before)
        loaded = gps.load_from_preset_route(aid, changed, stroke_index=0)
        self.assertEqual((loaded.waypoints[-1].npx, loaded.waypoints[-1].npy), (1200, 1200))
        self.assertEqual(loaded.route_id, before.route_id)
        with self.assertRaises(RuntimeError):
            db.edit_route(aid, rid, original["revision"], new_doc)
        renamed = db.edit_route(aid, rid, changed["revision"], {**new_doc, "name": "改名后的路线"})
        self.assertEqual(renamed["name"], "改名后的路线")
        self.assertEqual(len(list(db.user_routes_dir.glob("*.apbroute.json"))), 1)
        reloaded = MapDatabase(state_file=db.state_file)
        saved = reloaded.get_visible_routes(aid)[0]
        self.assertEqual(saved["id"], rid)
        self.assertEqual(saved["name"], renamed["name"])
        self.assertEqual(saved["strokes"], renamed["strokes"])
        builtin = next(r for r in reloaded.routes_by_area[aid] if not r["user_created"])
        with self.assertRaises(PermissionError):
            reloaded.delete_route(aid, builtin["id"], builtin["revision"])
        with self.assertRaises(PermissionError):
            reloaded.edit_route(aid, builtin["id"], builtin["revision"], new_doc)
        reloaded.delete_route(aid, rid, saved["revision"])
        self.assertEqual(reloaded.get_visible_routes(aid), [])
        self.assertEqual(reloaded.get_visible_routes(aid, minimap=True), [])
        self.assertEqual(reloaded.visible_route_ids, [])
        self.assertEqual(list(reloaded.user_routes_dir.glob("*.apbroute.json")), [])
        self.assertEqual(MapDatabase(state_file=db.state_file).visible_route_ids, [])
        with self.assertRaises(KeyError):
            reloaded.export_route(aid, rid)

    def test_independent_poi_sizes_and_persistence(self):
        from ap_map_overlay.database import normalize_poi_size

        db = self.db
        self.assertEqual((db.bigmap_poi_size, db.minimap_poi_size), (100, 100))
        db.update_filters(bigmap_poi_size=150)
        self.assertEqual((db.bigmap_poi_size, db.minimap_poi_size), (150, 100))
        db.update_filters(minimap_poi_size=70)
        self.assertEqual((db.bigmap_poi_size, db.minimap_poi_size), (150, 70))
        reloaded = MapDatabase(state_file=db.state_file)
        self.assertEqual((reloaded.bigmap_poi_size, reloaded.minimap_poi_size), (150, 70))
        self.assertEqual(normalize_poi_size(float("nan")), 100)
        self.assertEqual(normalize_poi_size("bad"), 100)
        reloaded.update_filters(bigmap_poi_size=999, minimap_poi_size=1)
        self.assertEqual((reloaded.bigmap_poi_size, reloaded.minimap_poi_size), (200, 50))
        reloaded.update_filters(bigmap_poi_size=100, minimap_poi_size=100)
        self.assertEqual((reloaded.bigmap_poi_size, reloaded.minimap_poi_size), (100, 100))

    def test_minimap_poi_projection_filters_and_visibility(self):
        from ap_map_overlay.gps_router import compute_minimap_pois, minimap_marker_rect

        db = self.db
        aid = 100000
        poi = next(p for p in db.pois_by_area[aid] if p.group_id == "daily_chest")
        wx, wz = db.areas[aid].projection.pixel_to_world(poi.native_px, poi.native_py)
        args = (aid, wx, wz, 1920, 1080)
        kwargs = dict(mm_px_per_native=1.0, minimap_center=(145.5, 123.5), minimap_scale=1.0)
        self.assertFalse(db.overlay_minimap_pois_enabled)
        self.assertIsNone(compute_minimap_pois(db, *args, **kwargs))
        db.update_filters(overlay_minimap_pois_enabled=True, overlay_bigmap_enabled=False,
                          overlay_bigmap_routes_enabled=False, overlay_minimap_routes_enabled=False,
                          overlay_minimap_gps_enabled=False, active_groups=["daily_chest"])
        cx, cy, radius, markers = compute_minimap_pois(db, *args, **kwargs)
        self.assertEqual((cx, cy, radius), (145.5, 123.5, 85.0))
        self.assertTrue(all(item["group_id"] == "daily_chest" for item, _, _ in markers))
        for item, x, y in markers:
            self.assertLessEqual((x - cx)**2 + (y - cy)**2, radius**2 + 0.01)
        _, x, y = next(item for item in markers if item[0]["id"] == poi.id)
        self.assertAlmostEqual(x, cx, places=1)
        self.assertAlmostEqual(y, cy, places=1)
        self.assertIsNotNone(minimap_marker_rect(x, y, 28, 30, 14, 15, cx, cy, radius))
        self.assertIsNone(minimap_marker_rect(cx + radius - 1, cy, 28, 30, 14, 15, cx, cy, radius))
        db.mark_done(poi.id)
        markers = compute_minimap_pois(db, *args, **kwargs)[3]
        self.assertEqual(next(p["status"] for p, _, _ in markers if p["id"] == poi.id), "done")
        db.update_filters(hide_done=True)
        self.assertNotIn(poi.id, [p["id"] for p, _, _ in compute_minimap_pois(db, *args, **kwargs)[3]])
        db.update_filters(active_groups=[])
        self.assertEqual(compute_minimap_pois(db, *args, **kwargs)[3], [])
        reloaded = MapDatabase(state_file=db.state_file)
        self.assertTrue(reloaded.overlay_minimap_pois_enabled)
        self.assertFalse(reloaded.overlay_bigmap_enabled)
        self.assertFalse(reloaded.overlay_minimap_gps_enabled)
        reloaded.update_filters(overlay_enabled=False)
        self.assertIsNone(compute_minimap_pois(reloaded, *args, **kwargs))

    def test_refresh_chest_routes_and_filter(self):
        from math import hypot

        db = self.db
        db.update_filters(active_groups=["daily_chest"])
        for aid, region, counts in ((100000, "xysg", [1, 9, 5, 33]), (101000, "fls", [2, 24, 24])):
            points = db.query_visible_pois(aid)
            self.assertEqual(len(points), sum(counts))
            self.assertTrue(all(p["category"] == "daily_chest" for p in points))
            route = next(r for r in db.routes_by_area[aid] if r["id"] == f"refresh-chest-{region}.apbroute")
            self.assertEqual([len(s["points_native"]) - 1 for s in route["strokes"]], counts)
            matched = set()
            for stroke in route["strokes"]:
                for x, y in stroke["points_native"][1:]:
                    nearest = min(points, key=lambda p: hypot(p["npx"] - x, p["npy"] - y))
                    self.assertLess(hypot(nearest["npx"] - x, nearest["npy"] - y), 24)
                    matched.add(nearest["id"])
            self.assertEqual(len(matched), sum(counts))
        candidate = db.poi_by_id["route-refresh-chest:xysg:001"]
        self.assertEqual((candidate.native_px, candidate.native_py), (4527.1, 1918.9))
        self.assertIn("待实地核实", candidate.subtitle)
        self.assertTrue(all(p.category != "daily_chest" for p in db.auto_verify_pois_by_area[100000]))
        self.assertTrue(all(p.category != "daily_chest" for p in db.auto_verify_pois_by_area[101000]))

    def test_reset_counts_records_and_invalidates_caches(self):
        db = self.db
        first, second, third = [p for p in db.pois_by_area[100000] if p.group_id == "chest"][:3]
        db.update_filters(active_groups=["chest"], hide_done=True, overlay_enabled=False)
        db.mark_done(first.id)
        db.mark_done(second.id, source="auto_minimap")
        db.mark_verified_undone(third.id)
        version = db.state_version
        self.assertEqual(db.stats_summary()["total_done"], 2)
        self.assertNotIn(first.id, {p["id"] for p in db.query_visible_pois(100000)})
        self.assertEqual(db.clear_all_progress(), 4)
        self.assertEqual(db.state_version, version + 1)
        stats = db.stats_summary()
        self.assertEqual((stats["total_done"], stats["total_verified_undone"], stats["recent_auto"]), (0, 0, []))
        visible = {p["id"]: p["status"] for p in db.query_visible_pois(100000)}
        self.assertEqual([visible[p.id] for p in (first, second, third)], ["undone"] * 3)
        self.assertEqual(db.clear_all_progress(), 0)
        self.assertEqual(db.state_version, version + 2)

    def test_failed_atomic_replace_preserves_progress_and_version(self):
        db = self.db
        first, second = list(db.poi_by_id)[:2]
        db.mark_done(first, source="auto_minimap")
        db.mark_verified_undone(second)
        stats, version = db.stats_summary(), db.state_version
        original = db.state_file.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("write failed")), self.assertRaises(OSError):
            db.clear_all_progress()
        self.assertEqual(db.state_file.read_bytes(), original)
        self.assertEqual(db.state_version, version)
        self.assertEqual(db.stats_summary(), stats)
        self.assertIn(first, db.done_map)
        self.assertIn(second, db.verified_undone)
        self.assertEqual(db.auto_history[-1]["poi_id"], first)
        self.assertFalse(list(db.state_file.parent.glob("*.tmp")))
