"""Minimal, dependency-free NMEA 0183 parsing (RMC + GGA + GSV).

Only the sentences and fields the integrity monitor needs are implemented;
the point is auditable correctness, not full NMEA coverage. All failures
raise typed exceptions so the collector loop can count/parse-fail without
crashing.

Spec: ``openspec/specs/nmea-ingestion/spec.md``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

from ..exceptions import NmeaChecksumError, NmeaParseError

# NMEA 0183 caps a sentence at 82 characters including the leading '$' and the
# trailing CRLF. Bounding here keeps the checksum XOR proportional to a fixed
# maximum rather than to whatever a transport hands us.
MAX_SENTENCE_LEN = 82


def compute_checksum(payload: str) -> str:
    """XOR checksum of an NMEA payload (text between ``$`` and ``*``).

    Args:
        payload: Sentence body, e.g. ``"GPRMC,120000.00,A,..."``.

    Returns:
        Two-character uppercase hex string, e.g. ``"6A"``.
    """
    cs = 0
    for ch in payload:
        cs ^= ord(ch)
    return f"{cs:02X}"


def validate_sentence(sentence: str) -> str:
    """Validate framing + checksum and return the payload.

    Args:
        sentence: Full sentence, e.g. ``"$GPRMC,...*6A"`` (trailing CR/LF ok).

    Returns:
        The payload between ``$`` and ``*``.

    Raises:
        NmeaParseError: If framing (``$``/``*``) is malformed.
        NmeaChecksumError: If the checksum does not match the payload.
    """
    s = sentence.strip()
    # Length first: an over-long input is refused without being scanned.
    if len(s) > MAX_SENTENCE_LEN:
        raise NmeaParseError(
            f"sentence too long: {len(s)} chars exceeds the NMEA 0183 maximum "
            f"of {MAX_SENTENCE_LEN}: {s[:30]!r}..."
        )
    if not s.startswith("$"):
        raise NmeaParseError(f"sentence does not start with '$': {s[:20]!r}")
    star = s.rfind("*")
    if star == -1 or len(s) < star + 3:
        raise NmeaParseError(f"sentence missing '*XX' checksum: {s[:30]!r}")
    payload, claimed = s[1:star], s[star + 1 : star + 3].upper()
    actual = compute_checksum(payload)
    if claimed != actual:
        raise NmeaChecksumError(
            f"checksum mismatch: claimed {claimed}, computed {actual}: {s[:30]!r}"
        )
    return payload


def _finite_float(value: str, what: str) -> float:
    """Parse a numeric field, refusing the non-finite values ``float()`` allows.

    ``float()`` accepts ``"nan"``, ``"inf"`` and ``"1e999"``. None is a reading a
    receiver can report, and letting one through either escapes the typed
    exception contract later (``int(nan)`` raises ``ValueError``) or reaches the
    detectors as a value no threshold comparison can judge.

    Raises:
        NmeaParseError: On a non-numeric or non-finite field.
    """
    try:
        number = float(value)
    except ValueError as exc:
        raise NmeaParseError(f"non-numeric {what} field: {value!r}") from exc
    if not math.isfinite(number):
        raise NmeaParseError(f"non-finite {what} field: {value!r}")
    return number


def _parse_latlon(value: str, hemi: str) -> float:
    """Convert NMEA ``ddmm.mmmm``/``dddmm.mmmm`` + hemisphere to signed degrees.

    The hemisphere letter also fixes the valid range: ``N``/``S`` are latitudes
    (|deg| <= 90), ``E``/``W`` longitudes (|deg| <= 180). Bounding here matters
    because a checksum-valid but impossible fix would otherwise flow into
    ``haversine_m()`` and produce a numerically valid, meaningless distance.
    The field itself is unsigned — the sign comes from the hemisphere letter —
    so a negative field is refused rather than silently flipping the
    hemisphere (``-0100.0000,N`` would otherwise parse as 1 degree south, and
    ``-9900.0000,N`` as -99 degrees, past the range check).

    Raises:
        NmeaParseError: On empty/invalid/non-finite/negative fields, bad
            hemisphere letters, minutes >= 60, or degrees outside the
            hemisphere's range.
    """
    if not value or hemi not in ("N", "S", "E", "W"):
        raise NmeaParseError(f"invalid lat/lon field: {value!r} {hemi!r}")
    raw = _finite_float(value, "lat/lon")
    if raw < 0:
        raise NmeaParseError(f"negative lat/lon field: {value!r}")
    degrees = int(raw // 100)
    minutes = raw - degrees * 100
    if minutes >= 60:
        raise NmeaParseError(f"minutes >= 60 in lat/lon field: {value!r}")
    deg = degrees + minutes / 60.0
    limit = 90.0 if hemi in ("N", "S") else 180.0
    if deg > limit:
        raise NmeaParseError(
            f"{'latitude' if limit == 90.0 else 'longitude'} out of range: "
            f"{deg:g} deg exceeds {limit:g} ({value!r} {hemi!r})"
        )
    return -deg if hemi in ("S", "W") else deg


def _parse_time_date(hhmmss: str, ddmmyy: str) -> datetime:
    """Combine RMC time + date fields into an aware UTC datetime.

    Raises:
        NmeaParseError: On malformed fields.
    """
    try:
        hh, mm = int(hhmmss[0:2]), int(hhmmss[2:4])
        ss = float(hhmmss[4:])
        if not math.isfinite(ss):  # int(inf) raises OverflowError, not ValueError
            raise ValueError(f"non-finite seconds: {hhmmss!r}")
        day, mon, yy = int(ddmmyy[0:2]), int(ddmmyy[2:4]), int(ddmmyy[4:6])
        whole = int(ss)
        micros = round((ss - whole) * 1e6)
        return datetime(
            2000 + yy, mon, day, hh, mm, whole, micros, tzinfo=timezone.utc
        )
    except (ValueError, IndexError) as exc:
        raise NmeaParseError(
            f"invalid time/date fields: {hhmmss!r} {ddmmyy!r}"
        ) from exc


@dataclass(frozen=True, slots=True)
class RmcData:
    """Parsed ``$xxRMC`` — recommended minimum fix.

    Attributes:
        time_utc: GPS-reported timestamp (aware, UTC).
        latitude_deg: Signed latitude.
        longitude_deg: Signed longitude.
        valid: ``True`` when status field is ``"A"`` (active fix).
        speed_knots: Speed over ground; ``None`` if absent.
    """

    time_utc: datetime
    latitude_deg: float
    longitude_deg: float
    valid: bool
    speed_knots: float | None


@dataclass(frozen=True, slots=True)
class GgaData:
    """Parsed ``$xxGGA`` — fix quality metadata.

    Attributes:
        fix_quality: 0 = no fix, 1 = GPS, 2 = DGPS, ...
        num_satellites: Satellites used in solution.
        hdop: Horizontal dilution of precision; ``None`` if absent.
        altitude_m: Antenna altitude above MSL; ``None`` if absent.
    """

    fix_quality: int
    num_satellites: int
    hdop: float | None
    altitude_m: float | None


def parse_rmc(sentence: str) -> RmcData:
    """Parse an RMC sentence.

    Args:
        sentence: Full ``$xxRMC`` sentence with valid checksum.

    Returns:
        :class:`RmcData`.

    Raises:
        NmeaParseError: Wrong sentence type or malformed fields.
        NmeaChecksumError: Bad checksum.
    """
    payload = validate_sentence(sentence)
    f = payload.split(",")
    if len(f) < 10 or not f[0].endswith("RMC"):
        raise NmeaParseError(f"not an RMC sentence: {payload[:20]!r}")
    time_utc = _parse_time_date(f[1], f[9])
    valid = f[2] == "A"
    lat = _parse_latlon(f[3], f[4])
    lon = _parse_latlon(f[5], f[6])
    speed = _finite_float(f[7], "speed") if f[7] else None
    return RmcData(time_utc, lat, lon, valid, speed)


@dataclass(frozen=True, slots=True)
class SatView:
    """One satellite's GSV view.

    Attributes:
        prn: Satellite PRN / id.
        elevation_deg: Elevation in degrees; ``None`` if the field is blank.
        azimuth_deg: Azimuth in degrees; ``None`` if the field is blank.
        snr_dbhz: Carrier-to-noise density (dB-Hz); ``None`` when the SV is
            in view but not tracked (a blank SNR field is missing data, not 0).
    """

    prn: int
    elevation_deg: float | None
    azimuth_deg: float | None
    snr_dbhz: float | None


@dataclass(frozen=True, slots=True)
class GsvMessage:
    """Parsed ``$xxGSV`` — one message of a multi-message satellites-in-view cycle.

    Attributes:
        talker: Two-character talker id (e.g. ``"GP"`` GPS, ``"GL"`` GLONASS)
            identifying the constellation this cycle reports.
        msg_count: Total messages in this cycle.
        msg_num: 1-based index of this message within the cycle.
        sats_in_view: Total satellites in view reported by the cycle.
        sats: The (up to four) satellite views carried by this message.
    """

    talker: str
    msg_count: int
    msg_num: int
    sats_in_view: int
    sats: list[SatView]


def _opt_float(value: str, what: str) -> float | None:
    """Parse an optional numeric GSV field: blank -> ``None``."""
    if not value:
        return None
    return _finite_float(value, f"GSV {what}")


def parse_gsv(sentence: str) -> GsvMessage:
    """Parse a GSV (satellites in view) sentence.

    Satellite records follow the three header fields in groups of four
    (prn, elevation, azimuth, SNR); a trailing group may be short when fewer
    than four satellites remain. A blank SNR field means "in view, not tracked"
    and is returned as ``None``.

    Args:
        sentence: Full ``$xxGSV`` sentence with valid checksum.

    Returns:
        :class:`GsvMessage`.

    Raises:
        NmeaParseError: Wrong sentence type or malformed fields.
        NmeaChecksumError: Bad checksum.
    """
    payload = validate_sentence(sentence)
    f = payload.split(",")
    if len(f) < 4 or not f[0].endswith("GSV"):
        raise NmeaParseError(f"not a GSV sentence: {payload[:20]!r}")
    talker = f[0][:-3]  # "$GPGSV" payload is "GPGSV" -> "GP"
    try:
        msg_count = int(f[1])
        msg_num = int(f[2])
        sats_in_view = int(f[3])
    except ValueError as exc:
        raise NmeaParseError(f"invalid GSV header fields: {payload[:20]!r}") from exc

    sats: list[SatView] = []
    records = f[4:]
    for i in range(0, len(records), 4):
        group = records[i : i + 4]
        if not group[0]:
            continue  # padding / empty slot
        try:
            prn = int(group[0])
        except ValueError as exc:
            raise NmeaParseError(f"invalid GSV prn field: {group[0]!r}") from exc
        elev = _opt_float(group[1] if len(group) > 1 else "", "elevation")
        azim = _opt_float(group[2] if len(group) > 2 else "", "azimuth")
        snr = _opt_float(group[3] if len(group) > 3 else "", "snr")
        sats.append(SatView(prn, elev, azim, snr))
    return GsvMessage(talker, msg_count, msg_num, sats_in_view, sats)


def parse_gga(sentence: str) -> GgaData:
    """Parse a GGA sentence.

    Args:
        sentence: Full ``$xxGGA`` sentence with valid checksum.

    Returns:
        :class:`GgaData`.

    Raises:
        NmeaParseError: Wrong sentence type or malformed fields.
        NmeaChecksumError: Bad checksum.
    """
    payload = validate_sentence(sentence)
    f = payload.split(",")
    if len(f) < 10 or not f[0].endswith("GGA"):
        raise NmeaParseError(f"not a GGA sentence: {payload[:20]!r}")
    try:
        quality = int(f[6]) if f[6] else 0
        sats = int(f[7]) if f[7] else 0
    except ValueError as exc:
        raise NmeaParseError(f"invalid GGA numeric fields: {payload!r}") from exc
    hdop = _finite_float(f[8], "GGA hdop") if f[8] else None
    alt = _finite_float(f[9], "GGA altitude") if f[9] else None
    return GgaData(quality, sats, hdop, alt)
