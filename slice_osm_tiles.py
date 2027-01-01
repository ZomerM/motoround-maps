import os
import sys
import math
import struct
import argparse
from collections import defaultdict
import osmium

TILE_MAGIC = 0x4D524D31  # "MRM1" в little-endian
MAX_POLY_VERTS = 8
MAX_ROADS_PER_TILE = 28000
MAX_BLDGS_PER_TILE = 8000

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


def simplify_polyline(coords, tol_deg=0.000012):
    """Мягкое упрощение (допуск ~1.3 метра), сохраняющее все дворовые повороты."""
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


class OsmTileSlicer(osmium.SimpleHandler):
    def __init__(self, min_lat, max_lat, min_lon, max_lon):
        super().__init__()
        self.min_lat = min_lat
        self.max_lat = max_lat
        self.min_lon = min_lon
        self.max_lon = max_lon
        # tiles[(lat_idx, lon_idx)] = {"roads": [...], "bldgs": [...]}
        self.tiles = defaultdict(lambda: {"roads": [], "bldgs": []})
        self.ways_processed = 0

    def _in_bbox(self, lat, lon):
        return (self.min_lat <= lat <= self.max_lat) and (self.min_lon <= lon <= self.max_lon)

    def way(self, w):
        tags = w.tags
        hw = tags.get("highway")
        bldg = tags.get("building")

        if not hw and not bldg:
            return

        # Фильтр дорог
        road_type = None
        if hw:
            if hw in MAIN_HIGHWAYS:
                road_type = 0
            elif hw in YARD_AND_PATH_HIGHWAYS:
                # Исключаем подземные переходы и лестницы внутри зданий
                if tags.get("indoor") == "yes" or tags.get("tunnel") == "building_passage":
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

        # Быстрая проверка попадания в общий регион
        if not any(self._in_bbox(lat, lon) for lat, lon in coords):
            return

        self.ways_processed += 1
        if self.ways_processed % 100000 == 0:
            print(f"Обработано объектов OSM: {self.ways_processed}...")

        # 1. Обработка дороги
        if road_type is not None:
            pts = simplify_polyline(coords, tol_deg=0.000012)
            for i in range(len(pts) - 1):
                lat1, lon1 = pts[i]
                lat2, lon2 = pts[i + 1]
                if abs(lat1 - lat2) < 1e-7 and abs(lon1 - lon2) < 1e-7:
                    continue

                # Добавляем сегмент во все тайлы 0.1° x 0.1°, которые он пересекает
                t_lat_min = int(math.floor(min(lat1, lat2) * 10.0))
                t_lat_max = int(math.floor(max(lat1, lat2) * 10.0))
                t_lon_min = int(math.floor(min(lon1, lon2) * 10.0))
                t_lon_max = int(math.floor(max(lon1, lon2) * 10.0))

                for t_lat in range(t_lat_min, t_lat_max + 1):
                    for t_lon in range(t_lon_min, t_lon_max + 1):
                        bucket = self.tiles[(t_lat, t_lon)]["roads"]
                        if len(bucket) < MAX_ROADS_PER_TILE:
                            bucket.append((lat1, lon1, lat2, lon2, road_type))

        # 2. Обработка здания (записывается в тайл для совместимости формата MRM1)
        elif bldg and bldg != "no" and len(coords) >= 4:
            # Убираем замыкающую точку, если совпадает с первой
            poly = coords[:-1] if coords[0] == coords[-1] else coords
            if len(poly) < 3:
                return
            # Ограничиваем до MAX_POLY_VERTS вершин равномерной выборкой
            if len(poly) > MAX_POLY_VERTS:
                step = len(poly) / float(MAX_POLY_VERTS)
                poly = [poly[int(i * step)] for i in range(MAX_POLY_VERTS)]

            c_lat = sum(p[0] for p in poly) / len(poly)
            c_lon = sum(p[1] for p in poly) / len(poly)
            t_lat = int(math.floor(c_lat * 10.0))
            t_lon = int(math.floor(c_lon * 10.0))

            bucket = self.tiles[(t_lat, t_lon)]["bldgs"]
            if len(bucket) < MAX_BLDGS_PER_TILE:
                bucket.append(poly)


def write_tiles_to_disk(tiles_dict, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    written_files = 0
    total_roads = 0

    for (lat_idx, lon_idx), data in tiles_dict.items():
        roads = data["roads"]
        bldgs = data["bldgs"]
        if not roads and not bldgs:
            continue

        # Сначала основные дороги (0), затем дворовые (1) — удобно для потокового чтения
        roads.sort(key=lambda r: r[4])

        filename = os.path.join(out_dir, f"{lat_idx:04d}_{lon_idx:04d}.bin")
        with open(filename, "wb") as f:
            # Заголовок: magic (uint32), roadCount (uint16), bldgCount (uint16)
            f.write(struct.pack("<IHH", TILE_MAGIC, len(roads), len(bldgs)))

            # Записи дорог: 4x float32 + 1x uint8 = 17 байт
            for lat1, lon1, lat2, lon2, r_type in roads:
                f.write(struct.pack("<ffffB", lat1, lon1, lat2, lon2, r_type))

            # Записи зданий: 1x uint8 + 8x float32 lat + 8x float32 lon = 65 байт
            for poly in bldgs:
                cnt = len(poly)
                lats = [0.0] * MAX_POLY_VERTS
                lons = [0.0] * MAX_POLY_VERTS
                for idx in range(cnt):
                    lats[idx] = poly[idx][0]
                    lons[idx] = poly[idx][1]
                f.write(struct.pack("<B8f8f", cnt, *lats, *lons))

        written_files += 1
        total_roads += len(roads)

    print(f"Готово! Записано тайлов: {written_files}, всего дорожных сегментов: {total_roads}")


def main():
    parser = argparse.ArgumentParser(description="Генератор бинарных офлайн-тайлов MRM1 для MotoRound")
    parser.add_argument("--pbf", required=True, help="Путь к входному файлу .osm.pbf")
    parser.add_argument("--out", required=True, help="Выходная папка для файлов XXXX_YYYY.bin")
    parser.add_argument("--min-lat", type=float, default=54.5, help="Минимальная широта")
    parser.add_argument("--max-lat", type=float, default=56.8, help="Максимальная широта")
    parser.add_argument("--min-lon", type=float, default=36.0, help="Минимальная долгота")
    parser.add_argument("--max-lon", type=float, default=39.5, help="Максимальная долгота")
    args = parser.parse_args()

    if not os.path.exists(args.pbf):
        print(f"Ошибка: файл {args.pbf} не найден")
        sys.exit(1)

    print(f"Чтение {args.pbf} в границах [{args.min_lat}..{args.max_lat}, {args.min_lon}..{args.max_lon}]...")
    slicer = OsmTileSlicer(args.min_lat, args.max_lat, args.min_lon, args.max_lon)
    slicer.apply_file(args.pbf, locations=True)
    write_tiles_to_disk(slicer.tiles, args.out)


if __name__ == "__main__":
    main()
