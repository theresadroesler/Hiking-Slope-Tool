"""
Fetch elevation data and cache it locally.

Defined here:
SOURCES (available for selection in the dropdown):
  - eu_dtm
  - tirol
  - bayern
  - gedtm30
  - (own DEMs are added via register_own_source)
DEFAULT_SOURCE sets EU_DTM as the default selection in the dropdown

Every source stays in ITS OWN CRS:
  EU-DTM   EPSG:3035  (metric), tiles 19.2 km
  Tyrol    EPSG:31254 (metric), tiles 5 km, 5 m grid of the state
  Bavaria  EPSG:25832 (metric), tiles 1 km = the download tiles of the LDBV
  GEDTM30  EPSG:4326  (degrees), tiles 0.25°
  own      CRS of the file, tiles 5 km (metric) or 0.05° (degrees)
The tiles are stored without reprojection as .npz in the QGIS profile folder.
Only the sample points of the route are transformed (into the CRS of the source), not
the raster. Exceptions: an own DEM finer than 5 m is averaged to 5 m
(in the same CRS), and if OpenTopography does not deliver in 3035, it is
reprojected to 3035.

Important: while drawing (render thread) NOTHING is ever loaded from the network.
Missing tiles are reported to the main thread via a signal and loaded there as a
QgsTask. Afterwards the cache emits tilesReady.
"""
import copy
import hashlib
import io
import math
import os
import threading
import time
import uuid
import warnings
import zipfile

import numpy as np

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsBlockingNetworkRequest,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsMessageLog,
    QgsRectangle,
    QgsSettings,
    QgsTask,
    QgsUnitTypes,
)
from qgis.PyQt.QtCore import QObject, Qt, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import QNetworkRequest

LOG_TAG = "Slope"
RES_DEG = 1.0 / 3600.0    # Default grid in degrees: 1 arc second (approx. 30 m)
PAD_PX = 2                # Margin per tile in pixels (for bilinear interpolation at tile edges)
NODATA = -99999.0
CACHE_VERSION = "n1"      # Tiles in the CRS of the source (old degree tiles are no longer used)
RETRY_AFTER_S = 300       # retry failed tiles only after 5 min
API_KEY_SETTING = "SlopeTool/opentopography_api_key" # stores the API key here
WGS84_ID = "EPSG:4326"


def get_api_key():
    return (QgsSettings().value(API_KEY_SETTING, "") or "").strip()


def set_api_key(key):
    QgsSettings().setValue(API_KEY_SETTING, (key or "").strip())


class TilesMissing(Exception):
    """Tiles are missing for the calculation; the download has been started."""


class FetchError(Exception):
    pass


def _bbox_to(rect, src_crs, dst_crs):
    """Transform a rectangle (xmin, ymin, xmax, ymax); the edges are densified."""
    tr = QgsCoordinateTransform(src_crs, dst_crs, QgsCoordinateTransformContext())
    r = tr.transformBoundingBox(QgsRectangle(*rect))
    return (r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum())


# -------------------------------------------- Sources
class _Source:
    """
    Everything in units of the CRS of the source (crs):
      tile_size  edge length of a tile
      res        grid spacing (x, y)
      bounds     area (xmin, ymin, xmax, ymax) or None = worldwide
    """
    id = ""
    label = ""
    attribution = ""
    note = ""
    needs_api_key = False
    crs_id = WGS84_ID
    tile_size = 0.25
    res = (RES_DEG, RES_DEG)
    bounds = None
    step_m = 10.0              # Spacing of the sample points along the route (meters)
    cache_tag = CACHE_VERSION  # new value = tiles of this source are loaded again

    @property
    def crs(self):
        c = self.__dict__.get("_crs")
        if c is None:
            c = QgsCoordinateReferenceSystem(self.crs_id)
            self._crs = c
        return c

    def tile_key(self, x, y):
        """Tile number (ix, iy) for a coordinate in the CRS of the source."""
        t = self.tile_size
        return (int(math.floor(x / t)), int(math.floor(y / t)))

    def tile_bounds(self, key, pad=None):
        if pad is None:
            pad = PAD_PX * max(abs(self.res[0]), abs(self.res[1]))
        ix, iy = key
        t = self.tile_size
        return (ix * t - pad, iy * t - pad, (ix + 1) * t + pad, (iy + 1) * t + pad)

    def covers(self, key):
        if self.bounds is None:
            return True
        w, s, e, n = self.tile_bounds(key, 0)
        bw, bs, be, bn = self.bounds
        return e > bw and w < be and n > bs and s < bn

    def open(self, gdal, api_key):
        """Once per download task: prepare the connection."""

    def fetch(self, gdal, key, api_key):
        """Returns (array float32 in meters, (x0, dx, y0, dy)) in the CRS of the source."""
        raise NotImplementedError

    def close(self):
        pass


def _clean(arr, factor=1.0, offset=0.0, nodata=None):
    """NoData -> NaN, apply the elevation factor, remove implausible values."""
    arr = arr.astype(np.float32)
    bad = ~np.isfinite(arr) | (arr == NODATA)
    if nodata is not None:
        bad |= arr == np.float32(nodata)
    arr[bad] = np.nan
    arr = arr * np.float32(factor) + np.float32(offset)
    with np.errstate(invalid="ignore"):
        arr[(arr < -1000) | (arr > 9000)] = np.nan
    return arr


def _empty_tile(source, key):
    """Tile without data (lies outside the file)."""
    w, s, e, n = source.tile_bounds(key)
    return (np.full((2, 2), np.nan, np.float32),
            (w, (e - w) / 2.0, n, -(n - s) / 2.0))


def _read_window(gdal, ds, bounds, factor=1.0):
    """
    Read a window WITHOUT reprojection: exactly the pixels of the file that touch the
    rectangle (in the CRS of the file). Returns (array, (x0, dx, y0, dy)) or None.
    """
    gt = ds.GetGeoTransform()
    if gt[2] != 0 or gt[4] != 0:
        raise FetchError("Rotated rasters are not supported")
    w, s, e, n = bounds
    xs = sorted(((w - gt[0]) / gt[1], (e - gt[0]) / gt[1]))
    ys = sorted(((n - gt[3]) / gt[5], (s - gt[3]) / gt[5]))
    c0 = max(0, int(math.floor(xs[0])))
    c1 = min(ds.RasterXSize, int(math.ceil(xs[1])))
    r0 = max(0, int(math.floor(ys[0])))
    r1 = min(ds.RasterYSize, int(math.ceil(ys[1])))
    if c1 - c0 < 2 or r1 - r0 < 2:
        return None
    band = ds.GetRasterBand(1)
    raw = band.ReadAsArray(c0, r0, c1 - c0, r1 - r0)
    if raw is None:
        raise FetchError(gdal.GetLastErrorMsg() or "Reading the raster failed")
    arr = _clean(raw, factor, band.GetOffset() or 0.0, band.GetNoDataValue())
    return arr, (gt[0] + c0 * gt[1], gt[1], gt[3] + r0 * gt[5], gt[5])


def _warp(gdal, src, source, key, factor=1.0, resample="bilinear"):
    """Only if needed: resample onto the grid of the source (same or different CRS)."""
    out = gdal.Warp(
        "", src, format="MEM", dstSRS=source.crs.toWkt(),
        outputBounds=source.tile_bounds(key),
        xRes=abs(source.res[0]), yRes=abs(source.res[1]),
        resampleAlg=resample, outputType=gdal.GDT_Float32, dstNodata=NODATA,
        multithread=True,
    )
    if out is None:
        raise FetchError(gdal.GetLastErrorMsg() or "reprojection failed")
    band = src.GetRasterBand(1)
    arr = _clean(out.GetRasterBand(1).ReadAsArray(), factor, band.GetOffset() or 0.0)
    gt = out.GetGeoTransform()
    out = None
    return arr, (gt[0], gt[1], gt[3], gt[5])


def _same_crs(ds, crs):
    c = QgsCoordinateReferenceSystem()
    c.createFromWkt(ds.GetProjection())
    return c.isValid() and c == crs


def _download_geotiff(gdal, url, service):
    """Fetch a GeoTIFF via HTTP (QGIS network incl. proxy). Returns (dataset, vsi path)."""
    req = QgsBlockingNetworkRequest()
    err = req.get(QNetworkRequest(QUrl(url)), forceRefresh=True)
    reply = req.reply()
    data = bytes(reply.content())
    status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
    if err != QgsBlockingNetworkRequest.NoError or data[:4] not in (b"II*\x00", b"MM\x00*"):
        text = data[:300].decode("utf-8", "replace").strip() or req.errorMessage()
        if status in (401, 403):
            text = "API-Key invalid. " + text
        raise FetchError(f"{service} (HTTP {status}): {text}")
    vsi = f"/vsimem/steigung_{uuid.uuid4().hex}.tif"
    gdal.FileFromMemBuffer(vsi, data)
    ds = gdal.Open(vsi)
    if ds is None:
        gdal.Unlink(vsi)
        raise FetchError(gdal.GetLastErrorMsg() or "no readable GeoTIFF")
    return ds, vsi


def _download_bytes(url, service):
    """
    Fetch a file via HTTP (QGIS network incl. proxy).
    Returns the bytes, or None if the server reports 404 (the file does not exist).
    Other errors (no network, server error) -> FetchError, the tile is retried later.
    """
    req = QgsBlockingNetworkRequest()
    err = req.get(QNetworkRequest(QUrl(url)), forceRefresh=True)
    reply = req.reply()
    status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
    if status in (404, 410):
        return None
    data = bytes(reply.content())
    if err != QgsBlockingNetworkRequest.NoError:
        text = data[:300].decode("utf-8", "replace").strip() or req.errorMessage()
        raise FetchError(f"{service} (HTTP {status}): {text}")
    return data


class EuDtmSource(_Source):
    """
    The EU-DTM is in EPSG:3035 (30 m). The OpenTopography API, however, only accepts the
    extent in degrees: the tile (3035) is therefore transformed to degrees for the
    REQUEST (with margin); the delivered raster itself
    stays in 3035.
    """
    id = "eu_dtm"
    label = "EU_DTM 30m, Europe"
    attribution = "EU_DTM, OpenTopography – portal.opentopography.org CC BY 4.0"
    note = "Digital Terrain Model of Continental Europe from Satellite Data, 30m "'<a href="https://portal.opentopography.org/datasetMetadata?otCollectionID=OT.092022.3035.1">Source</a>' 
    needs_api_key = True
    crs_id = "EPSG:3035"
    res = (30.0, -30.0)
    tile_size = 19200.0                          # 640 x 640 pixels
    BOUNDS_DEG = (-31.844, 27.384, 34.767, 71.617)
    MARGIN_DEG = 0.005                           # Margin of the request in degrees
    URL = ("https://portal.opentopography.org/API/globaldem?demtype=EU_DTM"
           "&south={s:.5f}&north={n:.5f}&west={w:.5f}&east={e:.5f}"
           "&outputFormat=GTiff&API_Key={k}")

    @property
    def bounds(self):
        b = self.__dict__.get("_bounds")
        if b is None:
            b = _bbox_to(self.BOUNDS_DEG, QgsCoordinateReferenceSystem(WGS84_ID), self.crs)
            self._bounds = b
        return b

    def fetch(self, gdal, key, api_key):
        if not api_key:
            raise FetchError("OpenTopography-API-Key missing")
        tb = self.tile_bounds(key)
        w, s, e, n = _bbox_to(tb, self.crs, QgsCoordinateReferenceSystem(WGS84_ID))
        m = self.MARGIN_DEG
        url = self.URL.format(s=s - m, n=n + m, w=w - m, e=e + m, k=api_key)
        src, vsi = _download_geotiff(gdal, url, "OpenTopography")
        try:
            if _same_crs(src, self.crs):
                tile = _read_window(gdal, src, tb)
                return tile if tile is not None else _empty_tile(self, key)
            return _warp(gdal, src, self, key)      # Response in a different CRS: to 3035
        finally:
            src = None
            gdal.Unlink(vsi)


class TirolSource(_Source):
    id = "tirol"
    label = "DTM Tyrol 5m"
    attribution = "Land Tirol – data.tirol.gv.at CC BY 4.0"
    note = "Digital Terrain Model of Tyrol from Airborne Laserscanning, 5m (WCS) "'<a href="https://www.data.gv.at/datasets/0454f5f3-1d8c-464e-847d-541901eb021a?locale=de">Source</a>'
    crs_id = "EPSG:31254"                     # MGI / Austria GK West
    res = (5.0, -5.0)
    tile_size = 5000.0                        # 5 x 5 km = 1000 x 1000 pixels
    step_m = 5.0
    WCS = "https://gis.tirol.gv.at/arcgis/services/Service_Public/terrain/MapServer/WCSServer"
    COVERAGE = "Gelaendemodell_5m_M28"
    # Grid of the service (from DescribeCoverage) in EPSG:31254: the cell centers lie
    # on full 5 m, so the cell edges are at x2.5 / x7.5 (see ENVELOPE).
    # X0/Y0 = left/top EDGE of the grid. The request must fall exactly on these edges,
    # otherwise the server takes the nearest real cell for every cell
    # (up to 2.5 m off).
    ENVELOPE = (-18752.5, 167802.5, 202157.5, 293567.5)
    X0, Y0, CELL = ENVELOPE[0], ENVELOPE[3], 5.0
    bounds = ENVELOPE
    cache_tag = "n2"          # n1 tiles were shifted by half a cell

    def fetch(self, gdal, key, api_key):
        w, s, e, n = self.tile_bounds(key)
        ex = self.ENVELOPE
        minx, maxx = max(w, ex[0]), min(e, ex[2])
        miny, maxy = max(s, ex[1]), min(n, ex[3])
        if maxx - minx < 2 * self.CELL or maxy - miny < 2 * self.CELL:
            return _empty_tile(self, key)          # Tile lies outside
        # snap to the 5 m grid of the service so that nothing is resampled
        c = self.CELL
        minx = self.X0 + math.floor((minx - self.X0) / c) * c
        maxx = self.X0 + math.ceil((maxx - self.X0) / c) * c
        maxy = self.Y0 - math.floor((self.Y0 - maxy) / c) * c
        miny = self.Y0 - math.ceil((self.Y0 - miny) / c) * c
        url = (f"{self.WCS}?service=WCS&version=1.0.0&request=GetCoverage"
               f"&coverage={self.COVERAGE}&crs={self.crs_id}&response_crs={self.crs_id}"
               f"&bbox={minx:.1f},{miny:.1f},{maxx:.1f},{maxy:.1f}"
               f"&resx={c:g}&resy={c:g}&format=GeoTIFF")
        src, vsi = _download_geotiff(gdal, url, "WCS Tirol")
        try:
            tile = _read_window(gdal, src, (w, s, e, n))
            if tile is None:
                return _empty_tile(self, key)
            tile[0][tile[0] == 0] = np.nan   # outside Tyrol the service returns 0 instead of "no data"
            return tile
        finally:
            src = None
            gdal.Unlink(vsi)


class BayernSource(_Source):
    """
    DGM 5 m of the Bavarian surveying administration (OpenData, CC BY 4.0).
    Every 1 km tile is a ZIP file with a text file "x y z" (200 x 200 points).
    The points lie on the cell centers (x.5): the cell edges fall exactly on the
    tile boundaries, the values are taken over 1:1.
    Tiles without margin: for bilinear interpolation at tile boundaries
    DemCache._sample_grid fetches the neighboring cells from the neighboring tile.
    """
    id = "bayern"
    label = "DTM Bavaria 5m"
    attribution = "Bayerische Vermessungsverwaltung – geodaten.bayern.de CC BY 4.0"
    note = "Digital Terrain Model of Bavaria from Airborne Laserscanning, 5m " '<a href="https://geodaten.bayern.de/opengeodata/OpenDataDetail.html?pn=dgm5">Source</a>'
    crs_id = "EPSG:25832"                     # ETRS89 / UTM 32N, for all of Bavaria
    res = (5.0, -5.0)
    tile_size = 1000.0                        # = download tile 1 x 1 km
    step_m = 5.0
    CELL = 5.0
    CELLS = 200                               # Cells per tile side
    URL = "https://download1.bayernwolke.de/a/dgm/dgm5xyz/{ix}_{iy}.zip"   # ix, iy in km
    # Rectangle around the state border (VG250), rounded to whole tiles
    bounds = (498000.0, 5235000.0, 856000.0, 5602000.0)

    def fetch(self, gdal, key, api_key):
        ix, iy = key
        x0, y1 = ix * self.tile_size, (iy + 1) * self.tile_size   # upper left corner
        gt = (x0, self.CELL, y1, -self.CELL)
        arr = np.full((self.CELLS, self.CELLS), np.nan, np.float32)
        data = _download_bytes(self.URL.format(ix=ix, iy=iy), "DGM Bayern")
        if data is None:                      # 404: tile does not exist (outside Bavaria)
            return arr, gt
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                name = next(n for n in zf.namelist() if n.lower().endswith((".txt", ".xyz")))
                xyz = np.loadtxt(io.BytesIO(zf.read(name)), dtype=np.float64, ndmin=2)
        except (zipfile.BadZipFile, StopIteration, ValueError) as e:
            raise FetchError(f"DGM Bayern {ix}_{iy}: Data error ({e})")
        # sort every point into its cell based on its coordinates
        col = np.floor((xyz[:, 0] - x0) / self.CELL).astype(np.int64)
        row = np.floor((y1 - xyz[:, 1]) / self.CELL).astype(np.int64)
        ok = (col >= 0) & (col < self.CELLS) & (row >= 0) & (row < self.CELLS)
        arr[row[ok], col[ok]] = xyz[ok, 2]
        return _clean(arr), gt


class Gedtm30Source(_Source):
    id = "gedtm30"
    label = "GEDTM30, worldwide, 30m"
    attribution = "GEDTM30, OpenTopography – portal.opentopography.org CC BY 4.0"
    note = "Global Ensemble Digital Terrain Model from Satellite Data, 30m " '<a href="https://portal.opentopography.org/datasetMetadata?otCollectionID=OT.082025.4326.1">Source</a>'
    crs_id = WGS84_ID
    tile_size = 0.25
    res = (0.00025, -0.00025)                 # Grid spacing of the file
    # (name, GDAL path, factor to meters if the file itself does not specify one)
    FILES = [
        ("v1.1",
         "/vsicurl/https://s3.opengeohub.org/global/edtm/"
         "gedtm_rf_m_30m_s_20060101_20151231_go_epsg.4326.3855_v20250611.tif", 0.1),
        ("v1.2",
         "/vsicurl/https://s3.opengeohub.org/global/dtm/v1.2/"
         "gedtm_rf_m_30m_s_20060101_20151231_go_epsg.4326.3855_v1.2.tif", 1.0),
    ]

    def open(self, gdal, api_key):
        self.ds, errors = None, []
        for name, path, factor in self.FILES:
            gdal.ErrorReset()
            ds = gdal.Open(path)
            if ds is not None:
                file_scale = ds.GetRasterBand(1).GetScale()
                self.factor = file_scale if file_scale not in (None, 0.0, 1.0) else factor
                self.ds = ds
                return
            errors.append(f"{name}: {gdal.GetLastErrorMsg() or 'unknown error'}")
        raise FetchError("GEDTM30 could not be accessed – " + " | ".join(errors))

    def fetch(self, gdal, key, api_key):
        tile = _read_window(gdal, self.ds, self.tile_bounds(key), self.factor)
        return tile if tile is not None else _empty_tile(self, key)

    def close(self):
        self.ds = None


class OwnRasterSource(_Source):
    """Own elevation model from a raster file (GeoTIFF etc.).

    Stays in the CRS of the file (metric or degrees).
    Grid spacing: at least 5 m, or the resolution of the file if it is coarser.
    """
    TILE_M = 5000.0      # Tile size for a metric CRS
    TILE_DEG = 0.05      # Tile size for a CRS in degrees (approx. 3.8 x 5.6 km)
    MIN_RES_M = 5.0

    def __init__(self, path):
        self.path = path
        name = os.path.basename(path)
        key = os.path.normcase(os.path.abspath(path))
        # id from the path: different files get different cache tiles
        self.id = "own_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        self.label = f"Own elevation model ({name})"
        self.attribution = f"Elevation data: {name} (own file)"
        self.note = "Own elevation model. If resolution is finer than 5m, data will be resmapled internally to 5m"
        self._read_metadata()

    @property
    def crs(self):
        return self._crs

    def _read_metadata(self):
        """Read CRS, area, resolution and elevation factor from the file."""
        from osgeo import gdal
        ds = gdal.Open(self.path)
        if ds is None:
            raise FetchError(f"Cannot open raster file: {self.path}")
        crs = QgsCoordinateReferenceSystem()
        crs.createFromWkt(ds.GetProjection())
        if not crs.isValid():
            raise FetchError("The raster file has no coordinate reference system.")
        self._crs = crs
        self.crs_id = crs.authid() or crs.toWkt()
        gt = ds.GetGeoTransform()
        nx, ny = ds.RasterXSize, ds.RasterYSize
        self.rotated = gt[2] != 0 or gt[4] != 0

        # Area in the CRS of the file (corners)
        xs = [gt[0] + fx * nx * gt[1] + fy * ny * gt[2] for fx in (0, 1) for fy in (0, 1)]
        ys = [gt[3] + fx * nx * gt[4] + fy * ny * gt[5] for fx in (0, 1) for fy in (0, 1)]
        self.bounds = (min(xs), min(ys), max(xs), max(ys))

        # Meters per CRS unit (x, y)
        if crs.isGeographic():
            mid = _bbox_to(self.bounds, crs, QgsCoordinateReferenceSystem(WGS84_ID))
            lat = (mid[1] + mid[3]) / 2.0
            m_x, m_y = 111320.0 * math.cos(math.radians(lat)), 111320.0
            self.tile_size = self.TILE_DEG
        else:
            f = QgsUnitTypes.fromUnitToUnitFactor(crs.mapUnits(), QgsUnitTypes.DistanceMeters)
            m_x = m_y = f
            self.tile_size = self.TILE_M / f

        # Pixel size of the file in meters
        px_m = max(abs(gt[1]) * m_x, abs(gt[5]) * m_y)

        # Grid spacing: at least 5 m, otherwise that of the file
        self.res_m = max(self.MIN_RES_M, px_m)
        self.coarsen = px_m < self.res_m           # finer than 5 m: average to 5 m
        if self.coarsen:
            self.res = (self.res_m / m_x, -self.res_m / m_y)
        else:
            self.res = (gt[1], gt[5])
        self.step_m = min(10.0, max(5.0, self.res_m / 3.0))

        scale = ds.GetRasterBand(1).GetScale()
        self.factor = scale if scale not in (None, 0.0, 1.0) else 1.0
        ds = None

    def open(self, gdal, api_key):
        self.ds = gdal.Open(self.path)
        if self.ds is None:
            raise FetchError(f"Cannot open raster file: {self.path}")

    def fetch(self, gdal, key, api_key):
        if not self.coarsen and not self.rotated:
            tile = _read_window(gdal, self.ds, self.tile_bounds(key), self.factor)
            return tile if tile is not None else _empty_tile(self, key)
        # finer than 5 m: average to 5 m in the same CRS
        return _warp(gdal, self.ds, self, key, self.factor,
                     "average" if self.coarsen else "bilinear")

    def close(self):
        self.ds = None


SOURCES = {s.id: s() for s in (EuDtmSource, TirolSource, BayernSource, Gedtm30Source)}
DEFAULT_SOURCE = EuDtmSource.id


def register_own_source(path):
    """Register an own DEM as an elevation source (or return the already registered one)."""
    src = OwnRasterSource(path)
    if src.id not in SOURCES:
        SOURCES[src.id] = src
    return SOURCES[src.id]

# ---------------------------------------------------------- Download-Task
class _FetchTask(QgsTask):
    def __init__(self, cache, source_id, keys, api_key):
        super().__init__(f"Hiking_Slope: loading {len(keys)} tile(s)"
                         f"({SOURCES[source_id].label})", QgsTask.CanCancel)
        self.cache = cache
        self.source_id = source_id
        self.keys = list(keys)
        self.api_key = api_key
        self.error = None
        self.failed = set()

    def run(self):
        try:
            from osgeo import gdal
        except ImportError as e:
            self.error = str(e)
            self.failed = set(self.keys)
            return False
        if hasattr(gdal, "ExceptionMgr"):   # GDAL >= 3.7, without changing a global setting
            with gdal.ExceptionMgr(useExceptions=False):
                return self._run(gdal)
        return self._run(gdal)

    def _run(self, gdal):
        gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
        gdal.SetConfigOption("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
        gdal.SetConfigOption("GDAL_HTTP_MAX_RETRY", "3")
        gdal.SetConfigOption("GDAL_HTTP_RETRY_DELAY", "1")

        source = copy.copy(SOURCES[self.source_id])   # own instance per task
        try:
            source.open(gdal, self.api_key)
        except Exception as e:
            self.error = str(e)
            self.failed = set(self.keys)
            return False

        try:
            for i, key in enumerate(self.keys):
                if self.isCanceled():
                    self.failed |= set(self.keys[i:])
                    return False
                try:
                    arr, gt = source.fetch(gdal, key, self.api_key)
                    self.cache._store(self.source_id, key, arr, gt)
                except Exception as e:
                    self.error = str(e)
                    self.failed.add(key)
                    if "API-Key" in str(e):          # wrong key: stop requesting
                        self.failed |= set(self.keys[i + 1:])
                        break
                self.setProgress(100.0 * (i + 1) / len(self.keys))
        finally:
            source.close()
        return not self.failed

    def finished(self, result):
        self.cache._task_finished(self)    # runs in the main thread again


# --------------------------------------------------------------------------- Cache
class DemCache(QObject):
    tilesReady = pyqtSignal()
    fetchFailed = pyqtSignal(str)
    _requested = pyqtSignal(str, object)   # render thread -> main thread

    def __init__(self, cache_dir=None, parent=None):
        super().__init__(parent)
        self.cache_dir = cache_dir or os.path.join(
            QgsApplication.qgisSettingsDirPath(), "cache", "elevation_dem")
        os.makedirs(self.cache_dir, exist_ok=True)
        self._mem = {}
        self._lock = threading.Lock()
        self._pending = set()      # (source_id, key)
        self._failed = {}          # (source_id, key) -> time
        self._tasks = []
        self._callbacks = []
        self._requested.connect(self._start_fetch, Qt.QueuedConnection)
        # Register the QGIS quit signal to clear the cache when QGIS is closed
        QgsApplication.instance().aboutToQuit.connect(self.clear_cache)

    def _path(self, source_id, key):
        return os.path.join(self.cache_dir,
                            f"{source_id}_{_cache_tag(source_id)}_{key[0]}_{key[1]}.npz")

    def _store(self, source_id, key, arr, gt):
        np.savez_compressed(self._path(source_id, key), dem=arr,
                            gt=np.array(gt, dtype=np.float64))
        with self._lock:
            self._mem[(source_id, key)] = (arr, gt)

    def has_tile(self, source_id, key):
        with self._lock:
            if (source_id, key) in self._mem:
                return True
        return os.path.exists(self._path(source_id, key))

    def _get(self, source_id, key):
        with self._lock:
            tile = self._mem.get((source_id, key))
        if tile is not None:
            return tile
        path = self._path(source_id, key)
        if not os.path.exists(path):
            return None
        try:
            with np.load(path) as f:
                tile = (f["dem"], tuple(f["gt"]))
        except Exception:
            return None
        with self._lock:
            self._mem[(source_id, key)] = tile
        return tile

    # -------------- Query
    def sample_many(self, source_id, xs, ys):
        """
        Bilinear elevations at points in the CRS OF THE SOURCE (SOURCES[source_id].crs).
        Returns (elevations with NaN, missing_tiles).
        """
        xs = np.asarray(xs, dtype=np.float64)
        ys = np.asarray(ys, dtype=np.float64)
        src = SOURCES[source_id]
        if hasattr(src, "CELLS"):             # Tiles without margin (Bavaria)
            return self._sample_grid(source_id, src, xs, ys)
        out = np.full(xs.shape, np.nan)
        missing = set()
        t = src.tile_size
        ix = np.floor(xs / t).astype(np.int64)
        iy = np.floor(ys / t).astype(np.int64)
        for key in set(zip(ix.tolist(), iy.tolist())):
            sel = (ix == key[0]) & (iy == key[1])
            tile = self._get(source_id, key)
            if tile is None:
                missing.add(key)
                continue
            out[sel] = _bilinear(tile[0], tile[1], xs[sel], ys[sel])
        return out, missing

    def _sample_grid(self, source_id, src, xs, ys):
        """
        Bilinear across tile boundaries: cell (i, j) counts globally from x = 0 / y = 0,
        each of the 4 neighboring cells is taken from the tile it lies in.
        """
        c, n = src.CELL, src.CELLS
        fx = xs / c - 0.5                      # Cell centers at x.5 -> index 0 at x = 2.5
        fy = ys / c - 0.5
        i0 = np.floor(fx).astype(np.int64)
        j0 = np.floor(fy).astype(np.int64)
        tx, ty = fx - i0, fy - j0
        missing = set()

        def cell(i, j):
            v = np.full(i.shape, np.nan)
            ki, kj = i // n, j // n
            for key in set(zip(ki.tolist(), kj.tolist())):
                sel = (ki == key[0]) & (kj == key[1])
                tile = self._get(source_id, key)
                if tile is None:
                    missing.add(key)
                    continue
                arr = tile[0]
                v[sel] = arr[n - 1 - (j[sel] % n), i[sel] % n]   # Row 0 = north
            return v

        v = np.vstack([cell(i0, j0), cell(i0 + 1, j0), cell(i0, j0 + 1), cell(i0 + 1, j0 + 1)])
        w = np.vstack([(1 - tx) * (1 - ty), tx * (1 - ty), (1 - tx) * ty, tx * ty])
        # Cells without data (e.g. beyond the state border) are left out,
        # the remaining ones are averaged by their weight
        valid = ~np.isnan(v)
        wsum = (w * valid).sum(axis=0)
        with np.errstate(invalid="ignore", divide="ignore"):
            val = np.where(valid, w * v, 0.0).sum(axis=0) / wsum
        val[~valid.any(axis=0)] = np.nan
        return val, missing

    # -------------------- Download
    def request(self, source_id, keys):
        """Thread-safe: register missing tiles for loading."""
        if keys:
            self._requested.emit(source_id, set(keys))

    def ensure_tiles(self, source_id, keys, callback=None):
        """
        Main thread: make sure the tiles are available. callback(ok, error_text) is called
        as soon as everything is there (immediately if already in the cache). Resets earlier
        failed attempts. Returns the number of tiles to load.
        """
        source = SOURCES[source_id]
        if any(not source.covers(k) for k in keys):
            if callback:
                callback(False, f"The route lies (partly) outside the coverage area of {source.label}. "
                "Please choose another elevation model.")
            return 0

        missing = {k for k in keys if not self.has_tile(source_id, k)}
        if missing and source.needs_api_key and not get_api_key():
            if callback:
                callback(False, "Please enter an OpenTopography API key under 'DEM Settings'.")
            return 0
        for k in missing:
            self._failed.pop((source_id, k), None)
        if not missing:
            if callback:
                callback(True, None)
            return 0
        if callback:
            self._callbacks.append((source_id, set(missing), callback))
        self._start_fetch(source_id, missing)
        return len(missing)

    def _start_fetch(self, source_id, keys):
        now = time.time()
        keys = {k for k in keys
                if (source_id, k) not in self._pending
                and now - self._failed.get((source_id, k), 0) > RETRY_AFTER_S
                and SOURCES[source_id].covers(k)
                and not self.has_tile(source_id, k)}
        if not keys:
            return
        self._pending |= {(source_id, k) for k in keys}
        task = _FetchTask(self, source_id, keys, get_api_key())
        self._tasks.append(task)
        QgsApplication.taskManager().addTask(task)

    def _task_finished(self, task):
        self._pending -= {(task.source_id, k) for k in task.keys}
        now = time.time()
        for k in task.failed:
            self._failed[(task.source_id, k)] = now
        if task in self._tasks:
            self._tasks.remove(task)
        if task.error:
            QgsMessageLog.logMessage(task.error, LOG_TAG, Qgis.Warning)
            self.fetchFailed.emit(task.error)

        pending_keys = {k for s, k in self._pending if s == task.source_id}
        done = [c for c in self._callbacks
                if c[0] == task.source_id and not (c[1] & pending_keys)]
        for item in done:
            self._callbacks.remove(item)
            source_id, wanted, cb = item
            ok = all(self.has_tile(source_id, k) for k in wanted)
            cb(ok, None if ok else (task.error or "Download failed"))

        self.tilesReady.emit()

    # NEW: clear the cache (connected above, called when QGIS is closed: QgsApplication.instance().aboutToQuit.connect(self.clear_cache) )
    def clear_cache(self):
        """Deletes all cached tiles from the cache directory."""
        with self._lock:
            self._mem.clear()
            self._pending.clear()
            self._failed.clear()
        
        if os.path.exists(self.cache_dir):
            for filename in os.listdir(self.cache_dir):
                file_path = os.path.join(self.cache_dir, filename)
                try:
                    if os.path.isfile(file_path) or os.path.islink(file_path):
                        os.unlink(file_path)
                except Exception as e:
                    QgsMessageLog.logMessage(f"Could not delete cache file: {e}", LOG_TAG, Qgis.Warning)


def _cache_tag(source_id):
    src = SOURCES.get(source_id)
    return src.cache_tag if src is not None else CACHE_VERSION


def _bilinear(arr, gt, xs, ys):
    """Bilinear interpolation; pixel values apply to the pixel center. gt = (x0, dx, y0, dy)."""
    x = (xs - gt[0]) / gt[1] - 0.5
    y = (ys - gt[2]) / gt[3] - 0.5
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx, fy = x - x0, y - y0
    h, w = arr.shape
    x0 = np.clip(x0, 0, w - 2)
    y0 = np.clip(y0, 0, h - 2)
    v00, v10 = arr[y0, x0], arr[y0, x0 + 1]
    v01, v11 = arr[y0 + 1, x0], arr[y0 + 1, x0 + 1]
    val = (v00 * (1 - fx) * (1 - fy) + v10 * fx * (1 - fy)
           + v01 * (1 - fx) * fy + v11 * fx * fy)
    bad = np.isnan(val)
    if bad.any():   # one neighbor without data: mean of the valid ones
        stack = np.vstack([v00[bad], v10[bad], v01[bad], v11[bad]])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            val[bad] = np.nanmean(stack, axis=0)
    return val
