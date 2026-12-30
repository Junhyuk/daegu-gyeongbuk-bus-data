"""Serial TAGO collection. Never expose request URLs, credentials or response bodies."""

import json
import re
import socket
import ssl
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from catalog import CITIES, Occurrence, Route, valid_point, with_stops

ROUTES = "getRouteNoList"
STOPS = "getRouteAcctoThrghSttnList"
MAX_REQUESTS = 3500
PAGE_SIZE = 300
MAX_PAGES = 20
MAX_RETRIES_PER_CITY = 64
TRANSIENT_WAITS = (2, 8, 25, 60)
TAGO99_WAITS = (1, 2, 5, 15, 60)
RECOVERY_WAITS = (0, 15, 60, 150)
DEFER_STOP = {"TAGO99", "HTTPUnavailable", "Network", "DNS",
              "TimeoutRequest", "TimeoutHeaders", "TimeoutBody"}


class ProviderError(Exception):
    """Only fixed, non-sensitive error codes are allowed."""


def retry_after(value, now):
    value = (value or "").strip()
    if re.fullmatch("[0-9]+", value):
        return max(10, float(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(10, date.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return 60


class Client:
    def __init__(self, key, *, clock=time.monotonic, sleep=time.sleep, max_retries=MAX_RETRIES_PER_CITY):
        if not key:
            raise ProviderError("MissingKey")
        self.key = key
        self.city_code = None
        self.max_retries = max_retries
        self.clock, self.sleep = clock, sleep
        self.ready = 0
        self.requests = self.retries = 0
        self.retries_by_city = {}
        self.stage = "initial"
        self.page = 0
        self.route_index = 0
        self.route_count = None
        self.completed_routes = 0
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def send(self, endpoint, params):
        if self.connection is None:
            self.connection = HTTPSConnection("apis.data.go.kr", timeout=20)
        query = urlencode(dict(params, cityCode=self.city_code, _type="json", serviceKey=self.key))
        path = "/1613000/BusRouteInfoInqireService/" + endpoint + "?" + query
        self.connection.request("GET", path, headers={"Accept": "application/json"})
        self.timeout_stage = "TimeoutHeaders"
        with self.connection.getresponse() as response:
            if response.status != 200:
                return response.status, response.getheader("Retry-After"), None
            self.timeout_stage = "TimeoutBody"
            payload = response.read(8_000_001)
        if len(payload) > 8_000_000:
            raise ProviderError("Oversize")
        if self.key.encode() in payload:
            raise ProviderError("UnexpectedResponse")
        try:
            obj = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError):
            raise ProviderError("NonJSON") from None
        if not isinstance(obj, dict) or "OpenAPI_ServiceResponse" in obj:
            raise ProviderError("PortalRejected")
        return 200, None, obj.get("response")

    def retries_left(self):
        return self.max_retries - self.retries_by_city.get(self.city_code, 0)

    def _charge_retry(self, reason):
        if self.requests >= MAX_REQUESTS:
            raise ProviderError("BudgetExceeded")
        if self.retries_left() <= 0:
            raise ProviderError(reason)
        self.retries_by_city[self.city_code] = self.retries_by_city.get(self.city_code, 0) + 1
        self.retries += 1

    def __call__(self, endpoint, *, deferred=None, **params):
        self.stage = "roster" if endpoint == ROUTES else "stops"
        self.page = params.get("pageNo", 1)
        if deferred:
            self._charge_retry(deferred if deferred in DEFER_STOP else "TAGO99")
        attempt = 0
        while True:
            if self.requests >= MAX_REQUESTS:
                raise ProviderError("BudgetExceeded")
            self.sleep(max(0, self.ready - self.clock()))
            self.ready = self.clock() + 0.5
            self.requests += 1
            self.timeout_stage = "TimeoutRequest"
            try:
                status, retry, response = self.send(endpoint, params)
            except ssl.SSLError:
                raise ProviderError("TLS") from None
            except TimeoutError:
                reason, waits = self.timeout_stage, TRANSIENT_WAITS
            except socket.gaierror:
                reason, waits = "DNS", TRANSIENT_WAITS
            except (OSError, HTTPException):
                reason, waits = "Network", TRANSIENT_WAITS
            else:
                if status == 429:
                    delay = retry_after(retry, time.time())
                    if delay > 60:
                        raise ProviderError("RateLimit")
                    reason, waits = "RateLimit", (delay, delay)
                elif status in (408, 500, 502, 503, 504):
                    reason, waits = "HTTPUnavailable", TRANSIENT_WAITS
                elif status != 200:
                    raise ProviderError("HTTPRejected")
                else:
                    if not isinstance(response, dict) or not isinstance(response.get("header"), dict):
                        raise ProviderError("InvalidHeader")
                    code = response["header"].get("resultCode")
                    if code in ("00", "0000"):
                        body = response.get("body")
                        if not isinstance(body, dict):
                            raise ProviderError("InvalidBody")
                        return body
                    if code in ("99", 99):
                        reason, waits = "TAGO99", TAGO99_WAITS
                    elif code == "04":
                        reason, waits = "TAGO04", (1, 2)
                    elif code in ("22", 22):
                        raise ProviderError("DailyLimit")
                    elif code in ("23", 23):
                        raise ProviderError("RateLimit")
                    else:
                        raise ProviderError("TAGORejected")
            self.close()
            if deferred or attempt >= len(waits):
                raise ProviderError(reason)
            self._charge_retry(reason)
            self.ready = self.clock() + waits[attempt]
            attempt += 1


def field(row, name):
    value = row.get(name)
    return (str(value).strip() or None) if type(value) in (str, int, float) else None


def integer(row, name):
    value = field(row, name)
    if value and re.fullmatch("[0-9]+", value):
        return int(value)
    raise ProviderError("InvalidInteger")


def items(body):
    values = body.get("items")
    if isinstance(values, dict):
        values = values.get("item")
    if isinstance(values, dict):
        return [values]
    if isinstance(values, list) and all(isinstance(row, dict) for row in values):
        return values
    if values in (None, "") and integer(body, "totalCount") == 0:
        return []
    raise ProviderError("InvalidItems")


class PageBuffer:
    """Only fully validated pages may survive a deferred stop request."""

    def __init__(self):
        self.rows = []
        self.total = None


def pages(fetch, endpoint, *, buffer=None, deferred=None, **params):
    buffer = buffer if buffer is not None else PageBuffer()
    result = buffer.rows
    first = len(result) // PAGE_SIZE + 1
    for n in range(first, MAX_PAGES + 1):
        if deferred and n == first:
            body = fetch(endpoint, pageNo=n, numOfRows=PAGE_SIZE, deferred=deferred, **params)
        else:
            body = fetch(endpoint, pageNo=n, numOfRows=PAGE_SIZE, **params)
        count = integer(body, "totalCount")
        if (integer(body, "pageNo") != n or integer(body, "numOfRows") != PAGE_SIZE
                or not 0 <= count <= PAGE_SIZE * MAX_PAGES or buffer.total not in (None, count)
                or (endpoint == ROUTES and count == 0)):
            raise ProviderError("InvalidPage")
        chunk = items(body)
        if len(chunk) != min(PAGE_SIZE, count - len(result)):
            raise ProviderError("IncompletePage")
        buffer.total = count
        result.extend(chunk)
        if len(result) == count:
            return result
    raise ProviderError("PageLimit")


def route_time(row, prefix):
    # TimeFormatter.normalizedVehicleTime interprets short vehicle values as minutes.
    value = field(row, prefix + "time")
    if not value:
        value = field(row, prefix + "vehicletime")
        if value and re.fullmatch("[0-9]+", value):
            if len(value) < 4:
                minutes = int(value)
                return "%02d:%02d" % divmod(minutes, 60) if minutes else None
            value = value[:4]
    if not value:
        return None
    match = re.fullmatch(r"([01][0-9]|2[0-3]):?([0-5][0-9])", value)
    return ":".join(match.groups()) if match else None


def route(row):
    rid = field(row, "routeid")
    number = field(row, "routeno")
    if not rid or not number:
        raise ProviderError("InvalidRoute")
    first, last = route_time(row, "start"), route_time(row, "end")
    interval = integer(row, "intervaltime") if field(row, "intervaltime") else None
    return Route(rid, number, field(row, "routenm"), field(row, "startnodenm"),
                 field(row, "endnodenm"), first, last if last != first else None,
                 interval or None, field(row, "routetp"))


def coordinates(row):
    try:
        lat = float(field(row, "gpslati") or field(row, "gpslatitude") or "")
        lon = float(field(row, "gpslong") or field(row, "gpslongitude") or "")
    except ValueError:
        return None, None
    for y, x in ((lat, lon), (lon, lat)):
        if valid_point(y, x):
            return y, x
    return None, None


def stops(rid, rows):
    result = []
    for row in rows:
        if "routeid" in row and field(row, "routeid") != rid:
            raise ProviderError("WrongRoute")
        sid, name = field(row, "nodeid"), field(row, "nodenm")
        if not sid or not name:
            raise ProviderError("InvalidStop")
        result.append(Occurrence(rid, integer(row, "nodeord"), sid, name, *coordinates(row)))
    if len(result) != len({s.sequence for s in result}):
        raise ProviderError("DuplicateSequence")
    return sorted(result, key=lambda stop: stop.sequence)


def checked_roster(city, rows):
    roster = [route(row) for row in rows]
    if len({r.id for r in roster}) != len(roster):
        raise ProviderError("DuplicateRoute")
    if any(not r.id.startswith(CITIES[city][1]) for r in roster):
        raise ProviderError("WrongCity")
    return roster


def assemble(city, rows, fetch_stops):
    roster = checked_roster(city, rows)
    occurrences = {r.id: stops(r.id, fetch_stops(r.id)) for r in roster}
    return with_stops(city, roster, occurrences)


def collect(city, client, *, report=None):
    if city == "pohang":
        raise ProviderError("UsePohangRelease")
    client.city_code = CITIES[city][0]
    client.route_index = 0
    client.route_count = None
    client.completed_routes = 0
    roster = checked_roster(city, pages(client, ROUTES))
    client.route_count = len(roster)
    occurrences, pending = {}, []

    def read_route(index, buffer, *, deferred=None):
        client.route_index = index
        rid = roster[index - 1].id
        rows = pages(client, STOPS, buffer=buffer, deferred=deferred, routeId=rid)
        occurrences[rid] = stops(rid, rows)
        client.completed_routes += 1

    for index in range(1, len(roster) + 1):
        buffer = PageBuffer()
        try:
            read_route(index, buffer)
        except ProviderError as exc:
            reason = str(exc)
            if reason not in DEFER_STOP or client.retries_left() <= len(pending):
                raise
            pending.append((index, buffer, reason))
            if report:
                report(f"{city} deferred route_index={index} page={client.page} ({reason})")
        if report and (index % 50 == 0 or index == len(roster)):
            report(f"{city} progress={index}/{len(roster)} collected={len(occurrences)} deferred={len(pending)}")

    # Round-robin so a persistent outage on one route cannot monopolize retries.
    deferred_count = len(pending)
    for delay in RECOVERY_WAITS:
        if not pending or client.retries_left() <= 0:
            break
        if delay:
            client.close()
            client.ready = max(client.ready, client.clock() + delay)
        batch, pending = pending, []
        for index, buffer, reason in batch:
            try:
                read_route(index, buffer, deferred=reason)
            except ProviderError as exc:
                if str(exc) not in DEFER_STOP:
                    raise
                pending.append((index, buffer, str(exc)))
    if report and deferred_count:
        for index, buffer, reason in pending:
            page = len(buffer.rows) // PAGE_SIZE + 1
            report(f"{city} unresolved route_index={index} page={page} ({reason})")
        report(f"{city} deferred={deferred_count} recovered={deferred_count - len(pending)} "
               f"unresolved={len(pending)}")
    if pending:
        client.route_index, buffer, reason = pending[0]
        client.page = len(buffer.rows) // PAGE_SIZE + 1
        raise ProviderError(reason)
    return with_stops(city, roster, occurrences)


def probe(city, client):
    """One roster sample. Never follows pagination or fetches stops."""
    client.city_code, prefix, _ = CITIES[city]
    body = client(ROUTES, pageNo=1, numOfRows=1)
    rows = items(body)
    if (integer(body, "pageNo") != 1 or integer(body, "numOfRows") != 1
            or integer(body, "totalCount") < 1 or len(rows) != 1
            or not route(rows[0]).id.startswith(prefix)):
        raise ProviderError("InvalidSample")
    return route(rows[0]).id


def sample(city, client):
    """Check one route and its first stop page, without building a candidate."""
    client.route_index = 0
    rid = probe(city, client)
    client.route_index = 1
    body = client(STOPS, pageNo=1, numOfRows=PAGE_SIZE, routeId=rid)
    count = integer(body, "totalCount")
    rows = items(body)
    if (integer(body, "pageNo") != 1 or integer(body, "numOfRows") != PAGE_SIZE
            or not 0 < count <= PAGE_SIZE * MAX_PAGES or len(rows) != min(count, PAGE_SIZE)):
        raise ProviderError("InvalidStopSample")
    return len(stops(rid, rows))
