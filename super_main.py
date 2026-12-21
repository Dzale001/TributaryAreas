import ezdxf
import math
import pandas as pd
from shapely.geometry import Point, Polygon, LineString, MultiPoint, box
from shapely.affinity import scale as affine_scale
from shapely.ops import voronoi_diagram, unary_union
from shapely.strtree import STRtree

from collections import defaultdict


# ============================================================
# Utilità geometriche
# ============================================================
def _polygonal_part(geom):
    """Tiene solo la parte poligonale: scarta LineString/Point residui."""
    if geom is None or geom.is_empty:
        return Polygon()
    if geom.geom_type in ("Polygon", "MultiPolygon"):
        return geom
    if geom.geom_type == "GeometryCollection":
        polys = [g for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        return unary_union(polys) if polys else Polygon()
    return Polygon()


def _finalize_region(geom, bound_polygon):
    geom = _polygonal_part(geom)
    if geom.geom_type == "MultiPolygon":
        geom = unary_union(geom.buffer(1E-6)).buffer(-1E-6)
    return _polygonal_part(geom.intersection(bound_polygon))


# ============================================================
# Buffer reali
# ============================================================
def truebuffer(StructDataframe):
    StructDataframe["True Struct Buffer Polygon"] = StructDataframe["True Struct Buffer Polygon"].astype(object)
    StructDataframe["Difference Buffer"] = StructDataframe["Difference Buffer"].astype(object)

    n = len(StructDataframe)

    # 1. Sottrai gli altri elementi strutturali dal buffer di ciascuna struttura
    for i in range(n):
        current_id = StructDataframe.loc[i, "Struct ID"]
        base_buffer = StructDataframe.loc[i, "Struct Buffer Polygon"]
        if base_buffer is None or base_buffer.is_empty:
            continue

        other_polys = [
            StructDataframe.loc[j, "Struct Polygon"]
            for j in range(n)
            if StructDataframe.loc[j, "Struct ID"] != current_id and not StructDataframe.loc[j, "Struct Polygon"].is_empty
        ]

        if other_polys:
            res = base_buffer.difference(unary_union(other_polys))
        else:
            res = base_buffer

        if not res.is_empty:
            res = res.buffer(0)
        StructDataframe.loc[i, "True Struct Buffer Polygon"] = res

    # 2. Intersezioni tra i buffer veri risultanti
    for i in range(n):
        current_id = StructDataframe.loc[i, "Struct ID"]
        curr_buffer = StructDataframe.loc[i, "True Struct Buffer Polygon"]

        if curr_buffer is None or curr_buffer.is_empty:
            StructDataframe.loc[i, "Difference Buffer"] = Polygon()
            continue

        intersection_list = []
        for j in range(n):
            if StructDataframe.loc[j, "Struct ID"] != current_id:
                other_buffer = StructDataframe.loc[j, "True Struct Buffer Polygon"]
                if other_buffer is not None and not other_buffer.is_empty:
                    inter = curr_buffer.intersection(other_buffer)
                    if not inter.is_empty:
                        intersection_list.append(inter)

        if intersection_list:
            StructDataframe.loc[i, "Difference Buffer"] = unary_union(intersection_list).buffer(0)
        else:
            StructDataframe.loc[i, "Difference Buffer"] = Polygon()

    # 3. Sottrai le sovrapposizioni dai buffer
    for i in range(n):
        buf = StructDataframe.loc[i, "True Struct Buffer Polygon"]
        diff = StructDataframe.loc[i, "Difference Buffer"]
        if buf is not None and not buf.is_empty and diff is not None and not diff.is_empty:
            StructDataframe.loc[i, "True Struct Buffer Polygon"] = buf.difference(diff).buffer(0)

    return StructDataframe


def compute_lengths(StructDataframe):
    """Lunghezza = lato maggiore del rettangolo minimo ruotato che racchiude l'elemento
    (coincide con la dimensione maggiore del bounding box se l'elemento è ortogonale agli assi)."""
    lengths = []
    for poly in StructDataframe["Struct Polygon"]:
        rect = poly.minimum_rotated_rectangle
        if rect.geom_type == "Polygon":
            c = list(rect.exterior.coords)
            lengths.append(max(math.dist(c[k], c[k + 1]) for k in range(4)))
        else:  # geometria degenere
            minx, miny, maxx, maxy = poly.bounds
            lengths.append(max(maxx - minx, maxy - miny))
    StructDataframe["Length"] = lengths
    return StructDataframe


# ============================================================
# Stanze
# ============================================================
def split_rooms_by_direction(RoomsDataframe):
    newRoomsDataframe = pd.DataFrame(columns=RoomsDataframe.columns)
    for i in range(len(RoomsDataframe)):
        room_polygon = RoomsDataframe.loc[i, "Room Polygon"]
        min_x, min_y, max_x, max_y = room_polygon.bounds
        if RoomsDataframe.loc[i, "Direction"] == "X":
            cut = (min_x + max_x) / 2
            boxes = [box(min_x, min_y, cut, max_y), box(cut, min_y, max_x, max_y)]
        else:
            cut = (min_y + max_y) / 2
            boxes = [box(min_x, min_y, max_x, cut), box(min_x, cut, max_x, max_y)]
        j = 0
        for b in boxes:
            clipped = room_polygon.intersection(b)
            if clipped.is_empty:
                continue
            subs = [clipped] if clipped.geom_type == "Polygon" else list(clipped.geoms)
            for sub in subs:
                if sub.is_empty or sub.geom_type != "Polygon":
                    continue
                newRoomsDataframe.loc[len(newRoomsDataframe)] = {
                    "Room ID": str(RoomsDataframe.loc[i, "Room ID"]) + str(j),
                    "Room Points": sub.exterior.coords,
                    "Room Polygon": Polygon(sub.exterior.coords),
                    "Type": RoomsDataframe.loc[i, "Type"],
                    "Direction": RoomsDataframe.loc[i, "Direction"]}
                j += 1
    return newRoomsDataframe


# ============================================================
# Divisione anisotropa delle aree
# ============================================================
def _influence_limit(struct_polygon, direction, buffer):
    """Fascia ammessa: perpendicolarmente all'orditura l'ingombro dell'elemento ± buffer,
    lungo l'orditura illimitata."""
    sx0, sy0, sx1, sy1 = struct_polygon.bounds
    BIG = 1e7
    if direction == "X":
        return box(-BIG, sy0 - buffer, BIG, sy1 + buffer)
    return box(sx0 - buffer, -BIG, sx1 + buffer, BIG)


def _sites(poly, sX, sY, step):
    """Punti lungo il bordo dell'elemento, nello spazio scalato."""
    ring = list(affine_scale(poly, xfact=sX, yfact=sY, origin=(0, 0)).exterior.coords)
    pts = []
    for (x0, y0), (x1, y1) in zip(ring[:-1], ring[1:]):
        n = max(1, int(math.ceil(math.hypot(x1 - x0, y1 - y0) / step)))
        for k in range(n):
            # arrotondo: punti quasi coincidenti mandano in errore il Voronoi di GEOS
            pts.append((round(x0 + (x1 - x0) * k / n, 3), round(y0 + (y1 - y0) * k / n, 3)))
    return list(dict.fromkeys(pts))


def _assign(region, excluded, elems, sites, allowed, sX, sY, out):
    """Assegna `region` all'elemento più vicino che può prenderla (entro il suo limite).
    Quello che un elemento non può prendere passa al successivo più vicino."""
    region = _polygonal_part(region)
    if region.is_empty or region.area < 1e-6:
        return
    ids = [e for e in elems if e not in excluded]
    if not ids:
        # nessun elemento può prendere questa zona entro il proprio limite
        out["__non_assegnata__"].append(region)
        return

    if len(ids) == 1:
        cells = {ids[0]: region}
    else:
        label = {}
        for e in ids:
            for p in sites[e]:
                label[p] = e
        pts = list(label)
        sr = affine_scale(region, xfact=sX, yfact=sY, origin=(0, 0))
        x0, y0, x1, y1 = sr.bounds
        pad = max(x1 - x0, y1 - y0) * 0.5 + 1
        env = box(x0 - pad, y0 - pad, x1 + pad, y1 + pad)
        vor = None
        for nd in (3, 2, 1, 0):      # se GEOS fallisce, riprovo con coordinate più grossolane
            try:
                lab = {}
                for p, e in label.items():
                    lab[(round(p[0], nd), round(p[1], nd))] = e
                vor = voronoi_diagram(MultiPoint(list(lab)), envelope=env)
                label, pts = lab, list(lab)
                break
            except ValueError:
                continue
        if vor is None:
            raise ValueError("Voronoi non calcolabile per la stanza")
        vcells = list(vor.geoms)
        tree = STRtree(vcells)
        acc = defaultdict(list)
        for p in pts:
            for k in tree.query(Point(p), predicate="intersects"):
                acc[label[p]].append(vcells[k])
                break
        cells = {}
        for e, cs in acc.items():
            real = affine_scale(unary_union([c.buffer(1e-6) for c in cs]), xfact=1 / sX, yfact=1 / sY, origin=(0, 0))
            cells[e] = _polygonal_part(real.intersection(region))

    for e, part in cells.items():
        if part.is_empty:
            continue
        ok = _polygonal_part(part.intersection(allowed[e]))
        if not ok.is_empty:
            out[e].append(ok)
        rejected = part.difference(allowed[e])
        _assign(rejected, excluded | {e}, elems, sites, allowed, sX, sY, out)


def anisotropic_cleave(StructDataframe, RoomsDataframe, BoundDataframe, stretch, buffer):
    StructDataframe["Scaled Centroid"] = StructDataframe["Scaled Centroid"].astype(object)
    StructDataframe["Centroid"] = StructDataframe["Centroid"].astype(object)
    StructDataframe["Associated Regions"] = StructDataframe["Associated Regions"].astype(object)
    StructDataframe["Associated Regions"] = StructDataframe["Associated Regions"].apply(lambda _: {})   # {Room ID: [celle]}
    StructDataframe["True Regions"] = StructDataframe["True Regions"].astype(object)
    StructDataframe["Associated Rooms"] = StructDataframe["Associated Rooms"].astype(object)

    row_of = {StructDataframe.loc[k, "Struct ID"]: k for k in range(len(StructDataframe))}

    for i in range(len(RoomsDataframe)):
        room_id = RoomsDataframe.loc[i, "Room ID"]
        room_polygon = RoomsDataframe.loc[i, "Room Polygon"]
        direction = RoomsDataframe.loc[i, "Direction"]
        sX, sY = (1.0, stretch) if direction == "X" else (stretch, 1.0)

        elems = list(RoomsDataframe.loc[i, "Associated Structs"])
        # anche gli elementi entro `buffer` dalla stanza possono influenzarla
        for k in range(len(StructDataframe)):
            sid = StructDataframe.loc[k, "Struct ID"]
            if sid not in elems and StructDataframe.loc[k, "Struct Polygon"].distance(room_polygon) <= buffer + 1e-6:
                elems.append(sid)

        sites = {e: _sites(StructDataframe.loc[row_of[e], "Struct Polygon"], sX, sY, max(buffer / 2, 1))
                 for e in elems}
        allowed = {e: _polygonal_part(
                        _influence_limit(StructDataframe.loc[row_of[e], "Struct Polygon"], direction, buffer)
                        .intersection(room_polygon))
                   for e in elems}

        out = defaultdict(list)
        _assign(room_polygon, frozenset(), elems, sites, allowed, sX, sY, out)

        # zone fuori dal limite di tutti gli elementi (es. oltre l'estremità delle travi):
        # le do all'elemento più vicino ignorando il limite, così nessuna parte della stanza resta vuota
        orphan_zones = out.pop("__non_assegnata__", [])
        if orphan_zones and elems:
            free = {e: room_polygon for e in elems}
            for zone in orphan_zones:
                _assign(zone, frozenset(), elems, sites, free, sX, sY, out)
            print(f"Stanza {room_id}: {unary_union(orphan_zones).area:.0f} di area fuori dai limiti, assegnata all'elemento più vicino")

        for e, cs in out.items():
            StructDataframe.loc[row_of[e], "Associated Regions"].setdefault(room_id, []).extend(cs)

    all_buffer = unary_union(list(StructDataframe["True Struct Buffer Polygon"]))

    for i in range(len(StructDataframe)):
        struct_polygon = StructDataframe.loc[i, "Struct Polygon"]
        true_buffer = StructDataframe.loc[i, "True Struct Buffer Polygon"]
        other_buffer = all_buffer.difference(true_buffer)
        base = unary_union([struct_polygon, true_buffer])      # elemento + suo buffer

        associated_bound_polygon = BoundDataframe.loc[
            BoundDataframe["Bound ID"] == StructDataframe.loc[i, "Associated Bound"], "Bound Polygon"].values[0]

        true_regions = {}
        covered_rooms = []
        for room_id, cells in StructDataframe.loc[i, "Associated Regions"].items():
            room_polygon = RoomsDataframe.loc[RoomsDataframe["Room ID"] == room_id, "Room Polygon"].values[0]
            # celle assegnate + la parte di elemento/buffer che cade in questa stanza
            piece = unary_union(cells + [base.intersection(room_polygon)])
            piece = _finalize_region(piece.difference(other_buffer), associated_bound_polygon)
            if piece.is_empty:
                continue
            true_regions[room_id] = piece
            covered_rooms.append(room_polygon)

        # parte di elemento/buffer che non cade in nessuna delle stanze associate
        leftover = base.difference(unary_union(covered_rooms)).difference(other_buffer)
        leftover = _finalize_region(leftover, associated_bound_polygon)
        if not leftover.is_empty:
            true_regions["Extra"] = leftover

        StructDataframe.at[i, "True Regions"] = true_regions                       # {ID regione: Polygon}
        StructDataframe.at[i, "Associated Rooms"] = [k for k in true_regions if k != "Extra"]

    return StructDataframe


# ============================================================
# Pulizia dei pezzi scollegati
# ============================================================
def prune_disconnected_regions(StructDataframe, tol=1e-6, min_shared=1e-3):
    """
    Per ogni elemento strutturale tiene solo i pezzi di regione collegati,
    direttamente o tramite altri pezzi, all'elemento stesso.
    I pezzi isolati vengono riassegnati alla struttura adiacente (stesso piano).
    """
    orphans = []
    for i in StructDataframe.index:
        regions = StructDataframe.at[i, "True Regions"]
        if not regions:
            continue
        struct_polygon = StructDataframe.at[i, "Struct Polygon"]
        bound_id = StructDataframe.at[i, "Associated Bound"]

        parts = []
        for room_id, geom in regions.items():
            geom = _polygonal_part(geom)
            if geom.is_empty:
                continue
            subs = geom.geoms if geom.geom_type == "MultiPolygon" else [geom]
            parts.extend((room_id, p) for p in subs if not p.is_empty)

        kept = {k for k, (_, p) in enumerate(parts) if p.distance(struct_polygon) <= tol}
        frontier = list(kept)
        while frontier:
            cur = frontier.pop()
            for k, (_, p) in enumerate(parts):
                if k not in kept and p.distance(parts[cur][1]) <= tol:
                    kept.add(k)
                    frontier.append(k)

        new_regions = defaultdict(list)
        for k, (room_id, p) in enumerate(parts):
            if k in kept:
                new_regions[room_id].append(p)
            else:
                orphans.append((room_id, p, bound_id, i))

        StructDataframe.at[i, "True Regions"] = {rid: unary_union(ps) for rid, ps in new_regions.items()}
        StructDataframe.at[i, "Associated Rooms"] = [k for k in new_regions if k != "Extra"]

    # ---- riassegnazione degli orfani: UNA volta sola, dopo aver raccolto tutti gli orfani ----
    def shared_length(a, b):
        return b.boundary.intersection(a.buffer(tol)).length

    pending = list(orphans)
    while pending:
        assigned_now = []
        for item in pending:
            room_id, poly, bound_id, origin = item
            best_i, best_len, best_same_room = None, min_shared, False

            for j in StructDataframe.index:
                if j == origin or StructDataframe.at[j, "Associated Bound"] != bound_id:
                    continue
                for rid, geom in StructDataframe.at[j, "True Regions"].items():
                    L = shared_length(poly, geom)
                    if L <= min_shared:
                        continue
                    same_room = (rid == room_id)
                    # preferisco regioni della stessa stanza, poi il bordo più lungo
                    if best_i is None or (same_room, L) > (best_same_room, best_len):
                        best_i, best_len, best_same_room = j, L, same_room

            if best_i is not None:
                regions = StructDataframe.at[best_i, "True Regions"]
                regions[room_id] = unary_union([regions[room_id], poly]) if room_id in regions else poly
                StructDataframe.at[best_i, "Associated Rooms"] = [k for k in regions if k != "Extra"]
                assigned_now.append(item)

        if not assigned_now:
            break
        pending = [o for o in pending if o not in assigned_now]

    # ultimo fallback: pezzi che non toccano nessuno -> struttura più vicina nello stesso piano
    for room_id, poly, bound_id, origin in pending:
        cands = [j for j in StructDataframe.index
                 if j != origin and StructDataframe.at[j, "Associated Bound"] == bound_id]
        if not cands:
            continue
        j = min(cands, key=lambda j: poly.distance(StructDataframe.at[j, "Struct Polygon"]))
        regions = StructDataframe.at[j, "True Regions"]
        regions["Extra"] = unary_union([regions["Extra"], poly]) if "Extra" in regions else poly
        print(f"Pezzo isolato (area {poly.area:.1f}) assegnato per vicinanza alla struttura {StructDataframe.at[j, 'Struct ID']}")

    return StructDataframe


# ============================================================
# Lettura DXF e pipeline
# ============================================================
def create_areas(file_path, buffer, stretch):
    doc = ezdxf.readfile(file_path)
    msp = doc.modelspace()
    struct_columns = ["Struct ID", "Text", "Struct Points", "Struct Polygon", "Struct Buffer Polygon", "True Struct Buffer Polygon", "Difference Buffer", "Centroid", "Scaled Centroid", "Associated Rooms", "Associated Regions", "True Regions", "Associated Bound"]
    rooms_columns = ["Room ID", "Room Points", "Room Polygon", "Associated Structs", "Type", "Direction"]
    bound_columns = ["Bound ID", "Bound Points", "Bound Polygon", "Associated Structs", "Associated Regions", "Number"]
    StructDataframe = pd.DataFrame(columns=struct_columns)
    RoomsDataframe = pd.DataFrame(columns=rooms_columns)
    BoundDataframe = pd.DataFrame(columns=bound_columns)

    dir_polylines = {}
    mtexts = {}

    for entity in msp:
        if entity.dxftype() == "LWPOLYLINE":
            points = [(float(p[0]), float(p[1])) for p in entity.get_points()]
            layer = entity.dxf.layer
            if layer == "AREE":
                StructDataframe.loc[len(StructDataframe)] = {"Struct ID": entity.dxf.handle,
                                                            "Struct Points": points,
                                                            "Struct Polygon": Polygon(points),
                                                            "Struct Buffer Polygon": Polygon(points).buffer(buffer, join_style="mitre", mitre_limit=100),
                                                            "Centroid": Polygon(points).centroid}
            elif layer == "BOUND":
                BoundDataframe.loc[len(BoundDataframe)] = {"Bound ID": entity.dxf.handle,
                                                          "Bound Points": points,
                                                          "Bound Polygon": Polygon(points)}
            elif layer in ("SCALE", "STANZE", "AGGETTI"):
                room_type = {"SCALE": "Stairs", "STANZE": "Room", "AGGETTI": "Other"}[layer]
                RoomsDataframe.loc[len(RoomsDataframe)] = {"Room ID": entity.dxf.handle,
                                                          "Room Points": points,
                                                          "Room Polygon": Polygon(points),
                                                          "Type": room_type}
            elif layer == "ORDITURA":
                dir_polylines[entity.dxf.handle] = {"points": points,
                                                    "polygon": LineString(points),
                                                    "closed": entity.closed}

        elif entity.dxftype() == "MTEXT" and entity.dxf.layer == "AREE":
            point = (float(entity.dxf.insert[0]), float(entity.dxf.insert[1]))
            mtexts[entity.dxf.handle] = {"text": entity.plain_text(),
                                         "point": Point(point),
                                         "insert": point}

    # Orditura dentro la stanza
    RoomsDataframe["Direction"] = RoomsDataframe["Direction"].astype(object)
    for i in range(len(RoomsDataframe)):
        for key, value in dir_polylines.items():
            if len(value["points"]) > 2:
                raise ValueError("Numero di punti maggiore di due")
            x0, y0 = value["points"][0]
            x1, y1 = value["points"][1]
            direction = "Y" if abs(y1 - y0) > abs(x1 - x0) else "X"
            if RoomsDataframe["Room Polygon"].iloc[i].contains(value["polygon"]):
                RoomsDataframe.loc[i, "Direction"] = direction

    # Testo dentro gli elementi strutturali
    StructDataframe["Text"] = StructDataframe["Text"].astype(object)
    for i in range(len(StructDataframe)):
        for key, value in mtexts.items():
            if StructDataframe.loc[i, "Struct Polygon"].contains(value["point"]):
                StructDataframe.loc[i, "Text"] = value["text"]

    StructDataframe = truebuffer(StructDataframe)
    RoomsDataframe = split_rooms_by_direction(RoomsDataframe)

    # Elementi strutturali che intersecano le stanze
    RoomsDataframe["Associated Structs"] = RoomsDataframe["Associated Structs"].apply(lambda _: [])
    StructDataframe["Associated Rooms"] = StructDataframe["Associated Rooms"].apply(lambda _: [])
    for i in range(len(RoomsDataframe)):
        for j in range(len(StructDataframe)):
            if RoomsDataframe.loc[i, "Room Polygon"].intersects(StructDataframe.loc[j, "Struct Polygon"]):
                RoomsDataframe.loc[i, "Associated Structs"].append(StructDataframe.loc[j, "Struct ID"])
                StructDataframe.loc[j, "Associated Rooms"].append(RoomsDataframe.loc[i, "Room ID"])

    # Elementi strutturali per piano
    StructDataframe["Associated Bound"] = StructDataframe["Associated Bound"].astype(object)
    BoundDataframe["Associated Structs"] = BoundDataframe["Associated Structs"].apply(lambda _: [])
    BoundDataframe["Associated Structs"] = BoundDataframe["Associated Structs"].astype(object)
    for i in range(len(StructDataframe)):
        for j in range(len(BoundDataframe)):
            if BoundDataframe.loc[j, "Bound Polygon"].contains(StructDataframe.loc[i, "Struct Polygon"]):
                StructDataframe.loc[i, "Associated Bound"] = BoundDataframe.loc[j, "Bound ID"]
                BoundDataframe.loc[j, "Associated Structs"].append(StructDataframe.loc[i, "Struct ID"])

    StructDataframe = anisotropic_cleave(StructDataframe, RoomsDataframe, BoundDataframe, stretch, buffer)
    StructDataframe = prune_disconnected_regions(StructDataframe, tol=0.0001)
    StructDataframe = compute_lengths(StructDataframe)
    # serve al viewer per sapere se ogni regione è stanza, scala o aggetto
    StructDataframe.attrs["room_types"] = dict(zip(RoomsDataframe["Room ID"], RoomsDataframe["Type"]))
    return StructDataframe


if __name__ == "__main__":
    buffer = 30
    stretch = 25
    df = create_areas("Disegno1.dxf", buffer, stretch)