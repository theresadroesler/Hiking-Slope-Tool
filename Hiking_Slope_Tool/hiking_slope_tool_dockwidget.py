"""
started by hiking_slope_tool.py (there: from .hiking_slope_tool_dockwidget import SlopePluginDockWidget).

Class SlopePluginDockWidget:
- Inherits everything from hiking_slope_tool_dockwidget_base.ui (FORM_CLASS, _ = uic.loadUiType(UI_PATH))
- embeds the class editor
Contains
- Signals (when something changes, e.g. a new input vector layer is selected, a signal is emitted and a specific function is called)
- Actions: Apply / Open ElevationProfile / Remove
"""
import os

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsSettings,
    QgsMapLayerProxyModel,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import QEvent, QObject, QPoint
from qgis.PyQt.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)
from qgis.gui import QgsFileWidget

from .dem_cache import DEFAULT_SOURCE, SOURCES, get_api_key, register_own_source, set_api_key
from .slope_core import coverage_fraction, tiles_for_geometry
from .class_editor import SlopeClassEditor
from .route_markers import DEFAULT_INTERVAL, RouteMarkerManager, get_settings, gpkg_layer_names
from .huts import MAX_DIST_M, create_huts_layer, huts_layer_for, remove_huts_layer
from .slope_style import (CLASSES_MARKER, DEFAULT_ROWS, OWN_DEM_MARKER, SOURCE_MARKER, STYLE_MARKER,
                          apply_slope_style, has_slope_style, layer_rows,
                          rows_from_json, rows_to_json)

ALLOWED_EXT = (".shp", ".gpkg")
DEFAULT_SEG_LEN = 50.0
SOURCE_SETTING = "steigung/source"
CLASSES_SETTING = "steigung/classes"
MARKER_INTERVAL_SETTING = "steigung/marker_interval"
OWN_CHOICE = "own"   # Entry "Own elevation model" in source_combo
API_KEY_URL = "https://portal.opentopography.org/myopentopo"

UI_PATH = os.path.join(os.path.dirname(__file__), "hiking_slope_tool_dockwidget_base.ui") # uses the visual template from Qt Designer
FORM_CLASS, _ = uic.loadUiType(UI_PATH)


class _FitLabelHeight(QObject):
    """Limits word-wrapping labels to the height they actually need.

    The QFormLayout calculates the height of labels with wordWrap at a width that is too
    narrow; the label becomes too tall and the text has a gap above it.
    On every size or layout change the height is set again for the real width.
    """
    def __init__(self, parent, labels):
        super().__init__(parent)
        self._labels = labels
        parent.installEventFilter(self)
        for lbl in labels:
            lbl.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest):
            for lbl in self._labels:
                h = lbl.heightForWidth(lbl.width()) if lbl.text() else 0
                if h != lbl.maximumHeight():
                    lbl.setMaximumHeight(h)
        return False


def _source_path(layer):
    return layer.source().split("|")[0]


def is_supported(layer):
    """Line layer from .shp or .gpkg."""
    return (isinstance(layer, QgsVectorLayer)
            and layer.providerType() == "ogr"
            and _source_path(layer).lower().endswith(ALLOWED_EXT))


def is_own_dem_candidate(layer):
    """Raster from a file (no WMS/WCS services)."""
    return (isinstance(layer, QgsRasterLayer)
            and layer.providerType() == "gdal"
            and os.path.isfile(layer.source()))

def raster_file_crs(path):
    """CRS that is stored IN THE RASTER FILE (the plugin uses this CRS for an own DEM)."""
    crs = QgsCoordinateReferenceSystem()
    try:
        from osgeo import gdal
        ds = gdal.Open(path)
        if ds is not None:
            crs.createFromWkt(ds.GetProjection())
        ds = None
    except Exception:
        pass
    return crs


def crs_text(crs):
    """e.g. 'EPSG:31254 – MGI / Austria GK West'"""
    return f"{crs.authid()} – {crs.description()}" if crs.isValid() else "none"


class SlopePluginDockWidget(QDockWidget, FORM_CLASS):
    def __init__(self, iface, dem_cache):
        super().__init__(iface.mainWindow())
        self.setupUi(self)

        self.iface = iface
        self.dem = dem_cache
        self._old_renderers = {}   # layer_id -> original renderer
        self._busy = False
    
        # --- NEW: enforce a minimum width so that nothing is cut off ---
        self.setMinimumWidth(430)


        # --- Configure UI components ---
        self.layer_combo.setFilters(QgsMapLayerProxyModel.LineLayer)
        self.layer_combo.setAllowEmptyLayer(True)
        self.open_btn.setToolTip("Load route from .shp or .gpkg")
        self.open_btn.clicked.connect(self._open_file)


        self._layer_note_default = self.layer_note.text()   # Text from the .ui when no route is selected
        self._crs_layer = None                               # Layer whose CRS is currently shown

        self.adv.setCollapsed(True)
        for sid, src in SOURCES.items():
            if sid.startswith("own_"):
                continue   # own DEMs go through the entry "Own elevation model"
            self.source_combo.addItem(src.label, sid)
        self.source_combo.addItem("Own elevation model", OWN_CHOICE)
        saved = QgsSettings().value(SOURCE_SETTING, DEFAULT_SOURCE)
        idx = self.source_combo.findData(saved)
        self.source_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.source_note.setStyleSheet("color: gray;")

        self.api_key.setText(get_api_key())
        self.api_key.setPlaceholderText("OpenTopography API-Key")
        self.api_key.editingFinished.connect(lambda: set_api_key(self.api_key.text()))

        
        # --- Own elevation model ---
        self.dd_own_elevation_file.setFilters(QgsMapLayerProxyModel.RasterLayer)
        self.dd_own_elevation_file.setAllowEmptyLayer(True)
        self.btn_own_elevation_browse.setToolTip("Load an elevation model from a raster file (e.g. GeoTIFF)")
        self.btn_own_elevation_browse.clicked.connect(self._browse_own_dem)
        # Show the CRS of the elevation model in crs_info_dem
        self.crs_info_dem.setStyleSheet("color: gray;")
        self.crs_info_dem.setWordWrap(True)
        # Prevent gaps above source_note / crs_info_dem (see _FitLabelHeight)
        self._fit_labels = _FitLabelHeight(self.adv, [self.source_note, self.crs_info_dem])
        self._dem_crs_layer = None                           # own DEM whose CRS is currently shown
        self.dd_own_elevation_file.layerChanged.connect(self._update_dem_crs_info)
        self.api_key_link.setText(
            f'<a href="{API_KEY_URL}">Get free API-Key from OpenTopography</a>')
        self.api_key_link.setOpenExternalLinks(True)

        self.seg_len.setRange(10.0, 2000.0)
        self.seg_len.setDecimals(0)
        self.seg_len.setSingleStep(10.0)
        self.seg_len.setSuffix(" m")
        self.seg_len.setClearValue(DEFAULT_SEG_LEN)
        self.seg_len.setValue(DEFAULT_SEG_LEN)
        self.note_segment_length.setStyleSheet("color: gray;")


        # --- Embed the class editor into the container of the UI ---
        self.class_editor = SlopeClassEditor()
        container_layout = QVBoxLayout(self.class_editor_container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.addWidget(self.class_editor)

        saved_rows = rows_from_json(QgsSettings().value(CLASSES_SETTING, "") or "")
        self.class_editor.set_rows(saved_rows or DEFAULT_ROWS)
    

        self.apply_btn.clicked.connect(self.apply)
        self.remove_btn.clicked.connect(self.remove_style)
        self.attribution.setStyleSheet("color: gray; font-size: 9pt;")

        # --- Distance markers (route_markers.py) ---
        self.markers = RouteMarkerManager(self.dem, self)
        self.markers.on_status = self._msg
        # --- AV huts (huts.py) ---
        QgsProject.instance().layersRemoved.connect(self._sync_huts)
        self.marker_box.setCollapsed(True)
        self.marker_interval.setRange(50.0, 50000.0)
        self.marker_interval.setDecimals(0)
        self.marker_interval.setSingleStep(100.0)
        self.marker_interval.setSuffix(" m")
        self.marker_interval.setClearValue(DEFAULT_INTERVAL)
        self.marker_interval.setKeyboardTracking(False)   # only recalculate after Enter/arrow
        self.marker_interval.setValue(
            float(QgsSettings().value(MARKER_INTERVAL_SETTING, DEFAULT_INTERVAL)))
        self.marker_interval.setToolTip("Distance between two markers along the route.")
        self.save_markers.setStorageMode(QgsFileWidget.SaveFile)
        try:
            self.save_markers.setConfirmOverwrite(False)   # asked on Apply (_resolve_marker_file)
        except AttributeError:
            pass
        self.save_markers.setFilter(
    "GeoPackage (*.gpkg);;GeoJSON (*.geojson);;ESRI Shapefile (*.shp)")
        self.save_markers.lineEdit().setPlaceholderText("[Create temporary layer]")
        # Route type: visible text, internal value
        self.dd_route_prop.addItem("One way", "oneway")
        self.dd_route_prop.addItem("Up and down on the same route", "outback")
        # Hint below the dropdown, only visible for "Up and down on the same route"
        self.route_note.setStyleSheet("color: gray;")
        self.chk_markers.toggled.connect(self._on_marker_options_changed)
        self.chk_reverse.toggled.connect(self._on_marker_options_changed)
        self.dd_route_prop.currentIndexChanged.connect(self._on_marker_options_changed)
        self.marker_interval.valueChanged.connect(self._on_marker_options_changed)
        self._update_marker_widgets()

        # --- Signals ---
        self.layer_combo.layerChanged.connect(self._on_layer_changed)
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        # When expanded, a QgsCollapsibleGroupBox shows all fields again, including the
        # intentionally hidden ones: set the visibility again afterwards
        self.adv.collapsedStateChanged.connect(
            lambda collapsed: collapsed or self._on_source_changed())
        self.marker_box.collapsedStateChanged.connect(
            lambda collapsed: collapsed or self._update_marker_widgets())
        self._on_source_changed()
        self.class_editor.changed.connect(self._on_classes_changed)
        QgsProject.instance().layersAdded.connect(self._refresh_layer_filter)
        QgsProject.instance().layersRemoved.connect(self._refresh_layer_filter)
        self._refresh_layer_filter()
        self._on_layer_changed(self.layer_combo.currentLayer())
        # only show dm_info / huts_info / status when they contain a message (otherwise no space)
        self.dm_info.setVisible(False)
        self.huts_info.setVisible(False)
        self.status.setVisible(False)

    # ------- Input
    def _refresh_layer_filter(self, *_):
        """Only line layers from .shp/.gpkg"""
        others = [l for l in QgsProject.instance().mapLayers().values()
                  if isinstance(l, QgsVectorLayer) and not is_supported(l)]
        self.layer_combo.setExceptedLayerList(others)
        # own DEM: only offer rasters from files
        not_files = [l for l in QgsProject.instance().mapLayers().values()
                     if isinstance(l, QgsRasterLayer) and not is_own_dem_candidate(l)]
        self.dd_own_elevation_file.setExceptedLayerList(not_files)

    def _open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load route", "", "*.shp *.gpkg")
        if not path:
            return
        layer = self.iface.addVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
        if layer is None or not layer.isValid():
            self._msg("Failed to load input file.", error=True)
            return
        self._refresh_layer_filter()
        if is_supported(layer) and layer.geometryType() == QgsWkbTypes.LineGeometry:
            self.layer_combo.setLayer(layer)
        else:
            self._msg("Selected input file does not contain valid line data.", error=True)
    
    def _browse_own_dem(self):
        """Load an own DEM from a file and select it."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Load elevation model", "",
            "Raster files (*.tif *.tiff *.vrt *.asc *.img *.bil *.flt *.dem);;All files (*)")
        if not path:
            return
        raster = self.iface.addRasterLayer(path, os.path.splitext(os.path.basename(path))[0])
        if raster is None or not raster.isValid():
            self._msg("Failed to load raster file.", error=True)
            return
        self._refresh_layer_filter()
        self.dd_own_elevation_file.setLayer(raster)

    def _select_own_dem(self, path):
        """Select the raster with this path in dd_own_elevation_file, if loaded."""
        if not path:
            return
        for l in QgsProject.instance().mapLayers().values():
            if is_own_dem_candidate(l) and os.path.normcase(l.source()) == os.path.normcase(path):
                self.dd_own_elevation_file.setLayer(l)
                return
            
    def _on_layer_changed(self, layer):
        self._watch_crs(layer)
        if layer is not None:
            seg = layer.customProperty(STYLE_MARKER)
            if seg is not None:
                self.seg_len.setValue(float(seg))
            sid = layer.customProperty(SOURCE_MARKER)
            if sid and sid.startswith("own_"):
                self._select_own_dem(layer.customProperty(OWN_DEM_MARKER))
                sid = OWN_CHOICE
            idx = self.source_combo.findData(sid) if sid else -1
            if idx >= 0:
                self.source_combo.setCurrentIndex(idx)
            rows = layer_rows(layer)
            if rows:
                self.class_editor.set_rows(rows)
            # Show the distance marker settings of this layer
            ms = get_settings(layer)
            self._loading_markers = True
            self.chk_markers.setChecked(bool(ms and ms.get("enabled")))
            if ms:
                self.marker_interval.setValue(float(ms.get("interval", DEFAULT_INTERVAL)))
                self.chk_reverse.setChecked(bool(ms.get("reverse")))
                idx = self.dd_route_prop.findData(ms.get("route_type", "oneway"))
                self.dd_route_prop.setCurrentIndex(max(idx, 0))
            # File containing the markers of this route (empty = temporary)
            self.save_markers.setFilePath(self.markers.marker_file(layer))
            self._loading_markers = False
            self._update_marker_widgets()
        # Does the selected route have a huts layer?
        self._set_huts_check(huts_layer_for(layer) is not None)
        self._update_crs_info()
        self.status.clear()
        self.status.setVisible(False)

    def _source_id(self):
        return self.source_combo.currentData()

    def _on_source_changed(self, *_):
        sid = self._source_id()
        QgsSettings().setValue(SOURCE_SETTING, sid)
        own = sid == OWN_CHOICE
        for wdg in (self.lbl_own_elevation, self.dd_own_elevation_file, self.btn_own_elevation_browse):
            wdg.setVisible(own)
        self._update_dem_crs_info()
        if own:
            self.source_note.setText("Own elevation model, resampled to 5m if resolution is finer.")
            for wdg in (self.api_key_label, self.api_key, self.api_key_link):
                wdg.setVisible(False)
            self.attribution.setText("Elevation data: own file")
            return
        src = SOURCES[sid]
        self.source_note.setText(src.note)
        for wdg in (self.api_key_label, self.api_key, self.api_key_link):
            wdg.setVisible(src.needs_api_key)
        self.attribution.setText(src.attribution)

    def _update_dem_crs_info(self, *_):
        """Show the input CRS of the elevation model in crs_info_dem."""
        sid = self._source_id()
        raster = self.dd_own_elevation_file.currentLayer() if sid == OWN_CHOICE else None
        # show again when the layer CRS is changed in QGIS
        if self._dem_crs_layer is not raster:
            if self._dem_crs_layer is not None:
                try:
                    self._dem_crs_layer.crsChanged.disconnect(self._update_dem_crs_info)
                except (TypeError, RuntimeError):
                    pass
            self._dem_crs_layer = raster
            if raster is not None:
                raster.crsChanged.connect(self._update_dem_crs_info)

        if sid != OWN_CHOICE:                       # predefined sources: fixed CRS
            self.crs_info_dem.setText(f"Input CRS: {crs_text(SOURCES[sid].crs)}")
            return
        if raster is None:
            self.crs_info_dem.clear()
            return
        file_crs = raster_file_crs(raster.source())
        text = f"Input CRS: {crs_text(file_crs)}"
        if not file_crs.isValid():
            text += " (the file has no CRS)"
        self.crs_info_dem.setText(text)

    def _on_classes_changed(self):
        """Only remember the new classes; the route is restyled on Apply."""
        if not self.class_editor.is_valid():
            return
        rows = self.class_editor.rows()
        if self.status.text().startswith("Please correct the slope classes first."):
            self.status.clear()
            self.status.setVisible(False)
        QgsSettings().setValue(CLASSES_SETTING, rows_to_json(rows))

    # ------- Distance markers
    def _update_marker_widgets(self):
        on = self.chk_markers.isChecked()
        self.marker_interval.setEnabled(on)
        self.chk_reverse.setEnabled(on)
        self.dd_route_prop.setEnabled(on)
        self.route_note.setVisible(self.dd_route_prop.currentData() == "outback")

    def _on_marker_options_changed(self, *_):
        """Checkbox, interval, direction or route type changed: only update the display and
        remember the interval; the markers are only created, changed or removed on Apply."""
        self._update_marker_widgets()
        QgsSettings().setValue(MARKER_INTERVAL_SETTING, self.marker_interval.value())

    # ------- AV huts
    def _set_huts_check(self, on):
        """Set chk_huts without creating or removing the layer."""
        self.chk_huts.blockSignals(True)
        self.chk_huts.setChecked(bool(on))
        self.chk_huts.blockSignals(False)

    def _huts_msg(self, text, error=False, found=False):
        """Huts message in the field huts_info: green if huts were found, otherwise red."""
        ok = found and not error
        self.huts_info.setStyleSheet("color: #1e8449;" if ok else "color: #c0392b;")
        self.huts_info.setText(text)
        self.huts_info.setVisible(bool(text))

    def _create_huts(self, route, new=False):
        """
        Create the huts layer of the route if there is none yet; new=True (Apply): always create
        an additional new one, existing huts layers stay unchanged in the project.
        Returns (text for the status line, error yes/no, huts found yes/no).
        """
        layer = None if new else huts_layer_for(route)
        if layer is not None:
            n = layer.featureCount()
        else:
            try:
                layer, n = create_huts_layer(route)
            except Exception as e:
                return f"AV huts: {e}", True, False
        if layer is None:
            return f"No AV huts found within {MAX_DIST_M:g} m of the route.", False, False
        return f"{n} AV huts within {MAX_DIST_M:g} m of the route.", False, True

    def set_huts(self, route, on):
        """
        Create (on) or remove the huts layer of the route; update chk_huts and all open
        elevation profiles of this route. Also called by the button in the elevation profile.
        """
        if on:
            text, error, _ = self._create_huts(route)
            on = huts_layer_for(route) is not None
            self._huts_msg(text, error, found=on)
        else:
            remove_huts_layer(route)
        current = self.layer_combo.currentLayer()
        if current is not None and current.id() == route.id():
            self._set_huts_check(on)
        self._show_huts_in_profiles(route.id(), on)

    def _show_huts_in_profiles(self, route_id, on):
        for dlg in getattr(self, "profile_dialogs", []):
            try:
                if dlg.layer.id() == route_id:
                    dlg.show_huts(on)
            except (RuntimeError, AttributeError):
                pass   # window already closed

    def _sync_huts(self, *_):
        """Huts layer deleted from the project by hand: update chk_huts and profiles."""
        layer = self.layer_combo.currentLayer()
        self._set_huts_check(layer is not None and huts_layer_for(layer) is not None)
        for dlg in getattr(self, "profile_dialogs", []):
            try:
                if dlg.dav_visible and huts_layer_for(dlg.layer) is None:
                    dlg.show_huts(False)
            except (RuntimeError, AttributeError):
                pass

    def _enable_markers(self, layer, source_id):
        # File from the field "Save distance markers"; empty = temporary layer.
        # If the file already exists, the user is asked first (overwrite / new layer / other name).
        wanted = self.save_markers.filePath().strip()
        path, layer_name, append = self._resolve_marker_file(layer, wanted) if wanted else (None, None, False)
        n = self.markers.enable(layer, self.marker_interval.value(), source_id,
                                self.chk_reverse.isChecked(),
                                self.dd_route_prop.currentData() or "oneway",
                                path=path, layer_name=layer_name, append=append)
        if n is None:
            self._msg("Distance markers: loading elevation data …")
        return n

    def _resolve_marker_file(self, route, path):
        """
        Determine the target for the distance markers before writing.
        Returns (file, layer name or None, append to GeoPackage?); (None, None, False)
        if the user cancels (markers stay temporary).
          .shp / .geojson exists: Overwrite file? Yes / No (No = choose another name)
          .gpkg exists: Overwrite file / Append new layer / Cancel (Cancel = choose another name)
        """
        while path:
            if not os.path.splitext(path)[1]:
                path += ".gpkg"
            if not os.path.exists(path):
                return path, None, False   # new file: no question
            # file exists: always ask, even if the markers of this route are already in it
            name = os.path.basename(path)
            if path.lower().endswith(".gpkg"):
                box = QMessageBox(QMessageBox.Question, "Save distance markers",
                                  f"The file \"{name}\" already exists.",
                                  parent=self)
                btn_over = box.addButton("Overwrite file", QMessageBox.DestructiveRole)
                btn_append = box.addButton("Append new layer", QMessageBox.AcceptRole)
                box.addButton(QMessageBox.Cancel)
                box.exec_()
                if box.clickedButton() is btn_over:
                    return path, None, False
                if box.clickedButton() is btn_append:
                    layer_name = self._ask_gpkg_layer_name(route, path)
                    if layer_name:
                        return path, layer_name, True
            else:
                answer = QMessageBox.question(
                    self, "Save distance markers",
                    f"The file \"{name}\" already exists. Overwrite file?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer == QMessageBox.Yes:
                    return path, None, False
            # No / Cancel: choose another file name
            path, _ = QFileDialog.getSaveFileName(
                self, "Save distance markers as", path,
                "GeoPackage (*.gpkg);;GeoJSON (*.geojson);;ESRI Shapefile (*.shp)",
                options=QFileDialog.DontConfirmOverwrite)
            if path:
                self.save_markers.setFilePath(path)
        return None, None, False

    def _ask_gpkg_layer_name(self, route, path):
        """Ask for the name of the new layer in the GeoPackage file (None = cancelled)."""
        existing = gpkg_layer_names(path)
        name = f"{route.name()}_distance_markers".replace(" ", "_")
        while True:
            name, ok = QInputDialog.getText(
                self, "Append new layer",
                f"Name of the new layer in \"{os.path.basename(path)}\":",
                QLineEdit.Normal, name)
            name = name.strip()
            if not ok or not name:
                return None
            if name not in existing:
                return name
            QMessageBox.warning(self, "Append new layer",
                                "A layer with this name already exists in the file. "
                                "Please choose another name.")

    def _watch_crs(self, layer):
        """Update the CRS display when the CRS of the route is changed in QGIS."""
        if self._crs_layer is not None:
            try:
                self._crs_layer.crsChanged.disconnect(self._update_crs_info)
            except (TypeError, RuntimeError):
                pass
        self._crs_layer = layer
        if layer is not None:
            layer.crsChanged.connect(self._update_crs_info)

    def _update_crs_info(self, *_):
        """Show the input CRS of the route in layer_note, hint (e.g. degrees -> UTM) in crs_info."""
        layer = self.layer_combo.currentLayer()
        if layer is None:
            self.layer_note.setText(self._layer_note_default)
            return
        crs = layer.crs()
        if crs.isValid():
            self.layer_note.setText(f"Input CRS: {crs.authid()} – {crs.description()}")
        else:
            self.layer_note.setText("Input CRS: none")

    # --------- Actions
    def apply(self):
        # Safety and validation checks
        if self._busy:
            return
        layer = self.layer_combo.currentLayer()
        if layer is None:
            self._msg("Missing input file.", error=True)
            return
        if not is_supported(layer):
            self._msg("Only line layers from .shp or .gpkg are supported.", error=True)
            return

        if not self.class_editor.is_valid():
            self._msg("Please correct the slope classes first.", error=True)
            return
        rows = self.class_editor.rows()

        if not layer.crs().isValid():   # CRS comes from the layer in QGIS
            self._msg("The route has no valid CRS", error=True)
            return

        # also own DEM
        source_id = self._source_id()
        own_path = None
        if source_id == OWN_CHOICE:
            raster = self.dd_own_elevation_file.currentLayer()
            if raster is None:
                self._msg("Please choose an elevation model or load your own.", error=True)
                return
            if not is_own_dem_candidate(raster):
                self._msg("The elevation model must be a raster file.", error=True)
                return
            own_path = raster.source()
            try:
                source_id = register_own_source(own_path).id
            except Exception as e:
                self._msg(f"Cannot use this elevation model: {e}", error=True)
                return
        source = SOURCES[source_id]

        # Determine and preload the elevation tiles needed along the route
        ctx = QgsProject.instance().transformContext()
        keys = set()
        try:
            for f in layer.getFeatures():
                if f.hasGeometry():
                    keys |= tiles_for_geometry(f.geometry(), layer.crs(), source_id, ctx)
        except Exception as e:
            self._msg(f"Failed to evaluate geometry: {e}", error=True)
            return
        if not keys:
            self._msg("The layer contains no lines.", error=True)
            return

        seg_len = self.seg_len.value() # Segment length is read
        set_api_key(self.api_key.text())
        self._busy = True
        self.apply_btn.setEnabled(False)

        def done(ok, err):
            self._busy = False
            self.apply_btn.setEnabled(True)
            if not ok:
                self._msg(f"Unable to load elevation data: {err}", error=True)
                return
            if source_id == "tirol":
                # Tyrol: route completely outside the state (service returns 0 there) -> abort as with the other sources;
                # partly outside -> continue, the warning below shows the share
                try:
                    tirol_cov = min(coverage_fraction(f.geometry(), layer.crs(), self.dem, source_id, ctx)
                                    for f in layer.getFeatures() if f.hasGeometry())
                except Exception:
                    tirol_cov = 1.0
                if tirol_cov == 0:
                    self._msg("Unable to load elevation data: The route lies outside the coverage "
                              f"area of {source.label}. Please choose another elevation model.", error=True)
                    return
            if layer.id() not in self._old_renderers and not has_slope_style(layer):
                self._old_renderers[layer.id()] = layer.renderer().clone()
            apply_slope_style(layer, seg_len, source_id, rows)
            # if own DEM
            if own_path: 
                layer.setCustomProperty(OWN_DEM_MARKER, own_path)   # so that it is found again after a restart
            else:
                layer.removeCustomProperty(OWN_DEM_MARKER)
            self.iface.layerTreeView().refreshLayerSymbology(layer.id())
            msg= ""
            try:
                fracs = [coverage_fraction(f.geometry(), layer.crs(), self.dem, source_id, ctx)
                         for f in layer.getFeatures() if f.hasGeometry()]
                cov = min(fracs) if fracs else 1.0
            except Exception:
                cov = 1.0
            if cov < 0.95:
                msg += (f"Warning: only {cov:.0%} of route intersect with elevation area "
                        f"{source.label}; Segments outside remain grey")
            # Create distance markers; messages in their own fields: dm_info (green),
            # info_save_markers (saved: green, error while saving: red)
            self.dm_info.clear()
            self.dm_info.setVisible(False)
            self.info_save_markers.clear()
            if self.chk_markers.isChecked():
                n = self._enable_markers(layer, source_id)
                if n:
                    self.dm_info.setStyleSheet("color: #1e8449;")
                    self.dm_info.setText(f"{n} distance markers created.")
                    self.dm_info.setVisible(True)
                if self.markers.saved_to:
                    self.info_save_markers.setStyleSheet("color: #1e8449;")
                    self.info_save_markers.setText(f"Distance markers saved to {self.markers.saved_to}.")
                if self.markers.save_error:
                    self.info_save_markers.setStyleSheet("color: #c0392b;")
                    self.info_save_markers.setText(f"Distance markers not saved: {self.markers.save_error}.")
            # not checked: existing markers stay as they are (nothing is removed)
            # AV huts: create the layer on Apply; message in its own field huts_info
            if self.chk_huts.isChecked():
                huts_text, huts_error, huts_found = self._create_huts(layer, new=True)
                self._huts_msg(huts_text, huts_error, found=huts_found)
                self._show_huts_in_profiles(layer.id(), huts_layer_for(layer) is not None)
            else:
                self.huts_info.clear()
                self.huts_info.setVisible(False)
            self._msg(msg, error=cov < 0.95)

            # Check whether the elevation profile should be created
            if self.chk_elevation_profile.isChecked():
                self._open_elevation_profile(layer)

        n = self.dem.ensure_tiles(source_id, keys, done) # download is started
        if n:
            self._msg(f"Loading {n} Elevation tile(s): {source.label} …")
        elif "api key" in self.status.text().lower().replace("-", " "):
            self.adv.setCollapsed(False)      # API key missing: expand the options

    def _open_elevation_profile(self, layer):
        """Opens the interactive elevation profile window."""
        try:
            from .elevation_profile import ElevationProfileDialog, MATPLOTLIB_AVAILABLE
            if not MATPLOTLIB_AVAILABLE:
                self._msg("Matplotlib is not installed. Elevation profile unavailable.", error=True)
                return
            
            rows = self.class_editor.rows() if self.class_editor else None
            source_id = self._source_id()
            
            # One window per feature (route); close old windows of this run
            for dlg in getattr(self, "profile_dialogs", []):
                try:
                    dlg.close()
                except RuntimeError:
                    pass   # window was already deleted
            self.profile_dialogs = []

            feats = [f for f in layer.getFeatures() if f.hasGeometry()]
            name_idx = layer.fields().lookupField("name")
            for i, f in enumerate(feats):
                title = layer.name()
                if len(feats) > 1:
                    name = f.attribute(name_idx) if name_idx >= 0 else None
                    title += f" – {name}" if name not in (None, "") and str(name) != "NULL" \
                        else f" – fid {f.id()}"
                dlg = ElevationProfileDialog(layer, self.dem, source_id, rows, self,
                                             fid=f.id(), title=title)
                dlg.show()
                if i:
                    # slightly offset so that the windows do not lie exactly on top of each other
                    dlg.move(self.profile_dialogs[0].pos() + QPoint(30 * i, 30 * i))
                self.profile_dialogs.append(dlg)
        except Exception as e:
            self._msg(f"Failed to create elevation profile: {e}", error=True)

    def remove_style(self):
        layer = self.layer_combo.currentLayer()
        if layer is None or not has_slope_style(layer):
            self._msg("Input layer has no slope symbology.")
            return
        self.markers.disable(layer)
        restore_style(layer, self._old_renderers.pop(layer.id(), None))
        self.iface.layerTreeView().refreshLayerSymbology(layer.id())
        self._msg("Style removed.")

    def restore_all(self):
        """When the plugin is unloaded: reset all layers."""
        self.markers.restore_all()
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsVectorLayer) and has_slope_style(layer):
                restore_style(layer, self._old_renderers.pop(layer.id(), None))

    def disconnect_project(self):
        self._watch_crs(None)
        if self._dem_crs_layer is not None:
            try:
                self._dem_crs_layer.crsChanged.disconnect(self._update_dem_crs_info)
            except (TypeError, RuntimeError):
                pass
            self._dem_crs_layer = None
        try:
            QgsProject.instance().layersAdded.disconnect(self._refresh_layer_filter)
            QgsProject.instance().layersRemoved.disconnect(self._refresh_layer_filter)
        except TypeError:
            pass
        try:
            QgsProject.instance().layersRemoved.disconnect(self._sync_huts)
        except TypeError:
            pass

    def _msg(self, text, error=False):
        self.status.setStyleSheet("color: #c0392b;" if error else "")
        self.status.setText(text)
        self.status.setVisible(bool(text))


def restore_style(layer, old_renderer):
    from qgis.core import QgsSingleSymbolRenderer, QgsSymbol
    if old_renderer is None:
        old_renderer = QgsSingleSymbolRenderer(QgsSymbol.defaultSymbol(layer.geometryType()))
    layer.setRenderer(old_renderer)
    layer.removeCustomProperty(STYLE_MARKER)
    layer.removeCustomProperty(SOURCE_MARKER)
    layer.removeCustomProperty(CLASSES_MARKER)
    layer.removeCustomProperty("steigung_plugin/markers")
    layer.removeCustomProperty(OWN_DEM_MARKER)
    layer.triggerRepaint()
