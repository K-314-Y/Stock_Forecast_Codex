import csv
from dataclasses import replace
from decimal import Decimal

from research.small_mvp.data import (BAR_FIELDS, ContractError, FEATURE_NAMES,
                                    load_dataset, read_json, validate_source)
from research.small_mvp.synthetic import csv_content, generate
from .helpers import GeneratedCase, LocalCase


class InputTests(LocalCase):
    def setUp(self):
        super().setUp()
        generate(self.folder, sessions_count=120)

    def rows(self):
        with (self.folder / "bars.csv").open(newline="") as stream:
            return list(csv.DictReader(stream))

    def write_rows(self, rows):
        (self.folder / "bars.csv").write_bytes(csv_content(BAR_FIELDS, rows))

    def source(self, **changes):
        source = read_json(self.folder / "source.json")
        source.update(changes)
        return source

    def test_valid_fixture_loads_hashes_provenance_and_event(self):
        data = load_dataset(self.folder)
        self.assertEqual(len(data.bars), 1200)
        self.assertEqual(len(data.events), 1)
        self.assertEqual(set(data.input_hashes), {"source.json", "bars.csv", "events.csv"})
        self.assertIsNone(data.source["available_at"])
        self.assertFalse(data.source["pit_verified"])

    def test_duplicate_and_out_of_order_bars_rejected(self):
        rows = self.rows()
        for first in (rows[0], rows[2]):
            with self.subTest(first=first["ticker"]):
                self.write_rows([first] + rows)
                with self.assertRaises(ContractError):
                    load_dataset(self.folder)

    def test_non_iso_dates_and_undeclared_dates_rejected(self):
        rows = self.rows()
        for invalid in ("2024-1-04", "2024-02-30", "2023-12-31"):
            with self.subTest(date=invalid):
                rows[0]["session_date"] = invalid
                self.write_rows(rows)
                with self.assertRaises(ContractError):
                    load_dataset(self.folder)

    def test_unknown_ticker_rejected(self):
        rows = self.rows()
        rows[0]["ticker"] = "99990"
        self.write_rows(rows)
        with self.assertRaises(ContractError):
            load_dataset(self.folder)

    def test_missing_invalid_or_nonfinite_price_is_unusable_never_filled(self):
        rows = self.rows()
        for value in ("", "0", "-10", "NaN", "Infinity", "not-a-price", "1e-999999", "1e999999"):
            with self.subTest(value=value):
                rows[0]["raw_open"] = value
                self.write_rows(rows)
                data = load_dataset(self.folder)
                bar = data.bars[(rows[0]["session_date"], rows[0]["ticker"])]
                self.assertIsNone(bar.open)
                self.assertFalse(bar.valid)

    def test_header_extra_columns_and_ragged_rows_rejected(self):
        original = (self.folder / "bars.csv").read_text()
        for content in (original.replace("raw_open", "adjusted_open", 1),
                        original.splitlines()[0] + ",extra\n",
                        original.splitlines()[0] + "\n2024-01-04\n"):
            (self.folder / "bars.csv").write_text(content)
            with self.assertRaises(ContractError):
                load_dataset(self.folder)

    def test_rights_basis_and_route_fail_closed(self):
        changes = ({"rights_verified": False}, {"price_basis": "ADJUSTED"},
                   {"adjustment_basis": "UNKNOWN"}, {"tick_size_basis": "GUESS"},
                   {"rights_evidence": ""}, {"split_coverage_evidence": ""},
                   {"synthetic": False, "provider": "RAKUTEN_LOCAL", "transfer_mode": "WINDOWS_LOCAL_ONLY"},
                   {"synthetic": False, "provider": "RAKUTEN_LOCAL", "transfer_mode": "NO_RSS"},
                   {"synthetic": "true"}, {"rights_verified": 1}, {"provider": []})
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ContractError):
                validate_source(self.source(**change))

    def test_permitted_local_contract_is_attestation_not_pit_certification(self):
        source = self.source(synthetic=False, provider="JQUANTS_FREE_LOCAL", transfer_mode="PERMITTED_LOCAL_TRANSFER")
        validate_source(source)
        self.assertFalse(source["pit_verified"])
        self.assertIsNone(source["available_at"])

    def test_retrieved_at_cannot_be_available_at_or_future_data(self):
        for change in ({"available_at": "2024-01-04T00:00:00Z"}, {"pit_verified": True},
                       {"retrieved_at": "2024-01-01T00:00:00"},
                       {"retrieved_at": "2020-01-01T00:00:00Z"}):
            with self.subTest(change=change), self.assertRaises(ContractError):
                validate_source(self.source(**change))

    def test_calendar_and_universe_are_explicit_unique_and_ordered(self):
        source = self.source()
        cases = ({"sessions": source["sessions"][::-1]},
                 {"sessions": source["sessions"] + [source["sessions"][-1]]},
                 {"universe": source["universe"][:9]},
                 {"universe": source["universe"][:-1] + [source["universe"][0]]})
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ContractError):
                validate_source(self.source(**case))

    def test_duplicate_json_keys_and_nonfinite_numbers_rejected(self):
        path = self.folder / "bad.json"
        for value in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
            path.write_text(value)
            with self.assertRaises(ContractError):
                read_json(path)

    def test_optional_event_file_missing_does_not_reconstruct_split(self):
        (self.folder / "events.csv").unlink()
        data = load_dataset(self.folder)
        _, reason = data.features(data.sessions[99], data.universe[2])
        self.assertEqual(reason, "UNVERIFIED_SPLIT_OR_BASIS")

    def test_duplicate_events_rejected(self):
        path = self.folder / "events.csv"
        lines = path.read_text().splitlines()
        path.write_text("\n".join(lines + [lines[1]]) + "\n")
        with self.assertRaises(ContractError):
            load_dataset(self.folder)

    def test_event_verification_cannot_be_later_than_retrieval(self):
        path = self.folder / "events.csv"
        lines = path.read_text().splitlines()
        fields = lines[1].split(",")
        fields[3] = "2099-01-01T00:00:00Z"
        path.write_text(lines[0] + "\n" + ",".join(fields) + "\n")
        with self.assertRaises(ContractError):
            load_dataset(self.folder)

    def test_structurally_unknown_split_enum_is_rejected(self):
        rows = self.rows()
        rows[0]["split_status"] = "probably fine"
        self.write_rows(rows)
        with self.assertRaises(ContractError):
            load_dataset(self.folder)


class FeatureTests(GeneratedCase):
    def test_exact_70_session_warmup_and_allowed_features(self):
        data = self.dataset()
        self.assertEqual(data.features(data.sessions[68], data.universe[0])[1], "WARMUP_70")
        features, reason = data.features(data.sessions[69], data.universe[0])
        self.assertEqual(reason, "OK")
        self.assertEqual(len(features), len(FEATURE_NAMES))
        self.assertEqual(len(features), 5)

    def test_future_bar_and_future_event_changes_do_not_change_features_or_history_hash(self):
        data = self.dataset()
        as_of, ticker = data.sessions[80], data.universe[0]
        expected, expected_hash = data.features(as_of, ticker), data.history_hash(as_of)
        for key, bar in list(data.bars.items()):
            if bar.session > as_of:
                data.bars[key] = replace(bar, close=Decimal("999999"))
        data.events.clear()  # The sole event lies after as_of.
        self.assertEqual(data.features(as_of, ticker), expected)
        self.assertEqual(data.history_hash(as_of), expected_hash)

    def test_no_calendar_compression_when_a_bar_is_missing(self):
        data = self.dataset()
        ticker, as_of = data.universe[0], data.sessions[80]
        del data.bars[(data.sessions[50], ticker)]
        self.assertEqual(data.features(as_of, ticker)[1], "MISSING_HISTORY")

    def test_nonpositive_ohlcv_tick_and_inconsistent_high_low_skip(self):
        for changes in ({"open": None}, {"volume": None}, {"tick": None}, {"low": Decimal("9999")}):
            with self.subTest(changes=changes):
                data = self.dataset()
                key = data.sessions[80], data.universe[0]
                data.bars[key] = replace(data.bars[key], **changes)
                self.assertEqual(data.features(*key)[1], "INVALID_RAW_HISTORY")

    def test_known_split_normalizes_returns_and_volume_without_adjusted_series(self):
        data = self.dataset()
        ticker = data.universe[2]
        event = next(iter(data.events.values()))
        features, reason = data.features(event.session, ticker)
        self.assertEqual(reason, "OK")
        self.assertLess(abs(features[0]), 0.05)
        self.assertTrue(0.7 < features[4] < 1.3)
        # Raw price really halves; an ordinary raw return would be near -50%.
        i = data.sessions.index(event.session)
        raw_return = data.bars[(event.session, ticker)].close / data.bars[(data.sessions[i - 1], ticker)].close - 1
        self.assertLess(raw_return, Decimal("-0.45"))

    def test_unknown_factor_mismatch_or_unverified_event_skips(self):
        for change in ({"split_status": "UNKNOWN"}, {"factor": None}, {"factor": Decimal(1)}):
            with self.subTest(change=change):
                data = self.dataset()
                key = next(iter(data.events))
                data.bars[key] = replace(data.bars[key], **change)
                self.assertEqual(data.features(*key)[1], "UNVERIFIED_SPLIT_OR_BASIS")

    def test_future_verification_cannot_authorize_past_feature(self):
        from datetime import timedelta
        data = self.dataset()
        key = next(iter(data.events))
        event = data.events[key]
        data.events[key] = replace(event, verified_at=event.verified_at + timedelta(days=20))
        self.assertEqual(data.features(*key)[1], "UNVERIFIED_SPLIT_OR_BASIS")

    def test_provider_event_factor_without_independent_evidence_skips(self):
        data = self.dataset()
        key = next(iter(data.events))
        data.events.clear()
        self.assertEqual(data.features(*key)[1], "UNVERIFIED_SPLIT_OR_BASIS")

    def test_zero_volatility_skips_instead_of_dividing_by_zero(self):
        data = self.dataset()
        ticker = data.universe[0]
        for key, bar in list(data.bars.items()):
            if bar.ticker == ticker:
                data.bars[key] = replace(bar, open=Decimal(100), close=Decimal(100), high=Decimal(101), low=Decimal(99))
        self.assertEqual(data.features(data.sessions[80], ticker)[1], "ZERO_VOLATILITY_60")

    def test_only_rolling_history_is_needed(self):
        data = self.dataset()
        as_of, ticker = data.sessions[200], data.universe[0]
        expected = data.features(as_of, ticker)
        del data.bars[(data.sessions[0], ticker)]
        self.assertEqual(data.features(as_of, ticker), expected)
