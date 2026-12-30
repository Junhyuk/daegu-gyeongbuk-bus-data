"""Build, verify and publish city snapshots. No credentials in CLI arguments or logs."""

import argparse
import json
import os
import re
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog import (CITIES, MAX_BYTES, compare, manifest, read_manifest, read_snapshot,
                     serialize, tag, with_stops, write_snapshot)
from tago import Client, ProviderError, collect, probe, sample

ROOT = Path(__file__).resolve().parent
REPO = "Junhyuk/daegu-gyeongbuk-bus-data"
POHANG = "Junhyuk/pohang-bus-data"
NOTES = """국토교통부 정류장 위치정보와 버스노선정보를 가공한 비공식 정적 자료입니다.
실시간 차량 위치 및 도착 예측은 포함하지 않습니다.
[버스정류장 위치정보](https://www.data.go.kr/data/15067528/fileData.do)
[버스노선정보](https://www.data.go.kr/data/15098529/openapi.do)"""
STOP_ERRORS = {"BudgetExceeded", "DailyLimit", "RateLimit", "PortalRejected", "TAGORejected",
               "HTTPRejected", "TLS", "MissingKey", "UnexpectedResponse"}


class IncompleteCollection(ValueError):
    """A smoke run or first publication cannot reuse an earlier snapshot."""


def report(message):
    print(message, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(message + "\n", file=stream)


def error_name(exc):
    return str(exc) if isinstance(exc, ProviderError) else type(exc).__name__


def run(*args):
    return subprocess.run(args, cwd=ROOT, check=True, capture_output=True, timeout=180).stdout.strip()


def slot(epoch):
    """Weekly verification starts Tuesday at 06:00 UTC (15:00 KST)."""
    day = datetime.fromtimestamp(epoch, timezone.utc).replace(hour=6, minute=0, second=0, microsecond=0)
    while day.weekday() != 1 or day.timestamp() > epoch:
        day -= timedelta(days=1)
    return int(day.timestamp())


def get_public(url, path, limit):
    # No service key or GitHub token is passed to curl.
    run("curl", "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
        "--retry", "2", "--max-time", "45", "--max-filesize", str(limit),
        "--output", str(path), url)


def import_pohang(epoch, wait=False):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        pointer = root / "latest.json"
        for attempt in range(21 if wait else 1):
            if attempt:
                time.sleep(90)
            get_public(f"https://raw.githubusercontent.com/{POHANG}/main/latest.json", pointer, 131072)
            entry = read_manifest(pointer, legacy=True)["pohang"]
            if slot(epoch) <= entry["verified_at"] <= time.time() + 60:
                break
        else:
            raise ProviderError("UpstreamPending")
        path = root / "pohang.sqlite"
        get_public(f"https://github.com/{POHANG}/releases/download/{entry['tag']}/pohang.sqlite",
                   path, MAX_BYTES)
        upstream = read_snapshot(path, "pohang", entry, legacy=True)
        return with_stops("pohang", upstream.routes, upstream.occurrences)


def prepare(folder, key, previous, epoch, *, scheduled=False, refresh_city=None):
    if refresh_city is not None and (scheduled or refresh_city not in CITIES or set(previous) != set(CITIES)):
        raise ValueError("single city refresh requires an existing full release and manual run")
    cities = (refresh_city,) if refresh_city else ("pohang", *(c for c in CITIES if c != "pohang"))
    folder.mkdir(parents=True)
    entries, failed = {}, []
    stopped = False
    with closing(Client(key)) as client:
        for city in cities:
            if not refresh_city and previous.get(city, {}).get("verified_at", 0) >= slot(epoch):
                report(f"{city} already verified for this slot")
                continue
            if stopped:
                failed.append(city)
                report(f"{city} skipped after shared transport failure")
                continue
            report(f"{city} collecting")
            started = time.monotonic()
            before, retried = client.requests, client.retries
            stage = "upstream" if city == "pohang" else "provider"
            try:
                if city == "pohang":
                    data = import_pohang(epoch, wait=scheduled)
                else:
                    data = collect(city, client, report=report)
                stage = "snapshot"
                path = folder / f"{city}.sqlite"
                entry = write_snapshot(folder, city, data, epoch)
                if key.encode() in path.read_bytes():
                    raise ProviderError("UnexpectedResponse")
                if read_snapshot(path, city, entry) != data:
                    raise ValueError("snapshot round-trip mismatch")
                entries[city] = entry
                report(f"{city} verified {len(data.routes)} routes, {len(data.stops)} stops, "
                       f"{entry['occurrence_count']} occurrences")
            except Exception as exc:
                category = error_name(exc)
                failed.append(city)
                report(f"{city} failed ({category})")
                if stage == "provider":
                    stage = f"{client.stage} route_index={client.route_index} page={client.page}"
                report(f"{city} stage={stage}")
                stopped = category in STOP_ERRORS
            finally:
                report(f"{city} requests={client.requests - before} retries={client.retries - retried}")
                missing = "unknown"
                if stage == "snapshot":
                    missing = 0
                elif city != "pohang" and client.route_count is not None:
                    missing = client.route_count - client.completed_routes
                report(f"{city} elapsed_seconds={time.monotonic() - started:.1f} missing_routes={missing}")
        report(f"Requests {client.requests}, retries {client.retries}")
    if failed and not previous:
        report("Incomplete collection: " + ", ".join(failed))
        raise IncompleteCollection("first publication or smoke requires all cities")
    (folder / "latest.json").write_bytes(manifest(entries))
    return failed


def changes(old, new, previous_tag):
    def changed(before, after):
        return {
            "added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "modified": sorted(k for k in before.keys() & after.keys() if before[k] != after[k]),
        }

    return {
        "previous_tag": previous_tag,
        "routes": changed({r.id: r for r in old.routes} if old else {}, {r.id: r for r in new.routes}),
        "occurrences": changed(old.occurrences if old else {}, new.occurrences),
        "stops": changed({s.id: s for s in old.stops} if old else {}, {s.id: s for s in new.stops}),
    }


def download(folder, version, filename):
    run("gh", "release", "download", version, "--repo", REPO, "--pattern", filename,
        "--dir", str(folder))
    return folder / filename


def verify_release(version, assets):
    if not re.fullmatch(r"v[0-9]{8}-[0-9]{6}", version):
        raise ValueError("invalid tag")
    info = json.loads(run("gh", "release", "view", version, "--repo", REPO,
                          "--json", "tagName,isDraft,isPrerelease,assets"))
    if (info["tagName"] != version or info["isDraft"] or info["isPrerelease"]
            or {a["name"] for a in info["assets"]} != set(assets)
            or any(not 0 < a["size"] <= (131072 if a["name"] == "latest.json" else MAX_BYTES)
                   for a in info["assets"])):
        raise ValueError("unexpected release")


def validate_candidate(folder, previous, *, adopt_tag=None):
    if adopt_tag is not None:
        if previous:
            raise ValueError("initial release already exists")
        verify_release(adopt_tag, ["latest.json", *(c + ".sqlite" for c in CITIES)])
        download(folder, adopt_tag, "latest.json")
    entries = read_manifest(folder / "latest.json", partial=bool(previous))
    if not previous and not entries:
        raise ValueError("initial release is empty")
    versions = {entry["tag"] for entry in entries.values()}
    if len(versions) > 1 or (adopt_tag is not None and versions != {adopt_tag}):
        raise ValueError("mixed release versions")
    now = int(time.time())
    result, history, failed = previous.copy(), {}, []
    with TemporaryDirectory() as tmp:
        for city, entry in entries.items():
            name = f"{city}.sqlite"
            try:
                epoch = entry["verified_at"]
                old = previous.get(city)
                if (epoch != entry["changed_at"] or not 0 <= now - epoch <= 86400
                        or (old and old["verified_at"] >= epoch)):
                    raise ValueError("stale candidate")
                if adopt_tag is not None:
                    download(folder, adopt_tag, name)
                data = read_snapshot(folder / name, city, entry)
                if with_stops(city, data.routes, data.occurrences).stops != data.stops:
                    raise ValueError("incomplete stop directory")
                baseline = None
                if old:
                    asset = download(Path(tmp), old["tag"], name)
                    baseline = read_snapshot(asset, city, old)
                    compare(baseline, data)
                    if old["content_sha256"] == entry["content_sha256"]:
                        if baseline != data:
                            raise ValueError("inconsistent data")
                        result[city] = dict(old, verified_at=epoch)
                        report(f"{city} unchanged")
                        continue
                history[city] = changes(baseline, data, old["tag"] if old else None)
                result[city] = entry
                report(f"{city} validated for release")
            except Exception as exc:
                report(f"{city} validation failed ({error_name(exc)})")
                failed.append(city)
    if set(result) != set(CITIES):
        raise ValueError("first release incomplete")
    return result, history, failed


def release(folder, version, changed, entries, commit):
    files = [f"{c}.sqlite" for c in sorted(changed)]
    try:
        run("gh", "release", "create", version, *(str(folder / name) for name in files),
            "--repo", REPO, "--target", commit, "--title", version, "--notes", NOTES)
    except subprocess.SubprocessError:
        report("Release creation incomplete. Checking for an identical release.")
    verify_release(version, files)
    with TemporaryDirectory() as tmp:
        for city in changed:
            path = download(Path(tmp), version, f"{city}.sqlite")
            read_snapshot(path, city, entries[city])


def authorized(mode):
    event = os.getenv("GITHUB_EVENT_NAME")
    return (os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REPOSITORY") == REPO
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and (ROOT / ".git").is_dir() and bool(os.getenv("GH_TOKEN"))
            and ((event == "schedule" and mode == "publish")
                 or (event == "workflow_dispatch" and os.getenv("CATALOG_MODE") == mode)))


CITY_NAMES = {"daegu": "대구", "pohang": "포항", "gumi": "구미", "gyeongsan": "경산",
              "gyeongju": "경주", "andong": "안동", "gimcheon": "김천",
              "yeongcheon": "영천", "yeongju": "영주"}


def city_report(entries, epoch, root):
    """Each city's latest published change in this slot, including earlier partial runs."""
    start = slot(epoch)
    kst = timezone(timedelta(hours=9))
    day = datetime.fromtimestamp(start, kst).date()
    lines = [f"## {day} 주간 버스 DB 변경 내역", "",
             "각 도시의 이번 주 마지막 변경본을 직전 배포본과 비교합니다. 숫자는 추가/삭제/수정 순입니다.",
             "경유 정보는 경유 목록이 달라진 노선 수입니다. 미확인 도시는 기존 자료를 유지합니다.", "",
             "| 도시 | 상태 | 노선 정보 | 경유 정보 | 정류장 | 최근 검증 시작 (한국 시간) | 상세 |",
             "|---|---|---:|---:|---:|---|---|"]
    for city, name in CITY_NAMES.items():
        entry = entries[city]
        checked = datetime.fromtimestamp(entry["verified_at"], kst).strftime("%Y-%m-%d %H:%M")
        counts, link = ["—"] * 3, "—"
        if entry["verified_at"] < start:
            state = "미확인"
        elif entry["changed_at"] < start:
            state, counts = "변경 없음", ["0/0/0"] * 3
        elif not (root / "history" / f"{entry['tag']}.json").is_file():
            state = "변경 이력 미확인"
        else:
            filename = f"history/{entry['tag']}.json"
            delta = json.loads((root / filename).read_bytes())[city]
            state = "변경" if delta["previous_tag"] else "최초 등록"
            counts = ["/".join(str(len(delta[group][key])) for key in ("added", "removed", "modified"))
                      for group in ("routes", "occurrences", "stops")]
            link = f"[변경 ID](https://github.com/{REPO}/blob/main/{filename})"
        lines.append("| " + " | ".join([name, state, *counts, checked, link]) + " |")
    return "\n".join(lines) + "\n"


def commit_pointer(entries, history, version):
    files = ["latest.json"]
    if history:
        (ROOT / "history").mkdir(exist_ok=True)
        files.append(f"history/{version}.json")
        with (ROOT / files[-1]).open("xb") as stream:
            stream.write(serialize(history))
    (ROOT / "latest.json").write_bytes(manifest(entries))
    summary = city_report(entries, max(e["verified_at"] for e in entries.values()), ROOT)
    (ROOT / "city-changes.md").write_text(summary, encoding="utf-8")
    files.append("city-changes.md")
    run("git", "add", "--", *files)
    run("git", "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "--only", "-m", "Verify Daegu and Gyeongbuk catalogs " + version, "--", *files)
    run("gh", "auth", "setup-git", "--hostname", "github.com", "--force")
    run("git", "push", "origin", "HEAD:refs/heads/main")
    report(summary)


def publish(mode, previous, folder):
    if not authorized(mode):
        raise PermissionError("publication disabled")
    commit = run("git", "rev-parse", "HEAD")
    run("git", "fetch", "--no-tags", "origin", "refs/heads/main")
    if run("git", "rev-parse", "FETCH_HEAD") != commit:
        raise ValueError("main moved during collection")
    adoption = os.environ["RELEASE_TAG"] if mode == "adopt" else None
    entries, history, failed = validate_candidate(folder, previous, adopt_tag=adoption)
    if entries != previous:
        version = tag(max(e["verified_at"] for e in entries.values()))
        if history and adoption is None:
            release(folder, version, history, entries, commit.decode("ascii"))
        commit_pointer(entries, history, version)
    elif entries:
        report(city_report(entries, int(time.time()), ROOT))
    marker = folder / "incomplete"
    if marker.exists():
        # Report only known city identifiers, even for an old or malformed marker.
        missing = sorted(set(marker.read_text(encoding="utf-8").split()) & CITIES.keys())
        report("Collection incomplete, kept previous catalogs: " + (", ".join(missing) or "unknown"))
    if failed:
        report("Validation failed, kept previous catalogs: " + ", ".join(failed))
    return bool(failed) or marker.exists()


def probe_all(key, *, include_stops=False):
    failed = False
    with closing(Client(key, max_retries=2 if include_stops else 0)) as client:
        for city in CITIES:
            try:
                if include_stops:
                    count = sample(city, client)
                    report(f"{city} stop sample verified rows={count}")
                else:
                    probe(city, client)
                    report(f"{city} roster sample verified")
            except Exception as exc:
                failed = True
                category = error_name(exc)
                report(f"{city} sample failed ({category})")
                report(f"{city} stage={client.stage} page={client.page}")
                if category in STOP_ERRORS:
                    break
        report(f"Sample requests {client.requests}, retries {client.retries}")
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("collect", "publish", "adopt", "smoke", "probe", "sample"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    key = os.environ.pop("TAGO_SERVICE_KEY", "").strip()
    if args.mode in ("probe", "sample"):
        return probe_all(key, include_stops=args.mode == "sample")
    previous = read_manifest(ROOT / "latest.json")
    if args.mode in ("collect", "smoke"):
        scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
        if scheduled and not previous:
            raise ValueError("initial release requires manual action")
        refresh = os.getenv("REFRESH_CITY", "pending") if args.mode == "collect" else "pending"
        failed = prepare(args.folder, key, previous if args.mode == "collect" else {},
                         int(time.time()), scheduled=scheduled,
                         refresh_city=None if refresh == "pending" else refresh)
        # Preserve valid cities on a partial run. Signal failure after pointer commit.
        if failed:
            (args.folder / "incomplete").write_text("\n".join(failed) + "\n", encoding="utf-8")
        return 0
    if args.mode == "adopt":
        args.folder.mkdir(parents=True)
    return int(publish(args.mode, previous, args.folder))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit("Catalog operation failed (" + error_name(exc) + ")") from None
