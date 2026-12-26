import unittest
from unittest.mock import Mock, patch

import tago


def response(items, count=None, page=1):
    return dict(pageNo=page, numOfRows=300, totalCount=len(items) if count is None else count,
                items=dict(item=items))


class TransportTests(unittest.TestCase):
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
