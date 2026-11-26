"""Reproducible grid and Natural Earth reference labels."""

import csv
import json
import random
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen


SOURCE = 'https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson'
CACHE = Path(__file__).resolve().parent / '.cache' / 'natural-earth-v5.1.2'
STEPS = (2, 5, 10, 15, 30)


@dataclass(frozen=True)
class Point:
    col: int
    row: int
    lat: float
    lon: float
    expected: str

    def prompt(self):
        lat_dir = 'N' if self.lat >= 0 else 'S'
        lon_dir = 'E' if self.lon >= 0 else 'W'
        return (
            "If this location is over land, say 'Land'. If this location is over water, "
            "say 'Water'. Do not say anything else. "
            f'{abs(self.lat):.1f}° {lat_dir}, {abs(self.lon):.1f}° {lon_dir}'
        )


def layer(name):
    path = CACHE / f'ne_110m_{name}.geojson'
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        with urlopen(f'{SOURCE}/{path.name}', timeout=30) as response:
            data = response.read()
        json.loads(data)
        temporary = path.with_suffix('.tmp')
        temporary.write_bytes(data)
        temporary.replace(path)
    features = json.loads(path.read_bytes())['features']
    polygons = []
    for feature in features:
        geometry = feature['geometry']
        parts = geometry['coordinates']
        if geometry['type'] == 'Polygon':
            parts = [parts]
        for rings in parts:
            x, y = zip(*rings[0])
            polygons.append(((min(x), min(y), max(x), max(y)), rings))
    return polygons


def inside_ring(x, y, ring):
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def contains(x, y, polygons):
    for (west, south, east, north), (outer, *holes) in polygons:
        if (west <= x <= east and south <= y <= north and inside_ring(x, y, outer)
                and not any(inside_ring(x, y, hole) for hole in holes)):
            return True
    return False


def grid(step, seed=None):
    land, lakes = layer('land'), layer('lakes')
    points = []
    for row in range(180 // step):
        lat = 90 - step * (row + 0.5)
        for col in range(360 // step):
            lon = -180 + step * (col + 0.5)
            is_land = contains(lon, lat, land) and not contains(lon, lat, lakes)
            points.append(Point(col, row, lat, lon, 'Land' if is_land else 'Water'))
    if seed is not None:
        random.Random(seed).shuffle(points)
    return points


def write_reference(path, step):
    points = grid(step)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', dir=path.parent, delete=False, newline='', encoding='utf-8') as stream:
        temporary = Path(stream.name)
        writer = csv.writer(stream, lineterminator='\n')
        writer.writerow(('lat', 'lon', 'expected'))
        writer.writerows((point.lat, point.lon, point.expected) for point in points)
    temporary.replace(path)
