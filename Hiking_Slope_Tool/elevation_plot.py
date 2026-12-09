# Imports NumPy for array manipulation in the plot
import numpy as np

# Imports Matplotlib color conversion and line collections
import matplotlib
from matplotlib.collections import LineCollection

# Imports styling helper functions from slope_style
from .slope_style import classes_from_rows


# Class that controls the graphical display of the elevation profile
class ElevationPlotRenderer:
    
    # Constructor: receives the Matplotlib axes object (`ax`), the canvas and the class rules (`rows`)
    def __init__(self, ax, canvas, rows):
        self.ax = ax                # Matplotlib axes object
        self.canvas = canvas        # Matplotlib canvas
        self.rows = rows            # Slope classes & colors

    # Method that draws the plot
    def plot_profile(self, distances, elevations, slopes, huts=None):
        self.ax.clear()  # Clears the previous content of the plot
        
        if len(distances) == 0: 
            return None, None
            
        x, y = distances, elevations
        
        # Prepares the coordinate pairs for segments
        points = np.array([x, y]).T.reshape(-1, 1, 2)
        segments = np.concatenate([points[:-1], points[1:]], axis=1)
        
        # Converts class rules into concrete thresholds and colors
        class_rules = classes_from_rows(self.rows)
        rgba_colors = []
        
        # Assigns each segment the matching color according to its slope
        for s in slopes[:-1]:
            matched_color = "#888888"  # Fallback color (grey)
            for vmin, vmax, color, _ in class_rules:
                if vmin <= s < vmax:   # Signed slope
                    matched_color = color
                    break
            rgba_colors.append(matplotlib.colors.to_rgba(matched_color))
            
        # Creates the LineCollection and adds it to the plot
        if segments.shape[0] > 0:
            lc = LineCollection(segments, colors=rgba_colors, linewidth=2.5)
            self.ax.add_collection(lc)

        # Draw DAV huts as markers (POIs)
        if huts:
            for hut in huts:
                dist = hut['dist']
                name = hut['Name2']
                
                # Interpolates or looks up the matching elevation (Y value) at this distance for the label
                # If hit exactly, we use np.interp for clean placement on the line
                elev_at_hut = np.interp(dist, x, y, left=y[0], right=y[-1]) if len(x) > 0 else 0.0
                
                # Vertical dashed line across the whole chart
                self.ax.axvline(x=dist, color='orange', linestyle='--', alpha=0.8, linewidth=1.5)
                
                # Name label at the hut
                self.ax.annotate(
                    name, 
                    xy=(dist, elev_at_hut), 
                    xytext=(0, 15), 
                    textcoords='offset points',
                    rotation=45,
                    ha='right',
                    fontsize=8,
                    color='darkred',
                    bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="orange", alpha=0.7)
                )
            
        # Sets the axis limits (X = distance, Y = elevation)
        self.ax.set_xlim(x.min(), x.max() if x.max() > x.min() else x.min() + 1)
        
        valid_y = y[~np.isnan(y)]
        if len(valid_y) > 0:
            #margin = max(10.0, (valid_y.max() - valid_y.min()) * 0.1)
            #self.ax.set_ylim(valid_y.min() - margin, valid_y.max() + margin)
            ymin, ymax = valid_y.min(), valid_y.max()
            span = ymax - ymin
            
            # Enforce a minimum span of 100 meters on the Y axis,
            # so that flat routes are not artificially stretched to look steep
            min_span = 100.0
            if span < min_span:
                center = (ymin + ymax) / 2.0
                ymin = center - min_span / 2.0
                ymax = center + min_span / 2.0
                margin = 5.0  # small buffer when the minimum span is enforced
            else:
                margin = max(10.0, span * 0.1)
                
            self.ax.set_ylim(ymin - margin, ymax + margin)


        # Add labels and grid
        self.ax.set_xlabel("Distance [m]")
        self.ax.set_ylabel("Elevation [m]")
        self.ax.grid(True, linestyle="--", alpha=0.6)
        
        # Define fixed margins for the layout so that labels are never cut off
        self.ax.figure.subplots_adjust(left=0.15, bottom=0.25, right=0.95, top=0.92)
        self.canvas.draw()
        
        # Returns the initial zoom limits
        return self.ax.get_xlim(), self.ax.get_ylim()