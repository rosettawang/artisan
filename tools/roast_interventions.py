#!/usr/bin/env python3
"""Every intervention in one roast, in order, with what the beans were doing.

Owner, Nov 30, 2026: "You should also be logging every intervention so I know
how to design the next roast."

Every command that reaches the Kaleido passes through the artisan-mcp bridge,
which records it, so this log is complete by construction:

  ~/.artisan-mcp/frames.jsonl   every frame on the wire, both directions
                                (source: artisan / bridge / machine)
  ~/.artisan-mcp/audit.log      every bridge write, with the reason given
                                when control was armed ("owner asked: ...")
  Artisan's own log             template (background) loads, recording on/off
  Pop Listener's marks-*.csv    when you pressed Pop (and the heat cut it caused)

One row per change: time from CHARGE, BT, ET, rate of rise, what changed, who
sent it, why (when known) and -- for Air and Drum -- what the machine reported
afterwards, because an acknowledgement is not an observation (Drum 20 is
acknowledged and then snaps back to 40).

    python3 tools/roast_interventions.py Logs/#34_....alog   # a saved roast
    python3 tools/roast_interventions.py --live              # the roast going on now

Writes <roasting>/Interventions/<roast>-interventions.html and prints a summary.
Stdlib only; runs on the system python3.
"""
from __future__ import annotations

import argparse, ast, datetime as dt, html, json, os, re, sys
from pathlib import Path

HOME = Path.home()
BRIDGE = HOME / '.artisan-mcp'
ARTISAN_LOG = HOME / 'Library/Application Support/Artisan-Scope/Artisan/artisan.log'
ROASTING = HOME / 'Documents/Claude/Projects/roasting'
POP_MARKS = HOME / 'Music/RoastAudio'          # Pop Listener's marks-*.csv
OUT_DIR = ROASTING / 'Interventions'

EVENTS = {1: 'CHARGE', 2: 'TP', 3: 'DRY END', 4: 'FC START', 5: 'FC END',
          6: 'SC START', 7: 'SC END', 8: 'DROP', 9: 'COOL END'}
VAR_NAMES = {'FC': 'Air', 'RC': 'Drum', 'HP': 'Burner', 'AH': 'Machine PID (auto heat)',
             'HS': 'Heating switch', 'CS': 'Cooling', 'TS': 'Target (SV)'}
# A TS step bigger than this is a jump (template swap, manual SV), not the PID
# following its curve -- which moves TS a fraction of a degree every 1.5 s.
TS_JUMP_F = 5.0
BANDS = [(212, 250), (250, 290), (290, 320), (320, 345)]


def ts(t: float) -> str:
    return dt.datetime.fromtimestamp(t).strftime('%H:%M:%S')


def mmss(sec: float) -> str:
    sign = '-' if sec < 0 else ''
    sec = abs(int(round(sec)))
    return f'{sign}{sec // 60}:{sec % 60:02d}'


def load_frames(t0: float, t1: float) -> list[dict]:
    rows = []
    with open(BRIDGE / 'frames.jsonl', errors='ignore') as f:
        for line in f:
            if '"t"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if t0 <= r.get('t', 0) <= t1:
                rows.append(r)
    return rows


def load_audit(t0: float, t1: float) -> list[dict]:
    rows = []
    p = BRIDGE / 'audit.log'
    if not p.exists():
        return rows
    with open(p, errors='ignore') as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if t0 <= r.get('ts', 0) <= t1:
                rows.append(r)
    return rows


def load_artisan_log(t0: float, t1: float, year: int) -> list[tuple[float, str]]:
    out = []
    if not ARTISAN_LOG.exists():
        return out
    pat = re.compile(r'^(\d\d-\d\d \d\d:\d\d:\d\d) .*?(background profile loaded: .*|MODE: (?:START|STOP) RECORDING)')
    with open(ARTISAN_LOG, errors='ignore') as f:
        for line in f:
            m = pat.match(line)
            if not m:
                continue
            t = dt.datetime.strptime(f'{year}-{m.group(1)}', '%Y-%m-%d %H:%M:%S').timestamp()
            if t0 <= t <= t1:
                out.append((t, m.group(2).strip()))
    return out


def load_pop_marks(t0: float, t1: float) -> list[tuple[float, str, str]]:
    """(t, label, bt) for Pop presses, heat cuts and confirmed pops."""
    import csv
    out = []
    if not POP_MARKS.exists():
        return out
    for p in sorted(POP_MARKS.glob('marks-*.csv')):
        try:
            for r in csv.DictReader(open(p, errors='ignore')):
                try:
                    t = float(r.get('epoch') or 0)
                except ValueError:
                    continue
                lab = (r.get('label') or '').strip()
                if t0 <= t <= t1 and lab in {'pop', 'heat_cut', 'label pop', 'hand_back', 'heat_back'}:
                    out.append((t, lab, r.get('bt') or ''))
        except OSError:
            continue
    return out


def readings(frames: list[dict]) -> list[tuple[float, dict]]:
    out = []
    for r in frames:
        if r.get('dir') == 'in' and 'BT:' in r.get('frame', ''):
            vals = dict(re.findall(r'([A-Z]{2}):(-?[\d.]+)', r['frame']))
            out.append((r['t'], {k: float(v) for k, v in vals.items()}))
    return out


class Beans:
    """BT/ET/RoR at any moment, from the machine's own readings."""
    def __init__(self, rd: list[tuple[float, dict]]):
        self.rd = rd

    def at(self, t: float) -> dict | None:
        best = None
        for tt, v in self.rd:
            if tt > t + 0.01:
                break
            best = v
        return best

    def ror(self, t: float) -> float | None:
        now, before = self.at(t), self.at(t - 60)
        if now and before and 'BT' in now and 'BT' in before:
            return now['BT'] - before['BT']
        return None

    def reported(self, var: str, t: float, after: float = 5.0) -> float | None:
        v = self.at(t + after)
        return v.get(var) if v else None


def commands(frames: list[dict]) -> list[tuple[float, str, str, str]]:
    """(t, source, VAR, value) for every actuating command on the wire."""
    out = []
    for r in frames:
        if r.get('dir') != 'out':
            continue
        m = re.match(r'\{\[(\w\w) ?([^\]]*)\]\}', r.get('frame', ''))
        if not m:
            continue
        var, val = m.group(1), m.group(2).strip()
        if var in {'PI', 'RD', 'TU', 'SC', 'SN'}:
            continue
        out.append((r['t'], r.get('source', '?'), var, val))
    return out


def find_window(args) -> tuple[float, float | None, str, dict | None]:
    """(CHARGE epoch, DROP epoch or None, name, profile dict or None)."""
    if args.alog:
        d = ast.literal_eval(Path(args.alog).read_text())
        e, t, ti = d['roastepoch'], d['timex'], d['timeindex']
        charge = e + t[ti[0]] if ti[0] >= 0 else e + t[0]
        drop = e + t[ti[6]] if ti[6] > 0 else e + t[-1]
        return charge, drop, Path(args.alog).stem, d
    # --live: the last CHARGE Artisan sent; the DROP after it, if any.
    since = dt.datetime.now().timestamp() - 6 * 3600
    cmds = commands(load_frames(since, 9e12))
    charges = [c[0] for c in cmds if c[2] == 'EV' and c[3] == '1']
    if not charges:
        raise SystemExit('no CHARGE in the last 6 hours of bridge frames')
    charge = charges[-1]
    drops = [c[0] for c in cmds if c[2] == 'EV' and c[3] == '8' and c[0] > charge]
    name = 'live-' + dt.datetime.fromtimestamp(charge).strftime('%Y-%m-%d_%H%M')
    return charge, (drops[-1] if drops else None), name, None


def build(args) -> tuple[str, list[dict], dict]:
    charge, drop, name, prof = find_window(args)
    end = (drop + 120) if drop else dt.datetime.now().timestamp()
    t0 = charge - args.before * 60
    frames = load_frames(t0, end)
    audit = load_audit(t0, end)
    beans = Beans(readings(frames))
    year = dt.datetime.fromtimestamp(charge).year

    # Bridge writes carry the note of the arm that preceded them.
    notes, note = {}, ''
    for a in audit:
        if a.get('kind') == 'arm':
            note = a.get('note', '')
        elif a.get('kind') == 'disarm':
            note = ''
        elif a.get('kind') == 'write':
            notes[round(a['ts'], 1)] = ('write', note, a)
        elif a.get('kind') == 'emergency_stop':
            notes[round(a['ts'], 1)] = ('emergency_stop', '', a)
    marks = load_pop_marks(t0, end)
    cuts = [t for t, lab, _ in marks if lab == 'heat_cut']

    rows: list[dict] = []
    last: dict[str, str] = {}
    last_src: dict[str, str] = {}
    stop_rows: dict[float, dict] = {}

    def add(t, what, who, why='', after=''):
        b = beans.at(t) or {}
        r = beans.ror(t)
        rows.append({'t': t, 'rel': t - charge, 'clock': ts(t),
                     'BT': b.get('BT'), 'ET': b.get('ET'), 'ror': r,
                     'what': what, 'who': who, 'why': why, 'after': after})

    for t, src, var, val in commands(frames):
        who = {'artisan': 'Artisan', 'bridge': 'Claude (bridge)'}.get(src, src)
        if src == 'artisan':
            who = 'Artisan (you, its buttons/sliders, playback or PID)'
        why = ''
        if src == 'bridge':
            k = min(notes, key=lambda x: abs(x - t), default=None)
            if k is not None and abs(k - t) < 2:
                kind, why, _ = notes[k]
                if kind == 'emergency_stop':
                    # AH 0, HP 0, FC 100 in one burst: one row, named for who pressed.
                    if any(abs(c - t) < 2 for c in cuts):
                        who, why = 'you, via Pop (Pop Listener)', 'Pop pressed: heat cut'
                    else:
                        who, why = 'emergency stop (bridge)', 'no reason recorded'
                    last[var] = val
                    last_src[var] = src
                    if k in stop_rows:
                        continue
                    add(t, '<b>Heat cut</b>: machine PID off, burner 0, Air 100', who, why)
                    stop_rows[k] = rows[-1]
                    continue
        if var == 'EV':
            try:
                ev = EVENTS.get(int(float(val)), f'event {val}')
            except ValueError:
                ev = f'event {val}'
            add(t, f'<b>{ev}</b> marked', who, why)
            continue
        if var == 'TS':
            try:
                v = float(val)
            except ValueError:
                continue
            prev = last.get('TS')
            last['TS'] = val
            if prev is None:
                add(t, f'Target (SV) {v:g} °F', who, why)
            elif abs(v - float(prev)) >= TS_JUMP_F:
                add(t, f'Target (SV) jumped {float(prev):g} → {v:g} °F', who, why)
            continue
        if last.get(var) == val and last_src.get(var) == src == 'artisan':
            continue                      # Artisan resends the same value
        prev = last.get(var)
        last[var] = val
        last_src[var] = src
        label = VAR_NAMES.get(var, var)
        if var == 'AH':
            what = f'{label} {"ON" if val.startswith("1") else "OFF"}'
        elif var in {'HS', 'CS'}:
            what = f'{label} {"ON" if val.startswith("1") else "OFF"}'
        else:
            what = f'{label} {val}%' + (f' (was {prev}%)' if prev not in (None, val) else '')
        after = ''
        if var in {'FC', 'RC', 'HP'}:
            rep = beans.reported(var, t)
            try:
                if rep is not None and abs(rep - float(val)) > 0.5:
                    after = f'machine reports {rep:g}% 5 s later'
            except ValueError:
                pass
        add(t, what, who, why, after)

    for t, lab, bt in marks:
        if lab == 'pop':
            add(t, '🔸 You pressed <b>Pop</b>' + (f' (BT {bt} °F)' if bt else ''), 'you (Pop Listener)')
        elif lab == 'label pop':
            add(t, 'You confirmed a detected pop' + (f' (BT {bt} °F)' if bt else ''), 'you (Pop Listener)')
        elif lab in {'hand_back', 'heat_back'}:
            add(t, 'Pop Listener handed the heat back', 'Pop Listener')

    for t, msg in load_artisan_log(t0, end, year):
        if msg.startswith('background profile loaded'):
            add(t, 'Template (background) loaded: ' + Path(msg.split(': ', 1)[1]).name, 'Artisan',
                'a new curve mid-roast moves the target' if t > charge else '')
        else:
            add(t, msg.replace('MODE: ', 'Recording ').replace('START RECORDING', 'on').replace('STOP RECORDING', 'off'), 'Artisan')

    rows.sort(key=lambda r: r['t'])

    # Summary for designing the next roast.
    rd = [(tt, v) for tt, v in beans.rd if tt >= charge and (drop is None or tt <= drop)]
    summ: dict = {'name': name, 'charge_clock': ts(charge),
                  'drop_clock': ts(drop) if drop else None,
                  'length': mmss((drop or end) - charge)}
    if rd:
        summ['charge_bt'] = rd[0][1].get('BT')
        summ['drop_bt'] = rd[-1][1].get('BT')
        for lo, hi in BANDS:
            ins = [tt for tt, v in rd if lo <= v.get('BT', -1) < hi]
            summ[f'{lo}-{hi}'] = round((max(ins) - min(ins)) / 60, 1) if len(ins) > 1 else 0.0
        pop = [beans.ror(tt) for tt, v in rd if 210 <= v.get('BT', -1) <= 250]
        pop = [p for p in pop if p is not None]
        summ['fastest_popping'] = round(max(pop), 1) if pop else None
    pops = [float(bt) for t, lab, bt in marks if lab in {'pop', 'label pop'} and bt and t >= charge]
    summ['pops'] = len(pops)
    summ['pop_bt'] = f'{min(pops):.0f}–{max(pops):.0f}' if pops else None
    summ['interventions'] = sum(1 for r in rows if r['rel'] >= 0 and 'Recording' not in r['what'])
    if prof:
        summ['batch'] = prof.get('roastbatchnr')
    return name, rows, summ


def render(name: str, rows: list[dict], summ: dict) -> str:
    def f(v, nd=1):
        return '' if v is None else f'{v:.{nd}f}'
    bands = ' · '.join(f'{k} °F {summ[k]} min' for k in ('212-250', '250-290', '290-320', '320-345') if k in summ)
    trs = []
    for r in rows:
        cls = ' class="pre"' if r['rel'] < 0 else ''
        warn = f'<div class="warn">{html.escape(r["after"])}</div>' if r['after'] else ''
        trs.append(
            f'<tr{cls}><td class="n">{mmss(r["rel"])}</td><td class="n mute">{r["clock"]}</td>'
            f'<td class="n">{f(r["BT"])}</td><td class="n">{f(r["ET"])}</td><td class="n">{f(r["ror"])}</td>'
            f'<td>{r["what"]}{warn}</td><td class="mute">{html.escape(r["who"])}</td>'
            f'<td class="mute">{html.escape(r["why"])}</td></tr>')
    gen = dt.datetime.now().strftime('%Y-%m-%d %H:%M')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Interventions — {html.escape(name)}</title>
<style>
:root{{--fg:#1d1a17;--mute:#7a6d62;--line:#e6ddd3;--bg:#fbf8f4;--warn:#9a3412;--pre:#f3eee7}}
@media (prefers-color-scheme: dark){{:root{{--fg:#eee7df;--mute:#a89a8d;--line:#3a332d;--bg:#1b1815;--warn:#fdba74;--pre:#24201c}}}}
body{{font:15px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;color:var(--fg);background:var(--bg);margin:0;padding:20px 16px 60px}}
.wrap{{max-width:1100px;margin:0 auto}} h1{{font-size:22px;margin:0 0 4px}} .lede{{color:var(--mute);margin:0 0 14px}}
.sum{{display:flex;flex-wrap:wrap;gap:8px 22px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;margin-bottom:16px}}
.sum b{{font-variant-numeric:tabular-nums}} table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{font-size:12px;color:var(--mute);font-weight:600;position:sticky;top:0;background:var(--bg)}}
.n{{font-variant-numeric:tabular-nums;white-space:nowrap}} .mute{{color:var(--mute);font-size:13px}}
tr.pre td{{background:var(--pre)}} .warn{{color:var(--warn);font-size:13px}}
.scroll{{overflow-x:auto}}
</style></head><body><div class="wrap">
<h1>Interventions — {html.escape(name)}</h1>
<p class="lede">Every command that reached the roaster, from the bridge's own record. Generated {gen}.
Shaded rows are before CHARGE. "Artisan" covers your clicks and sliders, template playback and Artisan's PID —
the wire does not say which.</p>
<div class="sum">
<span>CHARGE <b>{summ.get("charge_clock")}</b> at <b>{f(summ.get("charge_bt"))} °F</b></span>
<span>DROP <b>{summ.get("drop_clock") or "not yet"}</b> at <b>{f(summ.get("drop_bt"))} °F</b></span>
<span>Length <b>{summ.get("length")}</b></span>
<span>{bands}</span>
<span>Fastest climb while popping (210–250 °F): <b>{f(summ.get("fastest_popping"))} °F/min</b></span>
<span>Pops marked: <b>{summ.get("pops")}</b>{(" at BT <b>" + summ["pop_bt"] + " °F</b>") if summ.get("pop_bt") else ""}</span>
<span>Interventions after CHARGE: <b>{summ.get("interventions")}</b></span>
</div>
<div class="scroll"><table>
<tr><th>From CHARGE</th><th>Clock</th><th>BT °F</th><th>ET °F</th><th>RoR °F/min</th><th>What changed</th><th>Sent by</th><th>Why (when recorded)</th></tr>
{"".join(trs)}
</table></div></div></body></html>
'''


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('alog', nargs='?', help='a saved roast (.alog) from Logs/')
    ap.add_argument('--live', action='store_true', help='the roast since the last CHARGE')
    ap.add_argument('--before', type=float, default=10, help='minutes before CHARGE to include')
    ap.add_argument('--out', help='output .html (default Interventions/<roast>-interventions.html)')
    a = ap.parse_args()
    if not (a.alog or a.live):
        ap.error('give a .alog or --live')
    name, rows, summ = build(a)
    out = Path(a.out) if a.out else OUT_DIR / f'{name}-interventions.html'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(name, rows, summ))
    print(f'{out}')
    print(f"CHARGE {summ.get('charge_clock')} @ {summ.get('charge_bt')} F · DROP {summ.get('drop_clock')} @ {summ.get('drop_bt')} F · "
          f"{summ.get('length')} · {summ.get('interventions')} interventions after CHARGE")
    for r in rows:
        if r['rel'] >= -120:
            bt = '' if r['BT'] is None else f"{r['BT']:.0f}F"
            print(f"  {mmss(r['rel']):>6}  {bt:>5}  {re.sub('<[^>]+>', '', r['what'])}  [{r['who'].split(' (')[0]}]"
                  + (f"  -- {r['after']}" if r['after'] else '') + (f"  ({r['why']})" if r['why'] else ''))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
