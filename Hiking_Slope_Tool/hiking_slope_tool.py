# initialized by __init__.py; builds the menu button "Hiking slope Tool" and also starts the DemCache
import os
import shutil


from qgis.core import Qgis, QgsApplication, QgsProject, QgsVectorLayer
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QDockWidget

from . import slope_style
from .dem_cache import DemCache #

# Transformation grid MGI -> ETRS89 from BEV (CC BY 4.0), located in data/. Without this grid
# QGIS converts between Tyrol (EPSG:31254) and ETRS89/WGS84 only roughly ("ballpark").
GRID_FILE = "at_bev_AT_GIS_GRID_2021_09_28.tif"


def install_grid():
    """
    Copy the grid into the proj folder of the QGIS profile if it is missing there (QGIS
    looks for grids there). Returns the path of the copy if it was just copied, otherwise None.
    """
    src = os.path.join(os.path.dirname(__file__), "data", GRID_FILE)
    dst_dir = os.path.join(QgsApplication.qgisSettingsDirPath(), "proj")
    dst = os.path.join(dst_dir, GRID_FILE)
    if not os.path.exists(src) or os.path.exists(dst):
        return None
    try:
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copyfile(src, dst)
    except OSError:
        return None       # without the grid QGIS keeps using the rough transformation
    return os.path.normpath(dst)


class SlopePlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None
        self.dem = None

    def initGui(self):
        """Called by QGIS on activation: builds the Vector menu button"""
        self.dem = DemCache()
        slope_style.set_dem_cache(self.dem)
        slope_style.register()
        # find own DEMs of already styled layers again / assign them correctly after a restart
        slope_style.restore_own_sources()
        QgsProject.instance().layersAdded.connect(slope_style.restore_own_sources)
        # When new elevation tiles are available, redraw all layers with slope style
        self.dem.tilesReady.connect(self._repaint_styled_layers)
        # Show download errors while editing (not via the button)
        self.dem.fetchFailed.connect(self._show_fetch_error)
        # Copy the transformation grid for Tyrol into the QGIS profile once and notify
        grid_path = install_grid()
        if grid_path:
            self.iface.messageBar().pushMessage(
                "Hiking Slope Tool",
                f"Transformation grid for Austria (BEV, CC BY 4.0) installed to {grid_path}. "
                "Restart QGIS if a \"ballpark transform\" warning still appears. If not needed anymore, deinstall manually.",
                level=Qgis.Info, duration=0)

         # Action with icon and name
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
        self.action = QAction(icon, "Hiking Slope Tool", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.triggered.connect(self.toggle_dock)
        
        # Adds the tool directly to the Vector menu (without a submenu step)
        self.iface.vectorMenu().addAction(self.action)
        self.iface.addToolBarIcon(self.action)

    def unload(self):
        """Called when the plugin is closed: removes everything again."""
        if self.dock:
            self.dock.restore_all()        # otherwise layers point to a missing function
            self.dock.disconnect_project()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        try:
            QgsProject.instance().layersAdded.disconnect(slope_style.restore_own_sources)
        except TypeError:
            pass
        slope_style.unregister()
        slope_style.clear_cache()
        slope_style.set_dem_cache(None)
        if self.dem:
            self.dem.tilesReady.disconnect(self._repaint_styled_layers)
            self.dem.fetchFailed.disconnect(self._show_fetch_error)
            self.dem = None
        # Removes the action directly from the Vector menu on close
        self.iface.vectorMenu().removeAction(self.action)
        self.iface.removeToolBarIcon(self.action)

    def toggle_dock(self):
        """Opens the dock panel --> uses hiking_slope_tool_dockwidget.py for this (import SlopePluginDockWidget)"""
        if self.dock is None:
            from .hiking_slope_tool_dockwidget import SlopePluginDockWidget
            self.dock = SlopePluginDockWidget(self.iface, self.dem)
            self.dock.visibilityChanged.connect(self.action.setChecked)

            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
            self.dock.show()
            # The plugin opens on the right in a new tab if another dock is already open on the right
            mainWindow = self.iface.mainWindow()
            for child in mainWindow.findChildren(QDockWidget):
                if child != self.dock and child.isVisible() and mainWindow.dockWidgetArea(child) == Qt.RightDockWidgetArea:
                    mainWindow.tabifyDockWidget(child, self.dock)
                    # Bring the plugin tab to the front right away
                    self.dock.raise_()
                    break

            #for child in self.iface.mainWindow().findChildren(QDockWidget):
                #if child != self.dock and self.iface.mainWindow().dockWidgetArea(child) == Qt.RightDockWidgetArea:
                    #self.iface.mainWindow().tabifyDockWidget(child, self.dock)
                    #break
        else:
            self.dock.setVisible(not self.dock.isVisible())

    def _repaint_styled_layers(self):
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsVectorLayer) and slope_style.has_slope_style(layer):
                layer.triggerRepaint()

    def _show_fetch_error(self, text):
        self.iface.messageBar().pushWarning("Slope", f"Elevation Data: {text}")
