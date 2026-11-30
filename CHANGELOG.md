# Changelog

All notable changes to Atri Sangam are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`--json` on `atri-sangam-export-demo`.** Writes `<scenario>.json` instead of
  HTML: the series, the thresholds the daemon actually applied, each channel's
  documentation and the detector rules. A site drawing the replay itself then
  states no number of its own — the alternative, hand-drawn traces with a
  declared axis meaning, would have made the pages' existing claim that the
  dotted bands are the applied thresholds false. Sample times are seconds
  before the end of the replay, so a finished replay carries no absolute time
  and re-exports stay stable. Needs no charting library, and a test asserts that
  by running the export with `plotly` and `dash` import-blocked.

- **`--no-index` on `atri-sangam-export-demo`.** The exporter always wrote an
  `index.html` listing the four replays. mambakkam.net now renders that landing
  page from its own source at the same path, so a publish run replaced it — the
  site's page survived only until the next export. The flag skips it; the four
  replay pages and the shared `plotly.min.js` are unaffected, and an
  `index.html` already present is left untouched. Default behaviour is
  unchanged, so a standalone `--out <dir>` export is still self-contained.

### Fixed

- **A non-finite or signed NMEA field no longer stops the GPS reader.**
  `float()` accepts `nan`, `inf` and `1e999`, so a checksum-valid sentence
  carrying one got past the field parsers and then failed with a bare
  `ValueError` or `OverflowError` — for a GSV C/N₀, from inside
  `statistics.pstdev` once the cycle closed. The runner catches only
  `NmeaParseError`, so the NMEA reader thread logged a crash and exited; the
  daemon stayed up, but no further GPS or C/N₀ samples were ingested until it
  was restarted. Every numeric field now rejects non-finite values with
  `NmeaParseError`. Coordinate fields also reject a leading minus sign: the
  sign belongs to the hemisphere letter, and `-9900.0000,N` previously parsed
  as -99 degrees, under the 90-degree range check.

## [0.1.8] — 2026-07-22

### Added

- **`--ntp-max-half-width-s` and `--roughtime-max-half-width-s`.** The
  interval-width bounds were constructor-only, so a site whose round-trip
  delays exceeded them lost the entire channel — every server dropped, a
  consensus error every round, WARNING lines and nothing else, and no remedy
  short of editing the source. The previous consensus entry disclosed this
  rather than fixing it; this fixes it. Both default to the collectors' own
  values (1.0 s for NTP's `delay_s / 2`, 2.0 s for Roughtime's
  `radius_s + rtt / 2`), so omitting them changes nothing. Raising a bound
  widens how far one server can reach when bridging two honest servers that
  disagree — the flags' `--help` says so. With two or more servers, a value
  that is not finite and positive raises `ConfigError` at startup; with fewer
  than two servers the flag is accepted but has no effect, since it's only
  meaningful for the consensus collector.
- **`--roughtime-max-radius-s`.** The Roughtime channel bounds a server twice:
  its **signed** RADI uncertainty (10.0 s) and the **derived** interval
  `radius_s + rtt / 2` (2.0 s). Only the second was reachable from the command
  line, and a server must clear **both** — so raising
  `--roughtime-max-half-width-s` accomplished nothing for a server whose
  signed radius exceeded 10 s: a server signing a 12 s radius was still
  dropped, with a WARNING naming a bound the operator had no way to change.
  Both are now reachable, and they stay
  independent: raising one never implicitly raises the other, because one
  bounds what a server *signed for* and the other what the exchange
  *produced*. There is no NTP counterpart because NTP has no signed radius.
- **The daemon publishes channel state to the store.** Two new keyed tables,
  `channel_status` (the engine's own `ok`/`alarm`/`stale` verdict per channel,
  with last value, last timestamp and counts) and `channel_thresholds` (the
  detector settings actually applied), on both the SQLite and TimescaleDB
  backends. Status is written only when a channel transitions, so write volume
  tracks transitions rather than sample rate. Thresholds are published at
  startup for configured channels and on first appearance for channels the
  engine registers lazily — including the `*_cn0_spread` constellations, which
  are only discoverable from data.
- `atri-sangam-dashboard --window-s` bounds how much history is read and
  plotted (default 900 s).
- `StoreSchemaError`, raised when a viewer opens a database written before
  channel-state publishing, naming the remedy instead of degrading silently.
- **A static export of the dashboard for the public demo.**
  `atri-sangam-export-demo` renders one page per scenario against a shared,
  self-hosted `plotly.min.js`, with no server and no network at build time. The
  demo replay now includes honest NTP and Roughtime references, so the
  consensus band has something to bound. Every page states that it is a
  recorded replay of simulated data.
- **The dashboard draws agreement, not just values.** GPS is plotted against a
  consensus band spanning the independent time references, with their median —
  a hairline at a healthy site, fanning open under a spoof. Below it, one strip
  per channel on a shared time axis and crosshair, grouped so no plot carries
  two units. A stale channel's silence is shaded rather than left blank, alarm
  markers are shaped by detector, and status is never carried by colour alone.
  The headline is a single number: how long since GPS last agreed with the
  assembly, judged within the GPS channel's own published step threshold.
  Colours are validated values rather than chosen ones, in a dark-primary and a
  light mode.
- Per-channel `alarm_clear_s` — how long after its newest alarm a channel keeps
  reporting `alarm`. Defaults are set per channel at roughly 2–4× that
  channel's observation cadence.

### Fixed

- **Closed three ways a lying server could steer the consensus offset.** Both
  consensus channels agreed their offset from the midpoint of the Marzullo
  intersection region. That region is dominated by its narrowest contributor,
  and interval width is a self-reported precision claim — measured round-trip
  time for NTP, a signed `RADI` for Roughtime — which let a server shape the
  result three ways. It could **claim precision it did not have**: answering
  quickly, or signing a near-zero radius, while claiming an offset inside the
  honest servers' wider intervals, and win outright. It could **bridge**: stall
  its reply until its own interval spanned two honest servers that genuinely
  disagreed, turning a correct consensus error into a confident answer. And it
  could **evict**: place a tight claim near a wide honest server's edge so that
  a *precise* honest server fell out of the averaged set — three servers at
  stock defaults produced an agreed offset of 0.475 s while both honest servers
  reported 0 s.

  All three are closed by the same rule. Every server that passes an
  interval-width bound is counted; the offset is the **median of their own
  reported offsets**, so claimed precision no longer decides how much a server
  counts *or whether it is heard at all*; and that offset must be
  **corroborated** by at least a quorum of counted servers whose own intervals
  contain it, which a bridging server cannot satisfy. There is no
  survivor-selection step left for an attacker to shape. `marzullo()` is
  retained and still exported, but no longer decides the offset.

  The guarantee is now: **a strict minority of lying servers among the counted
  servers can move the agreed offset only within the range the honest counted
  servers reported.** "Counted" is load-bearing — a server dropped by the width
  bound is not counted, so dropping an *honest* server can weaken the
  guarantee.

  **What an operator will see.** `ntp_time_offset` and `roughtime_time_offset`
  shift slightly against 0.1.7. On honest rounds where every server's interval
  contains the true offset, the value is unchanged; it moves only when a
  falseticker is present, and then only within the honest servers' own range —
  for example 5.010 s becomes 5.020 s where the honest servers reported
  5.000 s and 5.020 s. Some rounds now emit **no sample**: an honest server
  whose error exceeds its own claimed uncertainty, or any round where a
  falseticker drags the median off the honest servers' intervals. Both fail
  closed, and staleness detection covers the gap. The consequence is worth
  stating plainly: a single lying server can now silence a round that 0.1.7
  would have answered. The guarantee this strengthens is on **correctness**,
  not availability — a strict minority cannot make the channel answer wrongly,
  but it can stop it answering. Successful rounds log which servers backed the
  result at DEBUG.
- **Threshold bands are centred on each channel's target, not on zero.** The
  step rule is `abs(value - target) > threshold` and the target is not always
  zero — C/N₀ spread targets 6 dB-Hz — so the dashboard drew that band around
  0, off the data it was meant to bound. It now reads the daemon's published
  thresholds instead of assuming defaults.
- The `stale` state is rendered. It was previously unreachable in the
  dashboard, which only ever computed `ok` or `alarm`.
- The dashboard no longer scans the entire sample and alarm history on every
  poll; reads are bounded by `--window-s`.
- The dashboard no longer fabricates a `MonitorConfig`/`SiteConfig` to obtain
  thresholds, removing the seam where the displayed limits could diverge from
  the enforced ones.
- **A channel that alarmed once and then recovered no longer displays as
  alarmed forever.** Channel status reports `alarm` only while an alarm is
  recent, measured against the channel's newest sample. The cumulative alarm
  count is still published as context, but no longer determines status.
- **`atri-sangam-run --source sim` no longer alarms on a clean scenario.** The
  simulator source replayed as fast as it could while the daemon stamped
  samples with the wall clock, so GPS-reported time raced ahead of local time
  (~3× real) and the growing offset tripped step and CUSUM — 118 alarms over a
  60-second clean run, from the command the README recommends for smoke-testing
  an install. The daemon now replays in real time: the same run produces zero
  step and zero CUSUM alarms, with the offset holding under 0.01 s against a
  0.5 s threshold. A simulated outage also costs real time now, so staleness
  fires for the reason the dropout scenario exercises rather than being skipped.
- **The NMEA parser's untrusted input is now bounded and range-checked.**
  `_parse_latlon` rejects degrees outside the range implied by the hemisphere
  letter — a checksum-valid `9130.0000,N` previously parsed to 91.5° latitude
  and flowed into the distance calculation as a numerically valid, meaningless
  value. `validate_sentence` refuses anything longer than the NMEA 0183 maximum
  of 82 characters before computing the checksum, and the gpsd and serial
  transports bound each read, so a stream that never sends a line terminator
  cannot be buffered without limit.

### Changed

- Sentences longer than the NMEA 0183 maximum of 82 characters are now
  rejected. A non-conforming receiver that emits longer sentences will have
  them dropped and logged rather than parsed.

## [0.1.7] — 2026-07-21

### Added
- **Multi-server Roughtime consensus.** `--roughtime-server` and
  `--roughtime-pubkey` are now repeatable and pair by position, so the
  cryptographically-verified time channel no longer rests on a single server.
  Two or more servers agree a robust offset by Marzullo interval intersection
  (`--roughtime-min-agreement` sets the quorum, default strict majority), with
  each interval built from the server's *signed* RADI uncertainty plus half the
  measured round-trip time, centred on the exchange midpoint. `HOST[:PORT]`
  allows servers on non-standard ports. Two new integrity channels:
  `roughtime_consensus_spread` (inter-server disagreement) and
  `roughtime_verify_failures` (responses failing cryptographic verification,
  alarming on a single failure). A server's signed radius is capped at
  `max_radius_s` (default 10 s) to raise the cost of one malicious server
  manufacturing a false quorum out of an unbounded uncertainty claim — **this
  is a mitigation, not a closure**: a radius that stays under the cap can still
  bridge two honest, genuinely-disagreeing servers. The liar's own centre still
  feeds `roughtime_consensus_spread`, so the false consensus is loud rather
  than silent *if* the bridged disagreement exceeds the spread channel's alarm
  threshold — a narrower bridge (e.g. honest servers 0.3 s apart) produces a
  confident, wrong offset with no alarm at all. Single-server
  deployments are unaffected.

### Fixed
- `roughtime_time_offset` allowed a maximum sample age of 120 s while
  `--roughtime-poll-s` defaults to 300 s, producing a false "outage or jamming"
  staleness alarm on every poll cycle. Raised to 900 s; the two new consensus
  channels get the same limit.
- `ntp_consensus_spread` had no explicit detector entry, so it inherited the
  10 s staleness limit from the runtime fallback while `--ntp-poll-s` defaults
  to 64 s — producing the same false "outage or jamming" alarm every poll
  cycle for any site running multi-NTP consensus, live since v0.1.0. Now has
  an explicit detector with a 200 s limit (about three missed polls). This
  also tightens alarm sensitivity on the channel: the fallback detector's
  `step.threshold=1.0` and `cusum h=1.0` become `step.threshold=0.5` and
  `cusum h=0.5` — a 2x increase in sensitivity, matching the Roughtime
  spread channel's defaults. Existing multi-NTP deployments will see
  `ntp_consensus_spread` alarm on disagreements half as large as before.
- A socket-level failure in the Roughtime client was raised as `RoughtimeError`,
  indistinguishable from a forged signature. Socket failures now raise
  `RoughtimeTransportError` (a subclass, so existing callers are unaffected), so
  a network outage is never miscounted as a cryptographic verification failure.
- The single-server Roughtime offset was computed against a clock read *after*
  the round trip, biasing every sample by roughly one network transit time. It
  now uses the midpoint of the exchange.

## [0.1.6] — 2026-07-20

### Added
- **TimescaleDB store.** Persistence is now a pluggable backend behind a `Store`
  protocol: the daemon and dashboard select `--store sqlite` (default) or
  `--store timescale --dsn <postgres-url>`. The TimescaleDB backend (new
  `[timescale]` extra, psycopg 3) stores samples/alarms as hypertables with the
  same `Sample`/`Alarm` round-trip as SQLite; the driver is resolved lazily and
  fail-fast so the core stays standard-library only. The connection is
  injectable, so the store logic is fully offline-testable.

### Changed
- The engine and dashboard now depend on the `Store` protocol rather than
  `SqliteStore` directly; a store factory (`open_store`) builds a backend by
  name. The dashboard's `--db` is no longer argparse-required (it depends on the
  chosen `--store`).

## [0.1.5] — 2026-07-20

### Added
- **WWVB GPIO backend.** The WWVB channel can now read a receiver module's
  envelope pin directly off a GPIO line (`--wwvb-gpio-chip`/`--wwvb-gpio-line`,
  `--wwvb-gpio-invert`), instead of requiring an external script to write edge
  records. Backed by libgpiod v2 (new `[gpio]` extra) with wall-clock (REALTIME)
  edge timestamps; resolved lazily and fail-fast (missing extra or unavailable
  chip/line raises at startup). Mutually exclusive with `--wwvb-edge-source`.
  Offline-testable via an injected reader; the decoder is unchanged.

## [0.1.4] — 2026-07-20

### Added
- **Multi-constellation C/N₀.** The C/N₀ spread tell is now computed
  independently per GNSS constellation: GSV cycles are assembled per talker id
  and emitted on `<constellation>_cn0_spread` channels (`gps_cn0_spread`,
  `glonass_cn0_spread`, `galileo_cn0_spread`, …), each auto-resolving the shared
  C/N₀ detector. A spoof that flattens one constellation alarms on that channel
  while the others stay healthy. The simulator now emits GPS + GLONASS, and
  `Cn0Uniform` takes an optional `talkers` filter to flatten a subset.
  `gps_cn0_spread` is unchanged, so GPS-only receivers behave as before.

### Changed
- `MonitorConfig.detector_for` resolves any `*_cn0_spread` channel to the shared
  C/N₀ detector (explicit `detectors` entries still win), replacing the single
  hard-coded `gps_cn0_spread` entry.

## [0.1.3] — 2026-07-20

### Added
- **C/N₀ spread spoofing tell.** New `gps_cn0_spread` integrity channel — the
  std-dev of per-satellite C/N₀ across the constellation, parsed from GSV
  sentences. Genuine sky signals vary with elevation (wide spread); a
  simulator/spoofer transmits at uniform power (spread collapses toward zero),
  which trips the step + CUSUM detectors. Rides the existing NMEA source (no new
  flag; present whenever the receiver emits GSV) and is auto-shown on the
  dashboard. New `cn0_uniform` simulator scenario (`atri-sangam-demo`/`-run`)
  reproduces the collapse offline. Adds GSV parsing to the NMEA parser.

## [0.1.2] — 2026-07-20

### Added
- **Live dashboard.** New `atri-sangam-dashboard --db <path>` console script
  points the Plotly Dash viewer at a running daemon's database and shows the
  real streams live (health pills, residual strips, event log), replacing the
  simulation-only view. The database is opened **read-only** (fail-fast on a
  missing path — never silently created), so the viewer cannot disturb the
  writer. The on-disk store now runs in **WAL** so a reader and the committing
  daemon never contend on a lock. The `python -m atri_sangam.dashboard.app
  --scenario` demo path is unchanged.

### Documentation
- Mermaid architecture diagram in the README covering the full channel set,
  including the opt-in NTP-consensus, WWVB, and Roughtime references.
- Runner spec (`openspec/specs/runner/spec.md`) now documents the opt-in WWVB
  and Roughtime channels — including Roughtime's mandatory Ed25519 trust anchor
  and fail-fast configuration errors — closing a gap left after the 0.1.1
  daemon wiring.

## [0.1.1] — 2026-07-19

### Added
- **Roughtime in the daemon.** `atri-sangam-run` now exposes the
  cryptographically-verified Roughtime time channel live via
  `--roughtime-server` + `--roughtime-pubkey` (base64 Ed25519 key, no trust-all
  fallback), with `--roughtime-port` (default 2002) and `--roughtime-poll-s`
  (default 300). Opt-in and off by default; invalid or missing keys, and a
  missing `[roughtime]` extra, fail fast at startup. Previously Roughtime was
  available only in the `atri-sangam-compare` demo.

[0.1.7]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.7
[0.1.6]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.6
[0.1.5]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.5
[0.1.4]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.4
[0.1.3]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.3
[0.1.2]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.2
[0.1.1]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.1

## [0.1.0] — 2026-07-19

First tagged release: a fixed-site GPS/PNT integrity monitor that cross-checks a
GPS receiver against independent time and position references and raises
explainable alarms. Core is stdlib-only; every collector, clock, and store is
injectable, so the full suite (171 tests) runs deterministically and offline.

### Core monitor
- Discrepancy engine with three detector layers: `step` (per-sample threshold),
  `cusum` (two-sided tabular CUSUM for slow walks), and `staleness` (per-channel
  max sample age). Every alarm carries provenance — channel, detector, value,
  threshold.
- Channels: `gps_time_offset`, `gps_position_error`, `ntp_time_offset`,
  `holdover_residual`, `solar_elev_residual`.
- SQLite store persisting samples and alarms behind an injectable interface.
- Deterministic NMEA attack simulator (`Clean`, `TimeWalk`, position-jump,
  dropout) doubling as mock test data, demo driver, and red-team tool.
- `atri-sangam-demo` CLI with `time_walk` / `position_jump` / `dropout` / `clean`
  scenarios.
- Optional Dash/Plotly dashboard (`[dashboard]` extra): health pills, residual
  strips, event log.

### Independent time channels
- **SNTP client** (RFC 4330) with validated replies — malformed/off-path
  responses are rejected, closing an off-path spoofing gap.
- **Multi-NTP Byzantine consensus** (#1): Marzullo interval intersection over
  several servers, emitting an `ntp_consensus_spread` integrity channel so a
  minority of lying servers is out-voted and flagged.
- **WWVB (60 kHz) radio-time channel** (#4): auditable time-code decoder +
  `wwvb_time_offset`, with an edge-record capture source and `--wwvb-edge-source`
  FIFO wiring (#5).
- **Roughtime channel** (#7): RFC-compliant TLV codec, SHA-512 Merkle proof
  verification, and Ed25519 signature checking (`[roughtime]` extra) — immune to
  network MITM. Available as a third independent stream in `atri-sangam-compare`.

### Runner / deployment
- **`atri-sangam-run` daemon** (#2): one thread per source/collector behind a
  single lock, deriving holdover from the GPS time offset and persisting to
  SQLite. Sources: `sim`, `gpsd` (stdlib-only), and `serial` (`[serial]` extra).
  Sample systemd unit included.
- Opt-in NTP wiring via repeatable `--ntp-server` (#3); omit entirely for an
  air-gapped site.

### Demos / tooling
- **`atri-sangam-compare`** two-stream proof (#6): simulated GPS vs. an
  independent NTP (and Roughtime) channel — under a spoof `gps_time_offset`
  diverges and alarms while the independent streams hold flat.

### Notes
- **Known follow-ups:** daemon `--roughtime-server` CLI wiring; native WWVB GPIO
  backend (currently a thin user capture script). See the README roadmap.

[0.1.0]: https://github.com/wegofwd2020-hub/atri-sangam/releases/tag/v0.1.0
