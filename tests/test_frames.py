import copy
import hashlib
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image

import hub.frames
from hub.frames import BLACK, Renderer, pack_frame, unpack_frame
from hub.household import PACIFIC


NOW = datetime(2026, 11, 12, 10, 0, tzinfo=ZoneInfo("America/Vancouver"))


def fixture():
    return {"events": [], "tasks": [{"id": str(i), "title": "Family task " + str(i), "due": "2026-11-11" if i == 0 else "2026-11-12", "status": "open"} for i in range(9)],
            "notes": [{"id": "note", "title": "Gia đình", "text": "Chuẩn bị đồ dùng cho gia đình."}],
            "reply": "Hello. How can I help the family?", "request": {"id": "request", "status": "completed"},
            "stale": False, "source_errors": {"calendar": False, "vault": False}, "generated_at": "2026-11-12T10:00:00-08:00"}


class FrameTests(unittest.TestCase):
    def test_panel_palette_and_pixel_order_match_the_reference(self):
        image = Image.new("P", (400, 300), 1)
        for x, color in enumerate((0, 1, 3, 2)):
            image.putpixel((x, 0), color)
        packed = pack_frame(image)
        self.assertEqual(len(packed), 30000)
        self.assertEqual(packed[0], 0x1E)  # black, white, red, yellow
        self.assertEqual(packed[1:], b"\x55" * 29999)
        image.putpixel((0, 0), 4)
        with self.assertRaises(ValueError):
            pack_frame(image)

    def test_frame_dimensions_are_not_silently_scaled(self):
        with self.assertRaises(ValueError):
            pack_frame(Image.new("P", (300, 400), 1))


    def test_battery_gauge_renders_and_follows_the_reported_level(self):
        renderer = Renderer()
        view = fixture()
        charged = renderer.render(view, "today", now=NOW, battery=80)
        low = renderer.render(view, "today", now=NOW, battery=15)
        missing = renderer.render(view, "today", now=NOW)
        self.assertNotEqual(charged.pixels, low.pixels)
        self.assertNotEqual(charged.pixels, missing.pixels)

    def test_battery_gauge_also_appears_on_the_night_frame(self):
        renderer = Renderer()
        with_battery = renderer.render(fixture(), "night", now=NOW, battery=42)
        without = renderer.render(fixture(), "night", now=NOW)
        self.assertNotEqual(with_battery.pixels, without.pixels)

    def test_vancouver_is_fixed_utc_minus_seven_after_daylight_saving_ended(self):
        self.assertEqual(PACIFIC.utcoffset(datetime(2026, 12, 28)).total_seconds(), -7 * 3600)
        self.assertEqual(datetime(2026, 12, 28, 19, tzinfo=PACIFIC).isoformat(), "2026-12-28T19:00:00-07:00")

    def test_clockless_home_shows_ten_rows_and_leaves_the_wifi_glyph_area_blank(self):
        renderer = Renderer()
        view = fixture()
        view["tasks"] = [{"title": "Task " + str(index), "due": "2026-11-12", "status": "open"} for index in range(12)]
        view["groceries"] = [{"item": "Grocery " + str(index), "state": "needed"} for index in range(12)]
        labels = []
        original = hub.frames._text
        def capture(*args, **kwargs):
            labels.append((args[1], args[2], str(args[3])))
            return original(*args, **kwargs)
        with patch.object(hub.frames, "_text", side_effect=capture):
            frame = renderer.render(view, "home", now=NOW, battery=85)
        # No clock anywhere in the frame.
        self.assertFalse(any(":" in label and any(ch.isdigit() for ch in label) and len(label) <= 6
                             for x, y, label in labels), "no clock text may be rendered")
        task_rows = sorted({y for x, y, label in labels if x == 32 and y >= 70})
        grocery_rows = sorted({y for x, y, label in labels if x == 210 and y >= 70})
        self.assertEqual(task_rows, [70 + i * 20 for i in range(10)])
        self.assertEqual(len(grocery_rows), 11)
        # The corner cluster is device-rendered: glyph x360..371 rows 13..25
        # must stay white in server pixels, and the battery icon sits at x376.
        pixels = unpack_frame(frame.pixels)
        for y in range(13, 26):
            for x in range(360, 372):
                self.assertEqual(pixels.getpixel((x, y)), 1, "server pixels must leave the device Wi-Fi glyph area white")
        self.assertNotEqual(pixels.getpixel((376, 15)), 1, "the battery icon belongs at the header's right edge")
        self.assertEqual(pixels.getpixel((338, 15)), 1, "no battery icon may remain at the old position")
        # No percentage digits next to the battery.
        self.assertFalse(any(label.endswith("%") and y < 40 for x, y, label in labels if x > 340),
                         "no battery percentage text in the header")

    def test_polling_and_normal_voice_progress_do_not_repaint_the_board(self):
        renderer = Renderer()
        view = fixture()
        first = renderer.render(view, "today", now=NOW)
        view["generated_at"] = "2026-11-12T10:00:30-08:00"
        view["request"]["status"] = "processing"
        again = renderer.render(view, "today", now=NOW)
        self.assertEqual(first.pixels, again.pixels)
        self.assertEqual(first.etag, hashlib.sha256(first.pixels).hexdigest())

    def test_every_page_request_converges_on_the_single_home_screen(self):
        renderer = Renderer()
        view = fixture()
        view["tasks"] *= 20
        view["groceries"] = [{"id": str(i), "item": "Grocery " + str(i), "state": "needed"} for i in range(100)]
        frames = [renderer.render(view, page, now=NOW) for page in ("weather", "today", "groceries", "home", "anything")]
        self.assertTrue(all(frame.page == "home" for frame in frames))
        self.assertTrue(all(frame.next_page == "home" and frame.previous_page == "home" for frame in frames))
        self.assertTrue(all(frame.pages == 1 and len(frame.pixels) == 30000 for frame in frames))
        self.assertTrue(all(frame.pixels == frames[0].pixels for frame in frames))

    def test_tasks_show_today_only_and_exclude_groceries(self):
        renderer, view = Renderer(), fixture()
        view["tasks"] = [{"title": "Today's family task", "due": "2026-11-12"}]
        original = renderer.render(view, "today", now=NOW).pixels
        view["tasks"].extend([
            {"title": "Overdue", "due": "2026-11-11"},
            {"title": "Undated", "due": ""},
            {"title": "Invalid date", "due": "not-a-date"},
            {"title": "Out-of-range local time", "due": "0001-01-01T00:00:00+00:00"},
            {"title": "Out-of-range event end", "due": "9999-12-31", "kind": "event", "all_day": True},
            {"title": "Future", "due": "2026-11-13"},
            {"title": "Buy groceries", "due": "2026-11-12", "grocery": True},
        ])
        self.assertEqual(renderer.render(view, "today", now=NOW).pixels, original)
        view["tasks"][0]["title"] = "Changed task for today"
        self.assertNotEqual(renderer.render(view, "today", now=NOW).pixels, original)

    def test_timed_task_due_dates_use_the_household_local_day(self):
        renderer, view = Renderer(), fixture()
        view["tasks"] = [{"title": "Today's task", "due": "2026-11-12"}]
        original = renderer.render(view, "today", now=NOW).pixels
        view["tasks"][0]["due"] = "2026-11-13T01:00:00+00:00"
        self.assertEqual(renderer.render(view, "today", now=NOW).pixels, original)
        view["tasks"][0]["due"] = "2026-11-13T20:00:00+00:00"
        self.assertNotEqual(renderer.render(view, "today", now=NOW).pixels, original)

    def test_empty_groceries_do_not_render_an_instruction_or_item_count(self):
        from unittest.mock import patch
        import hub.frames
        view = fixture()
        labels = []
        original = hub.frames._text
        def capture(*args, **kwargs):
            labels.append(str(args[3]))
            return original(*args, **kwargs)
        with patch.object(hub.frames, "_text", side_effect=capture):
            Renderer().render(view, "groceries", now=NOW)
        self.assertNotIn("Ask Catthew to add groceries.", labels)
        self.assertNotIn("0 items to buy", labels)


    def test_weather_page_draws_forecast_and_missing_data_safe(self):
        renderer = Renderer()
        view = fixture()
        weather = {"stale": False,
                   "current": {"temp_c": 6, "code": 3, "condition": "overcast", "label": "Cloudy",
                               "icon": "cloud", "high_c": 9, "low_c": 2, "precip_prob": 3, "wind_kmh": 9},
                   "hourly": [{"label": "Now", "code": 3, "condition": "Cloudy", "icon": "cloud",
                               "temp_c": 6, "precip_prob": 12}] * 6,
                   "daily": [{"day": "Today", "code": 61, "condition": "Rain", "icon": "rain",
                              "high_c": 9, "low_c": 2, "precip_prob": 55}] * 7}
        view["weather"] = weather
        frame = renderer.render(view, "weather", now=NOW)
        self.assertEqual((frame.page, frame.next_page, frame.pages), ("home", "home", 1))
        self.assertEqual(len(frame.pixels), 30000)
        with_weather = frame.pixels
        view["weather"] = None
        fallback = renderer.render(view, "weather", now=NOW)
        self.assertEqual(fallback.page, "home")
        self.assertNotEqual(with_weather, fallback.pixels)

    def test_night_page_is_not_part_of_daytime_rotation(self):
        renderer = Renderer()
        view = fixture()
        night = renderer.render(view, "night", now=NOW)
        self.assertEqual((night.page, night.next_page, night.previous_page), ("night", "home", "home"))
        self.assertEqual(len(night.pixels), 30000)
        for page in ("weather", "today", "groceries"):
            frame = renderer.render(view, page, now=NOW)
            self.assertNotEqual(frame.next_page, "night")
            self.assertNotEqual(frame.previous_page, "night")

    def test_hidden_calendar_and_notes_changes_do_not_refresh_either_page(self):
        renderer = Renderer()
        view = fixture()
        before = {key: renderer.render(view, key, now=NOW).etag for key in ("today", "groceries")}
        view["reply"] = "A spoken response that must never create a chat screen. " * 100
        view["reply_speech_status"] = "ready"
        view["events"] = [{"summary": "Future family event"}] * 100
        view["notes"] *= 100
        after = {key: renderer.render(view, key, now=NOW).etag for key in before}
        self.assertEqual(before, after)

    def test_elapsed_events_and_ordinary_overdue_tasks_are_not_shown(self):
        renderer, view = Renderer(), fixture()
        original = renderer.render(view, "today", now=NOW).pixels
        view["tasks"].append({"id": "past-event", "title": "Closure has passed", "due": "2026-11-11", "kind": "event", "all_day": True})
        self.assertEqual(renderer.render(view, "today", now=NOW).pixels, original)
        view["tasks"][0]["title"] = "A genuine overdue task remains actionable"
        self.assertEqual(renderer.render(view, "today", now=NOW).pixels, original)

    def test_grocery_changes_update_the_home_screen_and_purchases_disappear(self):
        renderer, view = Renderer(), fixture()
        before = renderer.render(view, "home", now=NOW).pixels
        view["groceries"] = [{"id": "milk", "item": "Milk (2 litres)", "state": "needed"}]
        self.assertNotEqual(renderer.render(view, "home", now=NOW).pixels, before)
        view["groceries"][0]["state"] = "purchased"
        self.assertEqual(renderer.render(view, "home", now=NOW).pixels, before)

    def test_source_errors_and_unknown_outcomes_are_visibly_distinct(self):
        renderer = Renderer()
        view = fixture()
        normal = renderer.render(view, "today", now=NOW)
        view["request"] = {"id": "new", "status": "uncertain", "error": "Check current records before repeating this request."}
        uncertain = renderer.render(view, "today", now=NOW)
        self.assertNotEqual(normal.pixels, uncertain.pixels)
        view["source_errors"]["calendar"] = True
        view["stale"] = True
        self.assertNotEqual(renderer.render(fixture(), "today", now=NOW).pixels, renderer.render(view, "today", now=NOW).pixels)

    def test_unconfirmed_requests_remain_visible_during_source_outages(self):
        renderer, view = Renderer(), fixture()
        view["stale"] = True
        before = {page: renderer.render(view, page, now=NOW).pixels for page in ("today", "groceries")}
        view["request"] = {"status": "uncertain"}
        for page in before:
            self.assertNotEqual(renderer.render(view, page, now=NOW).pixels, before[page])

    def test_unicode_and_long_words_render_without_invalid_palette_values(self):
        view = fixture()
        view["groceries"] = [{"item": "Gia đình · Chuẩn bị đồ dùng rất quan trọng " * 80 + "x" * 300, "state": "needed"}]
        result = Renderer().render(view, "groceries", now=NOW)
        self.assertEqual(len(result.pixels), 30000)


if __name__ == "__main__":
    unittest.main()
