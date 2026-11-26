"""Land-or-water benchmark through the local Codex CLI."""

import argparse
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from codex_client import CodexClient, CodexError, CodexTimeout, UsageLimitExceeded
from geography import STEPS, Point, grid, write_reference
from report import export


SCHEMA = '''
CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK (id = 1), step INTEGER, seed INTEGER);
CREATE TABLE IF NOT EXISTS points (
    point_id INTEGER PRIMARY KEY, col INTEGER, row INTEGER, lat REAL, lon REAL, expected TEXT
);
CREATE TABLE IF NOT EXISTS series (model TEXT, effort TEXT, PRIMARY KEY (model, effort));
CREATE TABLE IF NOT EXISTS answers (
    model TEXT, effort TEXT, point_id INTEGER, predicted TEXT, raw TEXT, latency_ms INTEGER, cli_version TEXT,
    PRIMARY KEY (model, effort, point_id),
    FOREIGN KEY (model, effort) REFERENCES series (model, effort),
    FOREIGN KEY (point_id) REFERENCES points (point_id)
);
'''


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('expected a positive integer')
    return number


def parse_args():
    parser = argparse.ArgumentParser(description='Land or water? Benchmark models through a ChatGPT subscription.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('models', help='list models and reasoning effort options in the Codex catalog')
    reference = commands.add_parser('reference', help='export coordinates and reference labels without calling a model')
    reference.add_argument('out', type=Path, help='output CSV path')
    reference.add_argument('--step', type=int, choices=STEPS, default=2, help='grid spacing in degrees')
    run = commands.add_parser('run', help='start or resume a benchmark run')
    run.add_argument('--model', action='append', metavar='MODEL[:EFFORT]', help='repeat to compare models or reasoning efforts')
    run.add_argument('--step', type=int, choices=STEPS, default=30, help='grid spacing in degrees (default: 30)')
    run.add_argument('--seed', type=int, default=0, help='seed for the point order (default: 0)')
    sizes = run.add_mutually_exclusive_group()
    sizes.add_argument('--limit', type=positive, default=12, help='target points per series (default: 12)')
    sizes.add_argument('--full', action='store_true', help='test the full grid')
    run.add_argument('--timeout', type=positive, default=180, help='request timeout in seconds')
    run.add_argument('--workers', type=positive, default=1, help='number of independent requests to run concurrently')
    run.add_argument('--wait-for-quota', action='store_true', help='resume after the Codex usage limit resets')
    run.add_argument('--out', type=Path, default=Path('results/smoke'), help='run directory')
    report = commands.add_parser('report', help='rebuild HTML and CSV from a saved run')
    report.add_argument('out', type=Path, help='run directory')
    report.add_argument('--dest', type=Path, help='separate output directory for a snapshot')
    return parser.parse_args()


def select_models(catalog, requested):
    if not requested:
        requested = [model['model'] for model in catalog.values() if model['isDefault']]
    if not requested:
        raise ValueError('The catalog has no default model. Specify --model.')
    selected = {}
    for spec in requested:
        model, _, effort = spec.partition(':')
        if model not in catalog:
            raise ValueError(f'{model} is not in the catalog. Run python bench.py models.')
        entry = catalog[model]
        supported = [option['reasoningEffort'] for option in entry['supportedReasoningEfforts']]
        effort = effort or entry['defaultReasoningEffort']
        if effort not in supported:
            raise ValueError(f'{model} supports these reasoning efforts: {", ".join(supported)}.')
        selected[model, effort] = None
    return list(selected)


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def prepare(db, step, seed):
    db.executescript(SCHEMA)
    settings = db.execute('SELECT step, seed FROM settings').fetchone()
    if settings:
        if tuple(settings) != (step, seed):
            raise ValueError(f'This run already uses --step {settings["step"]} and --seed {settings["seed"]}.')
        return
    points = grid(step, seed)
    with db:
        db.execute('BEGIN IMMEDIATE')
        settings = db.execute('SELECT step, seed FROM settings').fetchone()
        if settings:
            if tuple(settings) != (step, seed):
                raise ValueError('The grid settings differ from those in the existing run.')
            return
        db.execute('INSERT INTO settings VALUES (1, ?, ?)', (step, seed))
        db.executemany('INSERT INTO points VALUES (?, ?, ?, ?, ?, ?)',
                       ((i, p.col, p.row, p.lat, p.lon, p.expected) for i, p in enumerate(points, 1)))


def pending_points(db, series, target):
    with db:
        db.executemany('INSERT OR IGNORE INTO series VALUES (?, ?)', series)
    pending = []
    for model, effort in series:
        missing = db.execute('''
            SELECT point_id, col, row, lat, lon, expected FROM points WHERE point_id <= ? AND point_id NOT IN (
                SELECT point_id FROM answers WHERE model = ? AND effort = ?
            ) ORDER BY point_id
        ''', (target, model, effort))
        pending.extend((point_id, model, effort, Point(*coordinates)) for point_id, *coordinates in missing)
    return sorted(pending, key=lambda item: item[:3])


def classify(client, job):
    point_id, model, effort, point = job
    raw, latency_ms = client.classify(model, effort, point.prompt())
    label = raw.strip()
    predicted = label if label in ('Land', 'Water') else None
    return model, effort, point_id, predicted, raw, latency_ms, client.version


def collect(db, clients, pending):
    jobs = iter(pending)
    completed = 0
    failure = None
    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        active = {pool.submit(classify, client, job): client for client, job in zip(clients, jobs)}
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            available = []
            for future in done:
                available.append(active.pop(future))
                try:
                    answer = future.result()
                except (CodexError, OSError) as error:
                    if failure is None or isinstance(failure, CodexTimeout):
                        failure = error
                    elif not isinstance(error, (CodexTimeout, UsageLimitExceeded)):
                        failure = error
                    continue
                with db:
                    db.execute('INSERT INTO answers VALUES (?, ?, ?, ?, ?, ?, ?)', answer)
                completed += 1
                model, effort, _, predicted, *_ = answer
                if completed == 1 or completed % 10 == 0 or completed == len(pending):
                    print(f'{completed}/{len(pending)} · {model}:{effort} · {predicted or "format error"}', flush=True)
            if failure is None:
                active.update((pool.submit(classify, client, job), client) for client, job in zip(available, jobs))
    if failure is not None:
        raise failure


def run(args):
    total = (180 // args.step) * (360 // args.step)
    if not args.full and args.limit > total:
        raise ValueError(f'The grid has {total} points. Lower --limit or use a smaller grid step.')
    with ExitStack() as resources:
        client = resources.enter_context(CodexClient(args.timeout))
        series = select_models(client.models(), args.model)
        args.out.mkdir(parents=True, exist_ok=True)
        lock = resources.enter_context(closing(sqlite3.connect(args.out / 'runner.lock.sqlite3', timeout=0)))
        try:
            lock.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as error:
            if str(error) == 'database is locked':
                raise ValueError(f'Another process is already writing to {args.out}.') from None
            raise
        db = resources.enter_context(closing(connect(args.out / 'run.sqlite3')))
        prepare(db, args.step, args.seed)
        target = total if args.full else args.limit
        pending = pending_points(db, series, target)
        print(f'{len(pending)} new requests · {target} points per series', flush=True)
        try:
            if pending:
                clients = [client]
                for _ in range(min(args.workers, len(pending)) - 1):
                    clients.append(resources.enter_context(CodexClient(args.timeout)))
                collect(db, clients, pending)
        finally:
            export(db, args.out)
            print(f'Report: {(args.out / "index.html").resolve()}', flush=True)


def run_with_recovery(args):
    timeouts = 0
    while True:
        try:
            run(args)
            return
        except CodexTimeout as error:
            if timeouts == 3:
                raise
            delay = 5 * (2 ** timeouts)
            timeouts += 1
            print(f'{error} Resuming from saved results in {delay} seconds.', flush=True)
            time.sleep(delay)
        except UsageLimitExceeded:
            if not args.wait_for_quota:
                raise
            with CodexClient(args.timeout) as client:
                quota = client.request('account/rateLimits/read', {})
            limits = quota.get('rateLimitsByLimitId') or {'codex': quota['rateLimits']}
            chosen = {model.partition(':')[0] for model in args.model or []}
            now = time.time()
            resets = [window['resetsAt'] for key, limit in limits.items()
                      if key == 'codex' or limit.get('normalModelSlug') in chosen
                      for window in (limit.get('primary'), limit.get('secondary'))
                      if window and window['usedPercent'] >= 100 and (window.get('resetsAt') or 0) > now]
            if not resets:
                raise
            resume = max(resets) + 30
            timestamp = datetime.fromtimestamp(resume, tz=timezone.utc).isoformat(timespec='seconds')
            print(f'Codex usage limit reached. Resuming after {timestamp}.', flush=True)
            time.sleep(max(0, resume - time.time()))


def main():
    args = parse_args()
    try:
        if args.command == 'run':
            run_with_recovery(args)
        elif args.command == 'reference':
            write_reference(args.out, args.step)
        elif args.command == 'models':
            with CodexClient(60) as client:
                for model in client.models().values():
                    efforts = ', '.join(option['reasoningEffort'] for option in model['supportedReasoningEfforts'])
                    default = ' · default model' if model['isDefault'] else ''
                    print(f"{model['model']} · {efforts} · default effort {model['defaultReasoningEffort']}{default}")
        else:
            path = args.out / 'run.sqlite3'
            if not path.is_file():
                raise ValueError(f'Run database not found: {path}')
            with closing(connect(path)) as db:
                destination = args.dest or args.out
                db.execute('BEGIN')
                export(db, destination)
    except KeyboardInterrupt:
        print('Run interrupted. Repeat the command to resume.', file=sys.stderr)
        return 130
    except (CodexError, OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
