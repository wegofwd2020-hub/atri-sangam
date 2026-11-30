"""GSV parsing: per-satellite C/N0 (SNR) views, with blank SNR = not tracked."""

from __future__ import annotations

import pytest

from atri_sangam.collectors.nmea import compute_checksum, parse_gsv
from atri_sangam.exceptions import NmeaChecksumError, NmeaParseError


def _gsv(payload: str) -> str:
    return f"${payload}*{compute_checksum(payload)}"


def test_parse_gsv_extracts_talker():
    gps = parse_gsv(_gsv("GPGSV,1,1,01,05,10,050,40"))
    glo = parse_gsv(_gsv("GLGSV,1,1,01,70,20,120,44"))
    assert gps.talker == "GP"
    assert glo.talker == "GL"


def test_parse_gsv_reads_snr_per_sat():
    # 3-of-3 in a cycle: total_msgs=3, msg_num=2, sats_in_view=11, 4 SVs.
    msg = parse_gsv(_gsv("GPGSV,3,2,11,14,45,090,42,16,30,180,38,18,60,270,47,22,10,300,33"))
    assert msg.msg_count == 3
    assert msg.msg_num == 2
    assert msg.sats_in_view == 11
    assert [s.prn for s in msg.sats] == [14, 16, 18, 22]
    assert [s.snr_dbhz for s in msg.sats] == [42.0, 38.0, 47.0, 33.0]


def test_parse_gsv_blank_snr_is_none_not_zero():
    # Trailing SV has no SNR (not tracked) -> None, and a full trailing group
    # may be truncated when fewer than 4 SVs remain.
    msg = parse_gsv(_gsv("GPGSV,1,1,02,05,10,050,,09,20,120,40"))
    assert [s.snr_dbhz for s in msg.sats] == [None, 40.0]


def test_parse_gsv_bad_checksum_raises():
    good = _gsv("GPGSV,1,1,01,05,10,050,40")
    tampered = good[:-2] + "00"
    with pytest.raises(NmeaChecksumError):
        parse_gsv(tampered)


def test_parse_gsv_wrong_type_raises():
    with pytest.raises(NmeaParseError):
        parse_gsv(_gsv("GPRMC,120000.00,A,0000.0000,N,00000.0000,E,0,0,010120,,"))


@pytest.mark.parametrize("snr", ["nan", "inf"])
def test_parse_gsv_non_finite_snr_raises(snr: str):
    # A non-finite C/N0 made statistics.pstdev raise a bare ValueError /
    # OverflowError / AttributeError (varies by Python version) once the cycle
    # closed, outside the collector's NmeaParseError handler.
    with pytest.raises(NmeaParseError):
        parse_gsv(_gsv(f"GPGSV,1,1,01,05,10,050,{snr}"))
