"""Estimate usable capacity from completed, read-only battery observations."""

import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import math
import os
import sqlite3
import time
from zoneinfo import ZoneInfo

DEFAULTS = {
    'soh_nominal_kwh': 10.0,
    'soh_warning_pct': 80.0,
    'soh_approaching_pct': 75.0,
    'soh_replacement_pct': 70.0,
}
THRESHOLDS = ('soh_warning_pct', 'soh_approaching_pct', 'soh_replacement_pct')
COUNTER_GAP = 660
DAY_COUNTER_GAP = 960
DAY_MIN_DROP = 20
DAY_TOTAL_DROP = 45
DAY_RESULT_VERSION = 2
POWER_GAP = 90
IDLE_END = 1800
CHARGE_W = 50
COUNTER_STEP = 0.01
# Allow floating-point representation error around one register step.
COUNTER_EPSILON = 0.000001


def validate(config):
    for key in ('soh_nominal_kwh', *THRESHOLDS):
        if not finite(config[key], 1, 100):
            raise ValueError(f'Ungültiger Wert: {key} (Bereich 1 bis 100)')
    warning, approaching, replacement = (config[key] for key in THRESHOLDS)
    if not replacement < approaching < warning:
        raise ValueError('Die SoH-Warnschwellen müssen absteigend eingestellt sein.')


def finite(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def device_key(serial):
    return hashlib.sha256(serial.encode()).hexdigest() if serial else ''


def energy_totals(data, stamp, previous=None):
    counters = data.get('battery_health') or {}
    charge, discharge = (counters.get(key) for key in ('charge_kwh', 'discharge_kwh'))
    if not all(finite(value, 0, 42949672) for value in (charge, discharge)):
        return previous
    if previous and stamp <= previous['time']:
        return previous
    reset = bool(previous and (previous['reset_detected']
                 or charge < previous['charge_kwh'] - COUNTER_EPSILON
                 or discharge < previous['discharge_kwh'] - COUNTER_EPSILON))
    return dict(time=stamp, charge_kwh=charge, discharge_kwh=discharge, reset_detected=reset)


def weighted_median(values):
    ordered = sorted(values)
    half = sum(weight for _, weight in ordered) / 2
    total = 0
    for value, weight in ordered:
        total += weight
        if total >= half:
            return value


def discharge_depth_weight(drop):
    return 1.0 if drop >= 70 else min(0.79, (drop / 70) ** 2)


class Discharge:
    """One continuous descent, with a durable checkpoint between journal batches."""

    def __init__(self, state=None, *, measurement_day=False):
        self.measurement_day = measurement_day
        self.counter_gap = DAY_COUNTER_GAP if measurement_day else COUNTER_GAP
        self.state = state or {}
        self.previous = self.state.get('previous')
        self.active = self.state.get('active')
        self.counter_seen = self.state.get('counter_seen', False)

    def checkpoint(self):
        return dict(previous=self.previous, active=self.active, counter_seen=self.counter_seen)

    def observe(self, stamp, data, nominal):
        soc = data.get('soc')
        power = data.get('battery_power_w')
        if not finite(soc, 0, 100) or not finite(power, -30000, 30000):
            self.previous = self.active = None
            return None
        health = data.get('battery_health') or {}
        charge, discharge = health.get('charge_kwh'), health.get('discharge_kwh')
        counter = finite(charge, 0, 42949672) and finite(discharge, 0, 42949672)
        previous = self.previous
        if previous and stamp <= previous['time']:
            return None
        if self.counter_seen and not counter:
            # Frequent controller samples between counter reads can expose short charging.
            if power > CHARGE_W:
                self.previous = None
                if previous and stamp - previous['time'] <= self.counter_gap:
                    return self.finish(nominal)
                self.active = None
            elif previous and soc > previous['soc'] + 0.5:
                self.previous = None
                return self.break_segment(nominal)
            return None
        self.counter_seen |= counter
        sample = dict(time=stamp, soc=soc, power=power, charge=charge, discharge=discharge,
                      counter=counter, temperature=health.get('temperature_c'),
                      floor=health.get('min_soc'), ceiling=health.get('max_soc'))
        self.previous = sample
        if previous is None or previous['counter'] != counter:
            return self.break_segment(nominal)
        elapsed = stamp - previous['time']
        if elapsed > (self.counter_gap if counter else POWER_GAP):
            return self.break_segment(nominal)

        drop = previous['soc'] - soc
        if counter:
            charged = charge - previous['charge']
            energy = discharge - previous['discharge']
            if min(charged, energy) < -COUNTER_EPSILON or max(charged, energy) > 6000 * elapsed / 3_600_000 + 0.02:
                return self.break_segment(nominal)
            if charged > COUNTER_EPSILON and (energy > COUNTER_EPSILON or drop > 0.5):
                return self.break_segment(nominal)
        else:
            charged = 0
            energy = (max(0, -power) + max(0, -previous['power'])) * elapsed / 7_200_000

        for key in ('floor', 'ceiling'):
            if sample[key] is None:
                sample[key] = previous[key]
            elif previous[key] is not None and previous[key] != sample[key]:
                return self.break_segment(nominal)
        if charged > COUNTER_EPSILON or power > CHARGE_W:
            # End at the last clean endpoint, excluding the transition interval.
            return self.finish(nominal)
        if previous['power'] > CHARGE_W or drop < -0.5 or drop > (energy + 0.02) / (nominal * 0.35) * 100 + 1:
            return self.break_segment(nominal)

        if self.active is None:
            if energy < (COUNTER_STEP - COUNTER_EPSILON if counter else COUNTER_EPSILON):
                return None
            self.active = dict(start=previous, end=previous, energy=0.0, end_energy=0.0,
                               temperatures=0.0, temperature_count=0, extreme=False)
            self.add_temperature(previous['temperature'])
        active = self.active
        active['energy'] += max(0, energy)
        self.add_temperature(sample['temperature'])
        if soc < active['end']['soc'] - 0.05:
            active['end'] = sample
            active['end_energy'] = active['energy']
            active['end_temperatures'] = active['temperatures']
            active['end_temperature_count'] = active['temperature_count']
            active['end_extreme'] = active['extreme']
        if stamp - active['end']['time'] >= IDLE_END:
            return self.finish(nominal)
        return None

    def break_segment(self, nominal):
        # A bad interval breaks continuity. A messtag can retain the verified prefix.
        if self.measurement_day:
            return self.finish(nominal)
        self.active = None
        return None

    def add_temperature(self, temperature):
        if finite(temperature, -40, 80):
            self.active['temperatures'] += temperature
            self.active['temperature_count'] += 1
            self.active['extreme'] |= not 10 <= temperature <= 35

    def finish(self, nominal):
        active, self.active = self.active, None
        if not active:
            return None
        start, end = active['start'], active['end']
        drop = start['soc'] - end['soc']
        energy = active['end_energy']
        if drop < (DAY_MIN_DROP if self.measurement_day else 30):
            return None
        capacity = energy / (drop / 100)
        if not 0.35 * nominal <= capacity <= 1.2 * nominal:
            return None
        average_w = energy * 3_600_000 / (end['time'] - start['time'])
        count = active['end_temperature_count']
        # Missing temperature allows confirmation, extreme temperatures do not.
        quality = discharge_depth_weight(drop)
        if not start['counter']:
            quality *= 0.45
        if active['end_extreme'] or not 100 <= average_w <= 4000:
            quality *= 0.6
        if not count:
            quality *= 0.85
        return dict(start=start['time'], end=end['time'], start_soc=start['soc'], end_soc=end['soc'],
                    energy_kwh=energy, capacity_kwh=capacity, soh_pct=capacity / nominal * 100,
                    nominal_kwh=nominal, quality=quality, source='counter' if start['counter'] else 'power',
                    temperature_c=active['end_temperatures'] / count if count else None,
                    average_w=average_w, min_soc=start['floor'], max_soc=start['ceiling'])


def estimate(rows, nominal):
    # Limit the current estimate to recent cycles and prefer counter measurements.
    recent = rows[:12]
    counters = [row for row in recent if row['source'] == 'counter']
    used = counters if len(counters) >= 3 else recent
    values = [(row['capacity_kwh'], row['quality']) for row in used]
    center = weighted_median(values)
    spread = weighted_median([(abs(value - center), weight) for value, weight in values])
    weight = sum(w for _, w in values)
    enough = len(used) >= 3 and weight >= 1 and spread <= nominal * 0.1
    strong = sum(row['quality'] >= 0.8 for row in counters)
    return dict(capacity_kwh=round(center, 1) if enough else None,
                soh_pct=round(center / nominal * 100) if enough else None,
                loss_kwh=round(max(0, nominal - center), 1) if enough else None,
                loss_pct=round(max(0, 100 - center / nominal * 100)) if enough else None,
                spread_pct=round(spread / nominal * 100, 1) if len(used) >= 2 else None,
                reliability=('hoch' if strong >= 3 and spread <= nominal * 0.05 else 'eingeschränkt')
                if enough else 'unzureichend')


def confirmed_level(rows, config, now):
    latest = [row for row in rows
              if row['source'] == 'counter' and row['quality'] >= 0.8
              and 0 <= now - row['end'] <= 90 * 86400][:3]
    if len(latest) < 3 or now - latest[0]['end'] > 30 * 86400:
        return None
    values = [row['capacity_kwh'] / config['soh_nominal_kwh'] * 100 for row in latest]
    if max(values) - min(values) > 5:
        return None
    # Keep a margin for register quantization and approximation at the thresholds.
    return sum(max(values) + 1 < config[key] for key in THRESHOLDS)


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def day_window(day, zone):
    start = datetime.combine(day, datetime.min.time(), zone)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
    return start.timestamp(), end.timestamp()


def measurement_result(samples, expected, nominal, end):
    detector = Discharge(measurement_day=True)
    cycles = []
    counter_count = 0
    for stamp, raw in samples:
        data = json.loads(raw)
        counter_count += energy_totals(data, stamp) is not None
        cycle = detector.observe(stamp, data, nominal)
        if cycle:
            cycles.append(cycle)
    if detector.previous and end - detector.previous['time'] <= DAY_COUNTER_GAP:
        cycle = detector.finish(nominal)
        if cycle:
            cycles.append(cycle)
    qualified = []
    total_drop = 0
    for cycle in cycles:
        drop = cycle['start_soc'] - cycle['end_soc']
        depth_weight = discharge_depth_weight(drop)
        if cycle['source'] == 'counter' and cycle['quality'] >= .8 * depth_weight:
            qualified.append(cycle)
            total_drop += drop
    coverage = counter_count / expected
    center = weighted_median([(cycle['capacity_kwh'], cycle['quality']) for cycle in qualified])
    percentages = [cycle['soh_pct'] for cycle in qualified]
    if coverage < .8:
        reason = 'coverage'
    elif total_drop < DAY_TOTAL_DROP:
        reason = 'discharge'
    elif max(percentages) - min(percentages) > 8:
        reason = 'spread'
    else:
        reason = None
    return dict(version=DAY_RESULT_VERSION, samples=len(samples), counter_samples=counter_count, expected=expected,
                total_drop=round(total_drop, 1),
                suitable=len(qualified), reason=reason,
                capacity_kwh=round(center, 1) if reason is None else None,
                soh_pct=round(center / nominal * 100) if reason is None else None)


class BatteryHealth:
    def __init__(self, folder):
        self.path = folder / 'battery-health.sqlite3'
        self.error = ''
        self.ready = False

    def initialize(self):
        if self.ready:
            return
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS cycles (
                device TEXT, start REAL, end REAL, data TEXT NOT NULL,
                PRIMARY KEY (device, start));
                CREATE INDEX IF NOT EXISTS cycle_end ON cycles(device, end DESC);
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS measurement_days (
                    device TEXT, day TEXT, start REAL, end REAL, nominal REAL,
                    manual INTEGER NOT NULL, result TEXT, PRIMARY KEY (device, day));
                CREATE TABLE IF NOT EXISTS measurement_samples (
                    device TEXT, day TEXT, bucket INTEGER, time REAL, data TEXT NOT NULL, counter INTEGER,
                    PRIMARY KEY (device, day, bucket));''')
        os.chmod(self.path, 0o600)
        self.ready = True

    def connect(self):
        return sqlite3.connect(self.path, timeout=3)

    def plan_days(self, config, change=None, now=None):
        self.initialize()
        now = time.time() if now is None else now
        zone = ZoneInfo(config['timezone'])
        today = datetime.fromtimestamp(now, zone).date()
        device = device_key(config['expected_serial'])
        if not device:
            if change is not None:
                raise ValueError('Für Messtage zuerst den Wechselrichter einrichten.')
            return False
        key = 'measurement-month:' + device
        with self.connect() as db:
            if change is not None:
                monthly = change.get('month_day')
                if type(monthly) is not int or not 0 <= monthly <= 28:
                    raise ValueError('Ungültiger Monatstag. Wähle 1 bis 28 oder Aus.')
                manual = change.get('date', '')
                if manual:
                    if not isinstance(manual, str) or date.fromisoformat(manual).isoformat() != manual:
                        raise ValueError('Ungültiges Datum für den Messtag.')
                    manual = date.fromisoformat(manual)
                    if not today < manual <= today + timedelta(days=366):
                        raise ValueError('Wähle einen zukünftigen Kalendertag innerhalb eines Jahres.')
                db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, str(monthly)))
                db.execute('DELETE FROM measurement_days WHERE device=? AND start>? AND manual=0',
                           (device, now))
                if manual:
                    start, end = day_window(manual, zone)
                    db.execute('''INSERT INTO measurement_days VALUES (?,?,?,?,?,1,NULL)
                                  ON CONFLICT(device,day) DO UPDATE SET manual=1''',
                               (device, manual.isoformat(), start, end, config['soh_nominal_kwh']))
            else:
                row = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
                monthly = int(row[0]) if row else 0
            if monthly:
                first = today.replace(day=1)
                following = (first + timedelta(days=32)).replace(day=1)
                for month in (first, following):
                    day = month.replace(day=monthly)
                    start, end = day_window(day, zone)
                    if start >= now:
                        db.execute('INSERT OR IGNORE INTO measurement_days VALUES (?,?,?,?,?,0,NULL)',
                                   (device, day.isoformat(), start, end, config['soh_nominal_kwh']))
            return db.execute('''SELECT 1 FROM measurement_days
                                 WHERE device=? AND start<=? AND end>?''', (device, now, now)).fetchone() is not None

    def measurement_days(self, config):
        device = device_key(config['expected_serial'])
        with self.connect() as db:
            setting = db.execute('SELECT value FROM state WHERE key=?', ('measurement-month:' + device,)).fetchone()
            rows = db.execute('''SELECT day,start,end,result FROM measurement_days WHERE device=?
                                 ORDER BY CASE WHEN result IS NULL THEN 0 ELSE 1 END,
                                 CASE WHEN result IS NULL THEN start ELSE -start END LIMIT 24''', (device,))
            return dict(month_day=int(setting[0]) if setting else 0,
                        days=[dict(date=day, start=iso(start), end=iso(end), result=json.loads(result) if result else None)
                              for day, start, end, result in rows])

    def finish_measurement_days(self, config, now=None):
        device = device_key(config['expected_serial'])
        now = time.time() if now is None else now
        with self.connect() as db:
            days = db.execute('''SELECT day,start,end,nominal FROM measurement_days
                                 WHERE device=? AND end<=?
                                 AND COALESCE(json_extract(result, '$.version'), 0) < ?''',
                              (device, now - 60, DAY_RESULT_VERSION)).fetchall()
            for day, start, end, nominal in days:
                samples = db.execute('SELECT time,data FROM measurement_samples WHERE device=? AND day=? ORDER BY bucket',
                                     (device, day)).fetchall()
                result = measurement_result(samples, int((end-start)/300), nominal, end)
                db.execute('UPDATE measurement_days SET result=? WHERE device=? AND day=?',
                           (json.dumps(result), device, day))

    def update(self, journal, config):
        device = device_key(config['expected_serial'])
        if not device:
            return
        self.initialize()
        with self.connect() as db:
            row = db.execute("SELECT value FROM state WHERE key='cursor'").fetchone()
            cursor, old_device, state = json.loads(row[0]) if row else (0, device, None)
            detector = Discharge(state if device == old_device else None)
            totals_key = 'energy:' + device
            saved = db.execute('SELECT value FROM state WHERE key=?', (totals_key,)).fetchone()
            totals = json.loads(saved[0]) if saved else None
            # Page the journal by insertion order to limit locks, RAM and replay cost.
            with journal.connect() as source:
                records = source.execute(
                    "SELECT id,time,kind,job,data FROM events WHERE id>? ORDER BY id LIMIT 2000",
                    (cursor,)).fetchall()
                if cursor and not saved:
                    # Seed installations that already processed the journal before this card existed.
                    for stamp, raw in source.execute(
                        """SELECT time,data FROM events WHERE id<=? AND kind IN ('snapshot','decision')
                           AND json_extract(data, '$.battery_observation_device')=?
                           AND json_extract(data, '$.battery_health.discharge_kwh') IS NOT NULL
                           ORDER BY id DESC LIMIT 20""", (cursor, device)):
                        totals = energy_totals(json.loads(raw), stamp)
                        if totals is not None:
                            break
            original_totals = totals if saved else None
            days = db.execute('''SELECT day,start,end FROM measurement_days
                                 WHERE device=? AND result IS NULL AND start<=? ORDER BY start''',
                              (device, time.time())).fetchall()
            for cursor, stamp, kind, job, raw in records:
                if kind not in ('snapshot', 'decision', 'test_sample'):
                    continue
                data = json.loads(raw)
                recorded_device = data.get('battery_observation_device', device)
                if recorded_device != device:
                    detector = Discharge()
                    continue
                if job == 'charge-test' or kind == 'test_sample':
                    detector.observe(stamp, {}, config['soh_nominal_kwh'])
                    continue
                for day, start, end in days:
                    if start <= stamp < end and finite(data.get('soc'), 0, 100) and finite(data.get('battery_power_w'), -30000, 30000):
                        db.execute('''INSERT INTO measurement_samples VALUES (?,?,?,?,?,?)
                                      ON CONFLICT(device,day,bucket) DO UPDATE SET
                                      time=excluded.time,data=excluded.data,counter=excluded.counter
                                      WHERE excluded.counter>measurement_samples.counter''',
                                   (device, day, int((stamp-start)/300), stamp,
                                    json.dumps({key: data.get(key) for key in ('soc','battery_power_w','battery_health')}),
                                    int(energy_totals(data, stamp) is not None)))
                totals = energy_totals(data, stamp, totals)
                cycle = detector.observe(stamp, data, config['soh_nominal_kwh'])
                if cycle:
                    self.store_cycle(db, device, cycle)
            if not saved or totals != original_totals:
                db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (totals_key, json.dumps(totals)))
            db.execute("INSERT OR REPLACE INTO state VALUES ('cursor',?)",
                       (json.dumps((cursor, device, detector.checkpoint())),))
            return len(records) == 2000

    def backfill_legacy(self, journal, config):
        """Read the pre-journal archive once, without reusing overlapping samples."""
        device = device_key(config['expected_serial'])
        archive = self.path.with_name('history.sqlite3')
        if not device or not archive.is_file():
            return False
        self.initialize()
        with self.connect() as db:
            row = db.execute("SELECT value FROM state WHERE key='legacy'").fetchone()
            if row:
                owner, cursor, end, state, done = json.loads(row[0])
                if done or owner != device:
                    return False
            else:
                with journal.connect() as source:
                    earliest = source.execute(
                        "SELECT MIN(time) FROM events WHERE kind IN ('snapshot','decision','test_sample')"
                    ).fetchone()[0]
                first_cycle = db.execute('SELECT MIN(start) FROM cycles WHERE device=?', (device,)).fetchone()[0]
                end = min(stamp for stamp in (earliest, first_cycle, time.time()) if stamp is not None)
                cursor, state = 0, None

            with sqlite3.connect(archive.resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as source:
                tables = {name for (name,) in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'samples' not in tables:
                    return False
                if 'state' in tables:
                    model = source.execute('SELECT data FROM state WHERE id=1').fetchone()
                    settings = json.loads(model[0]).get('model') if model else None
                    if settings and settings[0] and device_key(settings[0]) != device:
                        return False
                records = source.execute(
                    'SELECT time,soc,power FROM samples WHERE time>? AND time<? ORDER BY time LIMIT 2000',
                    (cursor, end)).fetchall()

            detector = Discharge(state)
            for cursor, soc, power in records:
                cycle = detector.observe(cursor, {'soc': soc, 'battery_power_w': power}, config['soh_nominal_kwh'])
                if cycle:
                    self.store_cycle(db, device, cycle)
            done = len(records) < 2000
            db.execute("INSERT OR REPLACE INTO state VALUES ('legacy',?)",
                       (json.dumps((device, cursor, end, detector.checkpoint(), done)),))
            return not done

    @staticmethod
    def store_cycle(db, device, cycle):
        db.execute('INSERT OR IGNORE INTO cycles VALUES (?,?,?,?)',
                   (device, cycle['start'], cycle['end'], json.dumps(cycle)))

    def rows(self, config, limit=-1):
        self.initialize()
        device = device_key(config['expected_serial'])
        with self.connect() as db:
            return [json.loads(raw) for (raw,) in db.execute(
                'SELECT data FROM cycles WHERE device=? ORDER BY end DESC LIMIT ?', (device, limit))]

    def summary(self, config):
        rows = self.rows(config, 500)
        device = device_key(config['expected_serial'])
        with self.connect() as db:
            count = db.execute('SELECT COUNT(*) FROM cycles WHERE device=?', (device,)).fetchone()[0]
            counters = db.execute('SELECT value FROM state WHERE key=?', ('energy:' + device,)).fetchone()
        now = time.time()
        recent = [row for row in rows if 0 <= now - row['end'] <= 180 * 86400]
        nominal = config['soh_nominal_kwh']
        throughput = json.loads(counters[0]) if counters else None
        if throughput is not None:
            throughput['equivalent_cycles'] = throughput['discharge_kwh'] / nominal
            throughput['measured_at'] = iso(throughput.pop('time'))
        return dict(**estimate(recent, nominal), measurements=count, throughput=throughput,
                    last_measurement=iso(rows[0]['end']) if rows else None,
                    nominal_kwh=nominal, cycles=rows, measurement_days=self.measurement_days(config), error=self.error)

    def csv(self, config):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Beginn (UTC)', 'Ende (UTC)', 'Start-SoC (%)', 'End-SoC (%)', 'Entladeenergie (kWh)',
                         'Kapazität geschätzt (kWh)', 'SoH geschätzt (%)', 'Nennkapazität (kWh)',
                         'Messqualität (0–1)', 'Energiequelle', 'Temperatur (°C)', 'Mittlere Leistung (W)',
                         'Geräte-Untergrenze (%)', 'Geräte-Obergrenze (%)'])
        keys = ('start_soc', 'end_soc', 'energy_kwh', 'capacity_kwh', 'soh_pct', 'nominal_kwh', 'quality',
                'source', 'temperature_c', 'average_w', 'min_soc', 'max_soc')
        for row in self.rows(config):
            writer.writerow([iso(row['start']), iso(row['end']), *[row[key] for key in keys]])
        return output.getvalue().encode('utf-8-sig')

    def warn(self, config, send, now=None):
        level = confirmed_level(self.rows(config, 100), config, time.time() if now is None else now)
        if level is None:
            return
        # Persist the confirmed severity across restarts. A confirmed recovery can re-arm it.
        key = 'warning:' + device_key(config['expected_serial'])
        with self.connect() as db:
            previous = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
            old_level = int(previous[0]) if previous else 0
            if level > old_level:
                threshold = config[THRESHOLDS[level - 1]]
                message = (
                    'Mehrere Messungen bestätigen die Unterschreitung der Hinweisschwelle.',
                    'Mehrere Messungen zeigen eine Annäherung an die vertragliche Austauschgrenze.',
                    'Bitte prüfe anhand deines Enpal-Vertrags, ob ein Austauschanspruch bestehen könnte.',
                )[level - 1]
                if not send('soh-' + str(level), 'LUNA · Batteriegesundheit',
                            f'Geschätzter SoH unter {threshold:g} %. {message}'):
                    return
            if level != old_level:
                db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, str(level)))
