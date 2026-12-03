import { fromJsonString, toJsonString } from '@bufbuild/protobuf';
import { PlanFileSchema, type PlanFile } from './gen/dutyplan/v1/dutyplan_pb';
import { h, locale } from './core';

export const enc = encodeURIComponent;
// Dates are formatted with one Intl.DateTimeFormat per language and shape, and each date once: toLocaleDateString builds
// a new formatter every call, and the table names a date in every cell (it was over half of a redraw with 50 people).
export const formats = new Map();
export const formatted = (shape, opts, value, date) => {
  const k = locale() + ' ' + shape;
  let f = formats.get(k);
  if (!f) { f = { fmt: new Intl.DateTimeFormat(locale(), opts), memo: new Map() }; formats.set(k, f); }
  let out = f.memo.get(value);
  if (out === undefined) { out = f.fmt.format(date(value)); f.memo.set(value, out); }
  return out;
};
export const utcDay = (iso) => new Date(iso + 'T00:00:00Z');
export const fmtTime = (iso) => formatted('time', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }, iso, (x) => new Date(x));
export const fmtDate = (iso) => formatted('date', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' }, iso, utcDay);
export const fmtShortDate = (iso) => formatted('short', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' }, iso, utcDay);
export const addDays = (iso, n) => { const d = new Date(iso + 'T00:00:00Z'); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
// The dates «every N weeks until» (the server makes the same, store.repeatEvery): from each start date, every 7·every
// days up to and including until, without repeats. every 0 is no repeat.
export const MAX_EVERY = 8; // store.maxEveryWeeks
export function repeatDates(dates, until, every) {
  const out = new Set();
  for (const d of dates.filter(Boolean)) {
    if (!until || !every) { out.add(d); continue; }
    for (let x = d; x <= until && out.size <= 400; x = addDays(x, 7 * every)) out.add(x);
  }
  return [...out];
}

// The time of day of an event: «11:00» or «11:00–12:30», or '' when it has none. A 24-hour clock in both languages.
export const clock = (ev) => (ev.startTime ? (ev.endTime ? `${ev.startTime}–${ev.endTime}` : ev.startTime) : '');

// A cell of a CSV file: quoted when it has the separator, a quote or a line break; a leading = + - @ gets a ' so a spreadsheet
// does not take a name for a formula.
export const csvCell = (x, sep) => {
  let s = String(x ?? '');
  if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
  return s.includes(sep) || /["\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
};
// download: hands the browser a file made on the page
// A plan file (GetPlanFile, ImportPlan, RestorePlan): the PlanFile message as JSON with the proto's own field names and every
// field written, the same JSON a script sends. Reading one is strict: an unknown field or a wrong type is refused here.
export const planFileText = (file: PlanFile) =>
  toJsonString(PlanFileSchema, file, { alwaysEmitImplicit: true, useProtoFieldName: true, prettySpaces: 1 }) + '\n';

// pickPlanFile lets the person choose a plan file; null when they cancel. A file that is not one throws (inside write()).
export function pickPlanFile(): Promise<{ name: string; plan: PlanFile } | null> {
  return new Promise((resolve, reject) => {
    const input = h('input', { type: 'file', accept: '.json,application/json', hidden: true }) as HTMLInputElement;
    input.addEventListener('change', async () => {
      const f = input.files && input.files[0];
      input.remove();
      if (!f) return resolve(null);
      try {
        resolve({ name: f.name, plan: readPlanFile(await f.text()) });
      } catch (e) {
        reject(e);
      }
    });
    input.addEventListener('cancel', () => { input.remove(); resolve(null); });
    document.body.append(input);
    input.click();
  });
}
export function readPlanFile(text: string): PlanFile {
  if (text.length > MAX_PLAN_FILE) throw new Error(t('file.too_big', { max: Math.round(MAX_PLAN_FILE / 2 ** 20) }));
  let file: PlanFile;
  try {
    file = fromJsonString(PlanFileSchema, text);
  } catch (e) {
    throw new Error(t('file.unreadable'));
  }
  if (file.format !== 'dutyplan.plan') throw new Error(t('file.unreadable'));
  return file;
}
// the server's MaxPlanFileBytes (as JSON; the page sends binary, about a third)
const MAX_PLAN_FILE = 8 * 2 ** 20;

export function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
