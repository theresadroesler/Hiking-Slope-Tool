"""
Dynamic slope style: expression function + geometry generator layers.

The function slope_segments() is called for every feature while drawing.
If the route is moved or edited, the geometry changes, the
cache key no longer matches, and the slope is recalculated.
"""

import json
import math
import threading
from collections import OrderedDict

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsExpression,
    QgsFeature,
    QgsGeometry,
    QgsGeometryGeneratorSymbolLayer,
    QgsLineSymbol,
    QgsMessageLog,
    QgsProject,
    QgsRuleBasedRenderer,
    qgsfunction,
)
from qgis.PyQt.QtGui import QColor

from .dem_cache import DEFAULT_SOURCE, LOG_TAG, SOURCES, TilesMissing
from .slope_core import compute_slope_segments

FUNCTION_NAME = "slope_segments"
PIECES_NAME = "slope_route_pieces"        # Base line, split at hairpins (for drawing with offset)
STYLE_MARKER = "slope_plugin"          # Layer property: section length
SOURCE_MARKER = "slope_plugin/source"  # Layer property: elevation source
# ID of a feature that belongs to no layer. QGIS uses it to draw the symbol preview
# (legend, style dialog) with a sample line in screen units.
_NULL_FID = QgsFeature().id()
OWN_DEM_MARKER = "slope_plugin/own_dem"  # Layer property: path of the own DEM
CLASSES_MARKER = "slope_plugin/classes"  # Layer property: classes as JSON

# Classes as (upper limit in %, color); the last class is open upwards.
# The absolute slope is compared, uphill and downhill alike.
# Classes as (upper limit in %, color), signed in the direction of the line:
# negative = downhill (shades of blue), positive = uphill. The first class is open downwards,
# the last one upwards.
DEFAULT_ROWS = [
    (-30.0, "#08306b"),   # dark blue
    (-20.0, "#6faade"),   # blue
    (-10.0, "#c6dbef"),    # light blue
    (10.0, "#1a9641"),    # light green (-5 to 10 %)
    (20.0, "#e3d861"),    # yellow
    (30.0, "#f46d43"),    # orange
    (None, "#d7191c"),    # dark red
]
OPEN_END = 1000.0   # "infinity" for the first and the last class


def _fmt(v):
    return f"{v:g}".replace(".", ",")


def classes_from_rows(rows):
    """[(upper, color)] -> [(from, to, color, legend_text)]; signed slope."""
    out, prev = [], None
    for upper, color in rows:
        lo = -OPEN_END if prev is None else prev
        if upper is None:
            out.append((lo, OPEN_END, color, f"> {_fmt(prev)} %" if prev is not None else "all"))
        else:
            label = f"< {_fmt(upper)} %" if prev is None else f"{_fmt(prev)} – {_fmt(upper)} %"
            out.append((lo, float(upper), color, label))
            prev = float(upper)
    return out


def rows_to_json(rows):
    # "signed": signed classes. Older saved classes (absolute value only, from 0 %)
    # do not have this flag and are replaced by the default classes.
    return json.dumps({"signed": True, "rows": [[u, c] for u, c in rows]})


def rows_from_json(text):
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or not data.get("signed"):
            return None       # Classes from the older version (absolute slope)
        rows = [(None if u is None else float(u), str(c)) for u, c in data["rows"]]
        return rows if len(rows) >= 2 and rows[-1][0] is None else None
    except Exception:
        return None


def layer_rows(layer):
    """Classes a layer is styled with (or None)."""
    text = layer.customProperty(CLASSES_MARKER)
    return rows_from_json(text) if text else None



LINE_WIDTH_MM = 1.0
# Sideways offset of the line relative to its direction (mm on screen). If the route
# runs a stretch out and back, both directions then lie side by side instead of on top of each other.
# A bit more than half the line width so that the two tracks do not touch.
# Flip the sign to switch sides; 0 = no offset.
LINE_OFFSET_MM = 0.5

_dem = None
_cache = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX = 500
_logged_errors = set()


def set_dem_cache(dem):
    global _dem
    _dem = dem


def clear_cache():
    with _cache_lock:
        _cache.clear()


def _layer_crs(context):
    """CRS of the drawn layer from the expression context."""
    if context is None:
        return None
    authid = context.variable("layer_crs") if context.hasVariable("layer_crs") else None
    if authid:
        crs = QgsCoordinateReferenceSystem(authid)
        if crs.isValid():
            return crs
    layer_id = context.variable("layer_id") if context.hasVariable("layer_id") else None
    if layer_id:
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is not None:
            return layer.crs()
    return None


def _segments_for(geom, crs, seg_len, source_id):
    key = (bytes(geom.asWkb()), crs.toWkt(), float(seg_len), source_id)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    segments = compute_slope_segments(
        geom, crs, seg_len, _dem, source_id, QgsProject.instance().transformContext())
    with _cache_lock:
        _cache[key] = segments
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return segments


HAIRPIN_DEG = 179.99   # Change of direction above which a line is split for drawing


def _split_at_hairpins(geom):
    """
    Split the line into pieces at hairpins (change of direction > HAIRPIN_DEG) and remove duplicate
    vertices. For drawing only: with an offset (LINE_OFFSET_MM) QGIS cannot shift a line
    that reverses into itself (e.g. turning back at a summit) to the side and
    then does not draw the segment at all. Each piece on its own can be offset.
    The slope of the segment does not change.
    """
    lines = geom.asMultiPolyline() if geom.isMultipart() else [geom.asPolyline()]
    out = []
    for line in lines:
        pts = []
        for p in line:
            if not pts or p.x() != pts[-1].x() or p.y() != pts[-1].y():
                pts.append(p)
        piece = pts[:1]
        for i in range(1, len(pts)):
            piece.append(pts[i])
            if i < len(pts) - 1:
                ax, ay = pts[i].x() - pts[i - 1].x(), pts[i].y() - pts[i - 1].y()
                bx, by = pts[i + 1].x() - pts[i].x(), pts[i + 1].y() - pts[i].y()
                cos = (ax * bx + ay * by) / (math.hypot(ax, ay) * math.hypot(bx, by))
                if math.degrees(math.acos(max(-1.0, min(1.0, cos)))) > HAIRPIN_DEG:
                    out.append(QgsGeometry.fromPolylineXY(piece))
                    piece = [pts[i]]
        if len(piece) >= 2:
            out.append(QgsGeometry.fromPolylineXY(piece))
    return out


@qgsfunction(args="auto", group="Slope", usesgeometry=False, referenced_columns=[])
def slope_segments(geom, vmin, vmax, seg_len, source_id, feature, parent, context):
    """
    <h3>slope_segments(geometry, from, to, section_length, source)</h3>
    Parts of a line whose slope (absolute, in %) lies between <i>from</i>
    and <i>to</i>. The slope is calculated per section of the given
    length (meters) from an elevation model.
    Sources: 'eu_dtm' (Europe, OpenTopography) or 'gedtm30' (worldwide).
    <h4>Example</h4>
    <pre>slope_segments($geometry, 3, 6, 50, 'eu_dtm')</pre>
    """
    if _dem is None or geom is None or geom.isEmpty() or source_id not in SOURCES:
        return None
    # Symbol preview (legend): the sample line is not a real route. Do not calculate, otherwise
    # it would be transformed into the elevation model as coordinates (warning "ballpark transform").
    if feature is None or feature.id() == _NULL_FID:
        return None
    crs = _layer_crs(context)
    if crs is None or not crs.isValid():
        return None
    try:
        segments = _segments_for(geom, crs, seg_len, source_id)
    except TilesMissing:
        return None  # Download running, redrawn afterwards
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        if msg not in _logged_errors:
            _logged_errors.add(msg)
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
        return None

    parts = [g for g, s in segments if vmin <= s < vmax]   # Signed slope
    parts = [piece for g in parts for piece in _split_at_hairpins(g)]   # for drawing with offset
    if not parts:
        return None
    return QgsGeometry.collectGeometry(parts)


@qgsfunction(args="auto", group="Slope", usesgeometry=False, referenced_columns=[])
def slope_route_pieces(geom, feature, parent, context):
    """
    <h3>slope_route_pieces(geometry)</h3>
    The line, split into pieces at hairpins. For the grey base line of the slope style:
    this way the base line and the colored sections end at the same spot at a hairpin.
    """
    if geom is None or geom.isEmpty():
        return None
    pieces = _split_at_hairpins(geom)
    return QgsGeometry.collectGeometry(pieces) if pieces else None


def register():
    if not QgsExpression.isFunctionName(FUNCTION_NAME):
        QgsExpression.registerFunction(slope_segments)
    if not QgsExpression.isFunctionName(PIECES_NAME):
        QgsExpression.registerFunction(slope_route_pieces)


def unregister():
    if QgsExpression.isFunctionName(FUNCTION_NAME):
        QgsExpression.unregisterFunction(FUNCTION_NAME)
    if QgsExpression.isFunctionName(PIECES_NAME):
        QgsExpression.unregisterFunction(PIECES_NAME)


# --------------------------------------------------------------------------- Style
def _line_type():
    try:
        return Qgis.SymbolType.Line
    except AttributeError:  # QGIS < 3.30
        from qgis.core import QgsSymbol
        return QgsSymbol.Line

# Geometry generator function (as in QGIS)
def _generator_symbol(vmin, vmax, color, seg_len, source_id):
    expr = f"{FUNCTION_NAME}($geometry, {vmin}, {vmax}, {seg_len:g}, '{source_id}')"
    gen = QgsGeometryGeneratorSymbolLayer.create({"geometryModifier": expr})
    gen.setSymbolType(_line_type())
    sub = QgsLineSymbol.createSimple({
        "line_color": QColor(color).name(),
        "line_width": str(LINE_WIDTH_MM),
        "line_width_unit": "MM",
        "capstyle": "round",
        "joinstyle": "round",
        "offset": str(LINE_OFFSET_MM),
        "offset_unit": "MM",
    })
    gen.setSubSymbol(sub)
    return QgsLineSymbol([gen])


def _base_symbol():
    """
    Grey base line: the route stays visible while elevations are loading. Split at hairpins
    like the colored sections (slope_route_pieces), otherwise the offset base line sticks out
    at a hairpin as a grey arc beyond the colored sections.
    """
    gen = QgsGeometryGeneratorSymbolLayer.create({"geometryModifier": f"{PIECES_NAME}($geometry)"})
    gen.setSymbolType(_line_type())
    sub = QgsLineSymbol.createSimple({
        "line_color": "#9e9e9e",
        "line_width": str(LINE_WIDTH_MM + 0.6),
        "line_width_unit": "MM",
        "capstyle": "round",
        "joinstyle": "round",
        "offset": str(LINE_OFFSET_MM),
        "offset_unit": "MM",
    })
    gen.setSubSymbol(sub)
    return QgsLineSymbol([gen])


def apply_slope_style(layer, seg_len, source_id=DEFAULT_SOURCE, rows=None):
    rows = rows or DEFAULT_ROWS
    root = QgsRuleBasedRenderer.Rule(None)
    root.appendChild(QgsRuleBasedRenderer.Rule(_base_symbol(), label="Route"))
    for vmin, vmax, color, label in classes_from_rows(rows):
        root.appendChild(QgsRuleBasedRenderer.Rule(
            _generator_symbol(vmin, vmax, color, seg_len, source_id), label=label))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.setCustomProperty(STYLE_MARKER, float(seg_len))
    layer.setCustomProperty(SOURCE_MARKER, source_id)
    layer.setCustomProperty(CLASSES_MARKER, rows_to_json(rows))
    layer.triggerRepaint()


def has_slope_style(layer):
    return layer.customProperty(STYLE_MARKER) is not None


def restore_own_sources(layers=None):
    """Register own DEMs of styled layers again (e.g. after opening a project)."""
    from .dem_cache import register_own_source
    if layers is None:
        layers = QgsProject.instance().mapLayers().values()
    for layer in layers:
        path = layer.customProperty(OWN_DEM_MARKER)
        if path:
            try:
                register_own_source(path)
            except Exception as e:
                QgsMessageLog.logMessage(f"Own elevation model not available: {e}", LOG_TAG, Qgis.Warning)