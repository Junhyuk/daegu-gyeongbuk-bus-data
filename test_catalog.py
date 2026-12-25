"""Network-free contract tests for the nine seed databases and v2 snapshots."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import catalog as db


def fixture(city, name="역"):
    prefix = db.CITIES[city][1]
    rid, sid = prefix + "급행1-110", prefix + "001"
    stops = [db.Stop(sid, name, 36.0, 128.0, "00123")]
    routes = [db.Route(rid, "급행1", first_time="06:00")]
    visits = {rid: [db.Occurrence(rid, i, sid, name, 36.0, 128.0) for i in (2, 7)]}
    return db.Catalog(routes, visits, stops)


class CatalogTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_seeds(self):
        all_stops = {}
        for city, spec in db.CITIES.items():
            seed = db.with_stops(city, [], {})
            self.assertEqual(len(seed.stops), spec[2])
            for stop in seed.stops:
                db.check_location(*stop[:4])
                all_stops[city, stop.id] = stop
        self.assertEqual(len(all_stops), 23681)
        for city, sid in (("daegu", "DGB7011004000"), ("gyeongsan", "GYB151004000")):
            self.assertEqual(all_stops[city, sid].name, "동대구역복합환승센터앞")
        self.assertEqual(all_stops["yeongju", "TSB356000008"].name, "영주역")
        self.assertEqual(all_stops["yeongju", "TSB356000041"].name, "영주역건너")

    def test_seed_union_uses_current_name_and_preserves_ars(self):
        route = db.Route("GYB1", "1")
        visits = [db.Occurrence(route.id, 1, "GYB150000100", "새 이름"),
                  db.Occurrence(route.id, 2, "GYB_NEW", "추가")]
        merged = db.with_stops("gyeongsan", [route], {route.id: visits})
        lookup = {s.id: s for s in merged.stops}
        self.assertEqual(len(lookup), 4634)
        self.assertEqual(lookup["GYB150000100"].ars, "0402")
        self.assertEqual(lookup["GYB150000100"].name, "새 이름")
        self.assertIsNone(lookup["GYB_NEW"].lat)

    def test_hash_excludes_dates_and_preserves_repeated_visits(self):
        city = "gumi"
        entries = []
        for epoch in (1750000000, 1750001200):
            folder = self.folder / str(epoch)
            folder.mkdir()
            source = fixture(city)
            entry = db.write_snapshot(folder, city, source, epoch)
            entries.append(entry)
            self.assertEqual(db.read_snapshot(folder / "gumi.sqlite", city, entry), source)
        self.assertEqual(entries[0]["content_sha256"], entries[1]["content_sha256"])
        self.assertNotEqual(entries[0]["tag"], entries[1]["tag"])
        self.assertEqual(entries[0]["occurrence_count"], 2)
        self.assertEqual(entries[0]["stop_count"], 1)

    def test_rejects_corruption_wrong_schema_or_metadata(self):
        for index, sql in enumerate(("UPDATE metadata SET city='pohang'",
                                     "UPDATE occurrence SET position=5 WHERE position=1",
                                     "UPDATE stop SET ars='009'",
                                     "PRAGMA user_version=1",
                                     "CREATE TABLE spare(id TEXT)")):
            with self.subTest(sql=sql):
                folder = self.folder / str(index)
                folder.mkdir()
                path = folder / "gumi.sqlite"
                entry = db.write_snapshot(folder, "gumi", fixture("gumi"), 1750000000)
                with closing(sqlite3.connect(path)) as handle, handle:
                    handle.execute(sql)
                with self.assertRaises(ValueError):
                    db.read_snapshot(path, "gumi", entry)
                entry.update(sha256=db.digest(path.read_bytes()), size_bytes=path.stat().st_size)
                with self.assertRaises(ValueError):
                    db.read_snapshot(path, "gumi", entry)

    def test_legacy_pohang_conversion(self):
        content, routes, visits = db.records("pohang", fixture("pohang"), legacy=True)
        path = self.folder / "pohang.sqlite"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("PRAGMA user_version=1")
            for statement in db.SCHEMA[:3]:
                conn.execute(statement)
            conn.execute("INSERT INTO metadata VALUES ('pohang','tago',?,'37010')", (content,))
            conn.executemany("INSERT INTO route VALUES (?,?,?,?,?,?,?,?,?,?,?)", routes)
            conn.executemany("INSERT INTO occurrence VALUES (?,?,?,?,?,?,?,?)", visits)
        entry = dict(city_code="37010", namespace="tago", size_bytes=path.stat().st_size,
                     sha256=db.digest(path.read_bytes()), tag=db.tag(1750000000), content_sha256=content,
                     route_count=1, occurrence_count=2, verified_at=1750000000, changed_at=1750000000)
        data = db.read_snapshot(path, "pohang", entry, legacy=True)
        full = db.with_stops("pohang", data.routes, data.occurrences)
        self.assertEqual(len(full.stops), 2052)
        with self.assertRaises(ValueError):
            db.read_snapshot(path, "pohang", entry)

    def test_manifest_requires_all_nine(self):
        path = self.folder / "latest.json"
        entry = db.write_snapshot(self.folder, "gumi", fixture("gumi"), 1750000000)
        path.write_bytes(db.manifest({"gumi": entry}))
        with self.assertRaises(ValueError):
            db.read_manifest(path)
        self.assertEqual(db.read_manifest(path, partial=True), {"gumi": entry})
        for field, invalid in (("catalog_kind", "stop"), ("stop_count", 0), ("city_code", "22"),
                               ("tag", "v20260101-120000"), ("size_bytes", True)):
            with self.assertRaises(ValueError):
                db.validate_entry("gumi", dict(entry, **{field: invalid}))

    def test_prevent_decline_and_wrong_identity(self):
        data = fixture("gumi")
        with self.assertRaises(ValueError):
            db.compare(data, fixture("yeongju"))
        with self.assertRaises(ValueError):
            db.records("daegu", data)
        with self.assertRaises(ValueError):
            db.records("gumi", data._replace(stops=data.stops * 2))
        with self.assertRaises(ValueError):
            db.records("gumi", data._replace(stops=[data.stops[0]._replace(lat=0.0)]))
