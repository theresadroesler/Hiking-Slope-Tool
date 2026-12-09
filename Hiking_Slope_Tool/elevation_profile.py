# Imports operating system functions for path operations
import os
import numpy as np

# Imports QGIS core classes
from qgis.core import QgsApplication, QgsProject, QgsGeometry
from qgis.gui import QgsVertexMarker
from qgis.utils import iface

# Imports PyQt UI and widget components
from qgis.PyQt import uic
from qgis.PyQt.QtCore import Qt, QSize
from qgis.PyQt.QtWidgets import QDialog, QFileDialog, QVBoxLayout, QHBoxLayout, QScrollBar

# Tries to load the Matplotlib modules
try:
    import matplotlib
    matplotlib.use("Qt5Agg")
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
    from matplotlib.backends.backend_qtagg import NavigationToolbar2QT as NavigationToolbar
    from matplotlib.figure import Figure
    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False

# Imports the modular classes (data and plotting)
from .elevation_data import ElevationDataHandler
from .elevation_plot import ElevationPlotRenderer
from .slope_style import DEFAULT_ROWS, layer_rows
from .route_markers import walking_time_h, _fmt_time, route_profile
from .huts import huts_layer_for, hut_points

# Load the path to the Qt UI file
UI_PATH = os.path.join(os.path.dirname(__file__), "elev_profile.ui")
FORM_CLASS, _ = uic.loadUiType(UI_PATH)


# Main class for the elevation profile dialog
class ElevationProfileDialog(QDialog, FORM_CLASS):
    
    # Constructor: initializes the window and connects all modules
    def __init__(self, layer, dem_cache, source_id, rows=None, parent=None, fid=None, title=None):
        super().__init__(parent)
        self.setupUi(self)  # Loads all UI elements from the .ui file
        self.fid = fid      # Feature (route) shown in this window; None = all features
        self.setWindowTitle(f"Elevation Profile: {title or layer.name()}")
        self.route_title = title or layer.name()   # Title for the PNG/PDF export
        self.dock_widget = parent
        
        # Set the window properties
        self.resize(700, 300)
        self.setMinimumSize(500, 300)
        self.setWindowFlags(self.windowFlags() | Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint)

        self.layer = layer
        self.dem = dem_cache
        
        # Read layer properties (segment length and source)
        self.seg_len = float(layer.customProperty("steigung_plugin") or 10.0)
        self.source_id = layer.customProperty("steigung_plugin/source") or source_id
        
        # Load the class rules
        layer_custom_rows = layer_rows(layer)
        self.rows = layer_custom_rows if layer_custom_rows else (rows or DEFAULT_ROWS)
        
        # Initialize internal states
        self.init_xlim = None
        self.init_ylim = None
        self._updating_scrollbars = False
        self.dav_visible = False
        self.dav_artists = []
        self._huts_layer = None   # Huts layer whose changes the chart reacts to

        # Apply the statistics label styling
        label_style = "color: #2c3e50; font-size: 10pt; font-weight: bold;"
        for lbl in (self.lbl_length, self.lbl_elev_min_max, self.lbl_ascent_descent, self.lbl_time):
            lbl.setStyleSheet(label_style)

        if not MATPLOTLIB_AVAILABLE:
            return

        # Initialize the vertex marker on the map for hovering
        canvas = iface.mapCanvas() if iface else None
        self.marker = QgsVertexMarker(canvas) if canvas else None
        if self.marker:
            self.marker.setColor(Qt.blue)
            self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
            self.marker.setIconSize(8)
            self.marker.setPenWidth(2)
            self.marker.hide()

        # Instantiates the data handler (from elevation_data.py)
        self.data_handler = ElevationDataHandler(self.layer, self.dem, self.source_id, self.seg_len, fid)
        self.distances, self.elevations, self.slopes, self.coords_map = self.data_handler.extract_data()

        # Prepare the toolbar layout
        if self.toolbarContainer.layout() is None:
            toolbar_layout = QHBoxLayout(self.toolbarContainer)
            toolbar_layout.setContentsMargins(2, 2, 2, 2)
            toolbar_layout.setSpacing(4)

        # Set up the Matplotlib figure, canvas and toolbar
        self.fig = Figure(figsize=(9, 5))
        self.canvas = FigureCanvas(self.fig)
        self.internal_toolbar = NavigationToolbar(self.canvas, self)
        self.internal_toolbar.hide()

        # Build the layout for the plot and scrollbars
        plot_main_layout = QVBoxLayout(self.plotContainer)
        plot_main_layout.setContentsMargins(0, 0, 0, 0)
        plot_main_layout.setSpacing(0)

        h_layout = QHBoxLayout()
        h_layout.setContentsMargins(0, 0, 0, 0)
        h_layout.addWidget(self.canvas)

        self.v_scrollbar = QScrollBar(Qt.Vertical)
        self.v_scrollbar.setVisible(False)
        h_layout.addWidget(self.v_scrollbar)
        plot_main_layout.addLayout(h_layout)

        self.h_scrollbar = QScrollBar(Qt.Horizontal)
        self.h_scrollbar.setVisible(False)
        plot_main_layout.addWidget(self.h_scrollbar)

        # Create the Matplotlib subplot
        self.ax = self.fig.add_subplot(111)
        
        # Instantiates the plot renderer (from elevation_plot.py) and draws the plot
        self.plot_renderer = ElevationPlotRenderer(self.ax, self.canvas, self.rows)
        self.init_xlim, self.init_ylim = self.plot_renderer.plot_profile(self.distances, self.elevations, self.slopes)

        # Assign icons and tooltips to the buttons
        icon_size = QSize(24, 24)
        if hasattr(self, 'btn_zoom'):
            self.btn_zoom.setIcon(QgsApplication.getThemeIcon("/mActionZoomIn.svg"))
            self.btn_zoom.setIconSize(icon_size)
            self.btn_zoom.setToolTip("Zoom In (Rectangle)")
        if hasattr(self, 'btn_zoomx'):
            self.btn_zoomx.setIcon(QgsApplication.getThemeIcon("mActionZoomInXAxis.svg"))
            self.btn_zoomx.setIconSize(icon_size)
            self.btn_zoomx.setToolTip("Zoom X-Axis")
        if hasattr(self, 'btn_pan'):
            self.btn_pan.setIcon(QgsApplication.getThemeIcon("/mActionPan.svg"))
            self.btn_pan.setIconSize(icon_size)
            self.btn_pan.setToolTip("Pan")
        if hasattr(self, 'btn_zoomfull'):
            self.btn_zoomfull.setIcon(QgsApplication.getThemeIcon("/mActionZoomFullExtent.svg"))
            self.btn_zoomfull.setIconSize(icon_size)
            self.btn_zoomfull.setToolTip("Zoom Full")
        if hasattr(self, 'btn_export'):
            self.btn_export.setIcon(QgsApplication.getThemeIcon("/mActionFileSave.svg"))
            self.btn_export.setIconSize(icon_size)
            self.btn_export.setToolTip("Export CSV")
        if hasattr(self, 'btn_export_png_pdf'):
            self.btn_export_png_pdf.setToolTip("Export PNG/PDF")
        if hasattr(self, 'btn_load_dav'):
            self.btn_load_dav.setCheckable(True)
            self.btn_load_dav.setToolTip("Load DAV Huts to Elevation Profile and Maps")


        # Connect button clicks
        if hasattr(self, 'btn_export'):
            self.btn_export.clicked.connect(self._export_csv)
        if hasattr(self, 'btn_export_png_pdf'):
            self.btn_export_png_pdf.clicked.connect(self._export_image)
        if hasattr(self, 'btn_zoom'):
            self.btn_zoom.clicked.connect(self._on_zoom_clicked)
        if hasattr(self, 'btn_zoomx'):
            self.btn_zoomx.clicked.connect(self._on_zoomx_clicked)
        if hasattr(self, 'btn_pan'):
            self.btn_pan.clicked.connect(self._on_pan_clicked)
        if hasattr(self, 'btn_zoomfull'):
            self.btn_zoomfull.clicked.connect(self._on_zoom_full_clicked)
        if hasattr(self, 'btn_load_dav'):
            self.btn_load_dav.clicked.connect(self._on_load_dav_clicked)
        # If the route already has a huts layer (chk_huts in the dock), draw the huts right away
        if huts_layer_for(self.layer) is not None:
            self.show_huts(True)

        # Register Matplotlib events
        self.canvas.mpl_connect("motion_notify_event", self._on_hover)
        self.canvas.mpl_connect("scroll_event", self._on_scroll)
        self.ax.callbacks.connect('xlim_changed', self._update_scrollbars_visibility)
        self.ax.callbacks.connect('ylim_changed', self._update_scrollbars_visibility)

        # Scrollbar connections
        self.h_scrollbar.valueChanged.connect(self._on_h_scroll)
        self.v_scrollbar.valueChanged.connect(self._on_v_scroll)

        # IMPORTANT: connect the live update signals of the QGIS layer
        self.layer.geometryChanged.connect(self._on_layer_geometry_changed)
        self.layer.customPropertyChanged.connect(self._on_custom_property_changed)

        # Show the statistics initially
        self._update_statistics_labels()

    # Cleans up signals, markers and the DAV layer when the window is closed
    def closeEvent(self, event):
        try:
            self.layer.geometryChanged.disconnect(self._on_layer_geometry_changed)
        except Exception:
            pass
        try:
            self.layer.customPropertyChanged.disconnect(self._on_custom_property_changed)
        except Exception:
            pass

        # The huts layer stays in the project (belongs to the route, not to the window); only disconnect signals
        self._watch_huts_layer(None)

        if hasattr(self, 'marker') and self.marker:
            self.marker.hide()
            canvas = iface.mapCanvas() if iface else None
            if canvas and canvas.scene():
                try:
                    canvas.scene().removeItem(self.marker)
                except Exception:
                    pass
            self.marker = None
            
        super().closeEvent(event)
    # Adjusts the plot size to the window size (also when shrinking/enlarging)
    def resizeEvent(self, event):
        """Dynamically adjusts the Matplotlib plot when the window size changes."""
        super().resizeEvent(event)
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.draw_idle()

    # Reacts to route changes on the map
    def _on_layer_geometry_changed(self, fid, geom):
        if self.fid is not None and fid != self.fid:
            return   # a different route was edited
        self.seg_len = float(self.layer.customProperty("steigung_plugin") or 10.0)
        layer_custom_rows = layer_rows(self.layer)
        if layer_custom_rows:
            self.rows = layer_custom_rows
            self.plot_renderer.rows = self.rows

        # Fetch the data again via the DataHandler and update the plot
        self.data_handler.seg_len = self.seg_len
        self.distances, self.elevations, self.slopes, self.coords_map = self.data_handler.extract_data()
        self.init_xlim, self.init_ylim = self.plot_renderer.plot_profile(self.distances, self.elevations, self.slopes)
        self._update_statistics_labels()
        self._draw_huts()

    # Reacts to class or color changes in the class editor
    def _on_custom_property_changed(self, key):
        if "steigung_plugin" in key:
            layer_custom_rows = layer_rows(self.layer)
            if layer_custom_rows:
                self.rows = layer_custom_rows
                self.plot_renderer.rows = self.rows
            
            self.seg_len = float(self.layer.customProperty("steigung_plugin") or self.seg_len)
            self.plot_renderer.plot_profile(self.distances, self.elevations, self.slopes)
            self._draw_huts()   # also when the huts layer was created or removed

    # Gets the statistics values from the DataHandler and updates the UI labels
    def _route_statistics(self):
        """
        Length, min/max elevation, ascent and descent with the same calculation as the distance markers
        (route_markers.route_profile): whole route as with "One way", in the direction of the line.
        This way the values match the start marker.
        """
        import numpy as np
        ctx = QgsProject.instance().transformContext()
        total = ascent = descent = 0.0
        heights = []
        for f in self.data_handler.features():
            if not f.hasGeometry():
                continue
            p = route_profile(f.geometry(), self.layer.crs(), self.dem, self.source_id,
                              reverse=False, transform_context=ctx, route_type="oneway")
            if p is None:
                continue
            total += p.total
            ascent += float(p.up_rest[0])
            descent += float(p.down_rest[0])
            heights.append(p.H)
        h = np.concatenate(heights) if heights else np.array([])
        h = h[~np.isnan(h)]
        min_e = float(h.min()) if len(h) else 0.0
        max_e = float(h.max()) if len(h) else 0.0
        return total, min_e, max_e, ascent, descent

    def _update_statistics_labels(self):
        try:
            total_dist, min_e, max_e, ascent, descent = self._route_statistics()
        except Exception:
            # e.g. elevation tiles still missing: previous calculation from the segments
            total_dist, min_e, max_e, ascent, descent = self.data_handler.calculate_statistics()
        if total_dist == 0: 
            return
        self.lbl_length.setText(f"Length: {total_dist/1000.0:.2f} km")
        self.lbl_elev_min_max.setText(f"Elev Min/Max: {min_e:.0f}m / {max_e:.0f}m")
        self.lbl_ascent_descent.setText(f"Ascent/Descent: +{ascent:.0f}m / -{descent:.0f}m")
        t = walking_time_h(total_dist, ascent, descent)
        self.lbl_time.setText(f"Time: {_fmt_time(t)}")
       
    # Trigger the CSV export
    # Save the chart as PNG or PDF, with title (route) and the values below the chart
    def _export_image(self):
        if not MATPLOTLIB_AVAILABLE:
            return
        name = "".join(c if c.isalnum() or c in " -_" else "_" for c in self.route_title).strip()
        path, chosen = QFileDialog.getSaveFileName(
            self, "Export elevation profile", (name or "elevation_profile") + ".png",
            "PNG image (*.png);;PDF document (*.pdf)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".pdf" if "pdf" in chosen.lower() else ".png"

        # Put the title above and the values below the chart (outside the chart area;
        # bbox_inches="tight" enlarges the image accordingly), remove them again after saving
        stats = "     ".join(lbl.text() for lbl in (self.lbl_length, self.lbl_elev_min_max,
                                                    self.lbl_ascent_descent, self.lbl_time) if lbl.text())
        title = self.fig.text(0.5, 1.01, self.route_title, ha="center", va="bottom",
                              fontsize=12, fontweight="bold")
        footer = self.fig.text(0.5, -0.01, stats, ha="center", va="top", fontsize=9)
        try:
            self.fig.savefig(path, dpi=200, bbox_inches="tight", facecolor="white")
            iface.messageBar().pushMessage("Hiking Slope Tool", f"Profile saved to {path}", level=3, duration=5)
        except Exception as e:
            iface.messageBar().pushMessage("Error", f"Failed to save profile: {e}", level=2, duration=5)
        finally:
            title.remove()
            footer.remove()
            self.canvas.draw_idle()

    def _export_csv(self):
        self.data_handler.export_to_csv(self)

    # Button "Huts": in sync with chk_huts in the dock (creates the huts layer or removes it)
    def _on_load_dav_clicked(self):
        want = self.btn_load_dav.isChecked() if hasattr(self, 'btn_load_dav') else not self.dav_visible
        dock = self.dock_widget
        if dock is not None and hasattr(dock, 'set_huts'):
            dock.set_huts(self.layer, want)   # updates chk_huts and all open profiles of this route
        else:
            self.show_huts(want)

    # Show or hide the huts in the chart (also called from the dock)
    def show_huts(self, visible):
        self.dav_visible = bool(visible)
        if hasattr(self, 'btn_load_dav'):
            self.btn_load_dav.setChecked(self.dav_visible)
        self._draw_huts()

    # React to changes in the huts layer (hut moved, deleted, renamed ...)
    def _watch_huts_layer(self, layer):
        if layer is self._huts_layer:
            return
        if self._huts_layer is not None:
            try:
                for sig in (self._huts_layer.featureAdded, self._huts_layer.featuresDeleted,
                            self._huts_layer.geometryChanged, self._huts_layer.attributeValueChanged):
                    try:
                        sig.disconnect(self._on_huts_layer_changed)
                    except TypeError:
                        pass   # was not connected
            except RuntimeError:
                pass   # layer already deleted
        self._huts_layer = layer
        if layer is not None:
            for sig in (layer.featureAdded, layer.featuresDeleted,
                        layer.geometryChanged, layer.attributeValueChanged):
                sig.connect(self._on_huts_layer_changed)

    def _on_huts_layer_changed(self, *_):
        self._draw_huts()

    # Draw the huts from the route's huts layer into the chart
    def _draw_huts(self):
        if not MATPLOTLIB_AVAILABLE or not hasattr(self, 'ax'):
            return
        for artist in self.dav_artists:
            try:
                artist.remove()
            except (ValueError, NotImplementedError):
                pass   # already gone (chart was redrawn)
        self.dav_artists = []
        huts_layer = huts_layer_for(self.layer) if self.dav_visible else None
        self._watch_huts_layer(huts_layer)
        if huts_layer is None or len(self.distances) == 0:
            self.canvas.draw()
            return

        # Several routes in the layer: only huts that are closest to this route
        others = []
        if self.fid is not None:
            others = [QgsGeometry(f.geometry()) for f in self.layer.getFeatures()
                      if f.hasGeometry() and f.id() != self.fid]
        own = None
        if others:
            parts = [QgsGeometry(f.geometry()) for f in self.data_handler.features() if f.hasGeometry()]
            own = QgsGeometry.collectGeometry(parts) if parts else None

        xlim, ylim = self.ax.get_xlim(), self.ax.get_ylim()
        positions = []   # (kilometer value, name)
        for hut_name, hut_pt in hut_points(huts_layer, self.layer.crs()):
            if own is not None:
                g = QgsGeometry.fromPointXY(hut_pt)
                if any(o.distance(g) < own.distance(g) for o in others):
                    continue
            # Point of the route that is closest to the hut
            min_dist = float('inf')
            matched_dist = 0.0
            for d_val, map_pt in zip(self.distances, self.coords_map):
                dist_sq = (map_pt.x() - hut_pt.x())**2 + (map_pt.y() - hut_pt.y())**2
                if dist_sq < min_dist:
                    min_dist = dist_sq
                    matched_dist = d_val
            positions.append((matched_dist, hut_name))

        # Huts that are closer together than 3 % of the visible width
        # get a shared line; the names are placed side by side
        gap = (xlim[1] - xlim[0]) * 0.03
        groups = []
        for d, name in sorted(positions):
            if groups and d - groups[-1][0][-1] < gap:
                groups[-1][0].append(d)
                groups[-1][1].append(name)
            else:
                groups.append(([d], [name]))

        for dists, names in groups:
            x = sum(dists) / len(dists)
            line = self.ax.axvline(x=x, color='purple', linestyle='--', alpha=0.8, linewidth=1.5)
            text = self.ax.text(
                x + (xlim[1] - xlim[0]) * 0.008,
                ylim[1] * 0.96,
                "\n".join(names),
                rotation=90,
                fontsize=8,
                color='purple',
                fontweight='bold',
                verticalalignment='top',
                linespacing=1.1
            )
            self.dav_artists.extend([line, text])
        self.canvas.draw()

    # Hover event for marker synchronization
    def _on_hover(self, event):
        if not self.marker or event.xdata is None or event.ydata is None or len(self.distances) == 0:
            if self.marker: 
                self.marker.hide()
            return
        idx = np.argmin(np.abs(self.distances - event.xdata))
        pt = self.coords_map[idx]
        self.marker.setCenter(pt)
        self.marker.show()

    # Mouse wheel zoom
    def _on_scroll(self, event):
        if event.xdata is None or event.ydata is None:
            return
        base_scale = 1.15
        scale_factor = 1 / base_scale if event.button == 'up' else base_scale if event.button == 'down' else None
        if not scale_factor: 
            return

        cur_xlim = self.ax.get_xlim()
        cur_ylim = self.ax.get_ylim()
        xdata, ydata = event.xdata, event.ydata
        new_width = (cur_xlim[1] - cur_xlim[0]) * scale_factor
        new_height = (cur_ylim[1] - cur_ylim[0]) * scale_factor
        relx = (cur_xlim[1] - xdata) / (cur_xlim[1] - cur_xlim[0])
        rely = (cur_ylim[1] - ydata) / (cur_ylim[1] - cur_ylim[0])

        self.ax.set_xlim([xdata - new_width * (1 - relx), xdata + new_width * relx])
        self.ax.set_ylim([ydata - new_height * (1 - rely), ydata + new_height * rely])
        self.canvas.draw()

    # Adjust scrollbar visibility
    def _update_scrollbars_visibility(self, ax):
        if self.init_xlim is None or self.init_ylim is None or self._updating_scrollbars:
            return
        self._updating_scrollbars = True
        cur_xmin, cur_xmax = self.ax.get_xlim()
        cur_ymin, cur_ymax = self.ax.get_ylim()

        init_x_range = self.init_xlim[1] - self.init_xlim[0]
        cur_x_range = cur_xmax - cur_xmin
        if cur_x_range < init_x_range * 0.99:
            self.h_scrollbar.setVisible(True)
            val = int(100 * (cur_xmin - self.init_xlim[0]) / max(1e-6, (init_x_range - cur_x_range)))
            self.h_scrollbar.setValue(max(0, min(100, val)))
        else:
            self.h_scrollbar.setVisible(False)

        init_y_range = self.init_ylim[1] - self.init_ylim[0]
        cur_y_range = cur_ymax - cur_ymin
        if cur_y_range < init_y_range * 0.99:
            self.v_scrollbar.setVisible(True)
            val = int(100 * (cur_ymin - self.init_ylim[0]) / max(1e-6, (init_y_range - cur_y_range)))
            self.v_scrollbar.setValue(max(0, min(100, val)))
        else:
            self.v_scrollbar.setVisible(False)

        self._updating_scrollbars = False

    # Horizontal scrollbar slot
    def _on_h_scroll(self, value):
        if self._updating_scrollbars or self.init_xlim is None:
            return
        self._updating_scrollbars = True
        xmin, xmax = self.ax.get_xlim()
        width = xmax - xmin
        total_min, total_max = self.init_xlim[0], self.init_xlim[1]
        new_xmin = total_min + (value / 100.0) * ((total_max - total_min) - width)
        self.ax.set_xlim(new_xmin, new_xmin + width)
        self.canvas.draw()
        self._updating_scrollbars = False

    # Vertical scrollbar slot
    def _on_v_scroll(self, value):
        if self._updating_scrollbars or self.init_ylim is None:
            return
        self._updating_scrollbars = True
        ymin, ymax = self.ax.get_ylim()
        height = ymax - ymin
        total_min, total_max = self.init_ylim[0], self.init_ylim[1]
        new_ymin = total_min + (value / 100.0) * ((total_max - total_min) - height)
        self.ax.set_ylim(new_ymin, new_ymin + height)
        self.canvas.draw()
        self._updating_scrollbars = False

    # Toolbar actions (Zoom, Pan, Full Extent)
    def _on_zoom_clicked(self):
        self.internal_toolbar.zoom()

    def _on_zoomx_clicked(self):
        if len(self.distances) > 0:
            xmin, xmax = self.ax.get_xlim()
            dx = (xmax - xmin) * 0.15
            self.ax.set_xlim(xmin + dx, xmax - dx)
            self.canvas.draw()

    def _on_pan_clicked(self):
        self.internal_toolbar.pan()

    def _on_zoom_full_clicked(self):
        if self.marker: 
            self.marker.hide()
        self.internal_toolbar.home()
        if self.init_xlim and self.init_ylim:
            self.ax.set_xlim(self.init_xlim)
            self.ax.set_ylim(self.init_ylim)
            self.canvas.draw()