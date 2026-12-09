"""
Distance markers along the route.

Used in hiking_slope_tool_dockwidget.py (there: from .route_markers import RouteMarkerManager).

How it works: at the set interval (e.g. every 1000 m) a point is placed on the
route. Every point shows
  - the distance to the end of the route
  - the remaining elevation gain uphill (and downhill) to the end.

For route type "Out and back" the highest point of the line is the summit:
  - markers only on the way up: from the start to the summit at the set
    interval, plus one marker at the summit (the way back passes the same spots)
  - every marker shows distance and elevation gain to the summit (way up) AND to
    the end for the way back, i.e. from the point of the way back that is
    closest to the marker.

The points are in their own point layer ("<route> – distance markers").
It is temporary at first, but may be saved (e.g. as GeoPackage);
the route remembers its marker layer (MARKER_LAYER_PROPERTY).

There are two kinds of markers (field "origin"):
  - fixed markers ("auto") at the set interval. If the route is edited,
    the manager places them again after a short pause (like the styling).
  - own markers ("user"): the user places or moves a point in the marker layer.
    The manager snaps it to the route and calculates the values.
    If the route is edited, own markers stay where they are and get new
    values. If an own marker is no longer on the route afterwards (the section
    was moved), it is deleted.

Elevations come from the same elevation model and cache as the slope.
So that the elevation gain does not get too large due to noise in the DEM, the
elevation profile is smoothed over approx. 30 m beforehand.
"""

import json
import math
import os

import numpy as np

from qgis.core import (
    NULL,
    Qgis,
    QgsCoordinateTransform,
    QgsEditFormConfig,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPalLayerSettings,
    QgsPointXY,
    QgsProject,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsMarkerSymbol,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QObject, QTimer, QVariant
from qgis.PyQt.QtGui import QColor, QFont

from .dem_cache import SOURCES, TilesMissing
from .slope_core import _cumdist, _interp_xy, _parts_xy, dem_xy, metric_crs_for

MARKER_PROPERTY = "steigung_plugin/markers"   # Layer property of the route (JSON)
SMOOTH_M = 0.0                               # Smoothing of the elevation profile in meters
DEFAULT_INTERVAL = 1000.0
UPDATE_DELAY_MS = 400                         # Pause after editing before recalculating
MARKER_LAYER_PROPERTY = "steigung_plugin/marker_layer"   # Layer property of the route: ID of the marker layer
ORIGIN_AUTO = "auto"                          # fixed marker at the set interval (recreated)
ORIGIN_USER = "user"                          # own marker of the user (kept)
ON_ROUTE_TOL_M = 1.0                          # own marker further away from the route: section was moved -> move along

# Fields of the marker layer (name, type). Names at most 10 characters long: Shapefile
# truncates longer names, and the manager would no longer find its fields.
FIELDS = [
    ("dist_end_m", QVariant.Double),         # Distance to the end
    ("dist_sta_m", QVariant.Double),         # Distance from the start
    ("asc_end_m", QVariant.Double),          # Ascent to the end
    ("desc_end_m", QVariant.Double),         # Descent to the end
    ("dist_sum_m", QVariant.Double),         # to the summit: only Out and back, before the summit
    ("asc_sum_m", QVariant.Double),
    ("desc_sum_m", QVariant.Double),
    ("t_end_min", QVariant.Double),          # Walking time DIN 33466 to the end
    ("t_sum_min", QVariant.Double),          # only Out and back, to the summit
    ("label", QVariant.String),
    ("origin", QVariant.String),             # ORIGIN_AUTO or ORIGIN_USER
]
# Earlier, longer field names: removed from existing marker layers
LEGACY_FIELDS = ("dist_from_m", "ascent_rest_m", "descent_rest_m", "dist_summit_m",
                 "ascent_summit_m", "descent_summit_m", "time_end_min", "time_summit_min")


# --------------------------------------------------------------------------- Calculation
def _fmt_km(m):
    return f"{m / 1000.0:.1f}".replace(".", ",") + " km"


# Walking time according to DIN 33466 (trail manual of the Alpine clubs, 1.6.2.5):
# per hour 4 km horizontal, 300 m ascent, 500 m descent
WALK_KM_PER_H = 4.0
WALK_UP_M_PER_H = 300.0
WALK_DOWN_M_PER_H = 500.0


def walking_time_h(dist, ascent, descent):
    """
    Walking time in hours according to DIN 33466: calculate the time for the horizontal distance and the time
    for ascent and descent separately, then halve the smaller value and
    add it to the larger one. dist, ascent, descent in m. NaN if elevations are missing.
    """
    if math.isnan(ascent) or math.isnan(descent):
        return float("nan")
    t_hor = dist / 1000.0 / WALK_KM_PER_H
    t_ver = ascent / WALK_UP_M_PER_H + descent / WALK_DOWN_M_PER_H
    return max(t_hor, t_ver) + min(t_hor, t_ver) / 2.0


def _fmt_time(hours):
    """'1:45 h', rounded to 5 minutes."""
    if math.isnan(hours):
        return "–"
    minutes = int(round(hours * 60 / 5.0)) * 5
    return f"{minutes // 60}:{minutes % 60:02d} h"


def _fmt_part(dist, ascent, descent):
    """'3,5 km · ↑420 m · ↓130 m · 2:05 h'"""
    asc = "–" if math.isnan(ascent) else f"{ascent:.0f} m"
    desc = "–" if math.isnan(descent) else f"{descent:.0f} m"
    time = _fmt_time(walking_time_h(dist, ascent, descent))
    return f"{_fmt_km(dist)} · ↑{asc} · ↓{desc} · {time}"


def make_label(dist_end, ascent, descent, summit=None, is_summit=False, outback=False,
               is_start=False):
    """
    Label of a point.
    Each part ends with the walking time according to DIN 33466, e.g. '· 2:05 h'.
    One way:      '3,5 km · ↑420 m · ↓130 m · 2:05 h' (at the destination: 'End')
    At the start (is_start) 'Start' is added in the first line, below it the values
    for the whole route.
    Out and back: summit = (distance, ascent, descent) to the summit or None
      ▲ = from here to the summit (way up)
      ▼ = from here to the end, when passing here on the way back
      before the summit:  '▲ 1,2 km · ↑300 m · ↓20 m'  +  '▼ 2,3 km · ↑20 m · ↓300 m'
      at the summit:      '▲'  +  '▼ …'  (whole descent summit -> end)
      at the start:       '▲ …'  +  '▼ End'
    """
    if not outback:
        if dist_end <= 0.5:
            return "End"
        text = _fmt_part(dist_end, ascent, descent)
    else:
        up = f"▲ {_fmt_part(*summit)}" if summit is not None else "▲"
        down = "▼ End" if dist_end <= 0.5 else f"▼ {_fmt_part(dist_end, ascent, descent)}"
        text = f"{up}\n{down}"
    return f"Start\n{text}" if is_start else text


def _smooth(h, step):
    """Moving average over approx. SMOOTH_M meters (edges weighted correctly)."""
    w = max(1, int(round(SMOOTH_M / step)))
    if w <= 1 or len(h) < 3:
        return h
    if w % 2 == 0:
        w += 1
    kernel = np.ones(w)
    num = np.convolve(h, kernel, mode="same")
    den = np.convolve(np.ones_like(h), kernel, mode="same")
    return num / den


class RouteProfile:
    """
    Sampled route with elevation profile. Basis for markers at any position:
    the fixed markers at the interval 'interval' and the user's own markers.
    All distances 's' count in the direction of travel (with reverse from the end of the line).
    """

    def __init__(self):
        self.same_crs = True     # Layer CRS is already metric
        self.to_metric = None    # QgsCoordinateTransform layer -> metric CRS
        self.to_layer = None     # and back
        self.parts = []          # [(xy, cum, offset)]: vertices of the line (metric)
        self.reverse = False
        self.X = self.Y = self.D = None      # Sample points along the route
        self.H = None                        # Elevations at the sample points (filled, smoothed if needed)
        self.total = 0.0                     # Length of the route in m
        self.up_rest = self.down_rest = None  # Ascent/descent from sample point i to the end
        self.s_peak = None                   # only "Out and back": distance to the summit
        self.up_summit = self.down_summit = None


def route_profile(geom, layer_crs, dem, source_id, reverse=False,
                  transform_context=None, route_type="oneway"):
    """
    Sample the route and get the elevations. Returns a RouteProfile (None for an empty line).
    Raises TilesMissing if elevation tiles still have to be loaded.
    """
    if geom is None or geom.isEmpty():
        return None
    ctx = transform_context or QgsProject.instance().transformContext()
    step = SOURCES[source_id].step_m
    p = RouteProfile()

    # 1. into the metric CRS
    metric = metric_crs_for(layer_crs, geom)
    p.same_crs = metric == layer_crs
    p.to_metric = QgsCoordinateTransform(layer_crs, metric, ctx)
    p.to_layer = QgsCoordinateTransform(metric, layer_crs, ctx)
    g = QgsGeometry(geom)
    if not p.same_crs:
        g.transform(p.to_metric)

    # 2. sample all parts evenly and append them to each other
    xs, ys, ds = [], [], []
    offset = 0.0
    for xy in _parts_xy(g):
        cum = _cumdist(xy)
        length = cum[-1]
        if length <= 0:
            continue
        n = max(2, int(math.ceil(length / step)) + 1)
        dist = np.linspace(0.0, length, n)
        pts = _interp_xy(xy, cum, dist)
        xs.append(pts[:, 0])
        ys.append(pts[:, 1])
        ds.append(dist + offset)
        p.parts.append((xy, cum, offset))
        offset += length
    if not ds:
        return None
    X, Y, D = np.concatenate(xs), np.concatenate(ys), np.concatenate(ds)
    total = float(D[-1])

    # 3. Elevations: sample points into the CRS of the elevation model
    dx, dy = dem_xy(source_id, metric, np.column_stack([X, Y]), ctx)
    H, missing = dem.sample_many(source_id, dx, dy)
    if missing:
        dem.request(source_id, missing)
        raise TilesMissing(missing)

    # Reverse the direction: the end becomes the start
    if reverse:
        X, Y, H = X[::-1], Y[::-1], H[::-1]
        D = total - D[::-1]

    # Fill gaps without data along the distance, then smooth
    ok = ~np.isnan(H)
    i_peak = None
    if ok.sum() >= 2:
        H = np.interp(D, D[ok], H[ok])
        H = _smooth(H, step)
        dh = np.diff(H)
        up = np.clip(dh, 0, None)
        down = np.clip(-dh, 0, None)
        # Sum from point i to the end
        p.up_rest = np.concatenate([np.cumsum(up[::-1])[::-1], [0.0]])
        p.down_rest = np.concatenate([np.cumsum(down[::-1])[::-1], [0.0]])
        if route_type == "outback":
            # Summit = highest point of the smoothed profile
            i_peak = int(np.argmax(H))
            up_cum = np.concatenate([[0.0], np.cumsum(up)])       # Ascent from the start to i
            down_cum = np.concatenate([[0.0], np.cumsum(down)])
            p.up_summit = up_cum[i_peak] - up_cum                 # valid for i <= i_peak
            p.down_summit = down_cum[i_peak] - down_cum
    else:
        p.up_rest = p.down_rest = np.full(len(D), np.nan)

    p.X, p.Y, p.D, p.total = X, Y, D, total
    p.H = H
    p.reverse = bool(reverse)
    p.s_peak = float(D[i_peak]) if i_peak is not None else None
    return p


def auto_positions(p, interval, include_end=True):
    """Distances of the fixed markers: start, then every 'interval' meters, optionally the destination."""
    interval = max(float(interval), 1.0)
    if p.s_peak is None:
        pos = list(np.arange(0.0, p.total - 1.0, interval)) or [0.0]
        if include_end:
            pos.append(p.total)
    else:
        # Out and back: markers only on the way up (start -> summit) at the interval 'interval',
        # plus one marker at the summit. The way back gets no markers of its own because it
        # passes the same spots; every marker shows summit AND end.
        pos = list(np.arange(0.0, p.s_peak - 1.0, interval))
        pos.append(p.s_peak)
    return [float(s) for s in pos]


def marker_at(p, s, xy=None, point=None):
    """
    Values of a marker at the distance 's' (meters from the start in the direction of travel).

    xy / point: exact position of the marker (metric / in the layer CRS) if it is already
    known (own markers from locate()). Otherwise it is determined from 's'.

    Returns: dict with
      point     QgsPointXY in the layer CRS
      dist_end  distance to the end in m
      dist_from distance from the start in m
      ascent    remaining ascent to the end in m
      descent   remaining descent to the end in m
      summit    only "Out and back", before the summit: (distance, ascent, descent)
                to the summit in m, otherwise None
      is_summit True for the marker at the summit
    """
    s = float(min(max(s, 0.0), p.total))
    summit, is_summit = None, False
    if p.s_peak is not None:
        if abs(s - p.s_peak) < 1.0:
            is_summit = True
        elif s < p.s_peak:
            summit = (p.s_peak - s,
                      max(float(np.interp(s, p.D, p.up_summit)), 0.0),
                      max(float(np.interp(s, p.D, p.down_summit)), 0.0))
    if xy is None:
        x = float(np.interp(s, p.D, p.X))
        y = float(np.interp(s, p.D, p.Y))
    else:
        x, y = float(xy[0]), float(xy[1])
    # Values to the end from this point
    s_end = s
    if p.s_peak is not None and not is_summit and s < p.s_peak:
        # Out and back: find the point on the way back (after the summit) that is
        # closest to the marker. From there distance and elevation gain count up
        # to the end, i.e. only the descent from here, not the whole way over the summit.
        back = p.D >= p.s_peak
        d2 = (p.X[back] - x) ** 2 + (p.Y[back] - y) ** 2
        s_end = float(p.D[back][int(np.argmin(d2))])
    if point is None:
        point = QgsPointXY(x, y)
        if not p.same_crs:
            point = p.to_layer.transform(point)
    return {
        "point": point,
        "dist_from": float(s),
        "dist_end": max(p.total - s_end, 0.0),
        "ascent": float(np.interp(s_end, p.D, p.up_rest)),
        "descent": float(np.interp(s_end, p.D, p.down_rest)),
        "summit": summit,
        "is_summit": is_summit,
        "outback": p.s_peak is not None,
    }


def locate(p, point):
    """
    Closest point of the route to 'point' (QgsPointXY in the layer CRS).
    Returns (s, distance in m, point on the route in the layer CRS, (x, y) metric).
    Calculated on the real vertices of the line, not on the sample points.
    """
    q = point if p.same_crs else p.to_metric.transform(point)
    x, y = q.x(), q.y()
    ss, dd, pxs, pys = [], [], [], []
    for xy, cum, offset in p.parts:
        a = xy[:-1]
        ab = xy[1:] - a
        len2 = (ab ** 2).sum(axis=1)
        t = ((x - a[:, 0]) * ab[:, 0] + (y - a[:, 1]) * ab[:, 1]) / np.where(len2 > 0, len2, 1.0)
        t = np.clip(t, 0.0, 1.0)
        px = a[:, 0] + t * ab[:, 0]
        py = a[:, 1] + t * ab[:, 1]
        ss.append(offset + cum[:-1] + t * np.sqrt(len2))
        dd.append(np.hypot(px - x, py - y))
        pxs.append(px)
        pys.append(py)
    s, d = np.concatenate(ss), np.concatenate(dd)
    px, py = np.concatenate(pxs), np.concatenate(pys)
    if p.reverse:
        s = p.total - s
    i = int(np.argmin(d))
    if p.s_peak is not None:
        # Out and back: if the way up and the way back are at the same spot, the way up counts
        # (as with the fixed markers, which show summit AND end).
        out = np.flatnonzero(s <= p.s_peak + 1e-6)
        if len(out):
            j = int(out[np.argmin(d[out])])
            if d[j] <= d[i] + 0.5:
                i = j
    snapped = QgsPointXY(float(px[i]), float(py[i]))
    if not p.same_crs:
        snapped = p.to_layer.transform(snapped)
    return float(s[i]), float(d[i]), snapped, (float(px[i]), float(py[i]))


# --------------------------------------------------------------------------- Settings on the layer
def get_settings(layer):
    """{'enabled': bool, 'interval': float, 'reverse': bool, 'source': str,
    'route_type': 'oneway' | 'outback' | 'loop'} or None."""
    text = layer.customProperty(MARKER_PROPERTY)
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def set_settings(layer, settings):
    if settings is None:
        layer.removeCustomProperty(MARKER_PROPERTY)
    else:
        layer.setCustomProperty(MARKER_PROPERTY, json.dumps(settings))


# --------------------------------------------------------------------------- Point layer
def _create_marker_layer(route):
    crs = route.crs().authid() or route.crs().toWkt()
    layer = QgsVectorLayer(f"Point?crs={crs}", f"{route.name()} – distance markers", "memory")
    layer.dataProvider().addAttributes([QgsField(name, typ) for name, typ in FIELDS])
    layer.updateFields()

    symbol = QgsMarkerSymbol.createSimple({
        "name": "circle", "color": "255,255,255", "outline_color": "40,40,40",
        "outline_width": "0.5", "size": "2.6",
    })
    layer.renderer().setSymbol(symbol)

    fmt = QgsTextFormat()
    font = QFont("Arial")
    font.setBold(True)
    fmt.setFont(font)
    fmt.setSize(7.5)
    fmt.setColor(QColor("#222222"))
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(0.50)
    buf.setColor(QColor("white"))
    fmt.setBuffer(buf)
    pal = QgsPalLayerSettings()
    pal.fieldName = "label"
    pal.setFormat(fmt)
    try:
        pal.placement = QgsPalLayerSettings.OrderedPositionsAroundPoint
    except AttributeError:
        pass
    pal.dist = 2.5
    layer.setLabeling(QgsVectorLayerSimpleLabeling(pal))
    layer.setLabelsEnabled(True)
    # Place a new marker by click without opening the attribute form:
    # the plugin calculates the values.
    try:
        cfg = layer.editFormConfig()
        try:
            cfg.setSuppress(Qgis.AttributeFormSuppression.On)
        except AttributeError:  # older QGIS versions
            cfg.setSuppress(QgsEditFormConfig.SuppressOn)
        layer.setEditFormConfig(cfg)
    except Exception:
        pass
    return layer


def _add_above(marker_layer, route):
    """Insert the point layer into the layer tree directly above the route."""
    project = QgsProject.instance()
    project.addMapLayer(marker_layer, False)
    root = project.layerTreeRoot()
    node = root.findLayer(route.id())
    if node is not None and node.parent() is not None:
        parent = node.parent()
        parent.insertLayer(parent.children().index(node), marker_layer)
    else:
        root.insertLayer(0, marker_layer)


# --------------------------------------------------------------------------- Writing helpers
def _is_null(v):
    return v is None or v == NULL


def _differs(old, new):
    """True if the field contains something other than the newly calculated value."""
    if new is None:
        return not _is_null(old)
    if _is_null(old):
        return True
    if isinstance(new, float):
        try:
            return abs(float(old) - new) > 1e-6
        except (TypeError, ValueError):
            return True
    return old != new


def _marker_values(m, origin):
    """Field name -> value for a marker from marker_at()."""
    sm = m["summit"]
    at_summit = 0.0 if m["is_summit"] else None
    t_end = walking_time_h(m["dist_end"], m["ascent"], m["descent"])
    t_sum = walking_time_h(*sm) if sm else at_summit
    return {
        "dist_end_m": round(m["dist_end"], 1),
        "dist_sta_m": round(m["dist_from"], 1),
        "asc_end_m": None if math.isnan(m["ascent"]) else round(m["ascent"], 1),
        "desc_end_m": None if math.isnan(m["descent"]) else round(m["descent"], 1),
        "dist_sum_m": round(sm[0], 1) if sm else at_summit,
        "asc_sum_m": round(sm[1], 1) if sm else at_summit,
        "desc_sum_m": round(sm[2], 1) if sm else at_summit,
        "t_end_min": None if math.isnan(t_end) else float(round(t_end * 60)),
        "t_sum_min": None if t_sum is None or math.isnan(t_sum) else float(round(t_sum * 60)),
        "label": make_label(m["dist_end"], m["ascent"], m["descent"],
                            sm, m["is_summit"], m["outback"], is_start=m["dist_from"] <= 0.5),
        "origin": origin,
    }


def _changed_attrs(feat, fields, values):
    """{field index: value} only for fields whose value has changed.
    Access via the field name: a saved layer (e.g. GeoPackage) has an
    additional field 'fid' in first position, so the position of the fields is not fixed."""
    out = {}
    for name, val in values.items():
        idx = fields.lookupField(name)
        if idx >= 0 and _differs(feat.attribute(idx), val):
            out[idx] = val
    return out


def _point_geom(point, to_marker):
    return QgsGeometry.fromPointXY(to_marker.transform(point) if to_marker else point)


def _new_feature(fields, m, to_marker):
    """Fixed marker as a new feature."""
    feat = QgsFeature(fields)
    feat.setGeometry(_point_geom(m["point"], to_marker))
    for name, val in _marker_values(m, ORIGIN_AUTO).items():
        idx = fields.lookupField(name)
        if idx >= 0:
            feat.setAttribute(idx, val)
    return feat


def _ensure_fields(layer):
    """Bring the fields up to date (layers from older versions):
    add missing fields, remove fields with the earlier long names.
    Returns True if the field 'origin' was newly added."""
    fields = layer.fields()
    missing = [QgsField(name, typ) for name, typ in FIELDS if fields.lookupField(name) < 0]
    if missing:
        if layer.isEditable():
            for field in missing:
                layer.addAttribute(field)
        else:
            layer.dataProvider().addAttributes(missing)
        layer.updateFields()
    # delete from the back so that the remaining positions stay valid
    old = sorted((i for i in (layer.fields().lookupField(n) for n in LEGACY_FIELDS) if i >= 0),
                 reverse=True)
    if old:
        if layer.isEditable():
            for idx in old:
                layer.deleteAttribute(idx)
        else:
            layer.dataProvider().deleteAttributes(old)
        layer.updateFields()
    return any(field.name() == "origin" for field in missing)


def _transforms(marker_layer, route, ctx):
    """(marker CRS -> route CRS, back); (None, None) if both are the same."""
    if marker_layer.crs() == route.crs():
        return None, None
    return (QgsCoordinateTransform(marker_layer.crs(), route.crs(), ctx),
            QgsCoordinateTransform(route.crs(), marker_layer.crs(), ctx))


def _feature_point(feat, to_route):
    """Position of a marker in the route CRS."""
    v = feat.geometry().vertexAt(0)
    pt = QgsPointXY(v.x(), v.y())
    return to_route.transform(pt) if to_route else pt


def _nearest(profiles, point):
    """Closest point across all routes of the layer:
    (profile, s, distance in m, point on the route, (x, y) metric) or None."""
    best = None
    for p in profiles:
        s, dist, snapped, xy = locate(p, point)
        if best is None or dist < best[2]:
            best = (p, s, dist, snapped, xy)
    return best


def _is_temporary(layer):
    return layer.providerType() == "memory"


def _layer_file(layer):
    """File containing a layer ('' for temporary layers)."""
    if not isinstance(layer, QgsVectorLayer) or _is_temporary(layer):
        return ""
    return layer.source().split("|")[0]


def gpkg_layer_names(path):
    """Names of the layers in a GeoPackage file (empty if it cannot be opened)."""
    try:
        from osgeo import ogr
        ds = ogr.Open(path)
        if ds is None:
            return []
        return [ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())]
    except Exception:
        return []


def _same_file(a, b):
    return bool(a and b) and \
        os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _is_point_layer(layer):
    return isinstance(layer, QgsVectorLayer) and layer.geometryType() == _point_type()


def _point_type():
    try:
        return Qgis.GeometryType.Point
    except AttributeError:  # QGIS < 3.30
        return QgsWkbTypes.PointGeometry


# --------------------------------------------------------------------------- Manager
class RouteMarkerManager(QObject):
    """
    Manages the distance markers for all route layers.
    - enable()/disable() switch the markers for a route on or off
    - editing the route or new elevation tiles trigger a recalculation:
      fixed markers are placed again, own markers keep their position and
      get new values; own markers that are no longer on the route
      (moved section) are deleted
    - if the user places or moves a marker, it is snapped to the route
      and its values are calculated
    """

    def __init__(self, dem_cache, parent=None):
        super().__init__(parent)
        self.dem = dem_cache
        self._markers = {}     # route_id -> marker layer id
        self._timers = {}      # route_id -> QTimer
        self._connected = {}   # route_id -> route layer
        self._watched = {}     # marker layer id -> (layer, handler, route_id)
        self._pending = {}     # marker layer id -> fids the user has just edited
        self._retry = {}       # marker layer id -> edited fids for which elevations were still missing
        self._writing = False  # True while the manager itself writes into a marker layer
        self._save_paths = {}  # route_id -> (file, layer name or None, append to GeoPackage?)
        self.saved_to = None   # Result of the last enable(): file that was saved to
        self.save_error = None  # or the reason why saving failed
        self.on_status = None  # optional feedback to the dock: f(text, error)
        self.dem.tilesReady.connect(self.refresh_all)
        QgsProject.instance().layersWillBeRemoved.connect(self._layers_removed)
        QgsProject.instance().layersAdded.connect(self.reconnect_all)
        QTimer.singleShot(0, self.reconnect_all)

    def _status(self, text, error=False):
        if self.on_status:
            self.on_status(text, error)

    # ------------------------------------------------------------- On/Off
    def enable(self, route, interval, source_id, reverse=False, route_type="oneway", path=None,
               layer_name=None, append=False):
        """
        Switch on and calculate the markers for the route.
        path: file the marker layer is saved to; None = temporary layer.
        A new marker layer is always created; an existing one (temporary or saved)
        stays unchanged in the project. Exception: path is the file the markers are already
        in (without append) – then this layer is updated.
        An existing file is replaced completely, except
        append=True: then the markers go into the GeoPackage file as a new layer 'layer_name'.
        Whether an existing file may be replaced is asked by the dock beforehand. Result in
        saved_to / save_error.
        """
        set_settings(route, {"enabled": True, "interval": float(interval),
                             "reverse": bool(reverse), "source": source_id,
                             "route_type": route_type})
        self.saved_to = self.save_error = None
        if path:
            self._save_paths[route.id()] = (path, layer_name, bool(append))
        else:
            self._save_paths.pop(route.id(), None)
        # Detach the previous marker layer so that refresh() creates a new layer
        # (and saves it to the file if needed). The previous layer stays in the project.
        # It is only reused if the markers are already in exactly this file.
        lid = self._markers.get(route.id()) or route.customProperty(MARKER_LAYER_PROPERTY)
        old = QgsProject.instance().mapLayer(lid) if lid else None
        same_file = bool(path) and not append and old is not None and _same_file(_layer_file(old), path)
        if old is not None and not same_file:
            self._unwatch(old.id())
            self._markers.pop(route.id(), None)
            route.removeCustomProperty(MARKER_LAYER_PROPERTY)
        self._connect(route)
        return self.refresh(route)

    def marker_file(self, route):
        """File of the marker layer of this route ('' = temporary or none yet)."""
        lid = self._markers.get(route.id()) or route.customProperty(MARKER_LAYER_PROPERTY)
        return _layer_file(QgsProject.instance().mapLayer(lid)) if lid else ""

    def disable(self, route):
        set_settings(route, None)
        self.saved_to = self.save_error = None
        self._disconnect(route)
        self._remove_marker_layer(route.id())
        # Only keep the reference if the layer still exists (saved marker layer)
        lid = route.customProperty(MARKER_LAYER_PROPERTY)
        if lid and QgsProject.instance().mapLayer(lid) is None:
            route.removeCustomProperty(MARKER_LAYER_PROPERTY)


    def reconnect_all(self, layers=None):
        """Reconnect routes with markers switched on and recalculate
        (project loaded or plugin restarted)."""
        if layers is None:
            layers = list(QgsProject.instance().mapLayers().values())
        for layer in layers:
            if not isinstance(layer, QgsVectorLayer) or layer.id() in self._connected:
                continue
            s = get_settings(layer)
            if s and s.get("enabled"):
                self._connect(layer)
                self.schedule(layer)

    # ------------------------------------------------------------- Calculate
    def _profiles(self, route, s, ctx):
        """One elevation profile per line of the route layer. Raises TilesMissing."""
        out = []
        for f in route.getFeatures():
            if not f.hasGeometry():
                continue
            p = route_profile(f.geometry(), route.crs(), self.dem, s.get("source"),
                              s.get("reverse", False), ctx,
                              route_type=s.get("route_type", "oneway"))
            if p is not None:
                out.append(p)
        return out

    def refresh(self, route):
        """Recalculate the markers. Returns the number of points (None = elevations still missing)."""
        s = get_settings(route)
        if not s or not s.get("enabled"):
            return 0
        if s.get("source") not in SOURCES:
            return 0
        ctx = QgsProject.instance().transformContext()
        try:
            profiles = self._profiles(route, s, ctx)
        except TilesMissing:
            return None        # Download running; tilesReady calls refresh_all again
        except Exception as e:
            self._status(f"Distance markers: {e}", True)
            return 0
        try:
            layer = self._marker_layer(route)
            n = self._rebuild(layer, route, profiles,
                              s.get("interval", DEFAULT_INTERVAL), ctx)
        except Exception as e:
            self._status(f"Distance markers: {e}", True)
            return 0
        # Requested file: only save now, once the markers are calculated
        target = self._save_paths.pop(route.id(), None)
        if target:
            try:
                self.saved_to = self._save_as(layer, *target)
            except Exception as e:
                self.save_error = str(e)
                self._status(f"Distance markers not saved: {e}", True)
        return n

    def _save_as(self, layer, path, layer_name=None, append=False):
        """
        Write the marker layer to a file and switch the layer to this file
        (like 'Make Permanent' in QGIS: same layer, same style).
        An existing file is replaced completely; append=True: new layer 'layer_name' in
        an existing GeoPackage file. An existing layer is never written into.
        Returns the file path, None if the layer is already in this file.
        """
        ext = os.path.splitext(path)[1]
        if not ext:
            ext = ".gpkg"
            path += ext
        if not append and _same_file(_layer_file(layer), path):
            return None      # Markers are already in this file: they are updated there
        if append:
            if layer_name in gpkg_layer_names(path):
                raise RuntimeError(f"layer '{layer_name}' already exists in the file")
        else:
            for other in QgsProject.instance().mapLayers().values():
                if other is not layer and _same_file(_layer_file(other), path):
                    raise RuntimeError(f"the file is already used by layer '{other.name()}'")
        if layer.isEditable():
            raise RuntimeError("save or discard the edits of the marker layer first")
        driver = QgsVectorFileWriter.driverForExtension(ext)
        if not driver:
            raise RuntimeError(f"unknown file format '{ext}'")
        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder):
            raise RuntimeError(f"folder does not exist: {folder}")
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = driver
        opts.fileEncoding = "UTF-8"
        opts.layerName = layer_name or os.path.splitext(os.path.basename(path))[0]
        opts.actionOnExistingFile = (QgsVectorFileWriter.CreateOrOverwriteLayer if append
                                     else QgsVectorFileWriter.CreateOrOverwriteFile)
        result = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, QgsProject.instance().transformContext(), opts)
        if result[0] != QgsVectorFileWriter.NoError:
            raise RuntimeError(result[1] or "could not write the file")
        new_file = (result[2] if len(result) > 2 else "") or path
        new_layer = result[3] if len(result) > 3 else ""
        source = new_file + (f"|layername={new_layer}" if new_layer else "")
        # Name in QGIS after the file; for a new layer in a GeoPackage file "file – layer"
        display = os.path.splitext(os.path.basename(new_file))[0]
        if append:
            display = f"{display} – {new_layer or layer_name}"
        layer.setDataSource(source, display, "ogr")
        if not layer.isValid():
            raise RuntimeError("could not open the saved file")
        return new_file

    def _rebuild(self, layer, route, profiles, interval, ctx):
        """Replace fixed markers, check and recalculate own markers."""
        fresh = _ensure_fields(layer)     # Layer without 'origin': all points are fixed markers
        fields = layer.fields()
        i_origin = fields.lookupField("origin")
        i_sta = fields.lookupField("dist_sta_m")
        to_route, to_marker = _transforms(layer, route, ctx)
        retry = self._retry.pop(layer.id(), set())

        delete, changes, kept = [], {}, 0
        for f in layer.getFeatures():
            origin = f.attribute(i_origin) if i_origin >= 0 else None
            if fresh or origin == ORIGIN_AUTO or not f.hasGeometry():
                delete.append(f.id())
                continue
            # Never calculated (placed while e.g. elevations were missing): snap to the route.
            # Own marker already calculated and on the route: stays where it is.
            # If it is no longer on the route (section moved): place it on the new route at the same kilometer
            # (dist_sta_m).
            is_new = origin != ORIGIN_USER or f.id() in retry
            hit = _nearest(profiles, _feature_point(f, to_route))
            if hit is None:
                delete.append(f.id())
                continue
            p, s_pos, dist, snapped, xy = hit
            s_old = f.attribute(i_sta) if i_sta >= 0 else None
            if not is_new and dist > ON_ROUTE_TOL_M and not _is_null(s_old):
                m = marker_at(p, float(s_old))          # is limited to 0 .. length of the route
                geom = _point_geom(m["point"], to_marker)
            else:
                m = marker_at(p, s_pos, xy, snapped)
                geom = _point_geom(snapped, to_marker) if (is_new or dist > ON_ROUTE_TOL_M) and dist > 1e-3 else None
            attrs = _changed_attrs(f, fields, _marker_values(m, ORIGIN_USER))
            if geom is not None or attrs:
                changes[f.id()] = (geom, attrs)
            kept += 1

        add = [_new_feature(fields, marker_at(p, s_pos), to_marker)
               for p in profiles for s_pos in auto_positions(p, interval)]
        self._write(layer, delete, add, changes)
        return len(add) + kept

    def _write(self, layer, delete, add, changes):
        """
        Write changes into the marker layer. changes: {fid: (geometry or None, {field index: value})}
        If the layer is currently being edited, the changes go through the edit buffer
        (one step in 'Undo'), otherwise directly into the data source.
        """
        if not (delete or add or changes):
            return
        self._writing = True
        try:
            if layer.isEditable():
                layer.beginEditCommand("Update distance markers")
                try:
                    if delete and not layer.deleteFeatures(delete):
                        raise RuntimeError(f"could not delete the old markers in layer '{layer.name()}'")
                    for fid, (geom, attrs) in changes.items():
                        if geom is not None:
                            layer.changeGeometry(fid, geom)
                        for idx, val in attrs.items():
                            layer.changeAttributeValue(fid, idx, val)
                    if add:
                        layer.addFeatures(add)
                except Exception:
                    layer.destroyEditCommand()
                    raise
                layer.endEditCommand()
            else:
                # Step by step: if one fails, abort immediately. Otherwise new markers would be
                # added to old ones that could not be deleted (duplicate markers).
                prov = layer.dataProvider()
                if delete and not prov.deleteFeatures(delete):
                    raise RuntimeError(f"could not delete the old markers in layer '{layer.name()}'")
                geoms = {fid: g for fid, (g, _) in changes.items() if g is not None}
                if geoms and not prov.changeGeometryValues(geoms):
                    raise RuntimeError(f"could not write to layer '{layer.name()}'")
                attrs = {fid: a for fid, (_, a) in changes.items() if a}
                if attrs and not prov.changeAttributeValues(attrs):
                    raise RuntimeError(f"could not write to layer '{layer.name()}'")
                if add and not prov.addFeatures(add)[0]:
                    raise RuntimeError(f"could not write to layer '{layer.name()}'")
        finally:
            self._writing = False
            layer.updateExtents()
            layer.triggerRepaint()

    def refresh_all(self, *_):
        for route_id in list(self._connected):
            route = QgsProject.instance().mapLayer(route_id)
            if route is not None:
                self.refresh(route)

    def schedule(self, route):
        """After editing, wait briefly, then recalculate once."""
        timer = self._timers.get(route.id())
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(UPDATE_DELAY_MS)
            rid = route.id()
            timer.timeout.connect(lambda rid=rid: self._refresh_id(rid))
            self._timers[route.id()] = timer
        timer.start()

    def _refresh_id(self, route_id):
        route = QgsProject.instance().mapLayer(route_id)
        if route is not None:
            self.refresh(route)

    # ------------------------------------------------------------- Markers edited by the user
    def _watch(self, layer, route):
        """React to new and moved points in the marker layer."""
        lid = layer.id()
        if lid in self._watched:
            return
        handler = lambda fid, *_, lid=lid: self._marker_edited(lid, fid)
        layer.geometryChanged.connect(handler)
        layer.featureAdded.connect(handler)
        self._watched[lid] = (layer, handler, route.id())

    def _unwatch(self, lid):
        self._pending.pop(lid, None)
        self._retry.pop(lid, None)
        entry = self._watched.pop(lid, None)
        if entry is None:
            return
        layer, handler, _ = entry
        try:
            layer.geometryChanged.disconnect(handler)
            layer.featureAdded.disconnect(handler)
        except (TypeError, RuntimeError):
            pass    # layer already deleted

    def _marker_edited(self, lid, fid):
        if self._writing:
            return      # change made by the manager itself
        first = lid not in self._pending
        self._pending.setdefault(lid, set()).add(fid)
        if first:
            # only calculate after the current editing step of the map tool
            QTimer.singleShot(0, lambda lid=lid: self._process_edits(lid))

    def _process_edits(self, lid):
        """Snap markers placed or moved by the user to the route and calculate them."""
        fids = self._pending.pop(lid, None)
        entry = self._watched.get(lid)
        if not fids or entry is None:
            return
        layer, _, route_id = entry
        project = QgsProject.instance()
        route = project.mapLayer(route_id)
        if route is None or project.mapLayer(lid) is None or not layer.isEditable():
            return
        if layer.undoStack().canRedo():
            return      # the user is undoing something: do not overwrite anything
        s = get_settings(route)
        if not s or not s.get("enabled") or s.get("source") not in SOURCES:
            return
        ctx = project.transformContext()
        try:
            profiles = self._profiles(route, s, ctx)
        except TilesMissing:
            self._retry.setdefault(lid, set()).update(fids)   # refresh() catches up on it
            self._status("Distance markers: loading elevation data …")
            return
        except Exception as e:
            self._status(f"Distance markers: {e}", True)
            return
        try:
            _ensure_fields(layer)
            fields = layer.fields()
            to_route, to_marker = _transforms(layer, route, ctx)
            changes = {}
            for fid in fids:
                f = layer.getFeature(fid)
                if not f.isValid() or not f.hasGeometry():
                    continue
                hit = _nearest(profiles, _feature_point(f, to_route))
                if hit is None:
                    continue
                p, s_pos, dist, snapped, xy = hit
                m = marker_at(p, s_pos, xy, snapped)
                geom = _point_geom(snapped, to_marker) if dist > 1e-3 else None
                attrs = _changed_attrs(f, fields, _marker_values(m, ORIGIN_USER))
                if geom is not None or attrs:
                    changes[fid] = (geom, attrs)
            self._write(layer, [], [], changes)
        except Exception as e:
            self._status(f"Distance markers: {e}", True)

    # ------------------------------------------------------------- Layer management
    def _marker_layer(self, route):
        project = QgsProject.instance()
        lid = self._markers.get(route.id())
        layer = project.mapLayer(lid) if lid else None
        if layer is None:
            # Saved reference on the route (project reloaded, plugin restarted).
            # Do not take it over if another route already uses this layer (duplicated layer).
            lid = route.customProperty(MARKER_LAYER_PROPERTY)
            layer = project.mapLayer(lid) if lid else None
            if not _is_point_layer(layer) or lid in self._markers.values():
                layer = None
        if layer is None:
            layer = _create_marker_layer(route)
            _add_above(layer, route)
        self._markers[route.id()] = layer.id()
        if route.customProperty(MARKER_LAYER_PROPERTY) != layer.id():
            route.setCustomProperty(MARKER_LAYER_PROPERTY, layer.id())
        if layer.readOnly():
            layer.setReadOnly(False)    # Layers from older versions were read-only
        self._watch(layer, route)
        return layer

    def _remove_marker_layer(self, route_id):
        """Remove the reference. Temporary marker layers are removed, saved ones stay in the project."""
        lid = self._markers.pop(route_id, None)
        if lid:
            self._unwatch(lid)
            self._remove_layer_id(lid)

    @staticmethod
    def _remove_layer_id(lid):
        layer = QgsProject.instance().mapLayer(lid)
        if layer is not None and _is_temporary(layer):
            QgsProject.instance().removeMapLayer(lid)

    def _connect(self, route):
        if route.id() in self._connected:
            return
        handler = lambda *_, r=route: self.schedule(r)
        route.geometryChanged.connect(handler)
        route.featureAdded.connect(handler)
        route.featuresDeleted.connect(handler)
        route.afterRollBack.connect(handler)
        route.crsChanged.connect(handler)
        self._connected[route.id()] = (route, handler)

    def _disconnect(self, route_or_id):
        rid = route_or_id if isinstance(route_or_id, str) else route_or_id.id()
        self._save_paths.pop(rid, None)
        entry = self._connected.pop(rid, None)
        timer = self._timers.pop(rid, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        if entry is None:
            return
        route, handler = entry
        for sig in (route.geometryChanged, route.featureAdded, route.featuresDeleted,
                    route.afterRollBack, route.crsChanged):
            try:
                sig.disconnect(handler)
            except (TypeError, RuntimeError):
                pass

    def _layers_removed(self, ids):
        for rid in ids:
            if rid in self._connected:
                self._disconnect(rid)
                # only remove after the current delete operation
                lid = self._markers.pop(rid, None)
                if lid:
                    self._unwatch(lid)
                    QTimer.singleShot(0, lambda lid=lid: self._remove_layer_id(lid))
        # Marker layer deleted by the user: forget the reference (recreated when needed)
        for rid, lid in list(self._markers.items()):
            if lid in ids:
                self._markers.pop(rid, None)
                self._unwatch(lid)
                route = QgsProject.instance().mapLayer(rid)
                if route is not None:
                    route.removeCustomProperty(MARKER_LAYER_PROPERTY)

    def restore_all(self):
        """On unload: remove temporary marker layers (saved ones stay), disconnect signals."""
        for rid in list(self._connected):
            self._disconnect(rid)
        for rid in list(self._markers):
            self._remove_marker_layer(rid)
        for lid in list(self._watched):
            self._unwatch(lid)
        for signal, slot in ((self.dem.tilesReady, self.refresh_all),
                             (QgsProject.instance().layersWillBeRemoved, self._layers_removed),
                             (QgsProject.instance().layersAdded, self.reconnect_all)):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
