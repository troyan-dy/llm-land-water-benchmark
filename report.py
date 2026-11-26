"""Export a self-contained map report and a tidy CSV."""

import csv
from collections import defaultdict
from html import escape
from statistics import median


COLORS = {'Land': '#64c491', 'Water': '#327ab1', 'Disagreement': '#ff806c', 'Format error': '#d8b55f'}


def map_svg(points, step, label):
    paths = defaultdict(list)
    for col, row, category in points:
        paths[category].append(f'M{col} {row}h1v1h-1z')
    cells = ''.join(f'<path fill="{COLORS[key]}" d="{ "".join(parts)}"/>'
                    for key, parts in paths.items())
    return (f'<svg role="img" aria-label="{escape(label)}" viewBox="0 0 {360 // step} {180 // step}" '
            f'shape-rendering="crispEdges">{cells}</svg>')


def percent(count, total):
    return f'{count / total:.1%}' if total else '—'


def model_card(model, effort, rows, step, total):
    n = len(rows)
    correct = sum(row['predicted'] == row['expected'] for row in rows)
    invalid = sum(row['predicted'] is None for row in rows)
    by_class = {label: [row for row in rows if row['expected'] == label] for label in ('Land', 'Water')}
    recalls = {label: percent(sum(row['predicted'] == label for row in subset), len(subset))
               for label, subset in by_class.items()}
    prediction = map_svg(((r['col'], r['row'], r['predicted'] or 'Format error') for r in rows),
                         step, 'Model predictions by coordinate')
    errors = map_svg(((r['col'], r['row'], 'Disagreement' if r['predicted'] else 'Format error')
                      for r in rows if r['predicted'] != r['expected']), step, 'Disagreements and format errors')
    latency = f'{median(r["latency_ms"] for r in rows) / 1000:.1f} s' if n else '—'
    return f'''<section><h2>{escape(model)} <span>{escape(effort)}</span></h2>
<dl><div><dt>Accuracy</dt><dd>{percent(correct, n)}</dd></div>
<div><dt>Coverage</dt><dd>{n:,} / {total:,}</dd></div>
<div><dt>Land accuracy</dt><dd>{recalls['Land']}</dd></div><div><dt>Water accuracy</dt><dd>{recalls['Water']}</dd></div>
<div><dt>Format errors</dt><dd>{invalid}</dd></div><div><dt>Median response time</dt><dd>{latency}</dd></div></dl>
<div class="maps"><figure>{prediction}<figcaption>Model predictions</figcaption></figure>
<figure>{errors}<figcaption>Disagreements and format errors</figcaption></figure></div></section>'''


def export(db, path):
    path.mkdir(parents=True, exist_ok=True)
    step = db.execute('SELECT step FROM settings').fetchone()['step']
    truth = db.execute('SELECT col, row, expected FROM points').fetchall()
    rows = db.execute('''
        SELECT model, effort, lat, lon, expected, predicted, latency_ms, cli_version, col, row
        FROM answers JOIN points USING (point_id) ORDER BY model, effort, point_id
    ''').fetchall()
    by_model = defaultdict(list)
    for row in rows:
        by_model[row['model'], row['effort']].append(row)
    series = db.execute('SELECT model, effort FROM series ORDER BY model, effort').fetchall()
    reference = map_svg(truth, step, 'Natural Earth reference map')
    cards = ''.join(model_card(model, effort, by_model[model, effort], step, len(truth))
                    for model, effort in series)
    legend = ''.join(f'<li><i style="background:{color}"></i>{label}</li>' for label, color in COLORS.items())
    with (path / 'answers.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.writer(handle)
        fields = ('model', 'effort', 'lat', 'lon', 'expected', 'predicted', 'latency_ms', 'cli_version')
        writer.writerow(fields)
        writer.writerows(tuple(row[name] for name in fields) for row in rows)
    (path / 'index.html').write_text(f'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Land or Water?</title><style>
*{{box-sizing:border-box}} body{{margin:0;background:#101820;color:#edf3f4;font:16px/1.5 system-ui,sans-serif}}
main{{max-width:1200px;margin:auto;padding:clamp(18px,4vw,56px)}} h1{{font-size:clamp(2rem,6vw,4rem);margin:0;letter-spacing:-.045em}}
h2{{margin:0 0 14px;overflow-wrap:anywhere}} p{{margin:8px 0;color:#b6c5ce}} a{{color:#9dd9ff}}
section{{background:#172530;border:1px solid #303f4a;border-radius:16px;padding:clamp(14px,2.5vw,28px);margin-top:24px}}
figure{{margin:0;min-width:0}} figcaption{{color:#b6c5ce;font-size:.9rem;margin-top:5px}}
svg{{display:block;width:100%;height:auto;background:#0c141c;border:1px solid #445462;border-radius:6px}}
.reference{{max-width:620px}} .maps{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}}
dl{{display:flex;flex-wrap:wrap;gap:12px 26px;margin:0 0 18px}} dt, h2 span{{color:#b6c5ce;font-size:.9rem;font-weight:400}}
dd{{font-size:1.3rem;margin:0;font-variant-numeric:tabular-nums}} ul{{display:flex;flex-wrap:wrap;gap:8px 18px;padding:0;list-style:none}}
i{{display:inline-block;width:.8em;height:.8em;border-radius:2px;margin-right:.4em}}
@media(max-width:600px){{.maps{{grid-template-columns:1fr}}}}
</style><main><h1>Land or Water?</h1>
<p>{step}° grid · {len(truth):,} points · web search disabled · <a href="answers.csv">Download answers (CSV)</a></p>
<ul aria-label="Legend">{legend}</ul>
<section><h2>Natural Earth reference</h2><figure class="reference">{reference}</figure></section>
{cards}
<p>Accuracy includes all completed points, with format errors counted as incorrect.
Each point has equal weight. Blank cells on the prediction map are untested.</p>
</main></html>''', encoding='utf-8')
