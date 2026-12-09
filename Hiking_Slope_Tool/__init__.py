# Starts hiking_slope_tool.py, the foundation of the SlopePlugin

def classFactory(iface):
    """Called by QGIS when the plugin is loaded; returns the plugin object to QGIS"""
    from .hiking_slope_tool import SlopePlugin  # .hiking_slope_tool is the module name, i.e. the name of the main .py file
    return SlopePlugin(iface)  # SlopePlugin is the class name from hiking_slope_tool.py
