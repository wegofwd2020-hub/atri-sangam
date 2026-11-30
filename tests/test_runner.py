"""Runner step methods — single-threaded, deterministic, injectable."""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime, timezone

import pytest

from atri_sangam.collectors.gps import GpsSampleFactory
from atri_sangam.collectors.holdover import HoldoverModel
from atri_sangam.collectors.nmea import compute_checksum
from atri_sangam.config import MonitorConfig, SiteConfig
from atri_sangam.discrepancy.engine import DiscrepancyEngine
from atri_sangam.exceptions import CollectorTimeout, ConfigError
from atri_sangam.models import CH_GPS_TIME, CH_NTP_TIME, CH_HOLDOVER, Sample
from atri_sangam.runner.config import RunnerConfig
from atri_sangam.runner.monitor import Monitor
from atri_sangam.runner.sources import SimulatorSource
from atri_sangam.simulators.nmea_sim import Clean, NmeaSimulator, TimeWalk
from atri_sangam.storage.store import SqliteStore

SITE = SiteConfig(name="t", latitude_deg=51.5, longitude_deg=0.0, altitude_m=10.0)
START = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)


def build(engine=None, *, ntp_collector=None, roughtime_collector=None,
          publisher=None, time_func=None):
    engine = engine or DiscrepancyEngine(MonitorConfig(site=SITE))
    mon = Monitor(
        engine=engine,
        source=None,  # step tests call _*_step directly; no source needed
        gps_factory=GpsSampleFactory(SITE),
        holdover=HoldoverModel(window=50),
        ntp_collector=ntp_collector,
        roughtime_collector=roughtime_collector,
        publisher=publisher,
        config=RunnerConfig(
            ntp_poll_s=0.01, roughtime_poll_s=0.01,
            staleness_check_s=0.01, join_timeout_s=1.0,
        ),
        time_func=time_func or (lambda: 1000.0),
    )
    return engine, mon


class TestRunnerConfig:
    def test_rejects_nonpositive_cadence(self):
        from atri_sangam.exceptions import ConfigError

        with pytest.raises(ConfigError):
            RunnerConfig(ntp_poll_s=0.0)
        with pytest.raises(ConfigError):
            RunnerConfig(staleness_check_s=-1.0)

    def test_rejects_nonpositive_roughtime_poll(self):
        from atri_sangam.exceptions import ConfigError

        with pytest.raises(ConfigError):
            RunnerConfig(roughtime_poll_s=0.0)

    def test_roughtime_poll_defaults_to_300(self):
        assert RunnerConfig().roughtime_poll_s == 300.0


class TestNmeaStep:
    def test_derives_holdover_residual_pre_update(self):
        engine, mon = build()
        sim = NmeaSimulator(SITE, START, seed=1)
        lines = [f.rmc for f in sim.frames(4.0, Clean()) if f.rmc]
        # Step 1: 1 holdover point → not ready → no residual.
        mon._nmea_step(lines[0], local_unix_time=START.timestamp())
        assert engine.status()[CH_GPS_TIME]["samples"] == 1
        assert CH_HOLDOVER not in engine.status()
        # Step 2: model reaches 2 points only AFTER this step; residual is
        # computed PRE-update, so the holdover channel is still absent here.
        mon._nmea_step(lines[1], local_unix_time=START.timestamp() + 1.0)
        assert CH_HOLDOVER not in engine.status()
        # Step 3: model was ready at entry (2 points) → residual ingested now.
        mon._nmea_step(lines[2], local_unix_time=START.timestamp() + 2.0)
        assert CH_HOLDOVER in engine.status()

    def test_bad_line_is_dropped_not_raised(self):
        engine, mon = build()
        mon._nmea_step("not a sentence", local_unix_time=1000.0)  # must not raise
        assert engine.status() == {}

    def test_non_finite_field_is_dropped_and_reader_keeps_going(self):
        # A checksum-valid RMC whose latitude is "inf" used to raise a bare
        # ValueError past the NmeaParseError handler and end the NMEA reader
        # thread, so every later fix was lost until the daemon restarted.
        sim = NmeaSimulator(SITE, START, seed=1)
        lines = [f.rmc for f in sim.frames(3.0, Clean()) if f.rmc]
        lat_field = lines[1].split(",")[3]
        payload = lines[1][1 : lines[1].rindex("*")].replace(lat_field, "inf", 1)
        bad = f"${payload}*{compute_checksum(payload)}"

        class ListSource:
            def lines(self):
                yield from (lines[0], bad, lines[2])

            def close(self):
                pass

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        mon = Monitor(
            engine=engine,
            source=ListSource(),
            gps_factory=GpsSampleFactory(SITE),
            holdover=HoldoverModel(window=50),
            config=RunnerConfig(ntp_poll_s=999.0, staleness_check_s=999.0, join_timeout_s=2.0),
            time_func=_epoch_clock(START.timestamp()),
        )
        mon.start()
        assert mon.source_exhausted.wait(timeout=5.0), "source did not drain in time"
        mon.stop()
        assert engine.status()[CH_GPS_TIME]["samples"] == 2  # both good lines, bad one dropped


class TestNtpStep:
    def test_single_sample_collector_ingested(self):
        engine, mon = build(
            ntp_collector=_StubCollector(Sample(CH_NTP_TIME, 1000.0, 0.02))
        )
        mon._ntp_step()
        assert engine.status()[CH_NTP_TIME]["samples"] == 1

    def test_list_collector_all_samples_ingested(self):
        engine, mon = build(
            ntp_collector=_StubCollector(
                [Sample(CH_NTP_TIME, 1000.0, 0.02), Sample("ntp_consensus_spread", 1000.0, 0.01)]
            )
        )
        mon._ntp_step()
        assert engine.status()[CH_NTP_TIME]["samples"] == 1
        assert engine.status()["ntp_consensus_spread"]["samples"] == 1

    def test_collector_failure_is_swallowed(self):
        engine, mon = build(ntp_collector=_FailingCollector(CollectorTimeout("down")))
        mon._ntp_step()  # must not raise
        assert engine.status() == {}


class TestStalenessStep:
    def test_flags_silent_channel(self):
        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        engine.ingest(Sample(CH_NTP_TIME, 0.0, 0.02))  # last sample at t=0
        _, mon = build(engine=engine)
        mon._staleness_step(now=10_000.0)  # far past max_sample_age
        assert engine.status()[CH_NTP_TIME]["status"] == "stale"


class _StubCollector:
    def __init__(self, result):
        self._result = result

    def collect(self):
        return self._result


class _FailingCollector:
    def __init__(self, exc):
        self._exc = exc

    def collect(self):
        raise self._exc


def _epoch_clock(start_ts: float, step: float = 1.0):
    """Thread-safe monotonic clock aligned to the sim epoch: start, start+step, ...

    Only the NMEA reader thread calls it during the drain (NTP disabled,
    staleness idle over a large interval), so successive calls align local
    arrival time with the simulator's true frame time — making residuals
    meaningful and the assertions deterministic.
    """
    counter = itertools.count()
    lock = threading.Lock()

    def clock() -> float:
        with lock:
            return start_ts + step * next(counter)

    return clock


def _run_scenario(scenario):
    store = SqliteStore(":memory:")
    engine = DiscrepancyEngine(MonitorConfig(site=SITE), store=store)
    sim = NmeaSimulator(SITE, START, seed=7)
    source = SimulatorSource(sim, duration_s=60.0, scenario=scenario, rate_hz=1.0)
    mon = Monitor(
        engine=engine,
        source=source,
        gps_factory=GpsSampleFactory(SITE),
        holdover=HoldoverModel(window=50),
        ntp_collector=None,  # NMEA-only: keeps the epoch clock aligned
        config=RunnerConfig(ntp_poll_s=999.0, staleness_check_s=999.0, join_timeout_s=2.0),
        time_func=_epoch_clock(START.timestamp()),
    )
    mon.start()
    assert mon.source_exhausted.wait(timeout=5.0), "source did not drain in time"
    mon.stop()
    return store


class TestMonitorIntegration:
    def test_clean_run_produces_samples_and_no_alarms(self):
        store = _run_scenario(Clean())
        assert len(store.samples(CH_GPS_TIME)) == 60
        assert store.alarms() == []
        store.close()

    def test_time_walk_raises_gps_time_alarms(self):
        store = _run_scenario(TimeWalk(rate_s_per_s=0.05, begin_at_s=0.0))
        gps_time_alarms = [a for a in store.alarms() if a.channel == CH_GPS_TIME]
        assert gps_time_alarms, "a growing time spoof must alarm on gps_time_offset"
        store.close()


class TestCli:
    def test_build_monitor_from_sim_args_wires_a_runnable_monitor(self):
        from atri_sangam.runner.cli import build_args, build_monitor

        args = build_args([
            "--source", "sim", "--scenario", "clean", "--sim-duration", "5",
            "--lat", "51.5", "--lon", "0.0", "--alt-m", "10", "--db", ":memory:",
        ])
        mon, store = build_monitor(args)
        mon.start()
        assert mon.source_exhausted.wait(timeout=5.0)
        mon.stop()
        assert len(store.samples(CH_GPS_TIME)) == 5
        store.close()

    def test_rejects_unknown_scenario(self):
        from atri_sangam.runner.cli import build_args, build_monitor
        from atri_sangam.exceptions import ConfigError

        args = build_args([
            "--source", "sim", "--scenario", "nope",
            "--lat", "51.5", "--lon", "0.0",
        ])
        with pytest.raises(ConfigError):
            build_monitor(args)

    def test_help_documents_both_max_half_width_flags(self, capsys):
        # The help text is this branch's entire risk disclosure -- nothing
        # else pins the stated defaults or the bridging "raise it only if"
        # guidance shared by both flags. Either help string could be deleted,
        # or its stated default changed to a wrong number, with the rest of
        # the suite green.
        from atri_sangam.runner.cli import build_args

        with pytest.raises(SystemExit) as exc_info:
            build_args(["--help"])
        assert exc_info.value.code == 0
        help_text = capsys.readouterr().out
        # argparse wraps help text to terminal width, so a phrase can be
        # split across lines by whitespace (including a newline). Collapse
        # all whitespace runs to a single space before matching, so the
        # assertions don't depend on the terminal width pytest happens to
        # run under.
        normalized = " ".join(help_text.split())

        assert "--ntp-max-half-width-s" in normalized
        assert "--roughtime-max-half-width-s" in normalized
        assert "default 1.0" in normalized
        assert "default 2.0" in normalized
        assert normalized.count("raise it only if a legitimately slow") == 2


class TestNtpWiring:
    BASE = ["--source", "sim", "--scenario", "clean", "--lat", "51.5",
            "--lon", "0.0", "--db", ":memory:"]

    def test_no_ntp_server_disables_ntp(self):
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(self.BASE))
        assert mon._ntp is None
        store.close()

    def test_one_ntp_server_uses_single_collector(self):
        from atri_sangam.collectors.ntp import NtpCollector
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(
            build_args(self.BASE + ["--ntp-server", "pool.ntp.org"])
        )
        assert isinstance(mon._ntp, NtpCollector)
        store.close()

    def test_two_plus_servers_use_consensus(self):
        from atri_sangam.collectors.ntp_consensus import MultiNtpCollector
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(
            build_args(self.BASE + ["--ntp-server", "a", "--ntp-server", "b", "--ntp-server", "c"])
        )
        assert isinstance(mon._ntp, MultiNtpCollector)
        store.close()

    def test_min_agreement_out_of_range_raises(self):
        from atri_sangam.exceptions import ConfigError
        from atri_sangam.runner.cli import build_args, build_monitor

        args = build_args(
            self.BASE + ["--ntp-server", "a", "--ntp-server", "b", "--ntp-min-agreement", "5"]
        )
        with pytest.raises(ConfigError):
            build_monitor(args)

    def test_the_max_half_width_flag_reaches_the_collector(self):
        # The 15 builder-level tests all call _build_ntp_collector directly,
        # so nothing covered build_monitor's call site. Deleting the argument
        # there, or swapping it with the Roughtime one, left the whole suite
        # green while the flag did nothing for real CLI users.
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(
            build_args(
                self.BASE
                + ["--ntp-server", "a", "--ntp-server", "b",
                   "--ntp-max-half-width-s", "3.0"]
            )
        )
        assert mon._ntp._max_half_width_s == 3.0
        store.close()

    def test_omitting_the_max_half_width_flag_leaves_the_default(self):
        from atri_sangam.collectors.ntp_consensus import DEFAULT_MAX_HALF_WIDTH_S
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(
            build_args(self.BASE + ["--ntp-server", "a", "--ntp-server", "b"])
        )
        assert mon._ntp._max_half_width_s == DEFAULT_MAX_HALF_WIDTH_S
        store.close()


class _StubWwvbCollector:
    """WwvbCollector double: yields preset samples, then raises CollectorTimeout."""

    def __init__(self, samples):
        self._samples = list(samples)
        self.closed = False

    def collect(self):
        from atri_sangam.exceptions import CollectorTimeout

        if self._samples:
            return self._samples.pop(0)
        raise CollectorTimeout("edge stream ended")

    def close(self):
        self.closed = True


class TestWwvbRunner:
    def test_wwvb_step_ingests_sample(self):
        from atri_sangam.models import CH_WWVB_TIME

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        mon._wwvb = _StubWwvbCollector([Sample(CH_WWVB_TIME, 1000.0, 0.4)])
        mon._wwvb_step()
        assert engine.status()[CH_WWVB_TIME]["samples"] == 1

    def test_wwvb_step_swallows_collector_error(self):
        from atri_sangam.exceptions import NtpQueryError

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)

        class _Failing:
            def collect(self):
                raise NtpQueryError("boom")

        mon._wwvb = _Failing()
        mon._wwvb_step()  # must not raise
        assert engine.status() == {}

    def test_wwvb_thread_drains_and_exhausts(self):
        from atri_sangam.models import CH_WWVB_TIME

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        mon._wwvb = _StubWwvbCollector(
            [Sample(CH_WWVB_TIME, 1000.0, 0.4), Sample(CH_WWVB_TIME, 1060.0, 0.4)]
        )
        mon.start()
        assert mon.wwvb_exhausted.wait(timeout=5.0)
        mon.stop()
        assert engine.status()[CH_WWVB_TIME]["samples"] == 2


class TestRoughtimeRunner:
    def test_roughtime_step_ingests_sample(self):
        from atri_sangam.models import CH_ROUGHTIME_TIME

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        mon._roughtime = _StubCollector(Sample(CH_ROUGHTIME_TIME, 1000.0, 0.003))
        mon._roughtime_step()
        assert engine.status()[CH_ROUGHTIME_TIME]["samples"] == 1

    def test_roughtime_step_swallows_collector_error(self):
        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        mon._roughtime = _FailingCollector(CollectorTimeout("roughtime down"))
        mon._roughtime_step()  # must not raise
        assert engine.status() == {}

    def test_roughtime_step_noop_when_disabled(self):
        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        assert mon._roughtime is None
        mon._roughtime_step()  # must not raise
        assert engine.status() == {}

    def test_roughtime_thread_spawned_only_when_enabled(self):
        from atri_sangam.models import CH_ROUGHTIME_TIME

        engine = DiscrepancyEngine(MonitorConfig(site=SITE))
        _, mon = build(engine=engine)
        mon._roughtime = _StubCollector(Sample(CH_ROUGHTIME_TIME, 1000.0, 0.003))
        mon.start()
        try:
            names = {t.name for t in mon._threads}
            assert "roughtime" in names
        finally:
            mon.stop()
        # at least one poll happened within the 0.01s cadence before stop
        assert engine.status()[CH_ROUGHTIME_TIME]["samples"] >= 1


class TestWwvbCli:
    def test_no_wwvb_flag_disables_wwvb(self):
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(
            [
                "--source", "sim", "--scenario", "clean",
                "--lat", "51.5", "--lon", "0.0", "--db", ":memory:",
            ]
        ))
        assert mon._wwvb is None
        store.close()

    def test_wwvb_edge_source_wires_collector(self, tmp_path):
        from atri_sangam.collectors.wwvb import WwvbCollector
        from atri_sangam.runner.cli import build_args, build_monitor

        edge_file = tmp_path / "edges.txt"
        edge_file.write_text("1000.0 1\n1000.2 0\n")
        mon, store = build_monitor(build_args([
            "--source", "sim", "--scenario", "clean", "--lat", "51.5", "--lon", "0.0",
            "--db", ":memory:", "--wwvb-edge-source", str(edge_file),
        ]))
        assert isinstance(mon._wwvb, WwvbCollector)
        mon._wwvb.close()  # lazy open means edges() was never called: safe no-op
        store.close()

    def test_missing_wwvb_edge_source_path_raises_config_error(self, tmp_path):
        from atri_sangam.exceptions import ConfigError
        from atri_sangam.runner.cli import build_args, build_monitor

        missing = tmp_path / "does-not-exist.edges"
        args = build_args([
            "--source", "sim", "--scenario", "clean", "--lat", "51.5", "--lon", "0.0",
            "--db", ":memory:", "--wwvb-edge-source", str(missing),
        ])
        with pytest.raises(ConfigError):
            build_monitor(args)


class TestRoughtimeCli:
    BASE = ["--source", "sim", "--scenario", "clean", "--lat", "51.5",
            "--lon", "0.0", "--db", ":memory:"]
    KEY = "gD63hSj3ScS+wuOeGrubXlq35N1c5Lby/S+T7MNTjxo="  # decodes to 32 bytes

    def test_no_roughtime_server_disables_channel(self):
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(self.BASE))
        assert mon._roughtime is None
        store.close()

    def test_server_and_pubkey_wire_collector(self):
        # Building the collector resolves the Ed25519 verifier eagerly (fail-fast),
        # so this happy path needs the optional [roughtime] extra. CI runs without
        # it — skip there, matching the guard used in test_roughtime.py. The
        # fail-fast tests below need no extra (they raise before default_verify()).
        pytest.importorskip("cryptography")
        from atri_sangam.collectors.roughtime import RoughtimeCollector
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(
            self.BASE + ["--roughtime-server", "roughtime.example.org",
                         "--roughtime-pubkey", self.KEY]
        ))
        assert isinstance(mon._roughtime, RoughtimeCollector)
        store.close()

    def test_server_without_pubkey_raises(self):
        from atri_sangam.exceptions import ConfigError
        from atri_sangam.runner.cli import build_args, build_monitor

        args = build_args(self.BASE + ["--roughtime-server", "roughtime.example.org"])
        with pytest.raises(ConfigError):
            build_monitor(args)

    def test_bad_base64_pubkey_raises(self):
        from atri_sangam.exceptions import ConfigError
        from atri_sangam.runner.cli import build_args, build_monitor

        args = build_args(self.BASE + ["--roughtime-server", "r.example.org",
                                       "--roughtime-pubkey", "not!base64!"])
        with pytest.raises(ConfigError):
            build_monitor(args)

    def test_wrong_length_pubkey_raises(self):
        import base64

        from atri_sangam.exceptions import ConfigError
        from atri_sangam.runner.cli import build_args, build_monitor

        short = base64.b64encode(b"tooshort").decode()  # 8 bytes, not 32
        args = build_args(self.BASE + ["--roughtime-server", "r.example.org",
                                       "--roughtime-pubkey", short])
        with pytest.raises(ConfigError):
            build_monitor(args)

    def test_the_max_half_width_flag_reaches_the_collector(self, monkeypatch):
        # Roughtime twin of TestNtpWiring's flag test: nothing exercised
        # build_monitor's Roughtime call site, so deleting the argument there,
        # or swapping it with the NTP one, left the whole suite green. Uses
        # 4.0 (not the NTP test's 3.0) so a swap between the two channels
        # goes red rather than passing by coincidence.
        #
        # build_monitor's Roughtime call has no verify= injection point (see
        # _build_roughtime_collector's verify=None default): it resolves a
        # verifier itself via a function-local import of default_verify().
        # Monkeypatching that module attribute stands in for a real Ed25519
        # verifier, so this test runs without the optional [roughtime] extra
        # (and therefore under CI, which doesn't install it).
        monkeypatch.setattr(
            "atri_sangam.collectors.roughtime_ed25519.default_verify",
            lambda: (lambda *_: True),
        )
        from atri_sangam.runner.cli import build_args, build_monitor

        # Two servers, so build_monitor wires a MultiRoughtimeCollector — the
        # single-server RoughtimeCollector has no _max_half_width_s at all.
        mon, store = build_monitor(build_args(
            self.BASE + ["--roughtime-server", "a.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-server", "b.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-max-half-width-s", "4.0"]
        ))
        assert mon._roughtime._max_half_width_s == 4.0
        store.close()

    def test_omitting_the_flag_leaves_the_collector_default(self, monkeypatch):
        # Roughtime twin of TestNtpWiring's omission test: the design's
        # central property (each default is stated once, in the collector)
        # was tested for NTP and untested for Roughtime — a CLI default of
        # 1.0 instead of 2.0 left the whole suite green. Goes through
        # build_args -> build_monitor with the flag absent, matching the NTP
        # test's route rather than calling _build_roughtime_collector directly.
        monkeypatch.setattr(
            "atri_sangam.collectors.roughtime_ed25519.default_verify",
            lambda: (lambda *_: True),
        )
        from atri_sangam.collectors.roughtime_consensus import DEFAULT_MAX_HALF_WIDTH_S
        from atri_sangam.runner.cli import build_args, build_monitor

        # Two servers, so build_monitor wires a MultiRoughtimeCollector — the
        # single-server RoughtimeCollector has no _max_half_width_s at all.
        mon, store = build_monitor(build_args(
            self.BASE + ["--roughtime-server", "a.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-server", "b.example.org",
                         "--roughtime-pubkey", self.KEY]
        ))
        assert mon._roughtime._max_half_width_s == DEFAULT_MAX_HALF_WIDTH_S
        store.close()

    def test_the_max_radius_flag_reaches_the_collector(self, monkeypatch):
        # Without this flag, a server whose SIGNED RADIUS exceeds the
        # default 10s bound cannot be rescued by raising
        # --roughtime-max-half-width-s alone -- that flag covers the
        # round-trip term, not the signed claim. Uses 7.0 -- distinct from
        # the width test's 4.0 -- so forwarding one into the other's slot
        # goes red.
        monkeypatch.setattr(
            "atri_sangam.collectors.roughtime_ed25519.default_verify",
            lambda: (lambda *_: True),
        )
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(
            self.BASE + ["--roughtime-server", "a.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-server", "b.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-max-radius-s", "7.0"]
        ))
        assert mon._roughtime._max_radius_s == 7.0
        store.close()

    def test_omitting_the_max_radius_flag_leaves_the_default(self, monkeypatch):
        # Asserted against the constant, not a literal, so a hardcoded
        # argparse default cannot drift from the collector's.
        from atri_sangam.collectors.roughtime_consensus import DEFAULT_MAX_RADIUS_S

        monkeypatch.setattr(
            "atri_sangam.collectors.roughtime_ed25519.default_verify",
            lambda: (lambda *_: True),
        )
        from atri_sangam.runner.cli import build_args, build_monitor

        mon, store = build_monitor(build_args(
            self.BASE + ["--roughtime-server", "a.example.org",
                         "--roughtime-pubkey", self.KEY,
                         "--roughtime-server", "b.example.org",
                         "--roughtime-pubkey", self.KEY]
        ))
        assert mon._roughtime._max_radius_s == DEFAULT_MAX_RADIUS_S
        store.close()


class _SlowCloseWwvbCollector:
    """WwvbCollector double whose close() would block for a long time.

    Mirrors a file-backed EdgeRecordSource close hanging on a buffered-reader
    lock while the reader thread is blocked in readline(). Monitor.stop() must
    not call this, so stop() must return quickly regardless.
    """

    def collect(self):
        raise CollectorTimeout("edge stream ended")  # thread exits immediately

    def close(self):
        time.sleep(30)


class TestMonitorStopDoesNotHangOnWwvbClose:
    def test_stop_returns_quickly_even_if_wwvb_close_would_block(self):
        _, mon = build()
        mon._wwvb = _SlowCloseWwvbCollector()
        mon.start()
        assert mon.wwvb_exhausted.wait(timeout=5.0)
        started = time.monotonic()
        mon.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, (
            f"stop() took {elapsed}s — Monitor.stop() must not call the WWVB close()"
        )


class TestRoughtimeIngestion:
    """`_roughtime_step` must handle both collector shapes.

    The consensus collector returns a ``list[Sample]``; the single-server one
    returns a bare ``Sample`` (covered by TestRoughtimeRunner already). A
    failed consensus round can still carry integrity evidence — chiefly a
    verify-failure count — on ``RoughtimeConsensusError.samples``, and that
    evidence must be persisted rather than only logged.
    """

    def test_list_returning_collector_ingests_every_sample(self):
        from atri_sangam.models import (
            CH_ROUGHTIME_SPREAD,
            CH_ROUGHTIME_TIME,
            CH_ROUGHTIME_VERIFY_FAIL,
        )

        store = SqliteStore(":memory:")
        engine = DiscrepancyEngine(MonitorConfig(site=SITE), store=store)
        collector = _StubCollector(
            [
                Sample(CH_ROUGHTIME_TIME, 100.0, 0.01),
                Sample(CH_ROUGHTIME_SPREAD, 100.0, 0.002),
                Sample(CH_ROUGHTIME_VERIFY_FAIL, 100.0, 0.0),
            ]
        )
        _, mon = build(engine=engine, roughtime_collector=collector)

        mon._roughtime_step()

        assert set(store.channels()) == {
            CH_ROUGHTIME_TIME, CH_ROUGHTIME_SPREAD, CH_ROUGHTIME_VERIFY_FAIL,
        }

    def test_failed_round_still_persists_its_evidence(self):
        from atri_sangam.exceptions import RoughtimeConsensusError
        from atri_sangam.models import CH_ROUGHTIME_VERIFY_FAIL

        store = SqliteStore(":memory:")
        engine = DiscrepancyEngine(MonitorConfig(site=SITE), store=store)
        collector = _FailingCollector(
            RoughtimeConsensusError(
                "all servers forged",
                samples=(Sample(CH_ROUGHTIME_VERIFY_FAIL, 100.0, 3.0),),
            )
        )
        _, mon = build(engine=engine, roughtime_collector=collector)

        mon._roughtime_step()  # must not raise

        assert store.channels() == [CH_ROUGHTIME_VERIFY_FAIL]
        assert store.samples(CH_ROUGHTIME_VERIFY_FAIL)[0].value == 3.0


class TestStatePublishing:
    """The staleness sweep is where engine state reaches the store for viewers."""

    def test_staleness_step_publishes_status_and_thresholds(self):
        from atri_sangam.runner.publisher import StatusPublisher

        store = SqliteStore(":memory:")
        engine = DiscrepancyEngine(MonitorConfig(site=SITE), store=store)
        engine.ingest(Sample(CH_GPS_TIME, 10.0, 0.0))
        publisher = StatusPublisher(
            store, MonitorConfig(site=SITE), time_func=lambda: 11.0
        )
        _engine, mon = build(engine, publisher=publisher)

        mon._staleness_step(11.0)

        assert [s.channel for s in store.channel_statuses()] == [CH_GPS_TIME]
        assert [t.channel for t in store.channel_thresholds()] == [CH_GPS_TIME]

    def test_publishing_is_optional(self):
        # A Monitor built without a publisher must behave exactly as before.
        _engine, mon = build()
        mon._staleness_step(11.0)  # must not raise

    def test_cli_publishes_configured_thresholds_at_startup(self):
        """Bands for configured channels must exist before the first sample."""
        from atri_sangam.runner.cli import build_args, build_monitor

        args = build_args([
            "--source", "sim", "--scenario", "clean", "--sim-duration", "1",
            "--lat", "51.5", "--lon", "0.0", "--db", ":memory:",
        ])
        _mon, store = build_monitor(args)

        published = {t.channel: t for t in store.channel_thresholds()}
        expected = MonitorConfig(site=SITE).detectors
        assert set(published) == set(expected)
        for channel, detector in expected.items():
            assert published[channel].step_threshold == detector.step.threshold
            assert published[channel].step_target == detector.step.target
        store.close()

    def test_cn0_channels_are_published_on_first_appearance_with_their_target(self):
        """C/N0 channels are resolved by the *_cn0_spread suffix rule, not by a
        `detectors` entry, so they cannot be known at startup — which
        constellations exist is only discoverable from data. Their target is
        6.0, so a band drawn around 0 would be wrong by 6 dB-Hz.
        """
        from atri_sangam.runner.publisher import StatusPublisher

        config = MonitorConfig(site=SITE)
        assert "gps_cn0_spread" not in config.detectors  # pins the suffix rule

        store = SqliteStore(":memory:")
        StatusPublisher(store, config).publish_thresholds(["gps_cn0_spread"])

        published = store.channel_thresholds()[0]
        expected = config.detector_for("gps_cn0_spread")
        assert published.step_target == expected.step.target
        assert published.step_target != 0.0
        assert published.step_threshold == expected.step.threshold


class TestNtpMaxHalfWidthFlag:
    """The CLI can raise or lower the interval-width bound.

    Without this, a site whose round-trip delays exceed the built-in 1.0s
    bound loses the whole channel: every server dropped, a consensus error
    every round, and no remedy short of editing the source.
    """

    def _fakes(self):
        # The third server's 3.0s delay gives a 1.5s half-width, past the
        # 1.0s default but inside a raised 2.0s bound. Its offset differs
        # from the others on purpose: with identical offsets the consensus
        # would be 5.0 whether it was counted or dropped, and the test would
        # observe nothing.
        from test_ntp_consensus import FakeClient

        return [
            FakeClient(5.0, delay=0.02, server="fast-a"),
            FakeClient(5.0, delay=0.02, server="fast-b"),
            FakeClient(5.5, delay=3.0, server="slow"),
        ]

    def test_omitting_the_flag_leaves_the_collector_default(self):
        from atri_sangam.collectors.ntp_consensus import DEFAULT_MAX_HALF_WIDTH_S
        from atri_sangam.runner.cli import _build_ntp_collector

        collector = _build_ntp_collector(["a.example", "b.example"], None)
        assert collector._max_half_width_s == DEFAULT_MAX_HALF_WIDTH_S

    def test_the_flag_changes_which_servers_are_counted(self):
        # The assertion that matters. Checking the attribute alone would pass
        # against a collector that stores the value and ignores it.
        from atri_sangam.runner.cli import _build_ntp_collector

        at_default = _build_ntp_collector(["a.example", "b.example", "c.example"], None)
        at_default._clients = self._fakes()
        at_default._time = lambda: 1000.0
        _, spread = at_default.collect()
        assert spread.value == pytest.approx(0.0, abs=1e-9)  # slow server dropped

        raised = _build_ntp_collector(
            ["a.example", "b.example", "c.example"], None, max_half_width_s=2.0
        )
        raised._clients = self._fakes()
        raised._time = lambda: 1000.0
        _, spread = raised.collect()
        assert spread.value == pytest.approx(0.5, abs=1e-9)  # slow server counted

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("inf"), float("nan")])
    def test_an_invalid_bound_fails_at_startup(self, bad):
        from atri_sangam.runner.cli import _build_ntp_collector

        with pytest.raises(ConfigError):
            _build_ntp_collector(["a.example", "b.example"], None, max_half_width_s=bad)

    def test_a_single_server_ignores_the_flag(self):
        # One server builds the single-server collector, which performs no
        # intersection and has no width bound. Same as --ntp-min-agreement.
        from atri_sangam.collectors.ntp import NtpCollector
        from atri_sangam.runner.cli import _build_ntp_collector

        collector = _build_ntp_collector(["only.example"], None, max_half_width_s=9.0)
        assert isinstance(collector, NtpCollector)
