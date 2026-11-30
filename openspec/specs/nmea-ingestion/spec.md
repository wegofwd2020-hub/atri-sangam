# nmea-ingestion Specification

## Purpose

Parse GPS receiver output (NMEA 0183 RMC/GGA/GSV) and convert valid fixes into
integrity residuals against the surveyed fixed site: `gps_time_offset`
(seconds vs. the local clock) and `gps_position_error` (meters vs. the
surveyed antenna position). GSV sentences additionally feed the per-satellite
C/N₀ integrity channel (see the `cn0-integrity` spec).

## Requirements

### Requirement: Checksum validation

The system SHALL validate the NMEA XOR checksum of every sentence before any
field is interpreted, raising `NmeaChecksumError` on mismatch and
`NmeaParseError` on malformed framing. `NmeaChecksumError` SHALL be a
subclass of `NmeaParseError`.

#### Scenario: Corrupt sentence rejected

- **GIVEN** an RMC sentence whose body was altered after checksum computation
- **WHEN** the sentence is validated
- **THEN** `NmeaChecksumError` is raised and no fields are parsed

### Requirement: RMC and GGA field parsing

The system SHALL parse RMC time/date into an aware UTC datetime and NMEA
`ddmm.mmmm` coordinates into signed decimal degrees, raising
`NmeaParseError` for any malformed field rather than substituting defaults.

#### Scenario: Hemisphere signs applied

- **GIVEN** an RMC sentence with hemisphere fields `S` and `E`
- **WHEN** the sentence is parsed
- **THEN** latitude is negative and longitude is positive

### Requirement: Residual generation for valid fixes only

The system SHALL emit one `gps_time_offset` sample and one
`gps_position_error` sample per valid RMC fix, and SHALL emit no samples for
a void (status `V`) fix so that outages surface via staleness rather than
fabricated zeros.

#### Scenario: Valid fix produces two residuals

- **GIVEN** a valid RMC fix and the local clock reading at arrival
- **WHEN** the sample factory processes the sentence
- **THEN** it returns a time-offset sample (GPS UTC minus local clock) and a
  position-error sample (haversine meters to the surveyed site), both
  timestamped with the local clock reading

#### Scenario: Void fix produces nothing

- **GIVEN** an RMC sentence with status `V`
- **WHEN** the sample factory processes the sentence
- **THEN** it returns an empty list

### Requirement: GSV satellite-view parsing

The system SHALL parse GSV sentences into per-satellite views (PRN, elevation,
azimuth, C/N₀), reading satellite records in groups of four after the three
header fields and tolerating a short trailing group. A blank C/N₀ field means
"in view, not tracked" and SHALL be represented as `None`, never `0`. Malformed
fields SHALL raise `NmeaParseError`.

#### Scenario: Blank SNR is missing, not zero

- **GIVEN** a GSV sentence with a satellite whose C/N₀ field is blank
- **WHEN** the sentence is parsed
- **THEN** that satellite's C/N₀ is `None` (excluded from statistics), not `0`

### Requirement: Untrusted input is bounded and range-checked

The parser SHALL treat its input as untrusted. A sentence longer than the NMEA
0183 maximum of 82 characters SHALL be rejected with `NmeaParseError` **before**
the checksum is computed, so the scan is proportional to a fixed maximum rather
than to whatever a transport supplies. Latitude and longitude SHALL be rejected
when the degrees exceed the range implied by the hemisphere letter — 90 for
`N`/`S`, 180 for `E`/`W` — so an impossible fix cannot reach the distance
calculation. Coordinate fields are unsigned — the sign comes only from the
hemisphere letter — so a negative coordinate field SHALL be rejected. Numeric
fields SHALL be finite: `nan`, `inf` and overflowing values such as `1e999`,
which a general-purpose float parser accepts, SHALL raise `NmeaParseError`, so
that every parse failure stays within the typed exception the runner catches.
Transports reading from a socket or serial port SHALL bound each
read, because a stream that never emits a line terminator would otherwise be
buffered without limit before the parser is consulted.

#### Scenario: An impossible latitude is refused

- **GIVEN** a checksum-valid RMC sentence whose latitude field is `9130.0000,N`
- **WHEN** it is parsed
- **THEN** `NmeaParseError` is raised

#### Scenario: A valid high latitude is accepted

- **GIVEN** a checksum-valid RMC sentence whose latitude field is `8930.0000,N`
- **WHEN** it is parsed
- **THEN** the latitude is 89.5 degrees

#### Scenario: The hemisphere fixes the limit

- **GIVEN** a coordinate of 179.5 degrees
- **WHEN** it carries an `E` hemisphere, then an `N` hemisphere
- **THEN** the first is accepted and the second raises `NmeaParseError`

#### Scenario: A negative coordinate field is refused

- **GIVEN** a checksum-valid RMC sentence whose latitude field is `-9900.0000,N`
- **WHEN** it is parsed
- **THEN** `NmeaParseError` is raised

#### Scenario: A non-finite numeric field is a parse error

- **GIVEN** a checksum-valid RMC sentence whose latitude field is `inf`, or a
  checksum-valid GSV sentence whose C/N₀ field is `nan`
- **WHEN** it is parsed
- **THEN** `NmeaParseError` is raised, not another exception type

#### Scenario: An over-long sentence is refused before scanning

- **GIVEN** a sentence longer than 82 characters
- **WHEN** it is validated
- **THEN** `NmeaParseError` is raised

#### Scenario: A stream with no terminator is bounded

- **GIVEN** a transport whose stream contains no line terminator
- **WHEN** lines are read from it
- **THEN** each yielded line is no longer than the transport's read cap
