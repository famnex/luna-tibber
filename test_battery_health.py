import csv
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from audit import Journal
from battery_health import BatteryHealth, DEFAULTS, Discharge, confirmed_level, estimate
from luna import DEFAULT, Huawei, validate


def sample(soc, discharge=None, charge=0, power=-984, temperature=24):
    data = {'soc': soc, 'battery_power_w': power}
    if discharge is not None:
        data['battery_health'] = {'discharge_kwh': discharge, 'charge_kwh': charge,
                                  'temperature_c': temperature, 'min_soc': 5, 'max_soc': 100}
    return data


def cycle_samples():
    for index in range(101):
        # 100→5 %, 8.2 kWh over 500 minutes.
        yield index * 300, sample(100 - .95 * index, 10 + round(.082 * index, 2))
    yield 30300, sample(5.2, 18.2, .08, 984)


class DischargeTests(unittest.TestCase):
    def test_reference_example_with_checkpoint(self):
        detector = Discharge()
        for stamp, data in cycle_samples():
            result = detector.observe(stamp, data, 10)
            if stamp == 15000:
                detector = Discharge(detector.checkpoint())
        self.assertAlmostEqual(result['capacity_kwh'], 8.63158, places=5)
        self.assertAlmostEqual(result['soh_pct'], 86.3158, places=4)
        self.assertAlmostEqual(result['energy_kwh'], 8.2)
        self.assertEqual((result['quality'], result['temperature_c']), (1, 24))
        self.assertIsNone(detector.observe(30600, sample(5.5, 18.2, .12, 984), 10))

    def test_sparse_legacy_gap_does_not_invent_energy(self):
        detector = Discharge()
        for stamp, data in [(0, sample(100)), (3600, sample(5)), (7200, sample(6, power=500))]:
            self.assertIsNone(detector.observe(stamp, data, 10))

    def test_contiguous_legacy_power_is_lower_quality(self):
        detector = Discharge()
        for index in range(501):
            detector.observe(index * 60, sample(100 - .19 * index), 10)
        result = detector.observe(30060, sample(5, power=250), 10)
        self.assertAlmostEqual(result['energy_kwh'], 8.2)
        self.assertEqual((result['source'], result['quality']), ('power', .45 * .85))

    def test_rejects_resets_gaps_soc_jumps_and_mixed_counters(self):
        events = list(cycle_samples())
        for title, stamp, replacement in (
            ('gap', 17000, events[50][1]),
            ('charge reset', 15000, sample(52.5, 14.1, 0)),
            ('discharge reset', 15000, sample(52.5, 1)),
            ('jump', 15000, sample(22, 14.1)),
            ('mixed', 15000, sample(52.5, 14.1, .02)),
        ):
            with self.subTest(title=title):
                detector = Discharge()
                for time, data in events[:50]:
                    if title == 'charge reset':
                        data = dict(data, battery_health=dict(data['battery_health'], charge_kwh=1))
                    detector.observe(time, data, 10)
                # The mixed run or gap cannot produce the original 95-point measurement.
                self.assertIsNone(detector.observe(stamp, replacement, 10))
                self.assertIsNone(detector.active)

    def test_shorter_warm_cycle_gets_lower_weight_and_idle_closes(self):
        detector = Discharge()
        for index in range(91):
            detector.observe(index * 300, sample(70 - index / 2, 10 + .04 * index,
                                                 power=-480, temperature=40), 10)
        for index in range(91, 97):
            result = detector.observe(index * 300, sample(25, 13.6, power=0, temperature=40), 10)
        self.assertAlmostEqual(result['capacity_kwh'], 8.0)
        self.assertLess(result['quality'], .3)

    def test_aggregate_requires_repeats_and_prefers_counter(self):
        def row(capacity, quality=1, source='counter'):
            return dict(capacity_kwh=capacity, quality=quality, source=source)
        self.assertIsNone(estimate([row(8.6)], 10)['soh_pct'])
        rows = [row(4.5, .4, 'power'), row(8.5), row(8.6), row(8.8)]
        summary = estimate(rows, 10)
        self.assertEqual((summary['soh_pct'], summary['loss_kwh'], summary['reliability']), (86, 1.4, 'hoch'))
        self.assertEqual(summary['spread_pct'], 1.0)

    def test_alert_confirmation_checks_depth_agreement_and_recency(self):
        rows = [dict(capacity_kwh=6.7, quality=.9, source='counter', end=100)] * 3
        self.assertEqual(confirmed_level(rows, DEFAULTS, 101), 3)
        self.assertIsNone(confirmed_level(rows[:2], DEFAULTS, 101))
        self.assertIsNone(confirmed_level(rows, DEFAULTS, 100 + 31 * 86400))
        self.assertIsNone(confirmed_level([dict(rows[0], quality=.6), *rows[1:]], DEFAULTS, 101))
        self.assertIsNone(confirmed_level([dict(rows[0], capacity_kwh=8), *rows[1:]], DEFAULTS, 101))
        self.assertEqual(confirmed_level([dict(row, capacity_kwh=6.95) for row in rows], DEFAULTS, 101), 2)

    def test_invalid_warning_order(self):
        with self.assertRaises(ValueError):
            validate(dict(DEFAULT, soh_warning_pct=73))


class PersistenceTests(unittest.TestCase):
    def test_backfill_restart_idempotence_device_filter_and_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            journal = Journal(folder)
            config = dict(DEFAULT, expected_serial='unit')
            now = datetime.now(timezone.utc).timestamp() - 31000
            for stamp, data in cycle_samples():
                journal.record(config, dict(data, event='snapshot', time=datetime.fromtimestamp(now+stamp, timezone.utc).isoformat()))
            health = BatteryHealth(folder)
            health.update(journal, config)
            health = BatteryHealth(folder)
            health.update(journal, config)
            self.assertEqual(health.summary(config)['measurements'], 1)
            self.assertIsNone(health.summary(config)['soh_pct'])
            self.assertEqual(health.summary(dict(config, expected_serial='new'))['measurements'], 0)
            rows = list(csv.reader(health.csv(config).decode('utf-8-sig').splitlines()))
            self.assertEqual(len(rows), 2)
            self.assertAlmostEqual(float(rows[1][4]), 8.2)

    def test_reads_earlier_legacy_archive_once_and_skips_equivalent_journal_period(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            archive = folder / 'history.sqlite3'
            config = dict(DEFAULT, expected_serial='unit')
            journal = Journal(folder)
            end = datetime.now(timezone.utc).timestamp() - 600
            with sqlite3.connect(archive) as db:
                db.execute('CREATE TABLE samples (time REAL PRIMARY KEY, soc REAL, power REAL)')
                for start in (end - 70000, end - 31000):
                    db.executemany('INSERT INTO samples VALUES (?,?,?)',
                                   [(start+i*60, 100-.19*i, -984) for i in range(501)])
                    db.execute('INSERT INTO samples VALUES (?,?,?)', (start+30060, 5, 400))
            before = archive.read_bytes()
            journal.record(config, dict(sample(100), event='snapshot',
                                        time=datetime.fromtimestamp(end-31000, timezone.utc).isoformat()))
            health = BatteryHealth(folder)
            health.backfill_legacy(journal, config)
            health.backfill_legacy(journal, config)
            self.assertEqual(archive.read_bytes(), before)
            rows = health.rows(config)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['source'], 'power')

    def test_throughput_survives_restart_and_reports_counter_drop(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            config = dict(DEFAULT, expected_serial='unit')
            journal = Journal(folder)
            health = BatteryHealth(folder)
            self.assertIsNone(health.summary(config)['throughput'])

            def record(minutes, data):
                stamp = datetime.fromtimestamp(1800000000 + minutes * 60, timezone.utc).isoformat()
                journal.record(config, dict(data, time=stamp, event='snapshot'))

            record(0, sample(50, discharge=5000, charge=5500))
            health.update(journal, config)
            counters = BatteryHealth(folder).summary(config)['throughput']
            self.assertEqual((counters['equivalent_cycles'], counters['charge_kwh']), (500, 5500))
            self.assertEqual(health.summary(dict(config, soh_nominal_kwh=20))['throughput']['equivalent_cycles'], 250)
            self.assertIsNone(health.summary(dict(config, expected_serial='other'))['throughput'])

            # Simulate an existing install with a processed journal and no saved counter snapshot.
            with health.connect() as db:
                db.execute("DELETE FROM state WHERE key LIKE 'energy:%'")
            health.update(journal, config)
            self.assertEqual(health.summary(config)['throughput'], counters)

            record(5, sample(50))
            health.update(journal, config)
            self.assertEqual(health.summary(config)['throughput'], counters)
            record(10, sample(48, discharge=3, charge=10))
            health.update(journal, config)
            counters = health.summary(config)['throughput']
            self.assertEqual(counters['equivalent_cycles'], .3)
            self.assertTrue(counters['reset_detected'])

    def test_warning_is_persistent_and_retries_when_push_unavailable(self):
        from battery_health import device_key
        import json
        with tempfile.TemporaryDirectory() as directory:
            config = dict(DEFAULT, expected_serial='unit')
            health = BatteryHealth(Path(directory))
            health.initialize()
            with health.connect() as db:
                for index in range(3):
                    row = dict(capacity_kwh=6.7, quality=1, source='counter', end=100 + index)
                    db.execute('INSERT INTO cycles VALUES (?,?,?,?)',
                               (device_key('unit'), index, row['end'], json.dumps(row)))
            send = Mock(side_effect=[False, True])
            health.warn(config, send, 105)
            health.warn(config, send, 106)
            BatteryHealth(Path(directory)).warn(config, send, 107)
            self.assertEqual(send.call_count, 2)
            self.assertIn('Enpal', send.call_args.args[2])


class MeasurementDayTests(unittest.TestCase):
    def test_calendar_window_accounts_for_dst(self):
        from datetime import date
        from zoneinfo import ZoneInfo
        from battery_health import day_window
        zone = ZoneInfo('Europe/Berlin')
        for day, expected in [(date(2026, 3, 29), 276), (date(2026, 10, 25), 300)]:
            start, end = day_window(day, zone)
            self.assertEqual((end - start) / 300, expected)

    def test_measured_day_preserves_samples_and_reports_only_after_midnight(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            config = dict(DEFAULT, expected_serial='unit', timezone='UTC')
            journal = Journal(folder)
            health = BatteryHealth(folder)
            start = datetime(2026, 11, 12, tzinfo=timezone.utc).timestamp()
            scheduled = health.plan_days(config, {'month_day': 12, 'date': '2026-11-12'}, start - 3600)
            self.assertFalse(scheduled)
            self.assertTrue(health.plan_days(config, now=start + 1))
            for index in range(288):
                phase = min(100, index) / 100
                data = sample(100 - 95 * phase, 10 + round(8.2 * phase, 2),
                              power=-984 if index <= 100 else 0)
                stamp = datetime.fromtimestamp(start + 300 * index, timezone.utc).isoformat()
                journal.record(config, dict(data, time=stamp, event='snapshot'))
            health.update(journal, config)
            health.finish_measurement_days(config, now=start + 86399)
            day = next(row for row in health.measurement_days(config)['days'] if row['date'] == '2026-11-12')
            self.assertIsNone(day['result'])
            health = BatteryHealth(folder)
            health.initialize()
            health.finish_measurement_days(config, now=start + 86461)
            day = next(row for row in health.measurement_days(config)['days'] if row['date'] == '2026-11-12')
            self.assertEqual(day['result']['soh_pct'], 86)
            self.assertEqual(day['result']['counter_samples'], 288)
            with health.connect() as db:
                db.execute("UPDATE measurement_days SET result=? WHERE day='2026-11-12'",
                           ('{"reason":"discharge"}',))
            health.finish_measurement_days(config, now=start + 86500)
            updated = next(row for row in health.measurement_days(config)['days'] if row['date'] == '2026-11-12')
            self.assertEqual(updated['result']['soh_pct'], 86)
            self.assertIsNone(health.summary(config)['soh_pct'])

    def test_combines_partial_discharges_with_two_missing_slots(self):
        import json
        from battery_health import measurement_result
        rows = []
        for i in range(288):
            if i in (10, 11):
                continue
            if i <= 25:
                data = sample(80-i, 10 + i*.08)
            elif i == 26:
                data = sample(80, 12, .4, power=3000)
            else:
                steps = min(i-27, 25)
                data = sample(80-steps, 12 + steps*.08, .4, power=-960 if i <= 52 else 0)
            rows.append((i*300, json.dumps(data)))
        result = measurement_result(rows, 288, 10, 86400)
        self.assertEqual((result['soh_pct'], result['suitable'], result['total_drop']), (80, 2, 50))
        self.assertEqual(result['counter_samples'], 286)

    def test_coverage_and_no_deep_discharge_are_explicit(self):
        import json
        from battery_health import measurement_result
        self.assertEqual(measurement_result([], 288, 10, 86400)['reason'], 'coverage')
        rows = [(i * 300, json.dumps(sample(80, 10, power=0))) for i in range(288)]
        self.assertEqual(measurement_result(rows, 288, 10, 86400)['reason'], 'discharge')


class RegisterTests(unittest.IsolatedAsyncioTestCase):
    async def test_optional_reads_keep_counters_when_temperature_is_unavailable(self):
        from huawei_solar import register_names as rn
        values = {rn.STORAGE_TOTAL_CHARGE: 42, rn.STORAGE_TOTAL_DISCHARGE: 34.21,
                  rn.STORAGE_CHARGING_CUTOFF_CAPACITY: 95, rn.STORAGE_DISCHARGING_CUTOFF_CAPACITY: 5}

        async def read(registers):
            if rn.STORAGE_UNIT_1_BATTERY_TEMPERATURE in registers:
                raise TimeoutError
            return {key: SimpleNamespace(value=values[key]) for key in registers}

        huawei = Huawei({'expected_serial': 'unit'})
        huawei.device = SimpleNamespace(batch_update=AsyncMock(side_effect=read))
        self.assertEqual(await huawei.battery_health_registers(rn),
                         dict(charge_kwh=42, discharge_kwh=34.21, min_soc=5, max_soc=95))
