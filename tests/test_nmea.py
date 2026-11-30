"""Unit tests for NMEA parsing (checksum, framing, field conversion)."""

from __future__ import annotations

from datetime import timezone

import pytest

from atri_sangam.collectors import nmea
from atri_sangam.exceptions import NmeaChecksumError, NmeaParseError

# A hand-checked RMC sentence: 2026-07-18 12:00:00 UTC at Greenwich.
RMC_PAYLOAD = "GPRMC,120000.00,A,5128.6740,N,00000.0900,W,0.0,0.0,180726,,,A"
GGA_PAYLOAD = "GPGGA,120000.00,5128.6740,N,00000.0900,W,1,08,1.0,46.0,M,0.0,M,,"


def wrap(payload: str) -> str:
    return f"${payload}*{nmea.compute_checksum(payload)}"


class TestChecksum:
    def test_known_value(self):
        # XOR checksum of a trivial payload, verifiable by hand.
        assert nmea.compute_checksum("A") == "41"

    def test_roundtrip(self):
        assert nmea.validate_sentence(wrap(RMC_PAYLOAD)) == RMC_PAYLOAD

    def test_corrupt_body_raises_checksum_error(self):
        good = wrap(RMC_PAYLOAD)
        corrupted = good.replace("5128", "5129", 1)
        with pytest.raises(NmeaChecksumError):
            nmea.validate_sentence(corrupted)

    def test_checksum_error_is_a_parse_error(self):
        """Callers catching NmeaParseError must also see checksum failures."""
        assert issubclass(NmeaChecksumError, NmeaParseError)

    @pytest.mark.parametrize("bad", ["GPRMC,no,dollar*00", "$GPRMC,missing,star"])
    def test_bad_framing_raises(self, bad: str):
        with pytest.raises(NmeaParseError):
            nmea.validate_sentence(bad)


class TestParseRmc:
    def test_fields(self):
        rmc = nmea.parse_rmc(wrap(RMC_PAYLOAD))
        assert rmc.valid
        assert rmc.time_utc.tzinfo == timezone.utc
        assert rmc.time_utc.isoformat() == "2026-07-18T12:00:00+00:00"
        assert rmc.latitude_deg == pytest.approx(51.4779, abs=1e-4)
        assert rmc.longitude_deg == pytest.approx(-0.0015, abs=1e-4)
        assert rmc.speed_knots == 0.0

    def test_void_status_flagged_invalid(self):
        payload = RMC_PAYLOAD.replace(",A,", ",V,", 1)
        assert nmea.parse_rmc(wrap(payload)).valid is False

    def test_wrong_sentence_type_raises(self):
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(GGA_PAYLOAD))

    def test_garbage_time_field_raises(self):
        payload = RMC_PAYLOAD.replace("120000.00", "12xx00.00", 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(payload))

    def test_southern_western_hemispheres(self):
        payload = RMC_PAYLOAD.replace(",N,", ",S,").replace(",W,", ",E,")
        rmc = nmea.parse_rmc(wrap(payload))
        assert rmc.latitude_deg < 0
        assert rmc.longitude_deg > 0


class TestParseGga:
    def test_fields(self):
        gga = nmea.parse_gga(wrap(GGA_PAYLOAD))
        assert gga.fix_quality == 1
        assert gga.num_satellites == 8
        assert gga.hdop == pytest.approx(1.0)
        assert gga.altitude_m == pytest.approx(46.0)

    def test_wrong_type_raises(self):
        with pytest.raises(NmeaParseError):
            nmea.parse_gga(wrap(RMC_PAYLOAD))


class TestStaticLog:
    def test_mock_log_parses_with_one_corrupt_line(self, sample_nmea_log):
        """The bundled mock log: 10 good sentences, exactly 1 checksum failure."""
        ok, bad = 0, 0
        for line in sample_nmea_log:
            try:
                nmea.validate_sentence(line)
                ok += 1
            except NmeaParseError:
                bad += 1
        assert ok == 10
        assert bad == 1


class TestLatLonRange:
    """Degrees are bounded, matching SiteConfig's own range checks."""

    def _rmc(self, lat_field: str, lat_hemi: str) -> str:
        return wrap(
            f"GPRMC,120000.00,A,{lat_field},{lat_hemi},"
            "00000.0900,W,0.0,0.0,180726,,,A"
        )

    def test_latitude_above_90_is_rejected(self):
        # 9130.0000 parses as 91 degrees 30 minutes = 91.5 deg — checksum-valid,
        # physically impossible, and previously accepted.
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(self._rmc("9130.0000", "N"))

    def test_valid_high_latitude_still_accepted(self):
        data = nmea.parse_rmc(self._rmc("8930.0000", "N"))
        assert data.latitude_deg == pytest.approx(89.5)

    def test_exactly_90_degrees_is_accepted(self):
        data = nmea.parse_rmc(self._rmc("9000.0000", "N"))
        assert data.latitude_deg == pytest.approx(90.0)

    def test_longitude_above_180_is_rejected(self):
        with pytest.raises(NmeaParseError):
            nmea._parse_latlon("18100.0000", "E")

    def test_the_hemisphere_letter_fixes_the_limit(self):
        # 179.5 is a fine longitude and an impossible latitude — same digits,
        # different limit, which is why the hemisphere can drive the bound.
        assert nmea._parse_latlon("17930.0000", "E") == pytest.approx(179.5)
        with pytest.raises(NmeaParseError):
            nmea._parse_latlon("17930.0000", "N")


class TestNonFiniteAndSignedFields:
    """``float()`` accepts nan/inf and a sign; NMEA fields carry neither.

    Each case is checksum-valid, so only the field parsing stands between it
    and the residuals — and every failure must stay an ``NmeaParseError``,
    which is all the runner catches.
    """

    @pytest.mark.parametrize("field", ["nan", "inf", "-inf", "1e999"])
    def test_non_finite_latitude_is_a_parse_error(self, field: str):
        # Previously int(nan) raised a bare ValueError out of the parser.
        payload = RMC_PAYLOAD.replace("5128.6740", field, 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(payload))

    @pytest.mark.parametrize("field", ["1200inf", "1200nan"])
    def test_non_finite_seconds_is_a_parse_error(self, field: str):
        # Previously int(inf) raised OverflowError out of the parser.
        payload = RMC_PAYLOAD.replace("120000.00", field, 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(payload))

    @pytest.mark.parametrize("field", ["-0100.0000", "-9900.0000"])
    def test_negative_coordinate_field_is_rejected(self, field: str):
        # The sign belongs to the hemisphere letter. These parsed as -1 and
        # -99 degrees "N" — the second slipping under the 90-degree check.
        payload = RMC_PAYLOAD.replace("5128.6740", field, 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(payload))

    def test_zero_coordinate_is_still_accepted(self):
        payload = RMC_PAYLOAD.replace("5128.6740", "0000.0000", 1)
        assert nmea.parse_rmc(wrap(payload)).latitude_deg == 0.0

    def test_non_finite_speed_is_a_parse_error(self):
        payload = RMC_PAYLOAD.replace(",A,5128.6740,N,00000.0900,W,0.0,",
                                      ",A,5128.6740,N,00000.0900,W,nan,", 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_rmc(wrap(payload))

    @pytest.mark.parametrize("hdop, alt", [("nan", "46.0"), ("1.0", "inf")])
    def test_non_finite_gga_fields_are_a_parse_error(self, hdop: str, alt: str):
        payload = GGA_PAYLOAD.replace(",1.0,46.0,", f",{hdop},{alt},", 1)
        with pytest.raises(NmeaParseError):
            nmea.parse_gga(wrap(payload))


class TestSentenceLengthCap:
    """The checksum scan is bounded — the parser's one untrusted surface."""

    def test_over_long_sentence_is_rejected(self):
        # Valid framing and a real checksum, but longer than NMEA 0183 allows.
        sentence = wrap("GPRMC," + "0" * (nmea.MAX_SENTENCE_LEN + 50))
        with pytest.raises(NmeaParseError, match="too long"):
            nmea.validate_sentence(sentence)

    def test_a_sentence_at_the_limit_is_accepted(self):
        # Land exactly on the limit: '$' + payload + '*' + 2 checksum chars.
        payload = "GPRMC" + "0" * (nmea.MAX_SENTENCE_LEN - 1 - 5 - 3)
        sentence = wrap(payload)
        assert len(sentence) == nmea.MAX_SENTENCE_LEN
        assert nmea.validate_sentence(sentence) == payload

    def test_a_stream_with_no_terminator_is_rejected_not_scanned(self):
        # No '*XX' at all, and very long: refused on length, without XOR-ing
        # the whole thing first.
        with pytest.raises(NmeaParseError, match="too long"):
            nmea.validate_sentence("$" + "A" * 100_000)
