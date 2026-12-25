"""Read-only transit catalog contract, including the upstream Pohang v1 format."""
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

CITIES = {
    # Slug, code, observed ID prefix, expected number of government stop records.
    "daegu": ("22", "DGB", 5916), "pohang": ("37010", "PHB", 2051),
    "gumi": ("37050", "GMB", 2189), "gyeongsan": ("37100", "GYB", 4633),
    "gyeongju": ("37020", "KUB", 1968), "andong": ("37040", "ADB", 2346),
    "gimcheon": ("37030", "GCB", 1493), "yeongcheon": ("37070", "YCB", 2201),
    "yeongju": ("37060", "TSB", 884),
}
NAMESPACE = "tago"
MAX_BYTES = 64 * 1024 * 1024
MAX_ROUTES = 10_000
MAX_OCCURRENCES = 500_000
MAX_STOPS = 100_000
SCHEMA = (
    "CREATE TABLE metadata(city TEXT,namespace TEXT,content_sha256 TEXT,city_code TEXT)",
    "CREATE TABLE route(route_index INTEGER,route_id TEXT,number TEXT,name TEXT,"
    "start_name TEXT,end_name TEXT,first_time TEXT,last_time TEXT,interval_minutes INTEGER,"
    "route_type TEXT,stop_count INTEGER)",
    "CREATE TABLE occurrence(route_id TEXT,position INTEGER,variant_id TEXT,"
    "sequence INTEGER,stop_id TEXT,name TEXT,latitude REAL,longitude REAL)",
    "CREATE TABLE stop(id TEXT,name TEXT,lat REAL,lon REAL,ars TEXT)",
)


class Route(NamedTuple):
    id: str
    number: str
    name: str | None = None
    start: str | None = None
    end: str | None = None
    first_time: str | None = None
    last_time: str | None = None
    interval_minutes: int | None = None
    route_type: str | None = None


class Occurrence(NamedTuple):
    variant_id: str
    sequence: int
    id: str
    name: str
    latitude: float | None = None
    longitude: float | None = None


class Stop(NamedTuple):
    id: str
    name: str
    lat: float | None
    lon: float | None
    ars: str | None


class Catalog(NamedTuple):
    routes: list[Route]
    occurrences: dict[str, list[Occurrence]]
    stops: list[Stop]


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def tag(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("v%Y%m%d-%H%M%S")


def serialize(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def manifest(entries):
    return serialize({"schema_version": 2, "cities": entries})


def read_manifest(path: Path, *, legacy=False, partial=False):
    obj = json.loads(path.read_bytes())
    version = 1 if legacy else 2
    if (obj.keys() != {"schema_version", "cities"} or type(obj["schema_version"]) is not int
            or obj["schema_version"] != version or not isinstance(obj["cities"], dict)):
        raise ValueError("invalid manifest")
    entries = obj["cities"]
    allowed = {"pohang"} if legacy else set(CITIES)
    if not entries.keys() <= allowed or (entries and not partial and entries.keys() != allowed):
        raise ValueError("wrong city set")
    for city, entry in entries.items():
        validate_entry(city, entry, legacy)
    return entries


def validate_entry(city, entry, legacy=False):
    numbers = {"route_count", "occurrence_count", "size_bytes", "verified_at", "changed_at"}
    fields = {"namespace", "city_code", "tag", "sha256", "content_sha256"}
    if not legacy:
        numbers.add("stop_count")
        fields.add("catalog_kind")
    if (entry.keys() != fields | numbers or entry["namespace"] != NAMESPACE
            or entry["city_code"] != CITIES[city][0] or (legacy and city != "pohang")
            or any(type(entry[k]) is not int for k in numbers)
            or not 1 <= entry["size_bytes"] <= MAX_BYTES
            or not 1 <= entry["route_count"] <= MAX_ROUTES
            or not entry["route_count"] <= entry["occurrence_count"] <= MAX_OCCURRENCES
            or not 0 < entry["changed_at"] <= entry["verified_at"]
            or entry["tag"] != tag(entry["changed_at"])
            or (not legacy and (entry["catalog_kind"] != "full" or not 1 <= entry["stop_count"] <= MAX_STOPS))
            or not all(re.fullmatch("[0-9a-f]{64}", entry[k]) for k in ("sha256", "content_sha256"))):
        raise ValueError("bad manifest entry")


def sort_key(route):
    parts = re.split("([0-9]+)", route.number.casefold())
    return (bool(re.search("[가-힣]", route.number)),
            tuple(int(p) if i % 2 else p for i, p in enumerate(parts)), route.id)


def check_text(value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value.encode()) > 4096 or re.search(r"[\x00-\x1f\x7f]", value)):
        raise ValueError("invalid text")


def check_id(identifier):
    check_text(identifier)
    if len(identifier.encode()) > 256 or any(ch in identifier for ch in "/\\?#"):
        raise ValueError("invalid identifier")


def valid_point(lat, lon):
    return 34.5 <= lat <= 38 and 127.5 <= lon <= 130.5


def check_location(identifier, name, lat, lon):
    check_id(identifier)
    check_text(name)
    if (lat is not None or lon is not None) and not (
        type(lat) is float and type(lon) is float and valid_point(lat, lon)
    ):
        raise ValueError("invalid coordinates")


def validate(city, data, legacy):
    ids = {r.id for r in data.routes}
    if (not 1 <= len(data.routes) <= MAX_ROUTES or ids != data.occurrences.keys()
            or len(ids) != len(data.routes)
            or not len(ids) <= sum(map(len, data.occurrences.values())) <= MAX_OCCURRENCES
            or sorted(data.routes, key=sort_key) != data.routes):
        raise ValueError("incomplete or unordered roster")
    if not legacy and not 1 <= len(data.stops) <= MAX_STOPS:
        raise ValueError("invalid stop count")
    stop_ids = set()
    for stop in data.stops:
        check_location(*stop[:4])
        if stop.ars is not None:
            check_text(stop.ars)
        stop_ids.add(stop.id)
    if [s.id for s in data.stops] != sorted(stop_ids):
        raise ValueError("duplicate or unordered stop")
    for route in data.routes:
        rid = route.id
        check_id(rid)
        if not rid.startswith(CITIES[city][1]):
            raise ValueError("unexpected route namespace")
        check_text(route.number)
        for value in (route.name, route.start, route.end, route.route_type):
            if value is not None:
                check_text(value)
        for value in (route.first_time, route.last_time):
            if value is not None and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
                raise ValueError("invalid time")
        interval = route.interval_minutes
        if interval is not None and (type(interval) is not int or not 1 <= interval <= 1440):
            raise ValueError("invalid interval")
        previous = -1
        for item in data.occurrences[rid]:
            if (item.variant_id != rid or (not legacy and item.id not in stop_ids)
                    or type(item.sequence) is not int or not previous < item.sequence < 2**31):
                raise ValueError("invalid stop identity or sequence")
            previous = item.sequence
            check_location(*item[2:])


def records(city, data, legacy=False):
    validate(city, data, legacy)
    routes = [(i, *r, len(data.occurrences[r.id])) for i, r in enumerate(data.routes)]
    visits = [(r.id, i, *s) for r in data.routes for i, s in enumerate(data.occurrences[r.id])]
    logical = [1 if legacy else 2, city, NAMESPACE, CITIES[city][0], routes, visits]
    if not legacy:
        logical.append(data.stops)
    content = digest(json.dumps(logical, ensure_ascii=False, separators=(",", ":"),
                                allow_nan=False).encode())
    return content, routes, visits


def readonly(path):
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return closing(db)


def with_stops(city, routes, occurrences, seeds=Path(__file__).parent / "seeds"):
    code, prefix, count = CITIES[city]
    with readonly(seeds / f"{city}.sqlite") as db:
        if (db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                or db.execute("SELECT code FROM metadata").fetchall() != [(code,)]):
            raise ValueError("invalid seed")
        seed = {row[0]: Stop(*row) for row in db.execute(
            "SELECT id,name,lat,lon,NULLIF(trim(ars),'') FROM stops")}
        if len(seed) != count or any(not sid.startswith(prefix) for sid in seed):
            raise ValueError("wrong seed stop set")
    # Keep the government point and ARS if present. Prefer current route names.
    stops = {}
    for route in sorted(routes, key=sort_key):
        for item in occurrences[route.id]:
            point = seed.get(item.id, Stop(*item[2:], None))
            stops.setdefault(item.id, point._replace(name=item.name))
    seed.update(stops)
    return Catalog(sorted(routes, key=sort_key), occurrences, sorted(seed.values()))


def write_snapshot(folder: Path, city, data: Catalog, epoch: int):
    content, routes, visits = records(city, data)
    path = folder / f"{city}.sqlite"
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA user_version=2")
        for sql in SCHEMA:
            db.execute(sql)
        db.execute("INSERT INTO metadata VALUES (?,?,?,?)", (city, NAMESPACE, content, CITIES[city][0]))
        db.executemany("INSERT INTO route VALUES (?,?,?,?,?,?,?,?,?,?,?)", routes)
        db.executemany("INSERT INTO occurrence VALUES (?,?,?,?,?,?,?,?)", visits)
        db.executemany("INSERT INTO stop VALUES (?,?,?,?,?)", data.stops)
    size = path.stat().st_size
    if not 1 <= size <= MAX_BYTES:
        raise ValueError("oversized snapshot")
    return dict(namespace=NAMESPACE, city_code=CITIES[city][0], tag=tag(epoch), content_sha256=content,
                sha256=digest(path.read_bytes()), size_bytes=size, route_count=len(routes),
                occurrence_count=len(visits), verified_at=epoch, changed_at=epoch,
                stop_count=len(data.stops), catalog_kind="full")


def read_snapshot(path: Path, city, entry, *, legacy=False):
    validate_entry(city, entry, legacy)
    if path.stat().st_size != entry["size_bytes"] or digest(path.read_bytes()) != entry["sha256"]:
        raise ValueError("asset checksum mismatch")
    schema = SCHEMA[:3] if legacy else SCHEMA
    with readonly(path) as db:
        if (db.execute("PRAGMA user_version").fetchone()[0] != (1 if legacy else 2)
                or db.execute("SELECT sql FROM sqlite_master ORDER BY rowid").fetchall() != [(s,) for s in schema]
                or db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]):
            raise ValueError("bad schema or integrity")
        if db.execute("SELECT * FROM metadata").fetchall() != [
            (city, NAMESPACE, entry["content_sha256"], CITIES[city][0])
        ]:
            raise ValueError("wrong metadata")
        routes, visits, counts = [], {}, {}
        for row in db.execute("SELECT * FROM route ORDER BY route_index"):
            if row[0] != len(routes) or row[1] in visits:
                raise ValueError("invalid route index")
            routes.append(Route(*row[1:-1]))
            visits[row[1]] = []
            counts[row[1]] = row[-1]
        for row in db.execute("SELECT * FROM occurrence ORDER BY route_id,position"):
            if row[0] not in visits or row[1] != len(visits[row[0]]):
                raise ValueError("invalid occurrence position")
            visits[row[0]].append(Occurrence(*row[2:]))
        if any(len(items) != counts[rid] for rid, items in visits.items()):
            raise ValueError("invalid route stop count")
        stops = [] if legacy else [Stop(*row) for row in db.execute("SELECT * FROM stop ORDER BY id")]
    result = Catalog(routes, visits, stops)
    content, route_rows, visit_rows = records(city, result, legacy)
    if (len(route_rows) != entry["route_count"] or len(visit_rows) != entry["occurrence_count"]
            or len(stops) != entry.get("stop_count", 0) or content != entry["content_sha256"]):
        raise ValueError("invalid logical hash or counts")
    return result


def compare(old: Catalog, new: Catalog):
    common = old.occurrences.keys() & new.occurrences.keys()
    if (len(common) < 0.8 * len(old.routes) or len(new.stops) < 0.8 * len(old.stops)
            or sum(map(len, new.occurrences.values())) < 0.8 * sum(map(len, old.occurrences.values()))
            or any(len(new.occurrences[k]) < 0.5 * len(old.occurrences[k]) for k in common)):
        raise ValueError("unexpected decline")
