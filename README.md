# Hiking-Slope-Tool

A QGIS plugin that colors a hiking route by its gradient.

Select a line layer, choose an elevation model, and every section of the route is colored
according to its slope. Elevations are downloaded automatically. When editing the
route, the coloring updates by itself.

## Features

- **Gradient coloring** of line layers (`.shp` or `.gpkg`) in sections of a length you
  choose (default: 50 m). The slope of each section is the best-fit line through the
  elevations along that section, which makes it robust against noise in the terrain model.
- **Editable slope classes**: add, remove and recolor classes. Descents have negative
  values, ascents positive ones.
- **Live update**: the style is an expression-based geometry generator, so moving or
  editing a route recalculates the coloring automatically. The style is stored in the
  layer and survives saving and reopening a project.
- **Several elevation models** (see below), or your own raster file.
- **Distance markers** along the route (every 1000 m by default). Each marker shows the
  remaining distance, ascent and descent to the end of the route, plus the walking time
  according to DIN 33466. Routes can be treated as *one way* or *up and down on the same
  route*; the direction can be reversed. Markers can be moved by hand and are saved with
  the route if you like.
- **Interactive elevation profile** colored by slope, with zoom and pan, export as image
  and CSV, and the option to show huts along the way.
- **Hut and inn data** (data/dav_huts.geojson): adds all huts and inns within 250 m of the route as a
  separate point layer with further information (e.g. type, address, website). In the elevation profile, each hut
  is marked at its position along the route.
## Requirements

- QGIS 3.28 or newer
- Internet connection to download elevation data
- Python packages that ship with the standard QGIS installers: `numpy`, GDAL (`osgeo`) and
  `matplotlib` (only for the elevation profile; on some Linux distributions it has to be
  installed separately, e.g. `python3-matplotlib`)
- For the **EU_DTM** model: a free OpenTopography account and API key
  (see [Elevation models](#elevation-models))

## Installation

**From the QGIS plugin repository** (once published): *Plugins → Manage and Install
Plugins…*, search for "Hiking Slope Tool". While the plugin is flagged experimental, enable
*Show also experimental plugins* in the *Settings* tab.

**From a ZIP file**: download `Hiking_Slope_Tool_vX.X.zip` from the [Releases](https://github.com/theresadroesler/Hiking-Slope-Tool/releases) page, then in QGIS go to *Plugins → Manage and Install Plugins… → Install from ZIP*.

The plugin appears in the *Vector* menu and as a toolbar button and opens as a dock panel.

## Usage

1. Open the plugin from the *Vector* menu or the toolbar. The panel opens on the right.
2. Under **Input Vector Layer**, choose a line layer (`.shp` or `.gpkg`) or load a file
   with the `…` button. The layer needs a valid coordinate reference system.
3. Under **DEM Settings**, choose an **Elevation Model**. For EU_DTM, enter your
   OpenTopography API key.
4. Set the **Segment length**: the length of the sections for which the average slope is
   calculated.
5. Adjust the slope classes and colors under **Symbology** if you like.
6. Optionally tick **Distance markers**, **Create elevation profile** and
   **Add AV huts on route**.
7. Click **Apply**. The elevation tiles for your route are downloaded (the route stays
   grey until they are ready) and the route is colored.
8. Click **Remove** to restore the original style of the layer.

## Example routes

Two example routes for testing are in the [example_routes](example_routes) folder:

## Elevation models

| Model | Coverage | Resolution | API key |
|---|---|---|---|
| EU_DTM (OpenTopography) | Europe | 30 m | yes, free |
| DTM Tyrol | Tyrol, Austria | 5 m | no |
| DTM Bavaria | Bavaria, Germany | 5 m | no |
| GEDTM30 | worldwide | 30 m | no |
| Own elevation model | any raster file (GeoTIFF etc.) | as in the file | no |

**OpenTopography API key**: register for free at
<https://portal.opentopography.org/myopentopo> and request an API key. The key is stored in
your QGIS user settings. If you do not want to register, choose GEDTM30 or one of the
regional models.

If only part of the route lies inside the area of the chosen model, the other sections
stay grey and the plugin tells you the covered share.

## Notes and limitations

- Only line layers from `.shp` or `.gpkg` files are supported.
- Elevation tiles are downloaded on demand and cached in your QGIS profile folder
  (`cache/elevation_dem`). An internet connection is needed whenever a region is not in the
  cache.
- Accuracy depends on the elevation model. Gradients over short sections are noisier with
  a 30 m model than with a 5 m model.
- For Tyrol (EPSG:31254) the plugin copies a transformation grid of the Austrian
  Bundesamt für Eich- und Vermessungswesen (BEV) once into the `proj` folder of your QGIS
  profile, so that QGIS can transform coordinates accurately. You can delete the file
  `at_bev_AT_GIS_GRID_2021_09_28.tif` there if you do not need it.
- The bundled hut and inn data currently covers Bavaria only.
- The walking time is a rough estimate according to DIN 33466 (4 km, 300 m ascent and
  500 m descent per hour) and does not replace route planning.

## Data sources and attribution

- **EU_DTM**: OpenTopography, <https://portal.opentopography.org>, CC BY 4.0
- **DTM Tyrol 5 m**: Land Tirol, data.tirol.gv.at, CC BY 4.0
- **DTM Bavaria 5 m**: Bayerische Vermessungsverwaltung, geodaten.bayern.de, CC BY 4.0
- **GEDTM30**: Global Ensemble Digital Terrain Model, accessed via OpenTopography /
  OpenGeoHub, CC BY 4.0
- **Transformation grid MGI → ETRS89**: Bundesamt für Eich- und Vermessungswesen (BEV),
  CC BY 4.0
- **Hut and inn data** (`data/dav_huts.geojson`): "Hütten und Jugendherbergen", Bayerische Vermessungsverwaltung – www.geodaten.bayern.de, CC BY 4.0. The original KML file was converted to GeoJSON.

## License

Hiking Slope Tool is free software, released under the
[GNU General Public License, version 2 or (at your option) any later version](LICENSE).

## Authors

Mira Friederich and Theresa Drösler. The plugin was developed by students during a
university course.

## Feedback

Please report bugs and feature requests in the issue tracker of this repository.
