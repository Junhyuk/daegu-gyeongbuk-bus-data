import unittest
from unittest.mock import Mock, patch

import tago


def response(items, count=None, page=1):
    return dict(pageNo=page, numOfRows=300, totalCount=len(items) if count is None else count,
                items=dict(item=items))


class TransportTests(unittest.TestCase):
    def test_yeongcheon_deferred_network_then_tago99_recovers_only_missing_page(self):
        delays, events, attempts = [], [], []
        client = tago.Client("test", clock=lambda: 0, sleep=delays.append)

        def send(endpoint, params):
            if endpoint == tago.ROUTES:
                body = response([dict(routeid=f"YCB{i}", routeno=str(i)) for i in range(1, 174)])
            else:
                rid = params["routeId"]
                attempts.append(rid)
                if rid == "YCB153":
                    n = attempts.count(rid)
                    if n <= 5:
                        raise ConnectionResetError("private URL")
                    if n <= 8:
                        return 200, None, dict(header={"resultCode": "99"})
                body = response([dict(nodeid="YCB1", nodeord=1, nodenm="역")])
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        client.send = send
        result = tago.collect("yeongcheon", client, report=events.append)
        self.assertEqual((len(result.routes), client.completed_routes), (173, 173))
        self.assertEqual((client.requests, client.retries), (182, 8))
        self.assertEqual(attempts[-5:], ["YCB173"] + ["YCB153"] * 4)
        self.assertEqual(delays[-3:], [15, 60, 150])
        self.assertIn("yeongcheon deferred=1 recovered=1 unresolved=0", events)
        self.assertNotIn("private", " ".join(events))

    def test_recovery_rounds_stop_at_city_limit_or_quota(self):
        roster = response([dict(routeid="GMB1", routeno="1")])
        for limit, final, reason in [(6, TimeoutError(), "TimeoutRequest"),
                                     (64, (429, "10", None), "RateLimit")]:
            client = tago.Client("test", max_retries=limit, sleep=lambda _: None)
            client.send = Mock(side_effect=[
                (200, None, dict(header={"resultCode": "00"}, body=roster)),
                *[OSError("private")] * 5, TimeoutError(), final])
            with self.subTest(reason=reason), self.assertRaisesRegex(tago.ProviderError, "^" + reason + "$"):
                tago.collect("gumi", client)
            self.assertEqual((client.requests, client.retries), (8, 6))

    def test_gimcheon_recovers_312_after_reading_the_remaining_227_routes(self):
        client = tago.Client("test", sleep=lambda _: None)
        roster = [dict(routeid=f"GCB{i}", routeno=str(i)) for i in range(1, 540)]
        visits, logs = [], []

        def send(endpoint, params):
            if endpoint == tago.ROUTES:
                page = params["pageNo"]
                body = response(roster[300 * (page - 1):300 * page], 539, page)
            else:
                rid = params["routeId"]
                visits.append(rid)
                if rid == "GCB312" and "GCB539" not in visits:
                    raise TimeoutError("private request URL")
                body = response([dict(nodeid="GCB10", nodenm="김천역", nodeord=1, routeid=rid)])
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        client.send = send
        data = tago.collect("gimcheon", client, report=logs.append)
        self.assertEqual(len(data.occurrences), 539)
        self.assertEqual(len(data.occurrences["GCB312"]), 1)
        self.assertEqual(visits[311:317], ["GCB312"] * 5 + ["GCB313"])
        self.assertEqual(visits[-2:], ["GCB539", "GCB312"])
        self.assertEqual((client.requests, client.retries, client.completed_routes), (546, 5, 539))
        self.assertIn("gimcheon deferred=1 recovered=1 unresolved=0", logs)
        self.assertNotIn("private", " ".join(logs))

    def test_transient_stop_outage_preserves_previous_page_and_original_error(self):
        def ok(body):
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        roster = ok(response([dict(routeid="GMB1", routeno="1"), dict(routeid="GMB2", routeno="2")]))
        rows = [dict(nodeid="GMB1", nodenm="역", nodeord=n) for n in range(1, 302)]
        for failure, reason in [(OSError("private"), "Network"), ((503, None, None), "HTTPUnavailable")]:
            with self.subTest(reason=reason):
                client = tago.Client("test", sleep=lambda _: None)
                client.send = Mock(side_effect=[roster, ok(response(rows[:300], 301)),
                    *[failure] * 5, ok(response(rows[:1])), *[failure] * 4])
                with self.assertRaisesRegex(tago.ProviderError, "^" + reason + "$"):
                    tago.collect("gumi", client)
                self.assertEqual((client.completed_routes, client.route_index, client.page), (1, 1, 2))
                self.assertEqual((client.requests, client.retries), (12, 8))

    def test_exhausted_network_budget_cannot_be_relabelled_or_spent_again(self):
        client = tago.Client("test", max_retries=4, sleep=lambda _: None)
        roster = response([dict(routeid="GMB1", routeno="1"), dict(routeid="GMB2", routeno="2")])
        client.send = Mock(side_effect=[(200, None, dict(header={"resultCode": "00"}, body=roster)),
                                        *[OSError("private")] * 5])
        with self.assertRaisesRegex(tago.ProviderError, "^Network$"):
            tago.collect("gumi", client)
        self.assertEqual((client.requests, client.retries), (6, 4))

    def test_quota_and_invalid_stops_are_never_deferred(self):
        roster = response([dict(routeid="GMB1", routeno="1"), dict(routeid="GMB2", routeno="2")])
        for error, reason in [((429, "120", None), "RateLimit"),
                              ((403, None, None), "HTTPRejected"),
                              ((200, None, dict(header={"resultCode": "00"}, body=response([{}]))),
                               "InvalidStop")]:
            client = tago.Client("test", sleep=lambda _: None)
            client.send = Mock(side_effect=[
                (200, None, dict(header={"resultCode": "00"}, body=roster)), error])
            with self.subTest(reason=reason), self.assertRaisesRegex(tago.ProviderError, "^" + reason + "$"):
                tago.collect("gumi", client)
            self.assertEqual(client.requests, 2)

    @patch("tago.HTTPSConnection")
    def test_stop_timeouts_disclose_stage_only(self, connection):
        for phase in ("Request", "Headers", "Body"):
            connection.reset_mock(return_value=True)
            conn = connection.return_value
            resp = conn.getresponse.return_value.__enter__.return_value
            resp.status = 200
            method = {"Request": conn.request, "Headers": conn.getresponse, "Body": resp.read}[phase]
            method.side_effect = TimeoutError("private")
            client = tago.Client("test", max_retries=0)
            with self.subTest(phase=phase), self.assertRaisesRegex(tago.ProviderError, "^Timeout" + phase + "$"):
                client(tago.STOPS, routeId="GCB1", pageNo=1)

    def test_deferred_stop_page_preserves_earlier_pages_and_other_routes(self):
        client = tago.Client("test", sleep=Mock())
        roster = [dict(routeid=f"GMB{i}", routeno=str(i)) for i in (1, 2)]
        rows = [dict(nodeid="GMB1", nodenm="역", nodeord=n) for n in range(1, 302)]

        def ok(body):
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        client.send = Mock(side_effect=[
            ok(response(roster)), ok(response(rows[:300], 301)),
            *[(200, None, dict(header={"resultCode": "99"}))] * 6,
            ok(response(rows[:1])), ok(response(rows[300:], 301, 2)),
        ])
        result = tago.collect("gumi", client)
        self.assertEqual([s.sequence for s in result.occurrences["GMB1"]], list(range(1, 302)))
        self.assertEqual(len(result.occurrences["GMB2"]), 1)
        self.assertEqual([(p["routeId"], p["pageNo"]) for _, p in
                          (c.args for c in client.send.call_args_list[1:])],
                         [("GMB1", 1)] + [("GMB1", 2)] * 6 + [("GMB2", 1), ("GMB1", 2)])
        self.assertEqual((client.requests, client.retries), (10, 6))

    def test_deferred_retry_cannot_exceed_city_or_shared_budget(self):
        for retries, cap, expected in [(5, 3500, "TAGO99"), (64, 7, "BudgetExceeded")]:
            client = tago.Client("test", sleep=Mock(), max_retries=retries)
            roster = response([dict(routeid="GMB1", routeno="1")])
            client.send = Mock(side_effect=[
                (200, None, dict(header={"resultCode": "00"}, body=roster)),
                *[(200, None, dict(header={"resultCode": "99"}))] * 6,
            ])
            with patch.object(tago, "MAX_REQUESTS", cap), self.assertRaisesRegex(tago.ProviderError, expected):
                tago.collect("gumi", client)
            self.assertEqual((client.requests, client.retries), (7, 5))

    def test_recovery_rejects_changed_total_and_checks_later_pages(self):
        rows = [dict(nodeid="GMB1", nodenm="역", nodeord=n) for n in range(1, 602)]
        buffer = tago.PageBuffer()
        fetch = Mock(side_effect=[response(rows[:300], 601), tago.ProviderError("TAGO99")])
        with self.assertRaisesRegex(tago.ProviderError, "TAGO99"):
            tago.pages(fetch, tago.STOPS, buffer=buffer)
        with self.assertRaisesRegex(tago.ProviderError, "InvalidPage"):
            tago.pages(Mock(return_value=response(rows[300:600], 600, 2)), tago.STOPS,
                       buffer=buffer, deferred=True)
        fetch = Mock(side_effect=[response(rows[300:600], 601, 2), response(rows[600:], 601, 3)])
        self.assertEqual(tago.pages(fetch, tago.STOPS, buffer=buffer, deferred=True), rows)
        self.assertEqual([call.kwargs["pageNo"] for call in fetch.call_args_list], [2, 3])
        self.assertNotIn("deferred", fetch.call_args.kwargs)

    def test_progress_and_multiple_deferred_routes_do_not_hide_permanent_failure(self):
        client = tago.Client("test", sleep=Mock())
        report = Mock()
        attempted = []

        def send(endpoint, params):
            if endpoint == tago.ROUTES:
                body = response([dict(routeid=f"GMB{i}", routeno=str(i)) for i in range(1, 52)])
            else:
                index = client.route_index
                attempted.append(index)
                if index == 1 or (index == 2 and attempted.count(2) <= 6):
                    return 200, None, dict(header={"resultCode": "99"})
                body = response([dict(nodeid="GMB1", nodenm="역", nodeord=1)])
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        client.send = send
        with self.assertRaisesRegex(tago.ProviderError, "TAGO99"):
            tago.collect("gumi", client, report=report)
        self.assertEqual(attempted, [1] * 6 + [2] * 6 + list(range(3, 52)) + [1, 2, 1, 1, 1])
        self.assertEqual((client.completed_routes, client.route_count, client.route_index), (50, 51, 1))
        report.assert_any_call("gumi progress=50/51 collected=48 deferred=2")
        report.assert_any_call("gumi unresolved route_index=1 page=1 (TAGO99)")
        report.assert_any_call("gumi deferred=2 recovered=1 unresolved=1")

    def test_sample_validates_route_and_stops_in_two_requests(self):
        client = tago.Client("test", sleep=Mock(), max_retries=2)
        roster = dict(response([dict(routeid="GMB1", routeno="1")]), numOfRows=1)
        stop = dict(routeid="GMB1", nodeid="GMB10", nodenm="구미역", nodeord=1)
        for rows in ([stop], [], [dict(stop, routeid="GMB2")]):
            client.send = Mock(side_effect=[
                (200, None, dict(header={"resultCode": "00"}, body=body))
                for body in (roster, response(rows))])
            if rows == [stop]:
                self.assertEqual(tago.sample("gumi", client), 1)
            else:
                with self.assertRaises(tago.ProviderError):
                    tago.sample("gumi", client)
            self.assertEqual(client.send.call_count, 2)
            self.assertEqual(client.send.call_args.args[1]["routeId"], "GMB1")

    def test_retry_isolation_and_global_request_cap(self):
        fail = (200, None, dict(header={"resultCode": "99"}))
        ok = (200, None, dict(header={"resultCode": "00"}, body={"ok": True}))
        client = tago.Client("test", sleep=Mock(), max_retries=1)
        client.send = Mock(side_effect=[fail, ok, fail, fail, ok, fail])
        client.city_code = "22"
        self.assertTrue(client(tago.ROUTES)["ok"])
        with self.assertRaisesRegex(tago.ProviderError, "TAGO99"):
            client(tago.STOPS)
        client.city_code = "37050"
        self.assertTrue(client(tago.ROUTES)["ok"])
        client.city_code = "37100"
        with patch.object(tago, "MAX_REQUESTS", 6), self.assertRaisesRegex(tago.ProviderError, "BudgetExceeded"):
            client(tago.STOPS)
        self.assertEqual((client.requests, client.retries), (6, 2))
        self.assertEqual(client.retries_by_city, {"22": 1, "37050": 1})

    def test_retry_only_the_failed_stop_page(self):
        def ok(body):
            return 200, None, dict(header={"resultCode": "00"}, body=body)

        client = tago.Client("test", sleep=Mock())
        rows = [dict(nodeid="GMB1", nodenm="구미역", nodeord=n) for n in range(1, 302)]
        client.send = Mock(side_effect=[
            ok(response([dict(routeid="GMB1", routeno="1")])),
            ok(response(rows[:300], 301)),
            *[(200, None, dict(header={"resultCode": "99"}))] * 5,
            ok(response(rows[300:], 301, 2)),
        ])
        result = tago.collect("gumi", client)
        self.assertEqual(len(result.occurrences["GMB1"]), 301)
        self.assertEqual([call.args[1]["pageNo"] for call in client.send.call_args_list], [1, 1] + [2] * 6)
        self.assertEqual((client.requests, client.retries), (8, 5))

    def test_multi_page_and_incomplete(self):
        pages = [response([{}] * 300, 301), response([{}], 301, 2)]
        fetch = Mock(side_effect=pages)
        self.assertEqual(len(tago.pages(fetch, tago.ROUTES)), 301)
        for end in [response([{}], 302, 2), response([], 301, 2), response([{}], 301, 3)]:
            with self.assertRaises(tago.ProviderError):
                tago.pages(Mock(side_effect=[pages[0], end]), tago.ROUTES)

    def test_empty_count_required(self):
        self.assertEqual(tago.pages(lambda *a, **k: response([]), tago.STOPS), [])
        for page in [response([], 1), {}, {"items": ""}]:
            with self.assertRaises(tago.ProviderError):
                tago.pages(lambda *a, **k: page, tago.STOPS)
        with self.assertRaises(tago.ProviderError):
            tago.pages(lambda *a, **k: response([]), tago.ROUTES)

    def test_repeated_stop_and_sequence(self):
        first = dict(routeid="GMB급행1-110", nodeord=3, nodeid="GMB1", nodenm="역")
        second = dict(first, nodeord=1)
        self.assertEqual([x.sequence for x in tago.stops(first["routeid"], [first, second])], [1, 3])
        for bad in [first, dict(second, routeid="wrong"), dict(second, nodenm=" ")]:
            with self.assertRaises(tago.ProviderError):
                tago.stops(first["routeid"], [first, bad])

    def test_sort_and_coordinate_limits(self):
        self.assertEqual(tago.coordinates(dict(gpslati=128.59, gpslong=35.83)), (35.83, 128.59))
        self.assertEqual(tago.coordinates(dict(gpslati=0, gpslong=0)), (None, None))
        self.assertEqual(tago.coordinates(dict(gpslati=36.1, gpslong="NaN")), (None, None))
        row = dict(routeid="GMB급행1-110", routeno="급행1", startvehicletime="0630", endvehicletime="0630")
        self.assertEqual(tago.route(row).first_time, "06:30")
        self.assertIsNone(tago.route(row).last_time)
        self.assertIsNone(tago.route(dict(row, startvehicletime="2799")).first_time)

    def test_reject_wrong_city_before_crawl(self):
        fetch = Mock()
        with self.assertRaises(tago.ProviderError):
            tago.collect("pohang", fetch)
        with self.assertRaises(tago.ProviderError):
            tago.assemble("daegu", [dict(routeid="GMB1", routeno="1")], fetch)
        fetch.assert_not_called()

    def test_retry_budget_and_nonretryable_errors(self):
        client = tago.Client("unit-test", clock=lambda: 0, sleep=Mock())
        client.send = Mock(side_effect=[
            (200, None, dict(header={"resultCode": "99"})),
            (200, None, dict(header={"resultCode": "00"}, body={"ok": True})),
        ])
        self.assertEqual(client(tago.ROUTES), {"ok": True})
        self.assertEqual((client.requests, client.retries), (2, 1))
        with patch.object(tago, "MAX_REQUESTS", 2), self.assertRaisesRegex(tago.ProviderError, "Budget"):
            client(tago.ROUTES)
        for result in [(403, None, None), (429, "600", None),
                       (200, None, dict(header={"resultCode": "22"}))]:
            client.send = Mock(return_value=result)
            with self.assertRaises(tago.ProviderError):
                client(tago.ROUTES)
            self.assertEqual(client.send.call_count, 1)

    def test_probe_one_row_per_city_and_zero_retries(self):
        client = tago.Client("unit-test", sleep=Mock(), max_retries=0)
        for city, (code, prefix, _) in tago.CITIES.items():
            body = response([dict(routeid=prefix + "1", routeno="1")], count=15)
            body["numOfRows"] = 1
            client.send = Mock(return_value=(200, None, dict(header={"resultCode": "00"}, body=body)))
            tago.probe(city, client)
            self.assertEqual(client.city_code, code)
            client.send.assert_called_once_with(tago.ROUTES, {"pageNo": 1, "numOfRows": 1})
        self.assertEqual(client.requests, 9)
        client.send = Mock(return_value=(503, None, None))
        with self.assertRaisesRegex(tago.ProviderError, "HTTPUnavailable"):
            tago.probe("pohang", client)
        self.assertEqual(client.send.call_count, 1)
