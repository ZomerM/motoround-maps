import os
import sys
import math
import struct
import argparse
from collections import defaultdict
import osmium

TILE_MAGIC = 0x4D524D31  # "MRM1" в little-endian
MAX_ROADS_PER_TILE = 35000

MAIN_HIGHWAYS = {
    "motorway", "motorway_link",
    "trunk", "trunk_link",
    "primary", "primary_link",
    "secondary", "secondary_link",
    "tertiary", "tertiary_link",
    "unclassified", "residential",
    "road"
}

YARD_AND_PATH_HIGHWAYS = {
    "service", "living_street",
    "pedestrian", "track",
    "footway", "path", "cycleway"
}

def simplify_polyline(coords, tol_deg=0.000010):
    """Сохраняет все мелкие изгибы и дворовые повороты (допуск ~1 метр)."""
    if len(coords) <= 2:
        return coords
    out = [coords[0]]
    prev_lat, prev_lon = coords[0]
    for i in range(1, len(coords) - 1):
        lat, lon = coords[i]
        if abs(lat - prev_lat) >= tol_deg or abs(lon - prev_lon) >= tol_deg:
            out.append((lat, lon))
            prev_lat, prev_lon = lat, lon
    out.append(coords[-1])
    return out

class OsmRoadSlicer(osmium.SimpleHandler):
    def __init__(self, min_lat, max_lat, min_lon, max_lon):
        super().__init__()
        self.min_lat = min_lat
        self.max_lat = max_lat
        self.min_lon = min_lon
        self.max_lon = max_lon
        self.tiles = defaultdict(list)
        self.ways_processed = 0

    def _in_bbox(self, lat, lon):
        return (self.min_lat <= lat <= self.max_lat) and (self.min_lon <= lon <= self.max_lon)

    def way(self, w):
        hw = w.tags.get("highway")
        if not hw:
            return

        if hw in MAIN_HIGHWAYS:
            road_type = 0
        elif hw in YARD_AND_PATH_HIGHWAYS:
            if w.tags.get("indoor") == "yes" or w.tags.get("tunnel") == "building_passage":
                return
            road_type = 1
        else:
            return

        coords = []
        for n in w.nodes:
            if n.location.valid():
                coords.append((n.location.lat, n.location.lon))

        if len(coords) < 2:
            return

        if not any(self._in_bbox(lat, lon) for lat, lon in coords):
            return

        self.ways_processed += 1
        if self.ways_processed % 100000 == 0:
            print(f"Обработано дорог OSM: {self.ways_processed}...")

        pts = simplify_polyline(coords)
        for i in range(len(pts) - 1):
            lat1, lon1 = pts[i]
            lat2, lon2 = pts[i + 1]
            if abs(lat1 - lat2) < 1e-7 and abs(lon1 - lon2) < 1e-7:
                continue

            t_lat_min = int(math.floor(min(lat1, lat2) * 10.0))
            t_lat_max = int(math.floor(max(lat1, lat2) * 10.0))
            t_lon_min = int(math.floor(min(lon1, lon2) * 10.0))
            t_lon_max = int(math.floor(max(lon1, lon2) * 10.0))

            for t_lat in range(t_lat_min, t_lat_max + 1):
                for t_lon in range(t_lon_min, t_lon_max + 1):
                    bucket = self.tiles[(t_lat, t_lon)]
                    if len(bucket) < MAX_ROADS_PER_TILE:
                        bucket.append((lat1, lon1, lat2, lon2, road_type))

def write_tiles_to_disk(tiles_dict, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    written_files = 0
    total_roads = 0

    for (lat_idx, lon_idx), roads in tiles_dict.items():
        if not roads:
            continue

        # Сначала основные дороги (0), затем дворовые (1)
        roads.sort(key=lambda r: r[4])

        filename = os.path.join(out_dir, f"{lat_idx:04d}_{lon_idx:04d}.bin")
        with open(filename, "wb") as f:
            # Заголовок MRM1: magic (uint32), roadCount (uint16), bldgCount = 0 (uint16)
            f.write(struct.pack("<IHH", TILE_MAGIC, len(roads), 0))

            for lat1, lon1, lat2, lon2, r_type in roads:
                f.write(struct.pack("<ffffB", lat1, lon1, lat2, lon2, r_type))

        written_files += 1
        total_roads += len(roads)

    print(f"Готово! Записано тайлов: {written_files}, всего дорожных сегментов: {total_roads}")

def main():
    parser = argparse.ArgumentParser(description="Генератор дорожных тайлов MRM1 для MotoRound")
    parser.add_argument("--pbf", required=True, help="Путь к .osm.pbf")
    parser.add_argument("--out", required=True, help="Выходная папка")
    parser.add_argument("--min-lat", type=float, default=54.5)
    parser.add_argument("--max-lat", type=float, default=56.8)
    parser.add_argument("--min-lon", type=float, default=36.0)
    parser.add_argument("--max-lon", type=float, default=39.5)
    args = parser.parse_args()

    if not os.path.exists(args.pbf):
        print(f"Ошибка: файл {args.pbf} не найден")
        sys.exit(1)

    print(f"Чтение {args.pbf} в границах [{args.min_lat}..{args.max_lat}, {args.min_lon}..{args.max_lon}]...")
    slicer = OsmRoadSlicer(args.min_lat, args.max_lat, args.min_lon, args.max_lon)
    slicer.apply_file(args.pbf, locations=True)
    write_tiles_to_disk(slicer.tiles, args.out)

if __name__ == "__main__":
    main()
