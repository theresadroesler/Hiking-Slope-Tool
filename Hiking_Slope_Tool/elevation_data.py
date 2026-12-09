# Imports CSV to be able to export profile data
import csv

# Imports NumPy for arrays and math operations
import numpy as np

# Imports QGIS core classes for geometries and coordinate transformations
from qgis.core import (
    QgsFeatureRequest,
    QgsProject,
)

# Imports QGIS helper components for messages in the user interface
from qgis.utils import iface

# Imports the core calculation and CRS helpers from slope_core
from .slope_core import compute_slope_segments, dem_xy


# Class that only encapsulates profile data extraction and statistics calculation
class ElevationDataHandler:
    
    # Constructor: takes the layer, DEM cache, source ID and segment length
    def __init__(self, layer, dem_cache, source_id, seg_len, fid=None):
        self.layer = layer              # Stores the vector layer
        self.fid = fid                  # ID of the feature (one route); None = all features
        self.dem = dem_cache            # Stores the DEM cache
        self.source_id = source_id      # Stores the ID of the elevation source (e.g. eu_dtm)
        self.seg_len = seg_len          # Stores the segment length in meters
        
        # Initializes the data containers for distances, elevations, slopes and map coordinates
        self.distances = np.array([])
        self.elevations = np.array([])
        self.slopes = np.array([])
        self.coords_map = []


    # Returns only the feature of this profile (fid) or, without fid, all features
    def features(self):
        if self.fid is None:
            return self.layer.getFeatures()
        return self.layer.getFeatures(QgsFeatureRequest(self.fid))

    # Core function: extracts the data via the core (`compute_slope_segments`)
    def extract_data(self):
        ctx = QgsProject.instance().transformContext()  # Get the project transform context
        layer_crs = self.layer.crs()                    # Read the CRS of the layer
        
        distances, elevations, slopes, coords_map = [], [], [], []
        total_dist = 0.0

        # Iterates over the feature of this profile (or all, if no fid)
        for f in self.features():
            if not f.hasGeometry(): 
                continue
            geom = f.geometry()
            
            # Gets the calculated segments directly from the core (in sync with the map)
            try:
                segments = compute_slope_segments(geom, layer_crs, self.seg_len, self.dem, self.source_id, ctx)
            except Exception:
                continue

            if not segments:
                continue

            # Loops over every section of the route
            for seg_geom, slope_val in segments:
                pt_start = seg_geom.asPolyline()[0] if seg_geom.isMultipart() == False else seg_geom.asMultiPolyline()[0][0]
                seg_length = seg_geom.length()
                
                # Queries the elevation at the start point of the segment in the DEM
                # Transform the point into the CRS of the elevation model (e.g. 31254, 3035 or degrees)
                dx, dy = dem_xy(self.source_id, layer_crs, [[pt_start.x(), pt_start.y()]], ctx)
                h, _ = self.dem.sample_many(self.source_id, dx, dy)
                elev = h[0] if len(h) > 0 else np.nan

                distances.append(total_dist)
                elevations.append(elev)
                slopes.append(slope_val)
                coords_map.append(pt_start)

                total_dist += seg_length

            # Adds the very last end point of the route so that the profile closes cleanly
            if segments:
                last_geom, last_slope = segments[-1]
                pt_end = last_geom.asPolyline()[-1]
                dx, dy = dem_xy(self.source_id, layer_crs, [[pt_end.x(), pt_end.y()]], ctx)
                h_end, _ = self.dem.sample_many(self.source_id, dx, dy)
                
                distances.append(total_dist)
                elevations.append(h_end[0] if len(h_end) > 0 else np.nan)
                slopes.append(last_slope)
                coords_map.append(pt_end)

        # Stores the results as class attributes
        self.distances = np.array(distances)
        self.elevations = np.array(elevations)
        self.slopes = np.array(slopes)
        self.coords_map = coords_map
        
        return self.distances, self.elevations, self.slopes, self.coords_map

    # Calculates statistics (length, min/max elevation, ascent/descent)
    def calculate_statistics(self):
        if len(self.distances) == 0: 
            return 0.0, 0.0, 0.0, 0.0, 0.0
            
        total_dist = self.distances[-1]
        valid_elev = self.elevations[~np.isnan(self.elevations)]
        min_e = valid_elev.min() if len(valid_elev) > 0 else 0.0
        max_e = valid_elev.max() if len(valid_elev) > 0 else 0.0
        dy = np.diff(self.elevations)
        ascent = np.sum(dy[dy > 0]) if len(dy) > 0 else 0.0
        descent = np.sum(np.abs(dy[dy < 0])) if len(dy) > 0 else 0.0
        
        return total_dist, min_e, max_e, ascent, descent

    # Exports the profile data to a CSV file
    def export_to_csv(self, parent_widget):
        path, _ = csv.QFileDialog.getSaveFileName if hasattr(csv, 'QFileDialog') else __import__('qgis.PyQt.QtWidgets', fromlist=['QFileDialog']).QFileDialog.getSaveFileName(parent_widget, "Export Elevation Profile", "elevation_profile.csv", "CSV Files (*.csv)")
        if not path: 
            return
        try:
            with open(path, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Distance_m", "Elevation_m", "Slope_percent"])
                for d, e, s in zip(self.distances, self.elevations, self.slopes):
                    writer.writerow([f"{d:.2f}", f"{e:.2f}" if not np.isnan(e) else "", f"{s:.2f}"])
            iface.messageBar().pushMessage("Success", f"Profile exported to {path}", level=0, duration=3)
        except Exception as e:
            iface.messageBar().pushMessage("Error", f"Failed to export CSV: {e}", level=2, duration=5)
