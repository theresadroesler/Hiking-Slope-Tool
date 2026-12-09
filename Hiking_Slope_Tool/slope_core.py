"""
Calculation core: split the route into sections and determine the slope per section.

Steps for one line:
  1. into the metric CRS (layer CRS if in meters, otherwise the matching UTM zone)
  2. resample evenly (vertex every 'step' meters)
  3. vertices into the CRS of the elevation model (e.g. 31254, 3035 or degrees),
     elevations bilinear from the selected elevation model – the raster itself is
     not reprojected
  4. split the route into sections of the selected length
  5. slope per section = regression line elevation over distance (robust against noise)
  6. section geometries back into the layer CRS
"""

import math

import numpy as np

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsGeometry,
    QgsPointXY,
    QgsUnitTypes,
    QgsWkbTypes,
)

from .dem_cache import SOURCES, TilesMissing

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")


def is_metric(crs): # checks whether the coordinate system of the route is metric
    return (crs.isValid() and not crs.isGeographic()
            and crs.mapUnits() == QgsUnitTypes.DistanceMeters)


def utm_crs_for(lon, lat): # determine the matching UTM zone
    zone = int(math.floor((lon + 180.0) / 6.0)) % 60 + 1
    epsg = (32600 if lat >= 0 else 32700) + zone
    return QgsCoordinateReferenceSystem(f"EPSG:{epsg}")


def metric_crs_for(layer_crs, geom):
    """Determine the metric CRS for the calculation."""
    if is_metric(layer_crs): # if the CRS is metric, it is used directly
        return layer_crs
    c = geom.centroid().asPoint()
    if layer_crs != WGS84: # if the CRS is in degrees, it is transformed to WGS84 to determine the matching UTM zone
        tr = QgsCoordinateTransform(layer_crs, WGS84, QgsCoordinateTransformContext())
        c = tr.transform(c)
    return utm_crs_for(c.x(), c.y())


def dem_xy(source_id, crs, pts, transform_context=None):
    """
    Transform points (n,2 array) from 'crs' into the CRS of the elevation model.
    Returns (xs, ys); if it is the same CRS, nothing is calculated.
    """
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    dem_crs = SOURCES[source_id].crs
    if crs == dem_crs or len(pts) == 0:
        return pts[:, 0], pts[:, 1]
    tr = QgsCoordinateTransform(crs, dem_crs, transform_context or QgsCoordinateTransformContext())
    out = np.array([[q.x(), q.y()] for q in (tr.transform(QgsPointXY(x, y)) for x, y in pts)])
    return out[:, 0], out[:, 1]


# --------------------------------------------------------------------------- Geometry
def _parts_xy(geom):
    """Splits curved parts of the line into straight segments so that all lines are straight,
      and stores everything as an array (with x, y columns)"""
    g = geom
    if QgsWkbTypes.isCurvedType(g.wkbType()):
        g = QgsGeometry(g.constGet().segmentize())
    if g.isMultipart():
        lines = g.asMultiPolyline()
    else:
        lines = [g.asPolyline()]
    out = []
    for line in lines:
        if len(line) >= 2:
            out.append(np.array([[p.x(), p.y()] for p in line], dtype=np.float64))
    return out # returns list (array) out


def _cumdist(xy): 
    """Calculates the cumulative distance between the coordinates at the line vertices,
called in compute_slope_segments and gets its coordinates from _part_xy"""
    d = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
    return np.concatenate([[0.0], np.cumsum(d)])


def _interp_xy(xy, cum, dist):
    return np.column_stack([np.interp(dist, cum, xy[:, 0]), np.interp(dist, cum, xy[:, 1])])


def _substring(xy, cum, a, b):
    """Part of the line between the distances a and b."""
    inner = xy[(cum > a) & (cum < b)]
    start = _interp_xy(xy, cum, np.array([a]))
    end = _interp_xy(xy, cum, np.array([b]))
    return np.vstack([start, inner, end])


def segment_edges(length, seg_len):
    """Section boundaries; a remainder shorter than half a section length is appended."""
    if length <= seg_len:
        return np.array([0.0, length])
    edges = np.arange(0.0, length, seg_len)
    if length - edges[-1] < seg_len / 2.0 and len(edges) > 1:
        edges = edges[:-1]
    return np.append(edges, length)


def slope_percent(dist, h):
    """Slope of the regression line in percent (NaN elevations are ignored)."""
    ok = ~np.isnan(h)
    if ok.sum() < 2 or np.ptp(dist[ok]) == 0:
        return float("nan")
    return float(np.polyfit(dist[ok], h[ok], 1)[0] * 100.0)





# ------ Main function
def compute_slope_segments(geom, layer_crs, seg_len, dem, source_id, transform_context=None):
    """
    Returns a list of (QgsGeometry in the layer CRS, slope in %).
    Raises TilesMissing if elevation tiles still have to be loaded. -> called in slope_style and elevation_profile
    """
    if geom is None or geom.isEmpty():
        return []
    ctx = transform_context or QgsCoordinateTransformContext()
    seg_len = max(float(seg_len), 1.0)
    step = min(SOURCES[source_id].step_m, seg_len / 4.0)

    metric = metric_crs_for(layer_crs, geom)
    to_metric = QgsCoordinateTransform(layer_crs, metric, ctx)
    to_layer = QgsCoordinateTransform(metric, layer_crs, ctx)

    g = QgsGeometry(geom)
    if metric != layer_crs:
        g.transform(to_metric)

    result = []
    all_missing = set()
    for xy in _parts_xy(g):
        cum = _cumdist(xy)
        length = cum[-1]
        if length <= 0:
            continue

        # 2. resample evenly
        n = max(2, int(math.ceil(length / step)) + 1)
        dist = np.linspace(0.0, length, n)
        pts = _interp_xy(xy, cum, dist)

        # 3. Elevations: only the sample points into the CRS of the elevation model
        dx, dy = dem_xy(source_id, metric, pts, ctx)
        h, missing = dem.sample_many(source_id, dx, dy)
        if missing:
            all_missing |= missing
            continue

        # 4./5. Sections and slope
        edges = segment_edges(length, seg_len)
        for a, b in zip(edges[:-1], edges[1:]):
            sel = (dist >= a) & (dist <= b)
            s = slope_percent(dist[sel], h[sel])
            if math.isnan(s):
                continue
            part = _substring(xy, cum, a, b)
            seg_geom = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in part])
            if metric != layer_crs:
                seg_geom.transform(to_layer)
            result.append((seg_geom, s))

    if all_missing:
        dem.request(source_id, all_missing)
        raise TilesMissing(all_missing)
    return result


def tiles_for_geometry(geom, layer_crs, source_id, transform_context=None, step_m=200.0):
    """All tiles of a source that a line touches (for preloading)."""
    source = SOURCES[source_id]
    ctx = transform_context or QgsCoordinateTransformContext()
    metric = metric_crs_for(layer_crs, geom)
    to_metric = QgsCoordinateTransform(layer_crs, metric, ctx)
    g = QgsGeometry(geom)
    if metric != layer_crs:
        g.transform(to_metric)
    keys = set()
    for xy in _parts_xy(g):
        cum = _cumdist(xy)
        n = max(2, int(math.ceil(cum[-1] / step_m)) + 1)
        pts = np.vstack([_interp_xy(xy, cum, np.linspace(0, cum[-1], n)), xy])
        dx, dy = dem_xy(source_id, metric, pts, ctx)
        for x, y in zip(dx, dy):
            keys.add(source.tile_key(x, y))
    return keys


def coverage_fraction(geom, layer_crs, dem, source_id, transform_context=None, step_m=50.0):
    """Share of the route with valid elevation data (tiles must be loaded)."""
    ctx = transform_context or QgsCoordinateTransformContext()
    metric = metric_crs_for(layer_crs, geom)
    to_metric = QgsCoordinateTransform(layer_crs, metric, ctx)
    g = QgsGeometry(geom)
    if metric != layer_crs:
        g.transform(to_metric)
    valid = total = 0
    for xy in _parts_xy(g):
        cum = _cumdist(xy)
        n = max(2, int(math.ceil(cum[-1] / step_m)) + 1)
        pts = _interp_xy(xy, cum, np.linspace(0, cum[-1], n))
        dx, dy = dem_xy(source_id, metric, pts, ctx)
        h, _ = dem.sample_many(source_id, dx, dy)
        valid += int(np.sum(~np.isnan(h)))
        total += len(h)
    return valid / total if total else 0.0
