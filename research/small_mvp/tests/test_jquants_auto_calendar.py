from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import unittest

from research.small_mvp.jquants_auto_calendar import (
    CALENDAR_ENDPOINT,
    CALENDAR_SOURCE,
    MAX_PAGES,
    MAX_PAGINATION_KEY_LENGTH,
    CalendarError,
    fetch_calendar,
)

JST = timezone(timedelta(hours=9))
UTC = timezone.utc


class FakeApiError(Exception):
    """Simulates upstream HTTP/API exceptions from DailyConnection._page."""


def _make_receipt(
    retrieved_at: str = "2026-12-17T00:00:00+00:00",
    seed: bytes = b"page",
    body_bytes: int = 128,
) -> dict:
    return {
        "retrieved_at": retrieved_at,
        "response_body_sha256": hashlib.sha256(seed).hexdigest(),
        "response_body_bytes": body_bytes,
    }


class FakeClient:
    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[dict, str]] = []

    def _page(self, params: dict, endpoint: str = ""):
        self.calls.append((dict(params), endpoint))
        if not self._responses:
            raise AssertionError("unexpected _page call")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FetchCalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 17, 1, 0, 0, tzinfo=UTC)

    def test_two_pages_orders_all_days_and_records_receipts(self) -> None:
        r1 = _make_receipt("2026-12-17T09:59:58+09:00", b"p1", 210)
        r2 = _make_receipt("2026-12-17T00:59:59Z", b"p2", 190)
        client = FakeClient(
            [
                (
                    {
                        "data": [
                            {"Date": "2026-01-04", "HolDiv": "3"},
                            {"Date": "2026-01-01", "HolDiv": "0"},
                        ],
                        "pagination_key": "page-2",
                    },
                    r1,
                ),
                (
                    {
                        "data": [
                            {"Date": "2026-01-03", "HolDiv": "2"},
                            {"Date": "2026-01-02", "HolDiv": "1"},
                        ]
                    },
                    r2,
                ),
            ]
        )

        result = fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 4), self.now)

        self.assertEqual(result["from"], "2026-01-01")
        self.assertEqual(result["to"], "2026-01-04")
        self.assertEqual(result["source"], CALENDAR_SOURCE)
        self.assertEqual(result["retrieved_at"], "2026-12-17T00:59:59+00:00")
        self.assertNotIn("published_at", result)
        self.assertEqual(
            result["days"],
            [
                {"Date": "2026-01-01", "HolDiv": "0"},
                {"Date": "2026-01-02", "HolDiv": "1"},
                {"Date": "2026-01-03", "HolDiv": "2"},
                {"Date": "2026-01-04", "HolDiv": "3"},
            ],
        )
        self.assertEqual(
            result["page_receipts"],
            [
                {
                    "page": 1,
                    "retrieved_at": "2026-12-17T09:59:58+09:00",
                    "response_body_sha256": r1["response_body_sha256"],
                    "response_body_bytes": 210,
                },
                {
                    "page": 2,
                    "retrieved_at": "2026-12-17T00:59:59+00:00",
                    "response_body_sha256": r2["response_body_sha256"],
                    "response_body_bytes": 190,
                },
            ],
        )
        self.assertEqual(
            client.calls,
            [
                ({"from": "2026-01-01", "to": "2026-01-04"}, CALENDAR_ENDPOINT),
                (
                    {
                        "from": "2026-01-01",
                        "to": "2026-01-04",
                        "pagination_key": "page-2",
                    },
                    CALENDAR_ENDPOINT,
                ),
            ],
        )

    def test_same_client_shared_with_daily_endpoint(self) -> None:
        daily_endpoint = "https://api.jquants.com/v2/equities/bars/daily"
        client = FakeClient(
            [
                (
                    {"data": [{"Date": "2026-01-05", "HolDiv": "1"}]},
                    _make_receipt("2026-12-17T00:30:00+00:00", b"cal", 64),
                ),
                (
                    {"data": [{"Date": "2026-01-05", "Code": "7203"}]},
                    _make_receipt("2026-12-17T00:30:01+00:00", b"bar", 96),
                ),
            ]
        )

        cal = fetch_calendar(client, date(2026, 1, 5), date(2026, 1, 5), self.now)
        bars, _ = client._page({"date": "2026-01-05"}, endpoint=daily_endpoint)

        self.assertEqual(len(cal["days"]), 1)
        self.assertEqual(bars["data"][0]["Code"], "7203")
        self.assertEqual(
            client.calls,
            [
                ({"from": "2026-01-05", "to": "2026-01-05"}, CALENDAR_ENDPOINT),
                ({"date": "2026-01-05"}, daily_endpoint),
            ],
        )

    def test_single_day_holiday_and_exact_now_boundary(self) -> None:
        client = FakeClient(
            [
                (
                    {"data": [{"Date": "2026-01-01", "HolDiv": "0"}]},
                    _make_receipt(self.now.isoformat(), b"holiday", 0),
                )
            ]
        )

        result = fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 1), self.now)

        self.assertEqual(result["days"], [{"Date": "2026-01-01", "HolDiv": "0"}])
        self.assertEqual(result["retrieved_at"], self.now.isoformat())
        self.assertEqual(result["page_receipts"][0]["response_body_bytes"], 0)

    def test_leap_year_boundary(self) -> None:
        client = FakeClient(
            [
                (
                    {
                        "data": [
                            {"Date": "2024-02-28", "HolDiv": "1"},
                            {"Date": "2024-02-29", "HolDiv": "1"},
                            {"Date": "2024-03-01", "HolDiv": "1"},
                        ]
                    },
                    _make_receipt(),
                )
            ]
        )

        result = fetch_calendar(client, date(2024, 2, 28), date(2024, 3, 1), self.now)

        self.assertEqual(
            [d["Date"] for d in result["days"]],
            ["2024-02-28", "2024-02-29", "2024-03-01"],
        )

    def test_invalid_inputs_rejected(self) -> None:
        client = FakeClient([])
        d1 = date(2026, 1, 2)
        d0 = date(2026, 1, 1)
        naive_now = datetime(2026, 12, 17, 1, 0, 0)

        for args in [
            (client, d1, d0, self.now),
            (client, self.now, d1, self.now),
            (client, d0, self.now, self.now),
            (client, d0, d1, naive_now),
            (object(), d0, d1, self.now),
        ]:
            with self.subTest(args=args):
                with self.assertRaises(CalendarError):
                    fetch_calendar(*args)
        self.assertEqual(client.calls, [])

    def test_missing_date_rejected(self) -> None:
        client = FakeClient(
            [
                (
                    {
                        "data": [
                            {"Date": "2026-01-01", "HolDiv": "0"},
                            {"Date": "2026-01-03", "HolDiv": "1"},
                        ]
                    },
                    _make_receipt(),
                )
            ]
        )
        with self.assertRaises(CalendarError):
            fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 3), self.now)

    def test_duplicate_date_rejected_same_and_across_pages(self) -> None:
        same_page = FakeClient(
            [
                (
                    {
                        "data": [
                            {"Date": "2026-01-01", "HolDiv": "0"},
                            {"Date": "2026-01-01", "HolDiv": "1"},
                        ]
                    },
                    _make_receipt(),
                )
            ]
        )
        with self.assertRaises(CalendarError):
            fetch_calendar(same_page, date(2026, 1, 1), date(2026, 1, 2), self.now)

        across_pages = FakeClient(
            [
                (
                    {
                        "data": [{"Date": "2026-01-01", "HolDiv": "0"}],
                        "pagination_key": "p2",
                    },
                    _make_receipt(seed=b"p1"),
                ),
                (
                    {"data": [{"Date": "2026-01-01", "HolDiv": "0"}]},
                    _make_receipt(seed=b"p2"),
                ),
            ]
        )
        with self.assertRaises(CalendarError):
            fetch_calendar(across_pages, date(2026, 1, 1), date(2026, 1, 2), self.now)

    def test_out_of_range_date_and_row_limit_rejected(self) -> None:
        for bad_date in ("2025-12-31", "2026-01-03"):
            client = FakeClient(
                [
                    (
                        {"data": [{"Date": bad_date, "HolDiv": "1"}]},
                        _make_receipt(),
                    )
                ]
            )
            with self.subTest(bad_date=bad_date):
                with self.assertRaises(CalendarError) as ctx:
                    fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 2), self.now)
                self.assertNotIn(bad_date, str(ctx.exception))

        overflow = FakeClient(
            [
                (
                    {
                        "data": [
                            {"Date": "2026-01-01", "HolDiv": "0"},
                            {"Date": "2026-01-02", "HolDiv": "1"},
                        ]
                    },
                    _make_receipt(),
                )
            ]
        )
        with self.assertRaises(CalendarError):
            fetch_calendar(overflow, date(2026, 1, 1), date(2026, 1, 1), self.now)

    def test_invalid_date_holdiv_and_payload_types_rejected(self) -> None:
        bad_rows = [
            {"Date": 20260101, "HolDiv": "1"},
            {"Date": "20260101", "HolDiv": "1"},
            {"Date": "2026/01/01", "HolDiv": "1"},
            {"Date": "2026-02-30", "HolDiv": "1"},
            {"Date": "2026-01-01\n", "HolDiv": "1"},
            {"Date": "2026-01-01", "HolDiv": 1},
            {"Date": "2026-01-01", "HolDiv": None},
            {"Date": "2026-01-01", "HolDiv": "4"},
            {"Date": "2026-01-01", "HolDiv": "BAD_DIV_XYZ"},
            "not-a-dict",
        ]
        for row in bad_rows:
            client = FakeClient([({"data": [row]}, _make_receipt())])
            with self.subTest(row=row):
                with self.assertRaises(CalendarError) as ctx:
                    fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 1), self.now)
                self.assertNotIn("BAD_DIV_XYZ", str(ctx.exception))
                self.assertNotIn("2026-02-30", str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)

        for bad_response in [
            ("not-a-dict", _make_receipt()),
            ({"data": "not-a-list"}, _make_receipt()),
            ("not-a-tuple",),
        ]:
            client = FakeClient([bad_response])
            with self.subTest(bad_response=bad_response):
                with self.assertRaises(CalendarError):
                    fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 1), self.now)

    def test_pagination_loop_and_invalid_keys_rejected(self) -> None:
        loop_client = FakeClient(
            [
                (
                    {"data": [{"Date": "2026-01-01", "HolDiv": "0"}], "pagination_key": "k1"},
                    _make_receipt(seed=b"1"),
                ),
                (
                    {"data": [{"Date": "2026-01-02", "HolDiv": "1"}], "pagination_key": "k2"},
                    _make_receipt(seed=b"2"),
                ),
                (
                    {"data": [{"Date": "2026-01-03", "HolDiv": "1"}], "pagination_key": "k1"},
                    _make_receipt(seed=b"3"),
                ),
            ]
        )
        with self.assertRaises(CalendarError):
            fetch_calendar(loop_client, date(2026, 1, 1), date(2026, 1, 4), self.now)
        self.assertEqual(len(loop_client.calls), 3)

        for bad_key in [
            123,
            "",
            "   ",
            " k1 ",
            "k\n1",
            "k" * (MAX_PAGINATION_KEY_LENGTH + 1),
        ]:
            client = FakeClient(
                [
                    (
                        {"data": [{"Date": "2026-01-01", "HolDiv": "0"}], "pagination_key": bad_key},
                        _make_receipt(),
                    )
                ]
            )
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(CalendarError):
                    fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 2), self.now)

    def test_pagination_page_limit_boundary_and_overflow(self) -> None:
        start = date(2026, 1, 1)
        end = start + timedelta(days=MAX_PAGES - 1)
        exact_responses = []
        for idx in range(MAX_PAGES):
            day = (start + timedelta(days=idx)).isoformat()
            payload: dict = {"data": [{"Date": day, "HolDiv": "1"}]}
            if idx < MAX_PAGES - 1:
                payload["pagination_key"] = f"k-{idx + 1}"
            exact_responses.append((payload, _make_receipt(seed=f"p-{idx}".encode())))

        ok_client = FakeClient(exact_responses)
        result = fetch_calendar(ok_client, start, end, self.now)
        self.assertEqual(len(result["days"]), MAX_PAGES)
        self.assertEqual(len(ok_client.calls), MAX_PAGES)

        overflow_responses = []
        for idx in range(MAX_PAGES):
            day = (start + timedelta(days=idx)).isoformat()
            payload = {
                "data": [{"Date": day, "HolDiv": "1"}],
                "pagination_key": f"k-{idx + 1}",
            }
            overflow_responses.append((payload, _make_receipt(seed=f"o-{idx}".encode())))

        overflow_client = FakeClient(overflow_responses)
        with self.assertRaises(CalendarError):
            fetch_calendar(overflow_client, start, end + timedelta(days=1), self.now)
        self.assertEqual(len(overflow_client.calls), MAX_PAGES)

    def test_receipt_anomalies_rejected(self) -> None:
        future_utc = (self.now + timedelta(seconds=1)).isoformat()
        future_jst = (self.now.astimezone(JST) + timedelta(seconds=1)).isoformat()
        bad_receipts = [
            "not-a-dict",
            {**_make_receipt(), "retrieved_at": None},
            {**_make_receipt(), "retrieved_at": "2026-12-17"},
            {**_make_receipt(), "retrieved_at": "2026-12-17T00:00:00"},
            {**_make_receipt(), "retrieved_at": "SECRET_BAD_TS"},
            {**_make_receipt(), "retrieved_at": future_utc},
            {**_make_receipt(), "retrieved_at": future_jst},
            {**_make_receipt(), "response_body_sha256": "SECRET_BAD_HASH"},
            {**_make_receipt(), "response_body_sha256": "g" * 64},
            {**_make_receipt(), "response_body_sha256": "A" * 64},
            {**_make_receipt(), "response_body_sha256": "a" * 63},
            {**_make_receipt(), "response_body_sha256": ("a" * 64) + "\n"},
            {**_make_receipt(), "response_body_bytes": -1},
            {**_make_receipt(), "response_body_bytes": True},
            {**_make_receipt(), "response_body_bytes": False},
            {**_make_receipt(), "response_body_bytes": "10"},
            {**_make_receipt(), "response_body_bytes": 10.0},
        ]
        for receipt in bad_receipts:
            client = FakeClient(
                [({"data": [{"Date": "2026-01-01", "HolDiv": "0"}]}, receipt)]
            )
            with self.subTest(receipt=receipt):
                with self.assertRaises(CalendarError) as ctx:
                    fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 1), self.now)
                self.assertNotIn("SECRET_BAD_TS", str(ctx.exception))
                self.assertNotIn("SECRET_BAD_HASH", str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)

    def test_subsequent_page_http_error_propagates(self) -> None:
        client = FakeClient(
            [
                (
                    {"data": [{"Date": "2026-01-01", "HolDiv": "0"}], "pagination_key": "p2"},
                    _make_receipt(),
                ),
                FakeApiError("http 503"),
            ]
        )
        with self.assertRaises(FakeApiError):
            fetch_calendar(client, date(2026, 1, 1), date(2026, 1, 2), self.now)
        self.assertEqual(len(client.calls), 2)


if __name__ == "__main__":
    unittest.main()
