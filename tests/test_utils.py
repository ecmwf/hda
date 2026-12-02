from datetime import datetime
from unittest.mock import MagicMock

import pytest

from hda.utils import (
    DATASET_MAPPING,
    build_quota_hit_message,
    build_quota_warn_message,
    bytes_to_string,
    convert,
)


def _response(headers):
    r = MagicMock()
    r.headers = headers
    return r


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (512, "512"),
        (1024, "1KB"),
        (1536, "1.5KB"),
        (5 * 1024**3, "5GB"),
        (3 * 1024**5, "3PB"),
    ],
)
def test_bytes_to_string(value, expected):
    assert bytes_to_string(value) == expected


def test_bytes_to_string_non_numeric():
    assert bytes_to_string("ND") == "ND"


class TestQuotaWarnMessage:
    def test_above_threshold(self):
        r = _response({"X-Quota-Limit": "100", "X-Quota-Remaining": "90"})
        assert build_quota_warn_message(r) == "Warning: 90 requests remaining out of 100."

    def test_below_threshold(self):
        r = _response({"X-Quota-Limit": "100", "X-Quota-Remaining": "10"})
        assert build_quota_warn_message(r) is None

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"X-Quota-Limit": "abc", "X-Quota-Remaining": "1"},
            {"X-Quota-Limit": "0", "X-Quota-Remaining": "0"},
        ],
    )
    def test_missing_or_invalid_headers(self, headers):
        assert build_quota_warn_message(_response(headers)) is None


class TestQuotaHitMessage:
    def test_without_quota_headers(self):
        msg = build_quota_hit_message(_response({}))
        assert msg.startswith("Max quota reached")

    def test_with_quota_headers(self):
        reset_ms = 1_700_000_000_000
        r = _response(
            {"X-Quota-Limit": "100", "X-Quota-Remaining": "0", "X-Quota-Reset": str(reset_ms)},
        )
        msg = build_quota_hit_message(r)
        assert "0 requests remaining out of 100" in msg
        assert str(datetime.fromtimestamp(reset_ms / 1000)) in msg


class TestConvert:
    def test_v2_query_is_returned_unchanged(self):
        query = {"dataset_id": "EO:X", "bbox": [0, 0, 1, 1]}
        assert convert(query) is query

    def test_dataset_id_is_mapped(self):
        old, new = next(iter(DATASET_MAPPING.items()))
        assert convert({"datasetId": old}) == {"dataset_id": new}

    def test_unknown_dataset_id_is_kept(self):
        assert convert({"datasetId": "EO:FOO:BAR"}) == {"dataset_id": "EO:FOO:BAR"}

    def test_logs_a_deprecation_warning(self, caplog):
        convert({"datasetId": "EO:FOO:BAR"})
        assert "HDA v1 format" in caplog.text

    @pytest.mark.parametrize(
        ("dataset_id", "start_key", "end_key"),
        [
            ("EO:ECMWF:DAT:CAMS_X", "dtstart", "dtend"),
            ("EO:CLMS:DAT:X", "start", "end"),
            ("EO:MO:DAT:X", "min_date", "max_date"),
            ("EO:EUM:DAT:X", "dtstart", "dtend"),
            ("EO:EEA:DAT:CLMS_HRVPP_X", "start", "end"),
            ("EO:CNES:DAT:SWH_X", "creationDateStart", "creationDateEnd"),
            ("EO:ESA:DAT:X", "startDate", "completionDate"),
            ("EO:OTHER:DAT:X", "position_start", "position_end"),
        ],
    )
    def test_date_ranges(self, dataset_id, start_key, end_key):
        query = {
            "datasetId": dataset_id,
            "dateRangeSelectValues": [{"name": "Position", "start": "2020-01-01", "end": "2020-01-31"}],
        }
        result = convert(query)
        assert result[start_key] == "2020-01-01"
        assert result[end_key] == "2020-01-31"

    def test_other_value_types(self):
        query = {
            "datasetId": "EO:FOO:BAR",
            "boundingBoxValues": [{"name": "bbox", "bbox": [1, 2, 3, 4]}],
            "stringInputValues": [{"name": "a", "value": "1"}],
            "stringChoiceValues": [{"name": "b", "value": "2"}],
            "multiStringSelectValues": [{"name": "c", "value": ["3", "4"]}],
        }
        assert convert(query) == {
            "dataset_id": "EO:FOO:BAR",
            "bbox": [1, 2, 3, 4],
            "a": "1",
            "b": "2",
            "c": ["3", "4"],
        }
