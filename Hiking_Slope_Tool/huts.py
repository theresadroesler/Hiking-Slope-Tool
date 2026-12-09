"""
AV huts along the route.

Used in
  - hiking_slope_tool_dockwidget.py: checkbox chk_huts creates the huts layer or removes it
  - elevation_profile.py: shows the huts from this layer in the chart (button btn_load_dav)

create_huts_layer(route): all huts from data/dav_huts.geojson that are at most MAX_DIST_M
away from the route go into their own temporary point layer
"AV huts – <route>" (symbol, name as label, field dist_route_m = distance to the route).
The distance is calculated in meters (metric_crs_for, as for the slope).

The layer is editable and can be saved in QGIS. The plugin does not change it afterwards,
not even when the route is edited, so that the user's own changes are kept.
The route remembers its huts layer (HUTS_LAYER_PROPERTY).
"""

import os

from qgis.core import (
    QgsApplication,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPalLayerSettings,
    QgsPointXY,
    QgsProject,
    QgsSingleSymbolRenderer,
    QgsSvgMarkerSymbolLayer,
    QgsSymbol,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QColor, QFont

from .route_markers import _add_above
from .slope_core import metric_crs_for

HUTS_PATH = os.path.join(os.path.dirname(__file__), "data", "dav_huts.geojson")
HUTS_LAYER_PROPERTY = "steigung_plugin/huts_layer"   # Layer property of the route: ID of the huts layer
MAX_DIST_M = 250.0                                    # Huts up to this distance from the route
NAME_FIELD = "Name2"                                  # Field with the name of the hut
DIST_FIELD = "dist_route_m"                           # Distance to the route in m (added)


def _route_geometry(route):
    """All lines of the route layer as one geometry (None if there are none)."""
    parts = [QgsGeometry(f.geometry()) for f in route.getFeatures() if f.hasGeometry()]
    if not parts:
        return None
    return QgsGeometry.collectGeometry(parts)


def _style(layer):
    """Hut symbol (as before in the elevation profile) and name as label."""
    rel_path = os.path.join("accommodation", "accommodation_alpinehut.svg")
    svg_path = rel_path
    for base in QgsApplication.svgPaths():      # QGIS default SVG folder
        full = os.path.join(base, rel_path)
        if os.path.exists(full):
            svg_path = full
            break
    svg = QgsSvgMarkerSymbolLayer(svg_path)
    svg.setSize(6.0)                             # Symbol size in mm
    svg.setFillColor(QColor("#8B4513"))          # brown fill
    svg.setStrokeColor(QColor("#FFFFFF"))        # white outline
    svg.setStrokeWidth(0.4)
    symbol = QgsSymbol.defaultSymbol(layer.geometryType())
    symbol.changeSymbolLayer(0, svg)
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))

    if layer.fields().lookupField(NAME_FIELD) < 0:
        return
    fmt = QgsTextFormat()
    fmt.setFont(QFont("Arial"))
    fmt.setSize(8.0)
    fmt.setColor(QColor("#5a2d0c"))
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(1.0)
    buf.setColor(QColor("white"))
    fmt.setBuffer(buf)
    pal = QgsPalLayerSettings()
    pal.fieldName = NAME_FIELD
    pal.setFormat(fmt)
    try:
        pal.placement = QgsPalLayerSettings.OrderedPositionsAroundPoint
    except AttributeError:
        pass
    pal.dist = 3.5                               # Distance to the symbol in mm
    layer.setLabeling(QgsVectorLayerSimpleLabeling(pal))
    layer.setLabelsEnabled(True)


def create_huts_layer(route):
    """
    Create the huts layer for the route and insert it above the route.
    Returns (layer, number of huts); (None, 0) if there is no hut nearby
    (then no layer is created). Raises RuntimeError with the reason if it fails.
    """
    if not os.path.exists(HUTS_PATH):
        raise RuntimeError(f"file not found: {HUTS_PATH}")
    src = QgsVectorLayer(HUTS_PATH, "AV huts", "ogr")
    if not src.isValid():
        raise RuntimeError("cannot open dav_huts.geojson")
    route_geom = _route_geometry(route)
    if route_geom is None:
        raise RuntimeError("the route has no lines")

    # Distance in meters: route and huts into the metric CRS
    ctx = QgsProject.instance().transformContext()
    metric = metric_crs_for(route.crs(), route_geom)
    line = QgsGeometry(route_geom)
    if metric != route.crs():
        line.transform(QgsCoordinateTransform(route.crs(), metric, ctx))
    to_metric = QgsCoordinateTransform(src.crs(), metric, ctx)
    to_route = QgsCoordinateTransform(src.crs(), route.crs(), ctx)

    crs = route.crs().authid() or route.crs().toWkt()
    layer = QgsVectorLayer(f"Point?crs={crs}", f"AV huts – {route.name()}", "memory")
    prov = layer.dataProvider()
    prov.addAttributes([QgsField(f) for f in src.fields()] + [QgsField(DIST_FIELD, QVariant.Double)])
    layer.updateFields()

    feats = []
    for f in src.getFeatures():
        if not f.hasGeometry():
            continue
        try:
            g = QgsGeometry(f.geometry())
            g.transform(to_metric)
            dist = line.distance(g)
            if dist < 0 or dist > MAX_DIST_M:
                continue
            g = QgsGeometry(f.geometry())
            g.transform(to_route)
        except Exception:
            continue      # Point cannot be transformed
        nf = QgsFeature(layer.fields())
        nf.setGeometry(g)
        nf.setAttributes(list(f.attributes()) + [round(dist, 1)])
        feats.append(nf)
    if not feats:
        return None, 0
    prov.addFeatures(feats)
    layer.updateExtents()

    _style(layer)
    _add_above(layer, route)
    route.setCustomProperty(HUTS_LAYER_PROPERTY, layer.id())
    return layer, len(feats)


def huts_layer_for(route):
    """Huts layer of the route or None (none created yet or removed from the project)."""
    if route is None:
        return None
    lid = route.customProperty(HUTS_LAYER_PROPERTY)
    layer = QgsProject.instance().mapLayer(lid) if lid else None
    return layer if isinstance(layer, QgsVectorLayer) and layer.isValid() else None


def remove_huts_layer(route):
    """
    Remove the link. A temporary huts layer is removed from the project,
    a saved one stays (as with the distance markers).
    """
    layer = huts_layer_for(route)
    route.removeCustomProperty(HUTS_LAYER_PROPERTY)
    if layer is not None and layer.providerType() == "memory":
        QgsProject.instance().removeMapLayer(layer.id())


def hut_points(huts_layer, route_crs):
    """[(name, QgsPointXY in the route CRS)] of all huts in the layer, including the user's changes."""
    ctx = QgsProject.instance().transformContext()
    tr = None if huts_layer.crs() == route_crs else QgsCoordinateTransform(huts_layer.crs(), route_crs, ctx)
    idx = huts_layer.fields().lookupField(NAME_FIELD)
    out = []
    for f in huts_layer.getFeatures():
        if not f.hasGeometry():
            continue
        try:
            v = f.geometry().vertexAt(0)
            pt = QgsPointXY(v.x(), v.y())
            if tr is not None:
                pt = tr.transform(pt)
        except Exception:
            continue
        name = f.attribute(idx) if idx >= 0 else None
        name = "Hut" if name is None or str(name) in ("", "NULL") else str(name)
        out.append((name, pt))
    return out
