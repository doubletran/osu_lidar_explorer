# OSU Lidar Explorer

A local web map for browsing Oregon lidar tile boundaries and finding or copying the corresponding LAZ files.

## Features

- Displays discovered shapefile boundaries on an interactive Leaflet map.
- Searches and toggles boundary layers, fits the map to visible layers, and selects tiles by clicking or drawing a box.
- Reviews matching LAZ files, including missing tiles, file sizes, and totals, before copying files to a chosen folder.
- Logs shapefile discovery and read errors under `logs/`.

## Requirements

- Windows and Python
- Read access to the lidar project data root:
  `\\lidar\lds\OREGON LIDAR CONSORTIUM PROJECT DATA`
- Internet access for the Leaflet assets and OpenStreetMap map tiles

Install the Python dependency from the project directory:

```powershell
py -m pip install -r requirements.txt
```

`requirements.txt` installs GeoPandas. Leaflet is loaded from the unpkg CDN by the page.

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

The app discovers paths on the first run, reads the boundary shapefiles during startup, and saves the combined boundary response to `db/boundaries.json`. Later starts reuse that file, and `/api/boundaries` serves the prepared response without reopening the shapefiles.

To explicitly regenerate the boundary data from the currently configured paths:

```powershell
py .\app.py --rebuild-boundaries
```

If `boundaries.json` exists but is unreadable or malformed, startup reports an error rather than silently replacing it. Use the rebuild option to recreate it.

## Data discovery and configuration

The default data root is set in `app.py`. Under each location directory, the app searches `VECTOR` or `VECTORS` folders for shapefiles whose names contain `_075_` or `_0_75_`. Names containing `photo` or `ortho` are excluded. `POINTS` and `RASTERS` directories are excluded from vector discovery.

The app creates the `db/` directory and uses:

- `automatic_paths.json` for discovered locations and layer paths. It is generated only when it does not already exist.
- `custom_paths.json` for manually configured paths. Matching custom location/layer entries override automatic entries.
- `boundaries.json` for the prepared boundary response.

Path records require these fields: `location_id`, `layer_name`, `vectors_path`, `points_path`, and `tile_field`. The `vectors_path` must identify a `.shp` file. The configured points folder should contain the corresponding `.laz` files.

Because existing path databases and boundary data are reused, edits to source data or path records do not automatically refresh `boundaries.json`. Run with `--rebuild-boundaries` after changing those inputs. To regenerate automatic path discovery, remove or back up `db/automatic_paths.json` before starting the app; it will be created again if absent.

## Using the map

1. Enable one or more layers in the sidebar. Use search or **Select all layers** to manage the list.
2. Click tiles or enable **Draw selection box** to select intersecting tiles.
3. Choose **Find LAZ files** to review matching and missing files and the total size.
4. Choose **Choose location to download LAZ files** to copy found files to a selected folder. This action copies files; it does not download them from a remote service.

## API

- `GET /api/boundaries` — serves the initialized boundary response.
- `POST /api/download-plan` — checks selected tile IDs and returns matching LAZ files and missing tiles.
- `POST /api/copy-files` — copies the planned files to a selected destination.

## Logs and generated files

Runtime databases and logs are local generated files. The repository `.gitignore` excludes `db/`, `logs/`, `temp/`, and `__pycache__/`.

