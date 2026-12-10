# OSU Lidar Explorer

A local web map for browsing Oregon lidar tile boundaries and finding or copying the corresponding LAZ files.

## Features

- Displays discovered shapefile boundaries on an interactive Leaflet map.
- Searches and toggles boundary layers, fits the map to visible layers, and selects tiles by clicking or drawing a box.
- Find matching LAZ files for the selected tiles, including missing tiles, file sizes, and totals, before copying files to a chosen folder.
- 
## Requirements

- Windows and Python
- Read access to the lidar project data root:
  `\\lidar\lds\OREGON LIDAR CONSORTIUM PROJECT DATA`
- Internet access for the Leaflet assets and OpenStreetMap map tiles

Install the Python dependency from the project directory:

```powershell
py -m pip install -r requirements.txt
```

`requirements.txt` installs Flask, GeoPandas, and Waitress. Waitress serves the Flask app as its WSGI server; Leaflet is loaded from the unpkg CDN by the page.

## Run

From the project directory:

```powershell
py .\app.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The server binds to localhost and defaults to port `8000`. To use another port in PowerShell:

```powershell
$env:PORT = "8080"
py .\app.py
```

The app loads the boundary layer list at startup without reading the shapefiles. A shapefile is read the first time its layer is enabled, and its GeoJSON and tile IDs are cached in memory for the rest of the session.

To regenerate automatic path discovery from the configured data root:

```powershell
py .\app.py --rebuild
```

## Data discovery and configuration

### 1. Initialization (run with the --rebuild options)
At initialization, the app searches each lidar project inside the Oregon Lidar Consortium Project Data. Under each location directory, the app searches `VECTOR` or `VECTORS` folders for shapefiles whose names contain `_075_` or `_0_75_` (these are 0.75 minutes tile) `POINTS` and `RASTERS` directories are excluded from vector discovery. The program then find the corresponding POINTS folder (usually at the same level of the `VECTOR` folder) that contains at least one .laz file and find the `tile_field` in the shapefile (usually tile_id). After each location, the program will define layers : obj (
#### Multiple sublayers
By default, each location should have one matching shapefile. However, some projects involve using different projections (UTM10/UTM11), different areas, or different types of data (Near Infrared or Topobathyematric data). As a result, multiple matching shapefiles would be found. In this case, the program automatically reIn those cases, the program automatically find matching POINTS/

The app creates the `db/` directory and uses:

- `automatic_paths.json` for discovered locations and layer paths. It is generated and refreshed during `--rebuild`.
- `custom_paths.json` for manually configured paths, read during `--rebuild` and incorporated into `automatic_paths.json`. `custom_paths.json` need at least 

When running from source, `db/` and `logs/` are beside `app.py`. In a PyInstaller build, they are beside the executable; bundled HTML, JavaScript, CSS, and the title icon are served from the PyInstaller asset directory. Place `custom_paths.json` in the executable's `db/` folder and run with `--rebuild` to apply it.

Custom path entries require `location_id` and `vectors_path`. They may also specify `layer_name`, `points_path`, and `tile_field`; an omitted `layer_name` defaults to `location_id`, and an omitted `points_path` is discovered beside the shapefile. A provided points folder is validated for LAS/LAZ files. The `vectors_path` must identify a `.shp` file. If `tile_field` is empty, the app detects a tile-name field when preparing the boundary cache.

At startup, each configured points folder is checked to ensure it exists and contains at least one `.laz` file directly inside it. Invalid paths are written to the error log and prevent the app from starting until corrected.

On a rebuild, custom entries replace automatic vector discovery for their locations and are written into `automatic_paths.json`. Normal starts read only `automatic_paths.json`; after editing `custom_paths.json`, run with `--rebuild` to apply the changes. The rebuild also prepares the boundary cache. On a normal start, the server loads this cache into memory; the browser fetches GeoJSON only for layers that are enabled.

## Using the map

1. Enable one or more layers in the sidebar. Use search or **Select all layers** to manage the list.
2. Click tiles or enable **Draw selection box** to select intersecting tiles.
3. Choose **Find LAZ files** to review matching and missing files and the total size.
4. Choose **Choose location to download LAZ files** to copy found files to a selected folder. This action copies files; it does not download them from a remote service.

## API

- `GET /api/layers` — lists available boundary layers and cached tile counts without returning GeoJSON.
- `GET /api/boundaries?layerId=<layer-id>` — returns the startup-cached GeoJSON for one requested layer.
- `POST /api/download-plan` — checks selected tile IDs and returns matching LAZ files and missing tiles.
- `POST /api/copy-files` — copies the planned files to a selected destination.

## Logs and generated files

Runtime databases and logs are local generated files. The single error log is truncated when the app starts. The repository `.gitignore` excludes `db/`, `logs/`, `temp/`, and `__pycache__/`.

## Current limitation
If there are multiple layers in a location and if there is any sublayer in the custom_path, path is not currently supported

