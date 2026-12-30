"""Exercise the publication boundary without contacting GitHub or a provider."""
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from catalog import CITIES, manifest, tag, write_snapshot
import delivery
from test_catalog import fixture


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        silence = patch.object(delivery, "report")
        silence.start()
        self.addCleanup(silence.stop)
        self.root = Path(temp.name)
        self.epoch = int(time.time()) - 60
        self.candidate = self.root / "candidate"
        self.baseline = self.root / "baseline"
        self.entries = self.snapshots(self.baseline, self.epoch - 120)

    def snapshots(self, folder, epoch, cities=CITIES, changed=None):
        folder.mkdir()
        entries = {}
        for city in cities:
            data = fixture(city, "변경" if city == changed else "역")
            full = delivery.with_stops(city, data.routes, data.occurrences)
            entries[city] = write_snapshot(folder, city, full, epoch)
        (folder / "latest.json").write_bytes(manifest(entries))
        return entries

    def download(self, folder, version, filename):
        return Path(shutil.copy(self.baseline / filename, folder / filename))

    def test_schedule_slot(self):
        tuesday = int(datetime(2026, 12, 29, 6, tzinfo=timezone.utc).timestamp())
        self.assertEqual(delivery.slot(tuesday - 1), tuesday - 7 * 86400)
        self.assertEqual(delivery.slot(tuesday), tuesday)
        self.assertEqual(delivery.slot(tuesday + 3 * 86400), tuesday)
        self.assertEqual(delivery.slot(tuesday + 7 * 86400 - 1), tuesday)
        self.assertEqual(delivery.slot(tuesday + 7 * 86400), tuesday + 7 * 86400)

    def test_weekly_report_keeps_changes_across_partial_runs(self):
        start = int(datetime(2026, 12, 29, 6, tzinfo=timezone.utc).timestamp())
        entries = {c: dict(e, verified_at=start, changed_at=start-604800, tag=tag(start-604800))
                   for c, e in self.entries.items()}
        entries["gimcheon"]["verified_at"] = start - 1
        entries["gumi"].update(verified_at=start+500, changed_at=start+500, tag=tag(start+500))
        history = {"gumi": delivery.changes(fixture("gumi"), fixture("gumi", "역앞"), tag(start-604800))}
        (self.root / "history").mkdir()
        (self.root / "history" / (tag(start+500) + ".json")).write_text(json.dumps(history))
        entries["daegu"]["verified_at"] = start + 86400
        text = delivery.city_report(entries, start+86400, self.root)
        self.assertIn("2026-12-29", text)
        self.assertIn("| 김천 | 미확인", text)
        self.assertIn("| 대구 | 변경 없음", text)
        self.assertIn("| 구미 | 변경 | 0/0/0 | 0/0/1 | 0/0/1 |", text)
        self.assertIn("history/" + tag(start+500) + ".json", text)
        self.assertEqual(text.count("변경 없음"), 7)
        self.assertNotIn("| 구미 | 변경 |", delivery.city_report(entries, start+604800, self.root))
        self.assertIn("| 구미 | 변경 이력 미확인 |", delivery.city_report(entries, start+86400, self.candidate))

    def test_commit_includes_report_and_its_history(self):
        version = tag(self.epoch - 120)
        history = {c: delivery.changes(None, fixture(c), None) for c in CITIES}
        with patch.object(delivery, "ROOT", self.root), patch.object(delivery, "run"):
            delivery.commit_pointer(self.entries, history, version)
        summary = (self.root / "city-changes.md").read_text()
        self.assertEqual(summary.count("최초 등록"), 9)
        self.assertIn(f"history/{version}.json", summary)
        self.assertTrue(any(call.args[0] == summary for call in delivery.report.call_args_list))

    def test_skip_already_verified_and_reuse_pohang(self):
        with patch.object(delivery, "collect") as collect, patch.object(delivery, "import_pohang") as legacy:
            legacy.return_value = fixture("pohang")
            now = self.epoch
            previous = {c: {"verified_at": now} for c in CITIES if c != "pohang"}
            self.assertEqual(delivery.prepare(self.candidate, "unit-test", previous, now), [])
            legacy.assert_called_once()
            collect.assert_not_called()
        self.assertTrue((self.candidate / "pohang.sqlite").exists())

    def test_refresh_only_selected_city_even_if_already_verified(self):
        previous = dict(self.entries)
        previous["andong"] = dict(previous["andong"], verified_at=delivery.slot(self.epoch) - 1)
        data = fixture("gumi", "수정")
        with (patch.object(delivery, "collect", return_value=delivery.with_stops(
                "gumi", data.routes, data.occurrences)),
              patch.object(delivery, "import_pohang", side_effect=AssertionError("not requested")),
              patch.object(delivery, "download", side_effect=self.download)):
            self.assertEqual(delivery.prepare(self.candidate, "test-key", previous, self.epoch,
                                              refresh_city="gumi"), [])
            updated, history, failed = delivery.validate_candidate(self.candidate, previous)
        self.assertEqual(failed, [])
        self.assertEqual(set(history), {"gumi"})
        self.assertEqual([c for c in updated if updated[c] != previous[c]], ["gumi"])
        self.assertEqual([p.name for p in self.candidate.glob("*.sqlite")], ["gumi.sqlite"])

    def test_restricted_refresh_rejects_unknown_city_schedule_or_missing_baseline(self):
        for city, scheduled, previous in [("other", False, self.entries), ("gumi", True, self.entries),
                                          ("gumi", False, {})]:
            with self.subTest(city=city, scheduled=scheduled), self.assertRaises(ValueError):
                delivery.prepare(self.candidate, "test-key", previous, self.epoch,
                                 scheduled=scheduled, refresh_city=city)
            self.assertFalse(self.candidate.exists())

    def test_upstream_stale_is_not_fresh(self):
        entry = dict(verified_at=delivery.slot(self.epoch) - 1)
        with patch.object(delivery, "get_public") as download, patch.object(
                delivery, "read_manifest", return_value={"pohang": entry}):
            with self.assertRaisesRegex(delivery.ProviderError, "UpstreamPending"):
                delivery.import_pohang(self.epoch)
            download.assert_called_once()

    def test_first_release_all_or_nothing(self):
        self.snapshots(self.candidate, self.epoch)
        (self.candidate / "gumi.sqlite").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            delivery.validate_candidate(self.candidate, {})

    def test_unchanged_preserves_tag_partial_failure_keeps_baseline(self):
        current = self.snapshots(self.candidate, self.epoch, changed="gumi")
        (self.candidate / "yeongju.sqlite").write_bytes(b"corrupt")
        with patch.object(delivery, "download", side_effect=self.download):
            result, history, failed = delivery.validate_candidate(self.candidate, self.entries)
        self.assertEqual(failed, ["yeongju"])
        self.assertEqual(result["yeongju"], self.entries["yeongju"])
        self.assertEqual(result["daegu"], dict(self.entries["daegu"], verified_at=self.epoch))
        self.assertEqual(result["gumi"], current["gumi"])
        self.assertEqual(list(history), ["gumi"])
        self.assertTrue(history["gumi"]["stops"]["modified"])
        self.assertTrue(history["gumi"]["occurrences"]["modified"])

    def test_broken_previous_asset_cannot_be_renewed(self):
        self.snapshots(self.candidate, self.epoch, ["andong"])
        (self.baseline / "andong.sqlite").unlink()
        with patch.object(delivery, "download", side_effect=self.download):
            result, history, failed = delivery.validate_candidate(self.candidate, self.entries)
        self.assertEqual((result, history, failed), (self.entries, {}, ["andong"]))

    def test_adopt_validates_every_asset_and_avoids_live_requests(self):
        version = tag(self.epoch - 120)
        self.candidate.mkdir()
        with patch.object(delivery, "download", side_effect=self.download) as download, patch.object(
                delivery, "verify_release") as verify, patch.object(delivery, "collect") as collect:
            result, history, failed = delivery.validate_candidate(self.candidate, {}, adopt_tag=version)
            verify.assert_called_once()
            collect.assert_not_called()
            self.assertEqual(download.call_count, 10)
            with self.assertRaises(ValueError):
                delivery.validate_candidate(self.candidate, self.entries, adopt_tag=version)
        self.assertEqual(result, self.entries)
        self.assertEqual(set(history), set(CITIES))
        self.assertFalse(failed)

    def test_rejects_disallowed_release(self):
        with patch.object(delivery, "run") as run:
            with self.assertRaises(ValueError):
                delivery.verify_release("../../main", [])
            run.assert_not_called()
            version = tag(self.epoch)
            for draft, prerelease, assets in [(True, False, []), (False, True, []),
                                               (False, False, [{"name": "unexpected", "size": 1}])]:
                run.return_value = json.dumps(
                    dict(tagName=version, isDraft=draft, isPrerelease=prerelease, assets=assets))
                with self.assertRaises(ValueError):
                    delivery.verify_release(version, [])

    def test_publish_blocked_outside_actions(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(delivery, "run") as run:
            with self.assertRaises(PermissionError):
                delivery.publish("adopt", {}, self.candidate)
            run.assert_not_called()

    def test_partial_publication_names_the_missing_city_and_still_fails(self):
        self.candidate.mkdir()
        (self.candidate / "incomplete").write_text("gimcheon\n")
        with (patch.object(delivery, "authorized", return_value=True),
              patch.object(delivery, "run", return_value=b"main"),
              patch.object(delivery, "validate_candidate", return_value=(self.entries, {}, []))):
            self.assertTrue(delivery.publish("publish", self.entries, self.candidate))
        self.assertTrue(any("gimcheon" in call.args[0] for call in delivery.report.call_args_list))

    def test_initial_rollout_stops_on_quota_and_cannot_publish(self):
        with patch.object(delivery, "import_pohang", return_value=fixture("pohang")), patch.object(
                delivery, "collect", side_effect=delivery.ProviderError("DailyLimit")) as collect:
            with self.assertRaises(ValueError):
                delivery.prepare(self.candidate, "unit-test", {}, self.epoch)
            collect.assert_called_once()
        self.assertFalse((self.candidate / "latest.json").exists())

    def test_smoke_reports_failed_stage_without_exposing_route_or_secret(self):
        roster = dict(pageNo=1, numOfRows=300, totalCount=1,
                      items=dict(item=[dict(routeid="DGB-private", routeno="1")]))
        responses = [(200, None, dict(header={"resultCode": "00"}, body=roster))]
        responses += [(200, None, dict(header={"resultCode": "99"}))] * 10
        responses += [(403, None, None)]
        client = delivery.Client("private-key", sleep=lambda _: None)
        with patch.object(delivery, "Client", return_value=client), patch.object(
                client, "send", side_effect=responses), patch.object(
                delivery, "import_pohang", return_value=fixture("pohang")):
            with self.assertRaises(delivery.IncompleteCollection):
                delivery.prepare(self.candidate, "private-key", {}, self.epoch)
        logs = [call.args[0] for call in delivery.report.call_args_list]
        self.assertIn("daegu failed (TAGO99)", logs)
        self.assertIn("daegu stage=stops route_index=1 page=1", logs)
        self.assertIn("daegu requests=11 retries=9", logs)
        self.assertTrue(any("daegu elapsed_seconds=" in line and "missing_routes=1" in line for line in logs))
        self.assertIn("gumi failed (HTTPRejected)", logs)
        self.assertNotIn("private", " ".join(logs))
        self.assertFalse((self.candidate / "latest.json").exists())

    def test_unresolved_city_keeps_prior_tag_and_verification_time(self):
        previous = self.entries.copy()
        previous["gumi"] = dict(previous["gumi"], verified_at=delivery.slot(self.epoch) - 1)
        for city in previous.keys() - {"gumi"}:
            previous[city] = dict(previous[city], verified_at=self.epoch)
        roster = dict(pageNo=1, numOfRows=300, totalCount=1,
                      items=dict(item=[dict(routeid="GMB1", routeno="1")]))
        responses = [(200, None, dict(header={"resultCode": "00"}, body=roster))]
        responses += [(200, None, dict(header={"resultCode": "99"}))] * 10
        client = delivery.Client("test", sleep=lambda _: None)
        with patch.object(delivery, "Client", return_value=client), patch.object(
                client, "send", side_effect=responses):
            failures = delivery.prepare(self.candidate, "test", previous, self.epoch, scheduled=True)
        self.assertEqual(failures, ["gumi"])
        self.assertFalse((self.candidate / "gumi.sqlite").exists())
        result, history, _ = delivery.validate_candidate(self.candidate, previous)
        self.assertEqual(result, previous)
        self.assertEqual(history, {})
