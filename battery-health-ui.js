'use strict';

const batteryHealthNumber = (value, digits = 0) => new Intl.NumberFormat('de-DE', {
  maximumFractionDigits: digits
}).format(value);
const batteryHealthDate = stamp => new Date(stamp).toLocaleString('de-DE', {
  dateStyle: 'medium', timeStyle: 'short'
});
let batteryHealthData;
let batteryHealthLoading = false;

function drawBatteryHealth() {
  const panel = document.getElementById('batteryhealth');
  if (panel.hidden || document.getElementById('statshub').hidden || !batteryHealthData?.cycles.length) return;
  const canvas = document.getElementById('sohchart');
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  const context = canvas.getContext('2d');
  context.scale(dpr, dpr);
  const rows = [...batteryHealthData.cycles].reverse();
  const nominal = batteryHealthData.nominal_kwh;
  const maxKwh = Math.max(nominal, ...rows.map(row => row.capacity_kwh)) * 1.12;
  const first = rows[0].end;
  const last = rows.at(-1).end;
  const left = 44;
  const right = width - 12;
  const top = 12;
  const bottom = height - 23;
  const x = stamp => last === first ? (left + right) / 2 : left + (right-left) * (stamp-first)/(last-first);
  const y = value => bottom - (bottom-top) * value/maxKwh;
  const fg = getComputedStyle(panel).color;

  context.font = '12px system-ui';
  context.fillStyle = fg;
  context.strokeStyle = fg;
  for (const value of [0, nominal / 2, nominal]) {
    context.globalAlpha = .8;
    context.fillText(batteryHealthNumber(value, 1), 4, y(value) + 4);
    context.globalAlpha = .15;
    context.beginPath();
    context.moveTo(left, y(value));
    context.lineTo(right, y(value));
    context.stroke();
  }
  context.globalAlpha = .85;
  context.setLineDash([6, 4]);
  context.beginPath();
  const boundary = y(nominal * .7);
  context.moveTo(left, boundary);
  context.lineTo(right, boundary);
  context.stroke();
  context.setLineDash([]);
  context.fillText('70 %', left + 4, boundary - 5);

  context.beginPath();
  rows.forEach((row, i) => {
    const point = [x(row.end), y(row.capacity_kwh)];
    if (i === 0) context.moveTo(...point);
    else context.lineTo(...point);
  });
  context.globalAlpha = .4;
  context.stroke();
  for (const row of rows) {
    context.globalAlpha = .5 + .5 * row.quality;
    context.beginPath();
    context.arc(x(row.end), y(row.capacity_kwh), row.quality >= .8 ? 4 : 3, 0, Math.PI * 2);
    context.fill();
  }
}

function renderMeasurementDays(schedule) {
  const get = id => document.getElementById(id);
  get('sohmonthday').value = schedule.month_day;
  const rows = document.createDocumentFragment();
  for (const day of schedule.days) {
    const row = document.createElement('tr');
    const result = day.result;
    let status;
    if (!result) {
      status = Date.now() < Date.parse(day.start) ? 'Geplant'
        : Date.now() < Date.parse(day.end) ? 'Messung läuft' : 'Auswertung läuft';
    } else if (result.soh_pct != null) {
      status = 'Geschätzt: ' + batteryHealthNumber(result.soh_pct) + ' % · '
        + batteryHealthNumber(result.capacity_kwh, 1) + ' kWh'
        + ' · ' + result.suitable + (result.suitable === 1 ? ' geeignete Entladung' : ' geeignete Entladungen');
    } else {
      status = {
        coverage: 'Zu wenige Stichproben mit Batteriezählern',
        discharge: result.total_drop == null ? 'Keine geeignete tiefe Entladung'
          : 'Nur ' + batteryHealthNumber(result.total_drop, 1) + ' von 45 nötigen SoC-Punkten in geeigneten Entladungen',
        spread: 'Entladungen weichen zu stark voneinander ab'
      }[result.reason] || 'Keine Tages-Schätzung verfügbar';
    }
    const cells = [day.date.split('-').reverse().join('.'), status,
      result ? result.counter_samples + ' / ' + result.expected : '—'];
    for (const text of cells) {
      const cell = document.createElement('td');
      cell.textContent = text;
      row.append(cell);
    }
    rows.append(row);
  }
  get('sohdayrows').replaceChildren(rows);
}


async function loadBatteryHealth() {
  if (batteryHealthLoading) {
    drawBatteryHealth();
    return;
  }
  const get = id => document.getElementById(id);
  const value = (number, unit, digits) => number == null ? '—' : batteryHealthNumber(number, digits) + unit;
  const date = stamp => batteryHealthDate(stamp * 1000);
  batteryHealthLoading = true;
  get('sohrefresh').disabled = true;
  get('sohstatus').textContent = 'Messungen werden geladen …';
  try {
    const response = await fetch('/api/battery-health', {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const data = await response.json();
    batteryHealthData = data;
    renderMeasurementDays(data.measurement_days);
    get('sohvalue').textContent = value(data.soh_pct, ' %');
    get('sohcapacity').textContent = value(data.capacity_kwh, ' kWh', 1);
    get('sohloss').textContent = data.loss_kwh == null ? '—'
      : value(data.loss_kwh, ' kWh', 1) + ' · ' + value(data.loss_pct, ' %');
    const counters = data.throughput;
    get('sohcycles').textContent = value(counters?.equivalent_cycles, '', 1);
    get('sohthroughput').textContent = counters
      ? 'Geladen: ' + value(counters.charge_kwh, ' kWh', 1)
        + ' · Entladen: ' + value(counters.discharge_kwh, ' kWh', 1)
        + ' · Stand ' + batteryHealthDate(counters.measured_at)
        + (counters.reset_detected ? ' · Zählerrückgang erkannt' : '')
      : 'Kumulierte Batteriezähler noch nicht verfügbar.';
    get('sohcount').textContent = batteryHealthNumber(data.measurements);
    get('sohlast').textContent = data.last_measurement ? batteryHealthDate(data.last_measurement) : '—';
    get('sohquality').textContent = data.reliability;
    get('sohspread').textContent = value(data.spread_pct, ' Prozentpunkte', 1);
    get('sohstatus').textContent = data.error || (data.soh_pct == null
      ? 'Für einen aktuellen Schätzwert liegen noch zu wenige geeignete oder ausreichend übereinstimmende Messungen vor.'
      : 'Nennkapazität im Neuzustand: ' + value(data.nominal_kwh, ' kWh', 1) + '.');
    get('sohdetailcount').textContent = data.cycles.length < data.measurements
      ? 'Die letzten ' + data.cycles.length + ' Messungen. Der CSV-Export enthält den vollständigen Verlauf.'
      : data.cycles.length ? '' : 'Sobald geeignete Entladevorgänge erfasst sind, erscheinen sie hier.';
    const rows = document.createDocumentFragment();
    for (const cycle of data.cycles) {
      const row = document.createElement('tr');
      const cells = [
        date(cycle.start) + ' – ' + date(cycle.end),
        value(cycle.start_soc, '', 1) + ' → ' + value(cycle.end_soc, ' %', 1),
        value(cycle.energy_kwh, ' kWh', 2),
        value(cycle.capacity_kwh, ' kWh', 1),
        value(cycle.capacity_kwh / data.nominal_kwh * 100, ' %'),
        batteryHealthNumber(cycle.quality * 100) + ' % · ' + (cycle.source === 'counter' ? 'Batteriezähler' : 'Leistungsintegration'),
        value(cycle.temperature_c, ' °C', 1),
        value(cycle.average_w, ' W'),
        value(cycle.min_soc, ' %', 1) + ' / ' + value(cycle.max_soc, ' %', 1)
      ];
      for (const text of cells) {
        const cell = document.createElement('td');
        cell.textContent = text;
        row.append(cell);
      }
      rows.append(row);
    }
    get('sohrows').replaceChildren(rows);
    get('sohchartempty').hidden = data.cycles.length > 0;
    get('sohchart').hidden = data.cycles.length === 0;
    get('sohchartdates').textContent = data.cycles.length
      ? date(data.cycles.at(-1).end) + ' bis ' + date(data.cycles[0].end) : '';
    drawBatteryHealth();
  } catch {
    get('sohstatus').textContent = 'Batteriemessungen konnten nicht geladen werden.';
  } finally {
    batteryHealthLoading = false;
    get('sohrefresh').disabled = false;
  }
}

document.getElementById('sohrefresh').onclick = loadBatteryHealth;
window.addEventListener('resize', drawBatteryHealth);

document.getElementById('sohdayform').onsubmit = async event => {
  event.preventDefault();
  const get = id => document.getElementById(id);
  const notice = get('sohdaynotice');
  const button = event.submitter;
  button.disabled = true;
  try {
    await api('battery-health-days', {
      month_day: Number(get('sohmonthday').value),
      date: get('sohdaydate').value
    });
    get('sohdaydate').value = '';
    notice.textContent = 'Messtage gespeichert.';
    await loadBatteryHealth();
  } catch (error) {
    notice.textContent = error.message || 'Messtage konnten nicht gespeichert werden.';
  } finally {
    button.disabled = false;
  }
};
