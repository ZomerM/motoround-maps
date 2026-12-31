import argparse
import math
import os
import struct
from collections import defaultdict
import osmium

TILE_MAGIC = 0x4D524D31  # "MRM1" в little-endian
MAX_POLY_VERTS = 8
ROAD_STRUCT = struct.Struct("<ffffB")
BLDG_STRUCT = struct.Struct("<B8f8f")
HDR_STRUCT = struct.Struct("<IHH")

ALLOWED_HIGHWAYS = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "unclassified", "residential", "service", "living_street"
}
YARD_HIGHWAYS = {"service", "living_street"}

def simplify_polygon(coords: list[tuple[float, float]], max_verts: int = MAX_POLY_VERTS) -> list[tuple[float, float]]:
    if len(coords) > 3 and coords[0] == coords[-1]:
        coords = coords[:-1]
    n = len(coords)
    if n < 3:
        return []
    if n <= max_verts:
        return coords
    step = n / max_verts
    return [coords[int(i * step)] for i in range(max_verts)]

def load_existing_tile(filepath: str):
    roads = []
    buildings = []
    if not os.path.exists(filepath) or os.path.getsize(filepath) < HDR_STRUCT.size:
        return roads, buildings

    with open(filepath, "rb") as f:
        hdr_data = f.read(HDR_STRUCT.size)
        magic, road_cnt, bldg_cnt = HDR_STRUCT.unpack(hdr_data)
        if magic != TILE_MAGIC:
            return roads, buildings

        for _ in range(road_cnt):
            rec = f.read(ROAD_STRUCT.size)
            if len(rec) < ROAD_STRUCT.size:
                break
            lat1, lon1, lat2, lon2, r_type = ROAD_STRUCT.unpack(rec)
            roads.append((round(lat1, 6), round(lon1, 6), round(lat2, 6), round(lon2, 6), r_type))

        for _ in range(bldg_cnt):
            rec = f.read(BLDG_STRUCT.size)
            if len(rec) < BLDG_STRUCT.size:
                break
            unpacked = BLDG_STRUCT.unpack(rec)
            cnt = min(unpacked[0], MAX_POLY_VERTS)
            lats = unpacked[1:1 + MAX_POLY_VERTS]
            lons = unpacked[1 + MAX_POLY_VERTS:1 + 2 * MAX_POLY_VERTS]
            poly = [(round(lats[i], 6), round(lons[i], 6)) for i in range(cnt)]
            if len(poly) >= 3:
                buildings.append(poly)

    return roads, buildings

class OsmTileSlicer(osmium.SimpleHandler):
    def __init__(self, bbox: tuple[float, float, float, float] | None = None):
        super().__init__()
        self.bbox = bbox
        self.roads: dict[tuple[int, int], list[tuple[float, float, float, float, int]]] = defaultdict(list)
        self.buildings: dict[tuple[int, int], list[list[tuple[float, float]]]] = defaultdict(list)
        self.ways_processed = 0

    def _in_bbox(self, lat: float, lon: float) -> bool:
        if self.bbox is None:
            return True
        min_lat, min_lon, max_lat, max_lon = self.bbox
        return (min_lat <= lat <= max_lat) and (min_lon <= lon <= max_lon)

    def way(self, w):
        if len(w.nodes) < 2:
            return

        highway = w.tags.get("highway")
        building = w.tags.get("building")

        if highway not in ALLOWED_HIGHWAYS and not building:
            return

        pts: list[tuple[float, float]] = []
        for n in w.nodes:
            if n.location.valid():
                pts.append((round(n.location.lat, 6), round(n.location.lon, 6)))

        if len(pts) < 2:
            return

        self.ways_processed += 1
        if self.ways_processed % 1000000 == 0:
            print(f"Обработано путей: {self.ways_processed}...")

        if highway in ALLOWED_HIGHWAYS:
            road_type = 1 if highway in YARD_HIGHWAYS else 0
            for i in range(len(pts) - 1):
                lat1, lon1 = pts[i]
                lat2, lon2 = pts[i + 1]
                mid_lat = (lat1 + lat2) * 0.5
                mid_lon = (lon1 + lon2) * 0.5
                if not self._in_bbox(mid_lat, mid_lon):
                    continue
                t_lat = math.floor(mid_lat * 10.0)
                t_lon = math.floor(mid_lon * 10.0)
                self.roads[(t_lat, t_lon)].append((lat1, lon1, lat2, lon2, road_type))

        elif building and len(pts) >= 3:
            poly = simplify_polygon(pts, MAX_POLY_VERTS)
            if len(poly) >= 3:
                c_lat = sum(p[0] for p in poly) / len(poly)
                c_lon = sum(p[1] for p in poly) / len(poly)
                if not self._in_bbox(c_lat, c_lon):
                    return
                t_lat = math.floor(c_lat * 10.0)
                t_lon = math.floor(c_lon * 10.0)
                self.buildings[(t_lat, t_lon)].append(poly)

def write_tiles(slicer: OsmTileSlicer, out_dir: str):
    os.makedirs(out_dir, exist_ok=True)
    all_keys = set(slicer.roads.keys()) | set(slicer.buildings.keys())
    print(f"Запись и слияние {len(all_keys)} тайлов в {out_dir}...")

    written = 0
    merged = 0
    for (lat_idx, lon_idx) in sorted(all_keys):
        filename = f"{lat_idx:04d}_{lon_idx:04d}.bin"
        filepath = os.path.join(out_dir, filename)

        existing_roads, existing_bldgs = load_existing_tile(filepath)
        if existing_roads or existing_bldgs:
            merged += 1

        # Дедупликация дорог и зданий на стыках округов
        seen_roads = set(existing_roads)
        road_list = list(existing_roads)
        for r in slicer.roads.get((lat_idx, lon_idx), []):
            if r not in seen_roads:
                seen_roads.add(r)
                road_list.append(r)

        seen_bldgs = {tuple(b) for b in existing_bldgs}
        bldg_list = list(existing_bldgs)
        for b in slicer.buildings.get((lat_idx, lon_idx), []):
            tb = tuple(b)
            if tb not in seen_bldgs:
                seen_bldgs.add(tb)
                bldg_list.append(b)

        road_list = road_list[:65535]
        bldg_list = bldg_list[:65535]

        with open(filepath, "wb") as f:
            f.write(HDR_STRUCT.pack(TILE_MAGIC, len(road_list), len(bldg_list)))

            for lat1, lon1, lat2, lon2, r_type in road_list:
                f.write(ROAD_STRUCT.pack(lat1, lon1, lat2, lon2, r_type))

            for poly in bldg_list:
                cnt = len(poly)
                lats = [0.0] * MAX_POLY_VERTS
                lons = [0.0] * MAX_POLY_VERTS
                for idx, (plat, plon) in enumerate(poly):
                    lats[idx] = plat
                    lons[idx] = plon
                f.write(BLDG_STRUCT.pack(cnt, *lats, *lons))

        written += 1

    print(f"Готово! Записано файлов: {written} (из них объединено на стыках: {merged})")

def main():
    parser = argparse.ArgumentParser(description="Нарезка .osm.pbf в бинарные тайлы MRM1 для MotoRound_S3")
    parser.add_argument("--input", required=True, help="Путь к исходному .osm.pbf файлу")
    parser.add_argument("--output", default="tiles", help="Папка вывода .bin файлов")
    parser.add_argument("--bbox", default="", help="Фильтр границ: min_lat,min_lon,max_lat,max_lon")
    parser.add_argument("--idx", default="flex_mem", help="Индекс координат osmium")
    args = parser.parse_args()

    bbox_tuple = None
    if args.bbox.strip():
        parts = [float(x.strip()) for x in args.bbox.split(",")]
        if len(parts) == 4:
            bbox_tuple = (parts[0], parts[1], parts[2], parts[3])

    slicer = OsmTileSlicer(bbox=bbox_tuple)
    slicer.apply_file(args.input, locations=True, idx=args.idx)
    write_tiles(slicer, args.output)

if __name__ == "__main__":
    main()
